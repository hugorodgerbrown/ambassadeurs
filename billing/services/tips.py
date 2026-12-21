# Stripe hosted Checkout flow for a voluntary contribution ("tip"), VERB-110.
#
# A tip is a separate money flow from the prepaid registration deposit
# (billing.services.checkout) — it has no match-outcome lifecycle, so the Tip
# row is created PAID directly on confirmed payment (mirroring how
# record_deposit_paid creates a HELD Payment on completion, never at session
# creation).
#
# Unlike create_checkout_session's fixed per-registration idempotency key, a
# tip session has NO fixed idempotency key: a registrant may legitimately
# start several tip sessions with different amounts, and a fixed key with
# changed params would make Stripe error.
#
# verify_webhook and retrieve_checkout_session are reused as-is from
# billing.services.checkout — no duplication.

from __future__ import annotations

import logging

import stripe
from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils.translation import gettext as _

from matching.models import Registration

from ..models import Tip
from .payments import _configure_stripe, to_centimes

logger = logging.getLogger(__name__)


def tip_link_offered(registration: Registration | None) -> bool:
    """Return True when ``registration`` should be shown a link to ``/tip/``.

    The standalone tip page (``public:tip_page``) is linked from the homepage
    and the account page for the same audience it admits: free-tier
    registrants, while ``settings.TIPS_ENABLED`` is on. On top of the page's
    own gate it applies the confirmed-match panel's "don't ask twice" rule —
    once a tip has been paid the link is no longer offered. Callers link
    with ``?disclaimer=0``: nothing refunds a tip at season end, so the
    page must not promise one.

    Args:
        registration: The viewer's registration, or None for anonymous
            visitors and staff accounts without one.
    """
    if not settings.TIPS_ENABLED or registration is None:
        return False
    if not registration.is_free_tier:
        return False
    return not Tip.objects.for_registration(registration).paid().exists()


def create_tip_checkout_session(
    registration: Registration,
    *,
    amount_chf: int,
    message: str,
    success_url: str,
    cancel_url: str,
) -> stripe.checkout.Session:
    """Create a Stripe hosted Checkout Session for a voluntary contribution.

    ``mode="payment"`` with a single line item for ``amount_chf`` (converted
    to centimes via ``to_centimes``). No idempotency key is set — a registrant
    may legitimately start several tip sessions with different amounts, and a
    fixed key with changed params makes Stripe error.

    ``payment_method_types`` is deliberately NOT passed — see
    ``create_checkout_session`` for the reasoning (SKI-165). The methods on
    offer come from the Stripe dashboard, not from this call.

    Args:
        registration: The registration making the contribution.
        amount_chf: The whole-CHF amount to charge (1-500, validated by the
            caller's form).
        message: An optional "say something nice" message, stored in
            metadata and later persisted onto the Tip row (staff-only,
            not displayed to the tipper's counterpart).
        success_url: Where Stripe redirects on success. Must contain the
            literal ``{CHECKOUT_SESSION_ID}`` placeholder, which Stripe
            substitutes with the real session id.
        cancel_url: Where Stripe redirects if the payer cancels.

    Returns:
        The created ``stripe.checkout.Session`` (``.url`` is the redirect
        target, ``.id`` the session id).
    """
    _configure_stripe()
    session = stripe.checkout.Session.create(
        mode="payment",
        line_items=[
            {
                "price_data": {
                    "currency": settings.STRIPE_CURRENCY,
                    "unit_amount": to_centimes(amount_chf),
                    "product_data": {
                        "name": _("4 Vallées Ambassadors — thank-you tip"),
                    },
                },
                "quantity": 1,
            }
        ],
        customer_email=registration.user.email,
        success_url=success_url,
        cancel_url=cancel_url,
        metadata={
            "purpose": "tip",
            "registration_pk": str(registration.pk),
            "amount_chf": str(amount_chf),
            "message": message,
        },
    )
    logger.info(
        "Created Stripe tip Checkout session id=%s for registration pk=%s",
        session.id,
        registration.pk,
    )
    return session


