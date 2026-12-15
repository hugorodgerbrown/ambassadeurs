# Tests for billing.services.tips: Stripe hosted Checkout session creation
# for a voluntary contribution, and idempotent tip recording. Stripe is
# always mocked (monkeypatch stripe.checkout.Session.create) — no test in
# this module makes a real network call. Mirrors tests/billing/test_checkout.py.

from __future__ import annotations

from typing import Any

import pytest
import stripe
from django.test import override_settings

from billing.models import Tip
from billing.services.tips import (
    create_tip_checkout_session,
    record_tip_paid,
    tip_link_offered,
)
from tests.billing.factories import TipFactory
from tests.matching.factories import RegistrationFactory

pytestmark = pytest.mark.django_db


class _FakeCheckoutSession:
    """Minimal stand-in for a stripe.checkout.Session object."""

    def __init__(
        self,
        session_id: str = "cs_test0001",
        url: str = "https://checkout.stripe.com/pay/cs_test0001",
    ) -> None:
        self.id = session_id
        self.url = url


def _mock_session_create(
    monkeypatch: pytest.MonkeyPatch, **overrides: Any
) -> list[dict[str, Any]]:
    """Monkeypatch stripe.checkout.Session.create; return the call kwargs list."""
    calls: list[dict[str, Any]] = []

    def _fake_create(**kwargs: Any) -> _FakeCheckoutSession:
        calls.append(kwargs)
        return _FakeCheckoutSession(**overrides)

    monkeypatch.setattr(stripe.checkout.Session, "create", _fake_create)
    return calls


# ---------------------------------------------------------------------------
# create_tip_checkout_session
# ---------------------------------------------------------------------------