def record_tip_paid(
    *,
    registration: Registration,
    amount_chf: int,
    message: str,
    stripe_payment_intent_id: str,
) -> tuple[Tip, bool]:
    """Idempotently record a PAID Tip for a completed Stripe payment.

    Idempotent on ``stripe_payment_intent_id``: if a Tip already exists for
    this payment intent (the return view and the webhook both racing to
    record the same completion), the existing row is returned unchanged
    rather than creating a duplicate. The row is only created on confirmed
    payment — an abandoned checkout leaves no DB trace.

    The check-then-create below is not race-safe on its own — unlike the
    deposit flow, a Tip has no outer ``select_for_update()`` lock (there is
    no Registration-level serialisation point to hang one off), so a
    concurrent webhook retry racing ``tip_return`` could both pass the
    ``.filter().first()`` check before either commits. The database-level
    ``unique_tip_stripe_payment_intent_id`` constraint (``Tip.Meta.constraints``)
    is the actual race guard: a losing concurrent insert raises
    ``IntegrityError``, caught below and turned into a re-fetch of the
    winner's row — the race degrades to idempotency, never a duplicate.

    Args:
        registration: The registration the tip belongs to.
        amount_chf: The whole-CHF amount charged.
        message: The optional "say something nice" message.
        stripe_payment_intent_id: The Stripe PaymentIntent id from the
            completed session — the idempotency key for this function.

    Returns:
        A ``(tip, created)`` tuple, mirroring ``QuerySet.get_or_create``'s
        return shape.
    """
    existing = Tip.objects.filter(
        stripe_payment_intent_id=stripe_payment_intent_id
    ).first()
    if existing is not None:
        logger.info(
            "record_tip_paid: Tip already recorded for "
            "stripe_payment_intent_id=%s (pk=%s); no-op.",
            stripe_payment_intent_id,
            existing.pk,
        )
        return existing, False

    try:
        with transaction.atomic():
            tip = Tip.objects.create(
                registration=registration,
                amount_chf=amount_chf,
                message=message,
                status=Tip.Status.PAID,
                stripe_payment_intent_id=stripe_payment_intent_id,
            )
    except IntegrityError:
        # Lost the race: a concurrent call (webhook vs. tip_return) committed
        # its insert first. The unique_tip_stripe_payment_intent_id constraint
        # guarantees exactly one winner, so this get() cannot raise
        # DoesNotExist.
        existing = Tip.objects.get(stripe_payment_intent_id=stripe_payment_intent_id)
        logger.info(
            "record_tip_paid: lost the create race for "
            "stripe_payment_intent_id=%s; returning the winner's Tip pk=%s.",
            stripe_payment_intent_id,
            existing.pk,
        )
        return existing, False
    logger.info(
        "record_tip_paid: created PAID Tip pk=%s for registration pk=%s "
        "(amount_chf=%s, stripe_payment_intent_id=%s)",
        tip.pk,
        registration.pk,
        tip.amount_chf,
        stripe_payment_intent_id,
    )
    return tip, True


def record_tip_refunded(tip: Tip, *, stripe_refund_id: str) -> tuple[Tip, bool]:
    """Idempotently record a refund that Stripe has already issued for ``tip``.

    A tip has no in-app refund path at all — ``Tip.Status.REFUNDED`` was
    documented as dashboard-initiated with nothing that ever set it, so the
    only way to correct a row was to hand-edit the admin, recording no refund
    id and no audit trail (SKI-164). This closes that loop from the
    charge.refunded webhook. It makes no Stripe call: the money has already
    moved.

    Idempotent on the current status, because a webhook can be redelivered.

    Returns:
        A ``(tip, updated)`` tuple; ``updated`` is False for the
        already-recorded no-op.
    """
    with transaction.atomic():
        locked: Tip = Tip.objects.select_for_update().get(pk=tip.pk)
        if locked.status == Tip.Status.REFUNDED:
            logger.info(
                "record_tip_refunded: Tip pk=%s already REFUNDED; no-op.",
                locked.pk,
            )
            return locked, False

        locked.status = Tip.Status.REFUNDED
        locked.stripe_refund_id = stripe_refund_id
        locked.save(update_fields=["status", "stripe_refund_id", "updated_at"])
    logger.info(
        "record_tip_refunded: Tip pk=%s reconciled to REFUNDED (stripe_refund_id=%s)",
        locked.pk,
        stripe_refund_id,
    )
    return locked, True


def _parse_tip_amount_chf(raw: str | None) -> int | None:
    """Parse the ``amount_chf`` session metadata value, or None if unusable.

    Metadata is attacker-influenced-adjacent (round-tripped through Stripe,
    but ultimately sourced from whatever ``create_tip_checkout_session`` was
    called with) — never trust it to be a clean integer string. Returns None
    rather than raising so both callers (``public.views.tips.tip_return``,
    ``handle_checkout_completed``) can degrade gracefully instead of a
    user-facing 500 / an unhandled exception in the always-200 webhook.
    """
    if raw is None:
        return None
    try:
        amount_chf = int(raw)
    except ValueError:
        return None
    # A non-positive amount would fail Tip.amount_chf's Postgres CHECK
    # constraint inside record_tip_paid, where the IntegrityError would be
    # misread as an idempotency race — reject it here instead.
    if amount_chf < 1:
        return None
    return amount_chf