def test_create_tip_checkout_session_calls_stripe_with_expected_args(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """create_tip_checkout_session sends the expected mode/amount/methods/metadata."""
    calls = _mock_session_create(monkeypatch)
    registration = RegistrationFactory.create()

    create_tip_checkout_session(
        registration,
        amount_chf=10,
        message="Thanks for the help!",
        success_url="https://example.com/return/",
        cancel_url="https://example.com/cancel/",
    )

    assert len(calls) == 1
    kwargs = calls[0]
    assert kwargs["mode"] == "payment"
    # Deliberately absent (SKI-165): naming payment_method_types overrides
    # the account's dashboard configuration, so one unapproved method (e.g. a
    # TWINT application still pending) fails every payment, card included.
    assert "payment_method_types" not in kwargs
    assert kwargs["line_items"][0]["price_data"]["unit_amount"] == 1000
    assert kwargs["line_items"][0]["price_data"]["currency"] == "chf"
    assert kwargs["customer_email"] == registration.user.email
    assert kwargs["metadata"] == {
        "purpose": "tip",
        "registration_pk": str(registration.pk),
        "amount_chf": "10",
        "message": "Thanks for the help!",
    }
    assert kwargs["success_url"] == "https://example.com/return/"
    assert kwargs["cancel_url"] == "https://example.com/cancel/"


def test_create_tip_checkout_session_has_no_idempotency_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unlike the deposit flow, no fixed idempotency key is set.

    A registrant may legitimately start several tip sessions with different
    amounts; a fixed key with changed params would make Stripe error.
    """
    calls = _mock_session_create(monkeypatch)
    registration = RegistrationFactory.create()

    create_tip_checkout_session(
        registration,
        amount_chf=5,
        message="",
        success_url="https://example.com/return/",
        cancel_url="https://example.com/cancel/",
    )

    assert "idempotency_key" not in calls[0]


def test_create_tip_checkout_session_returns_the_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """create_tip_checkout_session returns the Session object from Stripe."""
    _mock_session_create(
        monkeypatch, session_id="cs_abc", url="https://checkout.stripe.com/pay/cs_abc"
    )
    registration = RegistrationFactory.create()

    session = create_tip_checkout_session(
        registration,
        amount_chf=20,
        message="",
        success_url="https://example.com/return/",
        cancel_url="https://example.com/cancel/",
    )

    assert session.id == "cs_abc"
    assert session.url == "https://checkout.stripe.com/pay/cs_abc"


def test_create_tip_checkout_session_configures_stripe_api_key(
    monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    """create_tip_checkout_session sets stripe.api_key from settings at call time."""
    _mock_session_create(monkeypatch)
    settings.STRIPE_SECRET_KEY = "sk_test_from_settings"  # noqa: S105
    registration = RegistrationFactory.create()

    create_tip_checkout_session(
        registration,
        amount_chf=5,
        message="",
        success_url="https://example.com/",
        cancel_url="https://example.com/",
    )

    assert stripe.api_key == "sk_test_from_settings"


# ---------------------------------------------------------------------------
# record_tip_paid
# ---------------------------------------------------------------------------


def test_record_tip_paid_creates_paid_tip() -> None:
    """record_tip_paid creates a PAID Tip when none exists yet."""
    registration = RegistrationFactory.create()

    tip, created = record_tip_paid(
        registration=registration,
        amount_chf=10,
        message="Cheers!",
        stripe_payment_intent_id="pi_test0001",
    )

    assert created is True
    assert tip.status == Tip.Status.PAID
    assert tip.amount_chf == 10
    assert tip.message == "Cheers!"
    assert tip.registration_id == registration.pk
    assert tip.stripe_payment_intent_id == "pi_test0001"
    assert Tip.objects.count() == 1


def test_record_tip_paid_is_idempotent_on_payment_intent_id() -> None:
    """A second call with the same stripe_payment_intent_id is a no-op."""
    registration = RegistrationFactory.create()

    first, first_created = record_tip_paid(
        registration=registration,
        amount_chf=10,
        message="",
        stripe_payment_intent_id="pi_shared",
    )
    second, second_created = record_tip_paid(
        registration=registration,
        amount_chf=10,
        message="",
        stripe_payment_intent_id="pi_shared",
    )

    assert first_created is True
    assert second_created is False
    assert first.pk == second.pk
    assert Tip.objects.count() == 1


def test_record_tip_paid_degrades_to_idempotency_on_create_race(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A concurrent create race (both callers pass the check-then-create's
    initial .filter().first() before either commits) degrades to idempotency
    — the loser re-fetches the winner's row rather than raising or creating
    a duplicate.

    Simulated by pre-creating the "winning" Tip row after
    record_tip_paid's own check has already run, forcing its .create() call
    to hit the unique_tip_stripe_payment_intent_id constraint exactly as a
    real concurrent commit would.
    """
    registration = RegistrationFactory.create()
    winner = TipFactory.create(
        registration=registration,
        amount_chf=10,
        stripe_payment_intent_id="pi_race",
    )

    real_filter = Tip.objects.filter

    def _filter_then_let_winner_land(*args: Any, **kwargs: Any) -> Any:
        # Simulate the race: return "not found yet" once, then let the real
        # queryset take over (the winner row already exists by this point,
        # planted above — this only fakes the *check*, not the DB state).
        qs = real_filter(*args, **kwargs)
        monkeypatch.setattr(Tip.objects, "filter", real_filter)
        return qs.none()

    monkeypatch.setattr(Tip.objects, "filter", _filter_then_let_winner_land)

    tip, created = record_tip_paid(
        registration=registration,
        amount_chf=10,
        message="",
        stripe_payment_intent_id="pi_race",
    )

    assert created is False
    assert tip.pk == winner.pk
    assert Tip.objects.filter(stripe_payment_intent_id="pi_race").count() == 1


# ---------------------------------------------------------------------------
# tip_link_offered — who is shown a link to the standalone tip page
# ---------------------------------------------------------------------------


def test_tip_link_offered_for_free_tier_registrant() -> None:
    """A free-tier registrant who has not tipped is offered the link."""
    registration = RegistrationFactory.create(fee_chf=0)
    assert tip_link_offered(registration) is True


def test_tip_link_not_offered_without_registration() -> None:
    """Anonymous visitors and staff (no registration) are never offered it."""
    assert tip_link_offered(None) is False


def test_tip_link_not_offered_to_paid_tier() -> None:
    """Someone who paid a deposit is never asked for a tip (ADR 0022)."""
    registration = RegistrationFactory.create(fee_chf=10)
    assert tip_link_offered(registration) is False


def test_tip_link_not_offered_after_a_paid_tip() -> None:
    """Once a tip has been paid the link is not offered again."""
    registration = RegistrationFactory.create(fee_chf=0)
    TipFactory.create(registration=registration, status=Tip.Status.PAID)
    assert tip_link_offered(registration) is False


@override_settings(TIPS_ENABLED=False)
def test_tip_link_not_offered_when_tips_disabled() -> None:
    """The TIPS_ENABLED kill switch withdraws the link for everyone."""
    registration = RegistrationFactory.create(fee_chf=0)
    assert tip_link_offered(registration) is False
