# Tests for the public site views.
#
# Covers the two-step registration flow (VERB-24, split by VERB-131): a role
# chooser (register_role) links to role-hardwired forms (register_form) at
# /register/<role>/; anonymous POST creates an UNVERIFIED registration and
# emails a confirmation link; confirming the link transitions
# UNVERIFIED → VERIFIED, logs the user in, and redirects to register_done.
# Facebook references are absent from all rendered pages.
#
# Also covers the match accept/decline flow (VERB-19): signed token grants
# access to the match page; HTMX partials for accept/decline are guarded by
# require_htmx; contact PII is only revealed after mutual accept.

import re
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
import stripe
from django.conf import settings
from django.core import mail
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from utm_tracker.models import LeadSource

from accounts.tokens import (
    make_match_access_token,
    make_registration_confirmation_token,
)
from billing.models import Payment, Tip
from matching.models import Match, Registration
from matching.services import accept_match, register_participant
from public.models import FormDownload, SurveyResponse
from tests.accounts.factories import UserFactory
from tests.billing.factories import PaymentFactory, TipFactory
from tests.matching.factories import MatchFactory, RegistrationFactory
from tests.public.factories import SurveyResponseFactory

pytestmark = pytest.mark.django_db


def test_home_renders() -> None:
    """The landing page returns 200 and uses the home template."""
    response = Client().get(reverse("public:home"))
    assert response.status_code == 200
    assert "public/home.html" in [t.name for t in response.templates]


def test_home_shows_both_role_ctas() -> None:
    """The homepage links directly to each role's hardwired registration form."""
    response = Client().get(reverse("public:home"))
    content = response.content
    ambassador_url = reverse("public:register_form", kwargs={"role": "ambassador"})
    referee_url = reverse("public:register_form", kwargs={"role": "referee"})
    assert ambassador_url.encode() in content
    assert referee_url.encode() in content
    assert b"I'm an Ambassador" in content
    assert b"I'm a Referee" in content


@override_settings(
    REGISTRATION_OPENS_AT="2020-01-01T00:00:00+00:00",
    REGISTRATION_CLOSES_AT="2020-12-31T23:59:59+00:00",
)
def test_home_shows_opens_soon_when_registration_closed() -> None:
    """With registration closed the homepage shows the opens-soon notice."""
    response = Client().get(reverse("public:home"))
    assert b"Registration opens soon" in response.content


def test_home_hides_opens_soon_when_registration_open() -> None:
    """With registration open (dev default) the opens-soon notice is hidden."""
    response = Client().get(reverse("public:home"))
    assert b"Registration opens soon" not in response.content


def test_home_contains_hero_image() -> None:
    """The homepage response includes the hero photograph path."""
    response = Client().get(reverse("public:home"))
    assert b"images/hero-1280.jpg" in response.content


@override_settings(SHOW_HOMEPAGE_QUEUE=True)
def test_home_mounts_queue_snapshot_when_enabled() -> None:
    """With SHOW_HOMEPAGE_QUEUE on, the homepage renders the queue card (VERB-149)."""
    response = Client().get(reverse("public:home"))
    assert b'id="queue-snapshot"' in response.content


@override_settings(SHOW_HOMEPAGE_QUEUE=False)
def test_home_hides_queue_snapshot_by_default() -> None:
    """With SHOW_HOMEPAGE_QUEUE off (the default), the queue card is omitted."""
    response = Client().get(reverse("public:home"))
    assert b'id="queue-snapshot"' not in response.content


# ---------------------------------------------------------------------------
# Role chooser (register_role)
# ---------------------------------------------------------------------------


def test_register_role_get_renders_matrix_and_continue() -> None:
    """GET /register/role/ asks both season questions and shows Continue."""
    response = Client().get(reverse("public:register_role"))
    assert response.status_code == 200
    assert "public/register_role.html" in [t.name for t in response.templates]
    content = response.content.decode()
    assert "Did you buy a season pass in 2024/25?" in content
    assert "Did you buy a season pass in 2025/26?" in content
    assert "Continue" in content
    assert 'name="pass_2024_25"' in content
    assert 'name="pass_2025_26"' in content


@override_settings(
    REGISTRATION_OPENS_AT="2020-01-01T00:00:00+00:00",
    REGISTRATION_CLOSES_AT="2020-12-31T23:59:59+00:00",
)
def test_register_role_closed_when_registration_closed() -> None:
    """With registration closed the chooser shows the closed page."""
    response = Client().get(reverse("public:register_role"))
    assert "public/register_closed.html" in [t.name for t in response.templates]


@pytest.mark.parametrize(
    ("pass_2024_25", "pass_2025_26"),
    [("yes", "yes"), ("yes", "no"), ("no", "yes")],
)
def test_register_role_post_any_yes_redirects_to_ambassador_form(
    pass_2024_25: str, pass_2025_26: str
) -> None:
    """POSTing any 'yes' answer redirects to the Ambassador form."""
    response = Client().post(
        reverse("public:register_role"),
        {"pass_2024_25": pass_2024_25, "pass_2025_26": pass_2025_26},
    )
    assert response.status_code == 302
    assert response.url == reverse(
        "public:register_form", kwargs={"role": "ambassador"}
    )


def test_register_role_post_both_no_redirects_to_referee_form() -> None:
    """POSTing 'no' to both questions redirects to the Referee form."""
    response = Client().post(
        reverse("public:register_role"),
        {"pass_2024_25": "no", "pass_2025_26": "no"},
    )
    assert response.status_code == 302
    assert response.url == reverse("public:register_form", kwargs={"role": "referee"})


def test_register_role_post_missing_answer_reincludes_form_with_error() -> None:
    """POSTing with a missing answer re-renders the form with a validation
    message, creates no Registration, and does not redirect.
    """
    response = Client().post(
        reverse("public:register_role"),
        {"pass_2024_25": "yes"},
    )
    assert response.status_code == 200
    assert "public/register_role.html" in [t.name for t in response.templates]
    content = response.content.decode()
    assert "Please answer both questions before continuing." in content
    assert Registration.objects.count() == 0


def test_register_role_post_already_registered_returns_403() -> None:
    """A logged-in, already-registered user POSTing to /register/role/ gets 403."""
    user = UserFactory.create()
    RegistrationFactory.create(
        user=user,
        role=Registration.Role.AMBASSADOR,
        prior_pass=Registration.PriorPass.SEASONAL,
        status=Registration.Status.VERIFIED,
    )
    client = Client()
    client.force_login(user)
    response = client.post(
        reverse("public:register_role"),
        {"pass_2024_25": "yes", "pass_2025_26": "no"},
    )
    assert response.status_code == 403
    assert "public/register_forbidden.html" in [t.name for t in response.templates]


# ---------------------------------------------------------------------------
# Role-derivation HTMX partial (register_role_derive)
# ---------------------------------------------------------------------------


def test_register_role_derive_plain_get_returns_400() -> None:
    """A plain (non-HTMX) GET to register_role_derive is rejected (Invariant 7)."""
    response = Client().get(reverse("public:register_role_derive"))
    assert response.status_code == 400


def test_register_role_derive_htmx_get_any_yes_shows_ambassador_button() -> None:
    """An HTMX GET with either answer 'yes' shows the Register as Ambassador button."""
    response = Client().get(
        reverse("public:register_role_derive"),
        {"pass_2024_25": "yes", "pass_2025_26": "no"},
        headers={"HX-Request": "true"},
    )
    assert response.status_code == 200
    assert "Register as Ambassador" in response.content.decode()


def test_register_role_derive_htmx_get_both_no_shows_referee_button() -> None:
    """An HTMX GET with both answers 'no' shows the Register as Referee button."""
    response = Client().get(
        reverse("public:register_role_derive"),
        {"pass_2024_25": "no", "pass_2025_26": "no"},
        headers={"HX-Request": "true"},
    )
    assert response.status_code == 200
    content = response.content.decode()
    assert "Register as Referee" in content
    assert "role-theme--referee" in content


def test_register_role_derive_htmx_get_incomplete_shows_continue_button() -> None:
    """An HTMX GET with a missing answer shows the neutral Continue button."""
    response = Client().get(
        reverse("public:register_role_derive"),
        {"pass_2024_25": "yes"},
        headers={"HX-Request": "true"},
    )
    assert response.status_code == 200
    content = response.content.decode()
    assert "Continue" in content
    assert "Register as" not in content


def test_register_role_derive_htmx_get_garbage_values_shows_continue_button() -> None:
    """Unexpected answer values derive no role and render Continue, not a 500."""
    response = Client().get(
        reverse("public:register_role_derive"),
        {"pass_2024_25": "banana", "pass_2025_26": "yes"},
        headers={"HX-Request": "true"},
    )
    assert response.status_code == 200
    content = response.content.decode()
    assert "Continue" in content
    assert "Register as" not in content


# ---------------------------------------------------------------------------
# Bare /register/ redirect (back-compat)
# ---------------------------------------------------------------------------


def test_register_bare_redirects_to_chooser() -> None:
    """GET /register/ with no ?role= redirects to the chooser."""
    response = Client().get(reverse("public:register"))
    assert response.status_code == 302
    assert response.url == reverse("public:register_role")


def test_register_with_ambassador_role_redirects_to_form() -> None:
    """GET /register/?role=ambassador redirects straight to the ambassador form."""
    response = Client().get(reverse("public:register") + "?role=ambassador")
    assert response.status_code == 302
    assert response.url == reverse(
        "public:register_form", kwargs={"role": "ambassador"}
    )


def test_register_with_referee_role_redirects_to_form() -> None:
    """GET /register/?role=referee redirects straight to the referee form."""
    response = Client().get(reverse("public:register") + "?role=referee")
    assert response.status_code == 302
    assert response.url == reverse("public:register_form", kwargs={"role": "referee"})


def test_register_with_unknown_role_redirects_to_chooser() -> None:
    """GET /register/?role=banana redirects to the chooser (unknown role hint)."""
    response = Client().get(reverse("public:register") + "?role=banana")
    assert response.status_code == 302
    assert response.url == reverse("public:register_role")


# ---------------------------------------------------------------------------
# Role-hardwired registration form (anonymous GET)
# ---------------------------------------------------------------------------


def test_register_form_get_renders_form_without_login() -> None:
    """GET /register/<role>/ returns 200 and the form without requiring login."""
    response = Client().get(reverse("public:register_form", kwargs={"role": "referee"}))
    assert response.status_code == 200
    assert "public/register_details.html" in [t.name for t in response.templates]
    # Email field is rendered for anonymous users.
    assert b'name="email"' in response.content


def test_register_form_get_ambassador_role_is_themed() -> None:
    """GET /register/ambassador/ themes the form for the ambassador."""
    response = Client().get(
        reverse("public:register_form", kwargs={"role": "ambassador"})
    )
    assert response.status_code == 200
    # The form heading is the generic "Your details"; the role is conveyed by
    # the eligibility eyebrow and the (absent) referee theme class.
    assert b"Eligibility \xc2\xb7 Ambassador" in response.content
    assert b"role-theme--referee" not in response.content


def test_register_form_get_referee_role_is_themed() -> None:
    """GET /register/referee/ themes the form for the referee."""
    response = Client().get(reverse("public:register_form", kwargs={"role": "referee"}))
    assert response.status_code == 200
    assert b"Eligibility \xc2\xb7 Referee" in response.content
    assert b"role-theme--referee" in response.content


def test_register_form_get_unknown_role_404s() -> None:
    """GET /register/banana/ (unknown role) returns 404."""
    response = Client().get(reverse("public:register_form", kwargs={"role": "banana"}))
    assert response.status_code == 404


@override_settings(
    REGISTRATION_OPENS_AT="2020-01-01T00:00:00+00:00",
    REGISTRATION_CLOSES_AT="2020-12-31T23:59:59+00:00",
)
def test_register_form_closed_when_registration_closed() -> None:
    """With registration closed the role form shows the closed page."""
    response = Client().get(
        reverse("public:register_form", kwargs={"role": "ambassador"})
    )
    assert "public/register_closed.html" in [t.name for t in response.templates]


# ---------------------------------------------------------------------------
# Combined registration form (anonymous POST — creates PENDING)
# ---------------------------------------------------------------------------


def _register_url(role: str) -> str:
    """Return the role-hardwired registration form URL for the given role slug."""
    return reverse("public:register_form", kwargs={"role": role})


def _valid_ambassador_post() -> dict[str, object]:
    """Return a minimal valid ambassador POST payload."""
    return {
        "role": "ambassador",
        "first_name": "Ada",
        "last_name": "Lovelace",
        "email": "ada@example.com",
        "prior_pass": Registration.PriorPass.SEASONAL,
        "terms_accepted": True,
    }


def _valid_referee_post() -> dict[str, object]:
    """Return a minimal valid referee POST payload."""
    return {
        "role": "referee",
        "first_name": "Grace",
        "last_name": "Hopper",
        "email": "grace@example.com",
        "terms_accepted": True,
    }


def test_register_post_creates_pending_registration() -> None:
    """A valid anonymous POST creates an UNVERIFIED registration (not VERIFIED)."""
    response = Client().post(_register_url("referee"), _valid_referee_post())
    assert response.status_code == 302
    assert response.url == reverse("public:register_email_sent")
    assert Registration.objects.count() == 1
    reg = Registration.objects.get()
    assert reg.status == Registration.Status.UNVERIFIED
    assert reg.role == Registration.Role.REFEREE


def test_register_post_sends_confirmation_email() -> None:
    """A valid anonymous POST sends a confirmation email to the supplied address."""
    with TestCase.captureOnCommitCallbacks(execute=True):
        Client().post(_register_url("referee"), _valid_referee_post())
    assert len(mail.outbox) == 1
    assert mail.outbox[0].to == ["grace@example.com"]
    # The confirmation link must point to the confirm endpoint, not verify.
    assert "register/confirm/" in mail.outbox[0].body


def test_register_post_pending_not_matched() -> None:
    """An UNVERIFIED registration must never trigger a match (Invariant 2)."""
    # Pre-populate a verified ambassador — if matching ran, a Match would be created.
    RegistrationFactory.create(
        role=Registration.Role.AMBASSADOR,
        prior_pass=Registration.PriorPass.SEASONAL,
        status=Registration.Status.VERIFIED,
    )
    Client().post(_register_url("referee"), _valid_referee_post())
    from matching.models import Match

    assert Match.objects.count() == 0
    reg = Registration.objects.filter(role=Registration.Role.REFEREE).get()
    assert reg.status == Registration.Status.UNVERIFIED


def test_register_post_invalid_redisplays_form() -> None:
    """An invalid POST (missing terms acceptance) re-renders the form.

    No Registration is created.
    """
    payload = _valid_referee_post()
    del payload["terms_accepted"]
    response = Client().post(_register_url("referee"), payload)
    assert response.status_code == 200
    assert not Registration.objects.exists()


def test_register_post_unknown_role_url_404() -> None:
    """A POST to an unknown role URL returns 404."""
    response = Client().post(
        reverse("public:register_form", kwargs={"role": "banana"}), {"role": "banana"}
    )
    assert response.status_code == 404


def test_register_post_role_mismatch_404s() -> None:
    """A POST whose hidden role field disagrees with the URL role 404s.

    The URL is authoritative (VERB-131) — a tampered body cannot change the
    role a Registration is created with.
    """
    payload = _valid_referee_post()
    payload["role"] = "ambassador"
    response = Client().post(_register_url("referee"), payload)
    assert response.status_code == 404
    assert not Registration.objects.exists()


def test_register_post_resends_for_existing_pending() -> None:
    """A re-submit for an email with an UNVERIFIED registration resends the link.

    No second Registration row is created; exactly one confirmation email is
    sent (plus the initial one that was sent when the row was created by the
    factory — we reset outbox before the second POST).
    """
    # Simulate an existing UNVERIFIED row for this email.
    user = UserFactory.create(username="grace@example.com", email="grace@example.com")
    RegistrationFactory.create(
        user=user,
        role=Registration.Role.REFEREE,
        prior_pass=Registration.PriorPass.NONE,
        status=Registration.Status.UNVERIFIED,
    )
    mail.outbox.clear()

    with TestCase.captureOnCommitCallbacks(execute=True):
        Client().post(_register_url("referee"), _valid_referee_post())

    assert Registration.objects.filter(role=Registration.Role.REFEREE).count() == 1
    assert len(mail.outbox) == 1
    assert "register/confirm/" in mail.outbox[0].body


def test_register_post_enrolled_email_is_non_enumerating() -> None:
    """An already-enrolled email gets a sign-in link and the same generic
    "check your email" redirect as a new registrant — no enrolment disclosure
    and no second registration row (VERB-72).
    """
    user = UserFactory.create(username="grace@example.com", email="grace@example.com")
    RegistrationFactory.create(
        user=user,
        role=Registration.Role.REFEREE,
        prior_pass=Registration.PriorPass.NONE,
        status=Registration.Status.VERIFIED,
    )
    mail.outbox.clear()

    with TestCase.captureOnCommitCallbacks(execute=True):
        response = Client().post(_register_url("referee"), _valid_referee_post())

    # Same redirect as a brand-new registration — the response never reveals
    # that the email is enrolled.
    assert response.status_code == 302
    assert response.url == reverse("public:register_email_sent")
    assert b"already registered" not in response.content
    # No second registration row was created.
    assert Registration.objects.filter(user__email="grace@example.com").count() == 1
    # A sign-in link (not a confirmation link) was emailed to the owner.
    assert len(mail.outbox) == 1
    assert "account/login/" in mail.outbox[0].body
    assert "register/confirm/" not in mail.outbox[0].body


def test_register_post_race_integrity_error_does_not_500() -> None:
    """An IntegrityError from a concurrent create must not propagate as a 500.

    Simulates the TOCTOU window: form validation passes (no existing
    registration found), but by the time the view calls register_participant
    a concurrent request has created the row and the OneToOne constraint fires.
    The view must catch that and redirect gracefully rather than 500-ing.
    """
    from unittest.mock import patch

    from django.db import IntegrityError

    # Patch register_participant to simulate the race condition: form validation
    # passes (no existing row), but the create inside the view raises
    # IntegrityError as if a concurrent request won the race.
    with patch(
        "public.services.register_participant",
        side_effect=IntegrityError("unique violation"),
    ):
        # Use an email that has no existing registration so form validation
        # passes; the IntegrityError is raised by the mock at create time.
        response = Client().post(_register_url("referee"), _valid_referee_post())

    # Must redirect to email-sent (no crash), not 500.
    assert response.status_code == 302
    assert response.url == reverse("public:register_email_sent")


@override_settings(DEBUG=True)
def test_register_post_stashes_confirm_url_in_debug() -> None:
    """In DEBUG the confirm URL is stashed in the session for the shortcut page."""
    client = Client()
    client.post(_register_url("referee"), _valid_referee_post())
    assert "debug_verify_url" in client.session


@override_settings(DEBUG=False)
def test_register_post_does_not_stash_url_outside_debug() -> None:
    """Outside DEBUG the confirm URL must not be stashed in the session."""
    client = Client()
    client.post(_register_url("referee"), _valid_referee_post())
    assert "debug_verify_url" not in client.session


def test_register_post_persists_nationality() -> None:
    """POSTing nationality persists it on the created Registration."""
    payload = _valid_referee_post()
    payload["nationality"] = "CH"
    Client().post(_register_url("referee"), payload)
    reg = Registration.objects.get(role=Registration.Role.REFEREE)
    assert str(reg.nationality) == "CH"


def test_register_post_nationality_optional() -> None:
    """Omitting nationality from the POST still creates a Registration."""
    Client().post(_register_url("referee"), _valid_referee_post())
    reg = Registration.objects.get(role=Registration.Role.REFEREE)
    assert str(reg.nationality) == ""


# ---------------------------------------------------------------------------
# register_email_sent
# ---------------------------------------------------------------------------


def test_register_email_sent_renders() -> None:
    """The check-your-inbox page renders."""
    response = Client().get(reverse("public:register_email_sent"))
    assert response.status_code == 200
    assert "public/register_email_sent.html" in [t.name for t in response.templates]


def test_register_email_sent_copy_mentions_joining_queue() -> None:
    """The email-sent page explicitly says the user joins the queue after confirming."""
    response = Client().get(reverse("public:register_email_sent"))
    assert b"join the matching queue" in response.content


@override_settings(DEBUG=True)
def test_register_email_sent_shows_confirm_link_in_debug() -> None:
    """In DEBUG the confirm link is shown on the sent page for click-through testing."""
    client = Client()
    response = client.post(_register_url("referee"), _valid_referee_post(), follow=True)
    assert response.status_code == 200
    assert b"Development shortcut" in response.content
    assert b"register/confirm/" in response.content
    # The one-shot value is popped, so a reload no longer shows the link.
    assert "debug_verify_url" not in client.session
    reload = client.get(reverse("public:register_email_sent"))
    assert b"Development shortcut" not in reload.content


@override_settings(DEBUG=False)
def test_register_email_sent_hides_confirm_link_outside_debug() -> None:
    """Outside DEBUG the confirm link is never stashed or shown."""
    client = Client()
    response = client.post(_register_url("referee"), _valid_referee_post(), follow=True)
    assert response.status_code == 200
    assert b"Development shortcut" not in response.content
    assert "debug_verify_url" not in client.session


# ---------------------------------------------------------------------------
# register_confirm
# ---------------------------------------------------------------------------


def test_register_confirm_valid_token_transitions_to_verified() -> None:
    """A valid confirm token transitions the registration UNVERIFIED → VERIFIED."""
    user = UserFactory.create(username="ada@example.com", email="ada@example.com")
    reg = RegistrationFactory.create(
        user=user,
        role=Registration.Role.AMBASSADOR,
        prior_pass=Registration.PriorPass.SEASONAL,
        status=Registration.Status.UNVERIFIED,
    )
    token = make_registration_confirmation_token(reg.pk)
    client = Client()
    response = client.get(reverse("public:register_confirm", args=[token]))

    assert response.status_code == 302
    assert response.url == reverse("public:register_done", args=["ambassador"])
    reg.refresh_from_db()
    assert reg.status == Registration.Status.VERIFIED


def test_register_confirm_logs_user_in() -> None:
    """Confirming a registration logs the user in."""
    user = UserFactory.create(username="ada@example.com", email="ada@example.com")
    reg = RegistrationFactory.create(
        user=user,
        role=Registration.Role.REFEREE,
        prior_pass=Registration.PriorPass.NONE,
        status=Registration.Status.UNVERIFIED,
    )
    token = make_registration_confirmation_token(reg.pk)
    client = Client()
    client.get(reverse("public:register_confirm", args=[token]))
    assert "_auth_user_id" in client.session
    assert int(client.session["_auth_user_id"]) == user.pk


def test_register_confirm_triggers_matching() -> None:
    """Confirming an UNVERIFIED registration proposes a match if a counterpart waits."""
    RegistrationFactory.create(
        role=Registration.Role.AMBASSADOR,
        prior_pass=Registration.PriorPass.SEASONAL,
        status=Registration.Status.VERIFIED,
    )
    user = UserFactory.create(username="grace@example.com", email="grace@example.com")
    reg = RegistrationFactory.create(
        user=user,
        role=Registration.Role.REFEREE,
        prior_pass=Registration.PriorPass.NONE,
        status=Registration.Status.UNVERIFIED,
    )
    token = make_registration_confirmation_token(reg.pk)
    with TestCase.captureOnCommitCallbacks(execute=True):
        Client().get(reverse("public:register_confirm", args=[token]))

    from matching.models import Match

    assert Match.objects.count() == 1
    # VERB-44: registration stays VERIFIED (not MATCHED) after a match is proposed.
    reg.refresh_from_db()
    assert reg.status == Registration.Status.VERIFIED


def test_register_confirm_invalid_token_returns_400() -> None:
    """A tampered or expired confirm token shows the invalid-link page with 400."""
    response = Client().get(reverse("public:register_confirm", args=["bad-token"]))
    assert response.status_code == 400
    assert "public/register_invalid.html" in [t.name for t in response.templates]


def test_register_confirm_tampered_token_returns_400() -> None:
    """A tampered token shows the invalid-link page with status 400."""
    user = UserFactory.create(username="ada@example.com", email="ada@example.com")
    reg = RegistrationFactory.create(
        user=user,
        status=Registration.Status.UNVERIFIED,
    )
    token = make_registration_confirmation_token(reg.pk)
    response = Client().get(reverse("public:register_confirm", args=[token + "x"]))
    assert response.status_code == 400
    assert "public/register_invalid.html" in [t.name for t in response.templates]


def test_register_confirm_expired_token_returns_400() -> None:
    """A well-formed but expired confirm token shows the invalid-link page with 400.

    The token is valid (correct signature) but is read with max_age=-1 to
    simulate expiry. The registration must remain UNVERIFIED (unchanged).
    """
    from unittest.mock import patch

    from accounts.tokens import read_registration_confirmation_token

    user = UserFactory.create(username="ada@example.com", email="ada@example.com")
    reg = RegistrationFactory.create(
        user=user,
        status=Registration.Status.UNVERIFIED,
    )
    token = make_registration_confirmation_token(reg.pk)

    # Wrap the real reader so it is called with max_age=-1 (always expired).
    def _expired_reader(t: str, max_age: int = -1) -> None:  # type: ignore[override]
        return read_registration_confirmation_token(t, max_age=-1)

    with patch(
        "public.views.registration.read_registration_confirmation_token",
        _expired_reader,
    ):
        response = Client().get(reverse("public:register_confirm", args=[token]))

    assert response.status_code == 400
    assert "public/register_invalid.html" in [t.name for t in response.templates]
    reg.refresh_from_db()
    assert reg.status == Registration.Status.UNVERIFIED


def test_register_confirm_already_confirmed_returns_400() -> None:
    """A confirm link for a non-UNVERIFIED registration returns 400 (used/replayed)."""
    user = UserFactory.create(username="ada@example.com", email="ada@example.com")
    reg = RegistrationFactory.create(
        user=user,
        status=Registration.Status.VERIFIED,  # already confirmed
    )
    token = make_registration_confirmation_token(reg.pk)
    response = Client().get(reverse("public:register_confirm", args=[token]))
    assert response.status_code == 400


def test_register_confirm_nonexistent_pk_returns_400() -> None:
    """A confirm token for a pk that does not exist returns 400."""
    token = make_registration_confirmation_token(99999)
    response = Client().get(reverse("public:register_confirm", args=[token]))
    assert response.status_code == 400


# ---------------------------------------------------------------------------
# Paid-tier deposit flow — Stripe hosted Checkout (VERB-86)
#
# Stripe is always mocked (monkeypatch stripe.checkout.Session.create/
# .retrieve and stripe.Webhook.construct_event) — no test here makes a real
# network call.
# ---------------------------------------------------------------------------


class _FakeCheckoutSession:
    """Minimal stand-in for a stripe.checkout.Session object."""

    def __init__(
        self,
        session_id: str = "cs_test0001",
        url: str = "https://checkout.stripe.com/pay/cs_test0001",
        payment_status: str = "unpaid",
        payment_intent: str | None = "pi_test0001",
        metadata: dict[str, str] | None = None,
    ) -> None:
        self.id = session_id
        self.url = url
        self.payment_status = payment_status
        self.payment_intent = payment_intent
        self.metadata = metadata if metadata is not None else {}


def test_register_confirm_free_tier_creates_no_checkout_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Free-tier register_confirm confirms directly: no Stripe call, no Payment."""
    calls: list[dict] = []
    monkeypatch.setattr(
        stripe.checkout.Session,
        "create",
        lambda **kw: calls.append(kw) or _FakeCheckoutSession(),
    )

    user = UserFactory.create(username="free@example.com", email="free@example.com")
    reg = RegistrationFactory.create(
        user=user, status=Registration.Status.UNVERIFIED, fee_chf=0
    )
    token = make_registration_confirmation_token(reg.pk)

    response = Client().get(reverse("public:register_confirm", args=[token]))

    assert response.status_code == 302
    assert response.url == reverse("public:register_done", args=["ambassador"])
    assert calls == []
    assert Payment.objects.count() == 0
    reg.refresh_from_db()
    assert reg.status == Registration.Status.VERIFIED


def test_register_confirm_paid_tier_redirects_to_payment_start() -> None:
    """Paid-tier register_confirm logs in and redirects to the payment funnel,
    leaving the registration UNVERIFIED and out of the eligible pool."""
    user = UserFactory.create(username="paid@example.com", email="paid@example.com")
    reg = RegistrationFactory.create(
        user=user, status=Registration.Status.UNVERIFIED, fee_chf=5
    )
    token = make_registration_confirmation_token(reg.pk)
    client = Client()

    response = client.get(reverse("public:register_confirm", args=[token]))

    assert response.status_code == 302
    assert response.url == reverse("public:register_payment_start")
    assert "_auth_user_id" in client.session
    reg.refresh_from_db()
    assert reg.status == Registration.Status.UNVERIFIED
    assert not Registration.objects.eligible_ambassadors().filter(pk=reg.pk).exists()


def test_register_payment_start_requires_login() -> None:
    """An anonymous request to register_payment_start is redirected to login."""
    response = Client().get(reverse("public:register_payment_start"))
    assert response.status_code == 302
    assert reverse("accounts:login") in response.url


def test_register_payment_start_creates_session_and_redirects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """register_payment_start creates a Checkout session and redirects to it."""
    monkeypatch.setattr(
        stripe.checkout.Session,
        "create",
        lambda **kw: _FakeCheckoutSession(
            url="https://checkout.stripe.com/pay/cs_test0001"
        ),
    )
    reg = RegistrationFactory.create(status=Registration.Status.UNVERIFIED, fee_chf=5)
    client = Client()
    client.force_login(reg.user)

    response = client.get(reverse("public:register_payment_start"))

    assert response.status_code == 302
    assert response.url == "https://checkout.stripe.com/pay/cs_test0001"


def test_register_payment_start_404s_for_free_tier() -> None:
    """register_payment_start 404s when the caller's registration is free-tier."""
    reg = RegistrationFactory.create(status=Registration.Status.UNVERIFIED, fee_chf=0)
    client = Client()
    client.force_login(reg.user)

    response = client.get(reverse("public:register_payment_start"))

    assert response.status_code == 404


def test_register_payment_start_404s_for_already_verified() -> None:
    """register_payment_start 404s once the registration is already VERIFIED."""
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=5)
    client = Client()
    client.force_login(reg.user)

    response = client.get(reverse("public:register_payment_start"))

    assert response.status_code == 404


def test_register_payment_return_requires_login() -> None:
    """An anonymous request to register_payment_return is redirected to login."""
    response = Client().get(reverse("public:register_payment_return"))
    assert response.status_code == 302
    assert reverse("accounts:login") in response.url


def test_register_payment_return_paid_session_finalizes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A paid session finalizes: one HELD Payment, registration VERIFIED + in
    pool, redirect to register_done."""
    reg = RegistrationFactory.create(status=Registration.Status.UNVERIFIED, fee_chf=5)
    session = _FakeCheckoutSession(
        payment_status="paid",
        payment_intent="pi_abc",
        metadata={"registration_pk": str(reg.pk)},
    )
    monkeypatch.setattr(stripe.checkout.Session, "retrieve", lambda session_id: session)
    client = Client()
    client.force_login(reg.user)

    response = client.get(
        reverse("public:register_payment_return"), {"session_id": "cs_test0001"}
    )

    assert response.status_code == 302
    assert response.url == reverse("public:register_done", args=["ambassador"])
    reg.refresh_from_db()
    assert reg.status == Registration.Status.VERIFIED
    assert Registration.objects.eligible_ambassadors().filter(pk=reg.pk).exists()
    assert Payment.objects.count() == 1
    payment = Payment.objects.get()
    assert payment.status == Payment.Status.HELD
    assert payment.stripe_payment_intent_id == "pi_abc"


def test_register_payment_return_unpaid_session_shows_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unpaid session renders the pending page and does not confirm."""
    reg = RegistrationFactory.create(status=Registration.Status.UNVERIFIED, fee_chf=5)
    session = _FakeCheckoutSession(
        payment_status="unpaid", metadata={"registration_pk": str(reg.pk)}
    )
    monkeypatch.setattr(stripe.checkout.Session, "retrieve", lambda session_id: session)
    client = Client()
    client.force_login(reg.user)

    response = client.get(
        reverse("public:register_payment_return"), {"session_id": "cs_test0001"}
    )

    assert response.status_code == 200
    assert "public/register_payment_pending.html" in [
        t.name for t in response.templates
    ]
    reg.refresh_from_db()
    assert reg.status == Registration.Status.UNVERIFIED
    assert Payment.objects.count() == 0


def test_register_payment_return_missing_session_id_shows_pending() -> None:
    """No ?session_id= at all also renders the pending page (no Stripe call)."""
    reg = RegistrationFactory.create(status=Registration.Status.UNVERIFIED, fee_chf=5)
    client = Client()
    client.force_login(reg.user)

    response = client.get(reverse("public:register_payment_return"))

    assert response.status_code == 200
    assert "public/register_payment_pending.html" in [
        t.name for t in response.templates
    ]


def test_register_payment_return_mismatched_metadata_shows_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A session whose metadata points at a different registration is rejected."""
    reg = RegistrationFactory.create(status=Registration.Status.UNVERIFIED, fee_chf=5)
    other_pk = reg.pk + 1
    session = _FakeCheckoutSession(
        payment_status="paid", metadata={"registration_pk": str(other_pk)}
    )
    monkeypatch.setattr(stripe.checkout.Session, "retrieve", lambda session_id: session)
    client = Client()
    client.force_login(reg.user)

    response = client.get(
        reverse("public:register_payment_return"), {"session_id": "cs_test0001"}
    )

    assert response.status_code == 200
    assert "public/register_payment_pending.html" in [
        t.name for t in response.templates
    ]
    reg.refresh_from_db()
    assert reg.status == Registration.Status.UNVERIFIED
    assert Payment.objects.count() == 0


def test_register_payment_cancelled_renders() -> None:
    """register_payment_cancelled renders the friendly cancel page."""
    response = Client().get(reverse("public:register_payment_cancelled"))
    assert response.status_code == 200
    assert "public/register_payment_cancelled.html" in [
        t.name for t in response.templates
    ]


def test_stripe_webhook_completed_finalizes(monkeypatch: pytest.MonkeyPatch) -> None:
    """checkout.session.completed finalises the registration via the webhook."""
    reg = RegistrationFactory.create(status=Registration.Status.UNVERIFIED, fee_chf=5)
    fake_event = {
        "type": "checkout.session.completed",
        "data": {
            "object": _FakeCheckoutSession(
                payment_status="paid",
                payment_intent="pi_wh",
                metadata={"registration_pk": str(reg.pk)},
            )
        },
    }
    monkeypatch.setattr(stripe.Webhook, "construct_event", lambda *a, **kw: fake_event)

    response = Client().post(
        reverse("stripe_webhook"),
        data=b"{}",
        content_type="application/json",
        headers={"stripe-signature": "sig"},
    )

    assert response.status_code == 200
    reg.refresh_from_db()
    assert reg.status == Registration.Status.VERIFIED
    assert Payment.objects.count() == 1
    payment = Payment.objects.get()
    assert payment.stripe_payment_intent_id == "pi_wh"


def test_stripe_webhook_completed_without_customer_finalizes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A completed session with no Stripe Customer (e.g. TWINT) still finalises.

    Payment-mode sessions do not create a Customer by default, so the webhook
    must not require one — only the payment_intent (SKI-163).
    """
    reg = RegistrationFactory.create(status=Registration.Status.UNVERIFIED, fee_chf=5)
    fake_event = {
        "type": "checkout.session.completed",
        "data": {
            "object": _FakeCheckoutSession(
                payment_status="paid",
                payment_intent="pi_twint",
                metadata={"registration_pk": str(reg.pk)},
            )
        },
    }
    monkeypatch.setattr(stripe.Webhook, "construct_event", lambda *a, **kw: fake_event)

    response = Client().post(
        reverse("stripe_webhook"),
        data=b"{}",
        content_type="application/json",
        headers={"stripe-signature": "sig"},
    )

    assert response.status_code == 200
    reg.refresh_from_db()
    assert reg.status == Registration.Status.VERIFIED
    assert Payment.objects.count() == 1
    payment = Payment.objects.get()
    assert payment.stripe_payment_intent_id == "pi_twint"


def test_stripe_webhook_unknown_registration_returns_200(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A completed event for a non-existent registration is accepted, not crashed."""
    fake_event = {
        "type": "checkout.session.completed",
        "data": {
            "object": _FakeCheckoutSession(
                payment_status="paid",
                payment_intent="pi_x",
                metadata={"registration_pk": "9999999"},
            )
        },
    }
    monkeypatch.setattr(stripe.Webhook, "construct_event", lambda *a, **kw: fake_event)

    response = Client().post(
        reverse("stripe_webhook"),
        data=b"{}",
        content_type="application/json",
        headers={"stripe-signature": "sig"},
    )

    assert response.status_code == 200
    assert Payment.objects.count() == 0


def test_stripe_webhook_idempotent_with_return_view(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The webhook and the return view finalising the same payment intent
    produce exactly one Payment and no double-confirm error."""
    reg = RegistrationFactory.create(status=Registration.Status.UNVERIFIED, fee_chf=5)
    session = _FakeCheckoutSession(
        payment_status="paid",
        payment_intent="pi_shared",
        metadata={"registration_pk": str(reg.pk)},
    )
    monkeypatch.setattr(stripe.checkout.Session, "retrieve", lambda session_id: session)
    fake_event = {
        "type": "checkout.session.completed",
        "data": {"object": session},
    }
    monkeypatch.setattr(stripe.Webhook, "construct_event", lambda *a, **kw: fake_event)

    client = Client()
    client.force_login(reg.user)
    return_response = client.get(
        reverse("public:register_payment_return"), {"session_id": "cs_test0001"}
    )
    webhook_response = Client().post(
        reverse("stripe_webhook"),
        data=b"{}",
        content_type="application/json",
        headers={"stripe-signature": "sig"},
    )

    assert return_response.status_code == 302
    assert webhook_response.status_code == 200
    assert Payment.objects.count() == 1
    reg.refresh_from_db()
    assert reg.status == Registration.Status.VERIFIED


def test_stripe_webhook_bad_signature_returns_400(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A webhook request with a bad signature is rejected with 400."""

    def _raise(*args: object, **kwargs: object) -> None:
        raise stripe.error.SignatureVerificationError("bad signature", "sig")

    monkeypatch.setattr(stripe.Webhook, "construct_event", _raise)

    response = Client().post(
        reverse("stripe_webhook"),
        data=b"{}",
        content_type="application/json",
        headers={"stripe-signature": "bad"},
    )

    assert response.status_code == 400


def test_stripe_webhook_rejects_get() -> None:
    """A GET request to the webhook endpoint is rejected (POST-only)."""
    response = Client().get(reverse("stripe_webhook"))
    assert response.status_code == 405


def test_account_cta_shown_for_unverified_paid_registration() -> None:
    """The account page shows the "Complete payment" CTA for an UNVERIFIED,
    fee_chf > 0 registration."""
    reg = RegistrationFactory.create(status=Registration.Status.UNVERIFIED, fee_chf=5)
    client = Client()
    client.force_login(reg.user)

    response = client.get(reverse("accounts:detail"))

    assert response.status_code == 200
    assert b"Complete payment" in response.content


def test_account_cta_hidden_for_unverified_free_registration() -> None:
    """The "Complete payment" CTA is absent for a free-tier UNVERIFIED registration."""
    reg = RegistrationFactory.create(status=Registration.Status.UNVERIFIED, fee_chf=0)
    client = Client()
    client.force_login(reg.user)

    response = client.get(reverse("accounts:detail"))

    assert response.status_code == 200
    assert b"Complete payment" not in response.content


# ---------------------------------------------------------------------------
# Already-registered user is refused access (VERB-115)
# ---------------------------------------------------------------------------


def test_register_role_get_already_registered_returns_403() -> None:
    """A logged-in user with a Registration receives 403 on GET /register/role/.

    Checks: 403 status, the register_forbidden.html template, and a link to
    accounts:detail.
    """
    user = UserFactory.create()
    RegistrationFactory.create(
        user=user,
        role=Registration.Role.AMBASSADOR,
        prior_pass=Registration.PriorPass.SEASONAL,
        status=Registration.Status.VERIFIED,
    )
    client = Client()
    client.force_login(user)
    response = client.get(reverse("public:register_role"))

    assert response.status_code == 403
    assert "public/register_forbidden.html" in [t.name for t in response.templates]
    content = response.content.decode()
    assert reverse("accounts:detail") in content


def test_register_form_get_already_registered_returns_403() -> None:
    """A logged-in user with a Registration receives 403 on GET /register/<role>/."""
    user = UserFactory.create()
    RegistrationFactory.create(
        user=user,
        role=Registration.Role.AMBASSADOR,
        prior_pass=Registration.PriorPass.SEASONAL,
        status=Registration.Status.VERIFIED,
    )
    client = Client()
    client.force_login(user)
    response = client.get(_register_url("ambassador"))

    assert response.status_code == 403
    assert "public/register_forbidden.html" in [t.name for t in response.templates]


def test_register_post_already_registered_returns_403() -> None:
    """A logged-in, already-registered user POSTing valid form data to
    /register/<role>/ receives 403 and no second Registration row is created.
    """
    user = UserFactory.create()
    RegistrationFactory.create(
        user=user,
        role=Registration.Role.AMBASSADOR,
        prior_pass=Registration.PriorPass.SEASONAL,
        status=Registration.Status.VERIFIED,
    )
    client = Client()
    client.force_login(user)
    response = client.post(
        _register_url("ambassador"),
        data={
            "role": "ambassador",
            "first_name": "Jane",
            "last_name": "Doe",
            "prior_pass": Registration.PriorPass.SEASONAL,
            "terms_accepted": "on",
        },
    )

    assert response.status_code == 403
    assert "public/register_forbidden.html" in [t.name for t in response.templates]
    assert Registration.objects.count() == 1


@pytest.mark.parametrize(
    ("has_registration", "registration_status", "expected_status"),
    [
        (False, None, 200),
        (True, Registration.Status.VERIFIED, 403),
        (True, Registration.Status.PAUSED, 403),
        (True, Registration.Status.UNVERIFIED, 403),
        (True, Registration.Status.SUSPENDED, 403),
        (True, Registration.Status.WITHDRAWN, 403),
    ],
)
def test_register_role_get_status_code_matrix(
    has_registration: bool,
    registration_status: str | None,
    expected_status: int,
) -> None:
    """GET /register/role/ returns 200 unless the caller is authenticated with a
    Registration (any status), in which case it returns 403.
    """
    client = Client()
    if has_registration:
        user = UserFactory.create()
        RegistrationFactory.create(user=user, status=registration_status)
        client.force_login(user)

    response = client.get(reverse("public:register_role"))

    assert response.status_code == expected_status


@pytest.mark.parametrize(
    ("has_registration", "registration_status", "expected_status"),
    [
        (False, None, 200),
        (True, Registration.Status.VERIFIED, 403),
        (True, Registration.Status.PAUSED, 403),
        (True, Registration.Status.UNVERIFIED, 403),
        (True, Registration.Status.SUSPENDED, 403),
        (True, Registration.Status.WITHDRAWN, 403),
    ],
)
def test_register_form_get_status_code_matrix(
    has_registration: bool,
    registration_status: str | None,
    expected_status: int,
) -> None:
    """GET /register/<role>/ returns 200 unless the caller is authenticated with a
    Registration (any status), in which case it returns 403.
    """
    client = Client()
    if has_registration:
        user = UserFactory.create()
        RegistrationFactory.create(user=user, status=registration_status)
        client.force_login(user)

    response = client.get(_register_url("ambassador"))

    assert response.status_code == expected_status


def test_register_form_get_authenticated_without_registration_shows_normal_form() -> (
    None
):
    """A logged-in user who has no Registration sees the normal enabled form
    without any already-registered banner or disabled attributes.
    """
    user = UserFactory.create()
    client = Client()
    client.force_login(user)
    response = client.get(_register_url("ambassador"))

    assert response.status_code == 200
    content = response.content.decode()
    assert "You're already registered" not in content
    assert "View my account" not in content
    # No disabled inputs or buttons — the form surface is fully enabled.
    assert "disabled" not in content


def test_register_form_get_anonymous_shows_normal_form() -> None:
    """An anonymous visitor sees the normal enabled form without any banner."""
    response = Client().get(_register_url("ambassador"))

    assert response.status_code == 200
    content = response.content.decode()
    assert "You're already registered" not in content
    assert "View my account" not in content


# ---------------------------------------------------------------------------
# register_done
# ---------------------------------------------------------------------------


def test_register_done_renders() -> None:
    """The confirmation page renders for a valid role."""
    response = Client().get(reverse("public:register_done", args=["referee"]))
    assert response.status_code == 200
    assert "public/register_done.html" in [t.name for t in response.templates]


def test_register_done_unknown_role_404() -> None:
    """An unknown role slug on the confirmation page returns 404."""
    response = Client().get(reverse("public:register_done", args=["banana"]))
    assert response.status_code == 404


# ---------------------------------------------------------------------------
# Willingness-to-pay survey (VERB-111)
# ---------------------------------------------------------------------------


def test_register_done_free_tier_verified_shows_survey() -> None:
    """A VERIFIED, free-tier registrant sees the survey block on register_done."""
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    client = Client()
    client.force_login(reg.user)

    response = client.get(reverse("public:register_done", args=[reg.role.lower()]))

    assert response.status_code == 200
    assert b'id="wtp-survey"' in response.content


def test_register_done_paid_tier_hides_survey() -> None:
    """A paid-tier (fee_chf > 0) registrant does not see the survey block."""
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=5)
    client = Client()
    client.force_login(reg.user)

    response = client.get(reverse("public:register_done", args=[reg.role.lower()]))

    assert response.status_code == 200
    assert b'id="wtp-survey"' not in response.content


def test_register_done_already_responded_hides_survey() -> None:
    """A free-tier registrant who already responded does not see the survey again."""
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    SurveyResponseFactory.create(registration=reg)
    client = Client()
    client.force_login(reg.user)

    response = client.get(reverse("public:register_done", args=[reg.role.lower()]))

    assert response.status_code == 200
    assert b'id="wtp-survey"' not in response.content


def test_register_done_anonymous_hides_survey() -> None:
    """An anonymous visitor sees no survey block on register_done."""
    response = Client().get(reverse("public:register_done", args=["referee"]))
    assert response.status_code == 200
    assert b'id="wtp-survey"' not in response.content


def test_register_done_unverified_hides_survey() -> None:
    """An UNVERIFIED free-tier registrant does not see the survey."""
    reg = RegistrationFactory.create(status=Registration.Status.UNVERIFIED, fee_chf=0)
    client = Client()
    client.force_login(reg.user)

    response = client.get(reverse("public:register_done", args=[reg.role.lower()]))

    assert response.status_code == 200
    assert b'id="wtp-survey"' not in response.content


def _valid_survey_post() -> dict[str, object]:
    """Return a minimal valid survey submission payload."""
    return {"max_deposit": SurveyResponse.MaxDeposit.CHF_10}


def test_register_survey_submit_requires_htmx() -> None:
    """A non-HTMX POST to register_survey_submit returns 400 (Invariant 7)."""
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    client = Client()
    client.force_login(reg.user)

    response = client.post(
        reverse("public:register_survey_submit"), _valid_survey_post()
    )

    assert response.status_code == 400
    assert SurveyResponse.objects.count() == 0


def test_register_survey_submit_rejects_get() -> None:
    """A GET to register_survey_submit is rejected (POST-only)."""
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    client = Client()
    client.force_login(reg.user)

    response = client.get(
        reverse("public:register_survey_submit"),
        headers={"hx-request": "true"},
    )

    assert response.status_code == 405


def test_register_survey_submit_creates_row_with_max_deposit() -> None:
    """A valid submission persists max_deposit from the form."""
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    client = Client()
    client.force_login(reg.user)

    response = client.post(
        reverse("public:register_survey_submit"),
        _valid_survey_post(),
        headers={"hx-request": "true"},
    )

    assert response.status_code == 200
    assert SurveyResponse.objects.count() == 1
    survey_response = SurveyResponse.objects.get()
    assert survey_response.registration_id == reg.pk
    assert survey_response.max_deposit == SurveyResponse.MaxDeposit.CHF_10


def test_register_survey_submit_second_submit_creates_no_second_row() -> None:
    """A second submission is a safe no-op: no second row, still 200."""
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    client = Client()
    client.force_login(reg.user)

    client.post(
        reverse("public:register_survey_submit"),
        _valid_survey_post(),
        headers={"hx-request": "true"},
    )
    response = client.post(
        reverse("public:register_survey_submit"),
        _valid_survey_post(),
        headers={"hx-request": "true"},
    )

    assert response.status_code == 200
    assert SurveyResponse.objects.count() == 1


def test_register_survey_submit_invalid_rerenders_with_errors() -> None:
    """Omitting the required max_deposit re-renders the survey with errors, no row."""
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    client = Client()
    client.force_login(reg.user)

    response = client.post(
        reverse("public:register_survey_submit"),
        {},
        headers={"hx-request": "true"},
    )

    assert response.status_code == 200
    assert "public/partials/wtp_survey.html" in [t.name for t in response.templates]
    assert SurveyResponse.objects.count() == 0


def test_register_survey_submit_paid_tier_returns_400() -> None:
    """A paid-tier registrant's submission is rejected with 400."""
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=5)
    client = Client()
    client.force_login(reg.user)

    response = client.post(
        reverse("public:register_survey_submit"),
        _valid_survey_post(),
        headers={"hx-request": "true"},
    )

    assert response.status_code == 400
    assert SurveyResponse.objects.count() == 0


def test_register_survey_submit_anonymous_returns_400() -> None:
    """An anonymous submission (no registration) is rejected with 400."""
    response = Client().post(
        reverse("public:register_survey_submit"),
        _valid_survey_post(),
        headers={"hx-request": "true"},
    )
    assert response.status_code == 400


def test_register_survey_submit_skip_returns_200_creates_no_row() -> None:
    """A skip submission returns an empty 200 and creates no SurveyResponse row."""
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    client = Client()
    client.force_login(reg.user)

    response = client.post(
        reverse("public:register_survey_submit"),
        {"skip": "1"},
        headers={"hx-request": "true"},
    )

    assert response.status_code == 200
    assert response.content == b""
    assert SurveyResponse.objects.count() == 0


def test_register_survey_submit_skip_ignores_missing_q1() -> None:
    """Skip bypasses q1_answer validation entirely (formnovalidate on the client
    mirrors this server-side: skip is checked before form validation)."""
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    client = Client()
    client.force_login(reg.user)

    response = client.post(
        reverse("public:register_survey_submit"),
        {"skip": "1"},
        headers={"hx-request": "true"},
    )

    assert response.status_code == 200
    assert SurveyResponse.objects.count() == 0


def test_register_survey_submit_skip_survey_reappears_on_reload() -> None:
    """Because skip persists nothing, the survey shows again on the next GET."""
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    client = Client()
    client.force_login(reg.user)

    client.post(
        reverse("public:register_survey_submit"),
        {"skip": "1"},
        headers={"hx-request": "true"},
    )

    response = client.get(reverse("public:register_done", args=[reg.role.lower()]))
    assert response.status_code == 200
    assert b'id="wtp-survey"' in response.content


# ---------------------------------------------------------------------------
# register_done — shared Match status card (VERB-116)
# ---------------------------------------------------------------------------


def test_register_done_status_card_unverified() -> None:
    """An UNVERIFIED registration (e.g. paid tier awaiting payment) shows Unverified."""
    reg = RegistrationFactory.create(status=Registration.Status.UNVERIFIED)
    client = Client()
    client.force_login(reg.user)
    response = client.get(reverse("public:register_done", args=["ambassador"]))
    assert response.status_code == 200
    content = response.content
    assert b"Match status" in content
    assert b"tag-status--muted" in content
    assert b"Unverified" in content
    assert b"Please confirm your email address to enter the pool." in content
    assert b"Your responsibilities" in content


def test_register_done_status_card_verified_queued() -> None:
    """A VERIFIED registration with no active match shows Queued (muted).

    The card's own queue-position sentence replaces the old standalone
    "pairs matched so far this season" line, which is gone from the page.
    """
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED)
    client = Client()
    client.force_login(reg.user)
    response = client.get(reverse("public:register_done", args=["ambassador"]))
    assert response.status_code == 200
    content = response.content
    assert b"Match status" in content
    assert b"tag-status--muted" in content
    assert b"Queued" in content
    assert b"in the queue" in content
    assert b"pairs matched so far this season" not in content
    assert b"pair matched so far this season" not in content
    assert b"Your responsibilities" in content


def test_register_done_status_card_active_proposed_match() -> None:
    """A registration already PROPOSED at registration time shows Pending.

    register_participant runs propose_match synchronously, so a user can reach
    register_done already holding a PROPOSED match — the card must reflect that
    rather than the underlying VERIFIED pool-standing state.
    """
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED)
    MatchFactory.create(ambassador_registration=reg, status=Match.Status.PROPOSED)
    client = Client()
    client.force_login(reg.user)
    response = client.get(reverse("public:register_done", args=["ambassador"]))
    assert response.status_code == 200
    content = response.content
    assert b"tag-status--wait" in content
    assert b"Pending" in content
    assert b"You have been matched with" in content
    assert b"Your responsibilities" in content


# ---------------------------------------------------------------------------
# Facebook removal — no Facebook references on any rendered page
# ---------------------------------------------------------------------------


def test_home_contains_no_facebook_login() -> None:
    """The homepage must not offer Facebook login (allauth removed in VERB-46).

    The hero copy legitimately names the Facebook *group* as the problem the
    product replaces, so this guards against social-login remnants (an OAuth
    endpoint or a "sign in with Facebook" affordance) rather than the word.
    """
    content = Client().get(reverse("public:home")).content.lower()
    assert b"facebook.com" not in content
    assert b"with facebook" not in content
    assert b"/accounts/facebook" not in content


def test_register_role_contains_no_facebook_reference() -> None:
    """The role chooser must not mention Facebook."""
    response = Client().get(reverse("public:register_role"))
    assert b"Facebook" not in response.content
    assert b"facebook" not in response.content


def test_register_form_contains_no_facebook_reference() -> None:
    """The role-hardwired registration form must not mention Facebook."""
    response = Client().get(_register_url("ambassador"))
    assert b"Facebook" not in response.content
    assert b"facebook" not in response.content


def test_account_detail_contains_no_facebook_reference() -> None:
    """The account detail page must not mention Facebook."""
    client = Client()
    client.force_login(UserFactory.create())
    response = client.get(reverse("accounts:detail"))
    assert b"Facebook" not in response.content
    assert b"facebook" not in response.content


# ---------------------------------------------------------------------------
# Legal pages
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("page", "marker"),
    [
        ("privacy", b"Privacy Policy"),
        ("cookies", b"Cookie Policy"),
        ("terms", b"Terms of Use"),
    ],
)
def test_legal_pages_render(page: str, marker: bytes) -> None:
    """Each legal page renders 200 with its heading and the footer links."""
    response = Client().get(reverse("public:legal", args=[page]))
    assert response.status_code == 200
    assert marker in response.content
    assert reverse("public:legal", args=["privacy"]).encode() in response.content


def test_legal_unknown_page_404() -> None:
    """An unknown legal slug returns 404."""
    response = Client().get(reverse("public:legal", args=["banana"]))
    assert response.status_code == 404


# ---------------------------------------------------------------------------
# How it works page
# ---------------------------------------------------------------------------


def test_how_it_works_renders_for_anonymous_user() -> None:
    """The how-it-works page returns 200 with the correct template (anonymous)."""
    response = Client().get(reverse("public:how_it_works"))
    assert response.status_code == 200
    assert "public/how_it_works.html" in [t.name for t in response.templates]


def test_faq_renders_for_anonymous_user() -> None:
    """The FAQ page returns 200 with the correct template (anonymous)."""
    response = Client().get(reverse("public:faq"))
    assert response.status_code == 200
    assert "public/faq.html" in [t.name for t in response.templates]


def test_faq_contains_eligibility_section() -> None:
    """The FAQ page renders eligibility questions for both roles."""
    response = Client().get(reverse("public:faq"))
    content = response.content
    assert b"Who qualifies as an Ambassador?" in content
    assert b"Who qualifies as a Referee?" in content
    assert b"Can a Mont 4 Card holder act as an Ambassador?" in content


def test_faq_contains_matching_section() -> None:
    """The FAQ page renders the matching-mechanics questions."""
    response = Client().get(reverse("public:faq"))
    content = response.content
    assert b"Do I choose my own partner?" in content
    assert b"How does the system decide who to pair me with?" in content


def test_faq_contains_contact_window_section() -> None:
    """The FAQ page renders the contact-window questions."""
    response = Client().get(reverse("public:faq"))
    content = response.content
    assert b"What is the contact window?" in content
    assert b"What happens if I miss the contact window?" in content
    assert b"What happens if my partner misses the contact window?" in content
    assert b"How long is the contact window?" in content


def test_faq_contains_after_matching_section() -> None:
    """The FAQ page renders the post-match questions including the off-app note."""
    response = Client().get(reverse("public:faq"))
    content = response.content
    assert b"What happens once both of us have accepted?" in content
    assert b"Does this site handle the application form or pass purchase?" in content


def test_faq_links_to_how_it_works() -> None:
    """The FAQ page links to the how-it-works page."""
    response = Client().get(reverse("public:faq"))
    assert reverse("public:how_it_works").encode() in response.content


def test_home_menu_links_to_faq_and_how_it_works() -> None:
    """The homepage hamburger menu links to the FAQ and how-it-works pages."""
    content = Client().get(reverse("public:home")).content
    assert reverse("public:faq").encode() in content
    assert reverse("public:how_it_works").encode() in content


def test_how_it_works_contains_section_markers() -> None:
    """The how-it-works page renders its four process-narrative step headings.

    The reworked page (#130) tells the story as four steps — register, match,
    accept, reveal — in plain language, deliberately exposing no internal
    state-machine vocabulary.
    """
    response = Client().get(reverse("public:how_it_works"))
    content = response.content
    assert b"You register with us" in content
    assert b"We match you" in content
    assert b"You accept" in content
    assert b"We reveal contact details" in content


def test_how_it_works_links_to_faq() -> None:
    """The how-it-works page links to the FAQ page."""
    response = Client().get(reverse("public:how_it_works"))
    assert reverse("public:faq").encode() in response.content


def test_faq_contains_contact_email() -> None:
    """The FAQ page shows the customer contact email address."""
    response = Client().get(reverse("public:faq"))
    assert b"customer@televerbier.ch" in response.content


def test_faq_contains_application_form_link() -> None:
    """The FAQ page contains a link to the application-form download."""
    response = Client().get(reverse("public:faq"))
    application_form_url = reverse("public:application_form").encode()
    assert application_form_url in response.content


def test_faq_contains_ambassador_offer_section() -> None:
    """The FAQ page groups the Ambassador Offer questions (what it is, how to
    apply) under the '4 Vallées Ambassador Offer' heading.
    """
    response = Client().get(reverse("public:faq"))
    content = response.content
    assert b"The 4 Vall\xc3\xa9es Ambassador Offer" in content
    assert b"What is the 4 Vall\xc3\xa9es Ambassador Offer?" in content
    assert b"How do I apply for the Ambassador discount?" in content
    assert b"What are the application requirements?" in content
    assert b"What is the season pass approval process?" in content


def test_faq_contains_ski_parrainage_section() -> None:
    """The FAQ page groups the service questions under the 'Ski Parrainage'
    heading, including the 'What is Ski Parrainage?' entry.
    """
    response = Client().get(reverse("public:faq"))
    content = response.content
    assert b"What is Ski Parrainage?" in content


def test_faq_details_all_have_unique_ids() -> None:
    """Every FAQ <details> accordion has a non-empty, unique id (VERB-133).

    This deep-links each question so it can open expanded and scrolled into
    view; the count of ids found must match the count of <details> elements
    so none is left without one.
    """
    response = Client().get(reverse("public:faq"))
    html = response.content.decode()
    details_count = html.count("<details")
    ids = re.findall(r'<details[^>]*\sid="([^"]+)"', html)
    assert all(ids)
    assert len(ids) == details_count
    assert len(ids) == len(set(ids))


def test_faq_details_ids_have_matching_anchor_links() -> None:
    """Representative FAQ questions expose a stable id with a matching
    "#<slug>" anchor link inside their summary (VERB-133).
    """
    response = Client().get(reverse("public:faq"))
    html = response.content.decode()
    for slug in ("contact-window", "what-is-ski-parrainage"):
        assert f'id="{slug}"' in html
        assert f'href="#{slug}"' in html


def test_how_it_works_link_in_footer() -> None:
    """The footer on the how-it-works page includes the 'How it works' link."""
    response = Client().get(reverse("public:how_it_works"))
    how_it_works_url = reverse("public:how_it_works").encode()
    assert how_it_works_url in response.content


# ---------------------------------------------------------------------------
# Colophon page
# ---------------------------------------------------------------------------


def test_colophon_renders_for_anonymous_user() -> None:
    """The colophon page returns 200 with the correct template (anonymous)."""
    response = Client().get(reverse("public:colophon"))
    assert response.status_code == 200
    assert "public/colophon.html" in [t.name for t in response.templates]


def test_colophon_lists_tech_stack() -> None:
    """The colophon names the core frameworks, hosting, and fonts."""
    response = Client().get(reverse("public:colophon"))
    content = response.content
    assert b"Django" in content
    assert b"Tailwind CSS" in content
    assert b"htmx" in content
    assert b"Render" in content
    assert b"Space Grotesk" in content


def test_colophon_link_in_footer() -> None:
    """The footer includes the colophon link."""
    response = Client().get(reverse("public:colophon"))
    assert reverse("public:colophon").encode() in response.content


# ---------------------------------------------------------------------------
# About page
# ---------------------------------------------------------------------------


def test_about_renders_for_anonymous_user() -> None:
    """The About page returns 200 with the correct template (anonymous)."""
    response = Client().get(reverse("public:about"))
    assert response.status_code == 200
    assert "public/about.html" in [t.name for t in response.templates]


def test_about_contains_section_headings() -> None:
    """The About page renders its owner-supplied Q&A section headings."""
    response = Client().get(reverse("public:about"))
    content = response.content
    assert b"Who is behind Ski Parrainage?" in content
    assert b"Why did you build Ski Parrainage?" in content
    assert b"How do you make money?" in content
    assert b"What next for Ski Parrainage?" in content


def test_about_links_to_snowdesk() -> None:
    """The About page links out to the owner's other project, snowdesk.info."""
    response = Client().get(reverse("public:about"))
    assert b'href="https://snowdesk.info"' in response.content


def test_about_link_in_footer() -> None:
    """The footer includes the About link."""
    response = Client().get(reverse("public:about"))
    assert reverse("public:about").encode() in response.content


def test_footer_language_selector_renders_both_languages() -> None:
    """The footer language selector links to EN and FR (VERB-48, SKI-153).

    It posted to ``set_language`` until the URL began carrying the language:
    with ``prefix_default_language=False`` the cookie selects nothing, so the
    form was machinery around a value nothing read. Switching is now navigation.
    The current language is marked with aria-current.
    """
    response = Client().get(reverse("public:how_it_works"))
    content = response.content.decode()
    assert 'hreflang="en"' in content
    assert 'hreflang="fr"' in content
    assert reverse("public:how_it_works") in content
    assert "/fr" + reverse("public:how_it_works") in content
    # Default language is English, so its link is marked current.
    assert 'aria-current="true"' in content


# ---------------------------------------------------------------------------
# Application-form download view
# ---------------------------------------------------------------------------


def test_download_application_form_creates_form_download_row() -> None:
    """Requesting the download view creates exactly one FormDownload row."""
    assert FormDownload.objects.count() == 0
    Client().get(reverse("public:application_form"))
    assert FormDownload.objects.count() == 1


@override_settings(APPLICATION_FORM_URL="https://example.test/form.pdf")
def test_download_application_form_redirects_to_configured_url() -> None:
    """The download view redirects (302) to the configured APPLICATION_FORM_URL."""
    response = Client().get(reverse("public:application_form"))
    assert response.status_code == 302
    assert response.url == settings.APPLICATION_FORM_URL


def test_download_application_form_fires_form_downloaded_event() -> None:
    """The download view sends a best-effort 'form_downloaded' analytics event."""
    with patch("public.views.pages.capture_event") as mock_capture:
        Client().get(reverse("public:application_form"))

    mock_capture.assert_called_once()
    args, _ = mock_capture.call_args
    assert args[1] == "form_downloaded"


# ---------------------------------------------------------------------------
# Registration analytics — alias_identities (VERB-124)
# ---------------------------------------------------------------------------


def test_register_post_aliases_anonymous_identity_onto_new_user() -> None:
    """A brand-new anonymous registration aliases the visitor onto the new user."""
    with patch("public.services.alias_identities") as mock_alias:
        Client().post(_register_url("referee"), _valid_referee_post())

    mock_alias.assert_called_once()
    registration = Registration.objects.get()
    args, _ = mock_alias.call_args
    assert args[1] == registration.user


def test_register_post_resend_does_not_alias_again() -> None:
    """Resending for an existing UNVERIFIED registration does not re-alias."""
    Client().post(_register_url("referee"), _valid_referee_post())

    with patch("public.services.alias_identities") as mock_alias:
        Client().post(_register_url("referee"), _valid_referee_post())

    mock_alias.assert_not_called()


# ---------------------------------------------------------------------------
# Marketing-source attribution — PostHog bridge (VERB-147, ADR 0023)
# ---------------------------------------------------------------------------


def test_register_post_registration_event_carries_derived_source() -> None:
    """A visitor arriving with a bare ?fbclid= then registering fires the
    'registration' event with the derived facebook/social source — and no
    raw click ID key.
    """
    client = Client()
    client.get(reverse("public:home"), {"fbclid": "abc123"})

    with (
        patch("matching.services.capture_event") as mock_capture,
        TestCase.captureOnCommitCallbacks(execute=True),
    ):
        client.post(_register_url("referee"), _valid_referee_post())

    mock_capture.assert_called_once()
    _, _, properties = mock_capture.call_args[0]
    assert properties["source"] == "facebook"
    assert properties["utm_source"] == "facebook"
    assert properties["utm_medium"] == "social"
    assert "fbclid" not in properties


def test_register_post_registration_event_unchanged_without_tracking_params() -> None:
    """A plain visit with no tracking params carries no marketing properties."""
    client = Client()
    client.get(reverse("public:home"))

    with (
        patch("matching.services.capture_event") as mock_capture,
        TestCase.captureOnCommitCallbacks(execute=True),
    ):
        client.post(_register_url("referee"), _valid_referee_post())

    mock_capture.assert_called_once()
    _, _, properties = mock_capture.call_args[0]
    assert set(properties) == {"role", "prior_pass", "status"}


def test_fbclid_visit_then_login_creates_one_facebook_social_lead_source() -> None:
    """A bare ?fbclid= visit, followed by authentication, persists exactly one
    LeadSource with source=facebook, medium=social (VERB-147, ADR 0023) —
    proving normalisation feeds through to the library's LeadSource.
    """
    user = UserFactory.create()
    client = Client()

    client.get(reverse("public:home"), {"fbclid": "abc123"})
    client.force_login(user)
    client.get(reverse("public:home"))

    assert LeadSource.objects.filter(user=user).count() == 1
    lead_source = LeadSource.objects.get(user=user)
    assert lead_source.source == "facebook"
    assert lead_source.medium == "social"
    assert lead_source.fbclid == "abc123"


# ---------------------------------------------------------------------------
# Miscellaneous
# ---------------------------------------------------------------------------


def test_service_worker_served_as_javascript() -> None:
    """/sw.js returns 200 with a JavaScript content type (no 404)."""
    response = Client().get(reverse("public:service_worker"))
    assert response.status_code == 200
    assert "javascript" in response["Content-Type"]


def test_favicon_redirects_to_static_icon() -> None:
    """/favicon.ico redirects to the static SVG icon rather than 404ing."""
    response = Client().get(reverse("public:favicon"))
    assert response.status_code in (301, 302)
    assert response.url.endswith("favicon.svg")


# ---------------------------------------------------------------------------
# Match detail view (VERB-19)
# ---------------------------------------------------------------------------


def _make_match_url(match: Match, registration: Registration) -> str:
    """Return the /match/<token>/ URL for the given registration on the match."""
    token = make_match_access_token(match.pk, registration.pk)
    return reverse("public:match", args=[token])


def test_match_detail_valid_token_renders_match_page() -> None:
    """A valid token returns 200 and uses the public/match.html template."""
    match = MatchFactory.create()
    url = _make_match_url(match, match.ambassador_registration)
    response = Client().get(url)
    assert response.status_code == 200
    assert "public/match.html" in [t.name for t in response.templates]


def test_match_detail_bad_token_returns_400_and_invalid_template() -> None:
    """A tampered token returns 400 and the match_invalid template."""
    response = Client().get(reverse("public:match", args=["not-a-token"]))
    assert response.status_code == 400
    assert "public/match_invalid.html" in [t.name for t in response.templates]


def test_match_detail_expired_token_returns_400() -> None:
    """An expired token returns 400 with the match_invalid template.

    ``read_match_access_token`` is patched to return ``None`` (the same value it
    returns for an expired token) so the view's expiry-gate code path is exercised
    without needing to manipulate the system clock.
    """
    match = MatchFactory.create()
    token = make_match_access_token(match.pk, match.ambassador_registration_id)
    with patch("public.views.match.read_match_access_token", return_value=None):
        response = Client().get(reverse("public:match", args=[token]))
    assert response.status_code == 400
    assert "public/match_invalid.html" in [t.name for t in response.templates]


def test_match_detail_registration_not_on_match_returns_400() -> None:
    """A token with a registration_pk not on the match returns 400."""
    match = MatchFactory.create()
    # Create a registration that is not on this match.
    other_reg = RegistrationFactory.create()
    token = make_match_access_token(match.pk, other_reg.pk)
    response = Client().get(reverse("public:match", args=[token]))
    assert response.status_code == 400
    assert "public/match_invalid.html" in [t.name for t in response.templates]


def test_match_detail_actionable_state_shows_accept_decline_buttons() -> None:
    """A PROPOSED match within the window shows Accept and Decline buttons."""
    match = MatchFactory.create()  # default: PROPOSED, far-future expires_at
    url = _make_match_url(match, match.ambassador_registration)
    response = Client().get(url)
    content = response.content
    assert b"Accept" in content
    assert b"Decline" in content


def test_match_detail_no_counterpart_pii_before_accept() -> None:
    """A PROPOSED match must not reveal the counterpart's name, email, or phone."""
    ambassador_reg = RegistrationFactory.create(
        role=Registration.Role.AMBASSADOR,
        prior_pass=Registration.PriorPass.SEASONAL,
        phone="+41790009999",
        status=Registration.Status.VERIFIED,
    )
    referee_reg = RegistrationFactory.create(
        referee=True,
        phone="+41790008888",
        status=Registration.Status.VERIFIED,
    )
    match = MatchFactory.create(
        ambassador_registration=ambassador_reg,
        referee_registration=referee_reg,
    )
    url = _make_match_url(match, ambassador_reg)
    response = Client().get(url)
    content = response.content.decode()
    # Referee's phone must not appear in the ambassador's view (not yet accepted).
    assert "+41790008888" not in content
    assert referee_reg.user.email not in content


def test_match_detail_shows_counterpart_nationality_before_accept() -> None:
    """The roster shows the counterpart's nationality before mutual accept
    (non-PII), while email and phone stay hidden (VERB-75, Invariant 1).
    """
    ambassador_reg = RegistrationFactory.create(
        role=Registration.Role.AMBASSADOR,
        prior_pass=Registration.PriorPass.SEASONAL,
        status=Registration.Status.VERIFIED,
    )
    referee_reg = RegistrationFactory.create(
        referee=True,
        nationality="FR",
        phone="+41790008888",
        status=Registration.Status.VERIFIED,
    )
    match = MatchFactory.create(
        ambassador_registration=ambassador_reg,
        referee_registration=referee_reg,
    )
    url = _make_match_url(match, ambassador_reg)
    content = Client().get(url).content.decode()
    # Nationality (country name) is revealed before accept ...
    assert "France" in content
    # ... but contact PII is still withheld.
    assert "+41790008888" not in content
    assert referee_reg.user.email not in content


def test_match_detail_accepted_reveals_counterpart_pii() -> None:
    """After mutual accept the counterpart's contact details are shown."""
    ambassador_reg = RegistrationFactory.create(
        role=Registration.Role.AMBASSADOR,
        prior_pass=Registration.PriorPass.SEASONAL,
        phone="+41790009999",
        status=Registration.Status.VERIFIED,
    )
    referee_reg = RegistrationFactory.create(
        referee=True,
        phone="+41790008888",
        status=Registration.Status.VERIFIED,
    )
    match = MatchFactory.create(
        accepted=True,
        ambassador_registration=ambassador_reg,
        referee_registration=referee_reg,
    )
    url = _make_match_url(match, ambassador_reg)
    response = Client().get(url)
    content = response.content.decode()
    # Referee's PII should now be visible to the ambassador.
    assert referee_reg.phone in content
    assert referee_reg.user.email in content


def test_match_detail_accepted_shows_next_steps_block() -> None:
    """After mutual accept the next-steps application block is shown."""
    ambassador_reg = RegistrationFactory.create(
        role=Registration.Role.AMBASSADOR,
        prior_pass=Registration.PriorPass.SEASONAL,
        status=Registration.Status.VERIFIED,
    )
    referee_reg = RegistrationFactory.create(
        referee=True,
        status=Registration.Status.VERIFIED,
    )
    match = MatchFactory.create(
        accepted=True,
        ambassador_registration=ambassador_reg,
        referee_registration=referee_reg,
    )
    url = _make_match_url(match, ambassador_reg)
    response = Client().get(url)
    content = response.content
    # Stable markers: the next-steps card id, the form download URL, and the
    # application email address must all appear once the match is accepted.
    assert b'id="next-steps"' in content
    assert reverse("public:application_form").encode() in content
    assert b"customer@televerbier.ch" in content


def test_match_detail_next_steps_absent_before_mutual_accept() -> None:
    """A PROPOSED match must not show the next-steps application block."""
    ambassador_reg = RegistrationFactory.create(
        role=Registration.Role.AMBASSADOR,
        prior_pass=Registration.PriorPass.SEASONAL,
        status=Registration.Status.VERIFIED,
    )
    referee_reg = RegistrationFactory.create(
        referee=True,
        status=Registration.Status.VERIFIED,
    )
    match = MatchFactory.create(
        ambassador_registration=ambassador_reg,
        referee_registration=referee_reg,
    )
    url = _make_match_url(match, ambassador_reg)
    response = Client().get(url)
    content = response.content
    # Next-steps block must not appear before both parties accept.
    assert b'id="next-steps"' not in content


def test_match_detail_terminal_match_shows_no_action_buttons() -> None:
    """A terminal match (DECLINED) renders no Accept or Decline buttons."""
    match = MatchFactory.create(declined=True)
    # Use the ambassador side (declined_by=AMBASSADOR by default, but we just
    # need any party's view).
    url = _make_match_url(match, match.ambassador_registration)
    response = Client().get(url)
    content = response.content
    assert b'name="action"' not in content
    # The page should not contain the action form buttons.
    assert b"Accept" not in content or b"<button" not in content


def test_match_detail_htmx_accept_transitions_to_waiting_state() -> None:
    """HTMX accept by first party → waiting state, no counterpart PII in response."""
    ambassador_reg = RegistrationFactory.create(
        role=Registration.Role.AMBASSADOR,
        prior_pass=Registration.PriorPass.SEASONAL,
        phone="+41790009999",
        status=Registration.Status.VERIFIED,
    )
    referee_reg = RegistrationFactory.create(
        referee=True,
        phone="+41790008888",
        status=Registration.Status.VERIFIED,
    )
    match = MatchFactory.create(
        ambassador_registration=ambassador_reg,
        referee_registration=referee_reg,
    )
    token = make_match_access_token(match.pk, ambassador_reg.pk)
    url = reverse("public:match_accept", args=[token])
    with TestCase.captureOnCommitCallbacks(execute=True):
        response = Client().post(url, headers={"hx-request": "true"})

    assert response.status_code == 200
    content = response.content.decode()
    # Waiting state markers (the viewer accepted, awaiting the partner).
    assert "You've accepted" in content
    assert "1 of 2 accepted" in content
    # No counterpart contact PII (phone) in the waiting state.
    assert "+41790008888" not in content


def test_match_detail_htmx_second_accept_shows_accepted_state_and_pii() -> None:
    """HTMX second accept → ACCEPTED state; counterpart PII is revealed."""
    ambassador_reg = RegistrationFactory.create(
        role=Registration.Role.AMBASSADOR,
        prior_pass=Registration.PriorPass.SEASONAL,
        phone="+41790009999",
        status=Registration.Status.VERIFIED,
    )
    referee_reg = RegistrationFactory.create(
        referee=True,
        phone="+41790008888",
        status=Registration.Status.VERIFIED,
    )
    match = MatchFactory.create(
        ambassador_registration=ambassador_reg,
        referee_registration=referee_reg,
    )

    # First accept — ambassador side (outside HTMX; use the service directly).
    with TestCase.captureOnCommitCallbacks(execute=False):
        accept_match(match, ambassador_reg)

    match.refresh_from_db()
    assert match.status == Match.Status.PENDING  # VERB-44: first accept → PENDING

    # Second accept — referee via HTMX.
    token = make_match_access_token(match.pk, referee_reg.pk)
    url = reverse("public:match_accept", args=[token])
    with TestCase.captureOnCommitCallbacks(execute=True):
        response = Client().post(url, headers={"hx-request": "true"})

    assert response.status_code == 200
    match.refresh_from_db()
    assert match.status == Match.Status.ACCEPTED

    content = response.content.decode()
    # Counterpart PII (ambassador's phone) is present for the referee.
    assert "+41790009999" in content


def test_match_detail_htmx_decline_shows_declined_state() -> None:
    """HTMX decline → DECLINED state; decliner paused, other party re-queued.

    VERB-74: declining now pauses the decliner's registration (not deletes it).
    """
    ambassador_reg = RegistrationFactory.create(
        role=Registration.Role.AMBASSADOR,
        prior_pass=Registration.PriorPass.SEASONAL,
        status=Registration.Status.VERIFIED,
        priority=0,
    )
    referee_reg = RegistrationFactory.create(
        referee=True,
        status=Registration.Status.VERIFIED,
        priority=0,
    )
    match = MatchFactory.create(
        ambassador_registration=ambassador_reg,
        referee_registration=referee_reg,
    )
    token = make_match_access_token(match.pk, ambassador_reg.pk)
    url = reverse("public:match_decline", args=[token])
    response = Client().post(url, headers={"hx-request": "true"})

    assert response.status_code == 200
    match.refresh_from_db()
    assert match.status == Match.Status.DECLINED

    # Decliner (ambassador) is paused; other party (referee) is re-queued to front.
    ambassador_reg.refresh_from_db()
    assert ambassador_reg.status == Registration.Status.PAUSED
    referee_reg.refresh_from_db()
    assert referee_reg.status == Registration.Status.VERIFIED
    assert referee_reg.priority == 1

    content = response.content.decode()
    assert "paused" in content.lower()


def test_match_detail_htmx_decline_decliner_sees_paused_message() -> None:
    """HTMX decline partial shows the 'registration paused' message to the decliner.

    VERB-74: the partial's DECLINED branch splits on match.declined_by == side.
    The decliner (ambassador here) should see the paused message with a link
    to their account page (not a re-register link).
    """
    ambassador_reg = RegistrationFactory.create(
        role=Registration.Role.AMBASSADOR,
        prior_pass=Registration.PriorPass.SEASONAL,
        status=Registration.Status.VERIFIED,
    )
    referee_reg = RegistrationFactory.create(
        referee=True,
        status=Registration.Status.VERIFIED,
    )
    match = MatchFactory.create(
        ambassador_registration=ambassador_reg,
        referee_registration=referee_reg,
    )
    token = make_match_access_token(match.pk, ambassador_reg.pk)
    url = reverse("public:match_decline", args=[token])
    response = Client().post(url, headers={"hx-request": "true"})

    assert response.status_code == 200
    assert "public/partials/match_actions.html" in [t.name for t in response.templates]
    # The decliner's branch renders a link to the account page (structural URL check,
    # independent of translation).
    account_url = reverse("accounts:detail")
    assert account_url.encode() in response.content
    # The old re-register link must not appear.
    register_url = reverse("public:register")
    assert register_url.encode() not in response.content
    # The match must be DECLINED in the database.
    match.refresh_from_db()
    assert match.status == Match.Status.DECLINED


def test_match_detail_htmx_decline_counterpart_sees_requeued_message() -> None:
    """After a decline the non-declining party's HTMX view shows re-queued message.

    The counterpart (referee here) follows their own token after the ambassador
    declines. The DECLINED branch shows them the re-queued message (not the
    removed message meant for the decliner).
    """
    ambassador_reg = RegistrationFactory.create(
        role=Registration.Role.AMBASSADOR,
        prior_pass=Registration.PriorPass.SEASONAL,
        status=Registration.Status.VERIFIED,
    )
    referee_reg = RegistrationFactory.create(
        referee=True,
        status=Registration.Status.VERIFIED,
    )
    match = MatchFactory.create(
        ambassador_registration=ambassador_reg,
        referee_registration=referee_reg,
    )

    # The ambassador declines via the service directly (to avoid going through HTMX).
    from matching.services import decline_match as svc_decline_match

    svc_decline_match(match, ambassador_reg)

    # The referee now visits their own token.
    match.refresh_from_db()
    referee_token = make_match_access_token(match.pk, referee_reg.pk)
    response = Client().get(
        reverse("public:match", args=[referee_token]),
    )
    # GET on the full match page should render the DECLINED state.
    assert response.status_code == 200
    assert "public/match.html" in [t.name for t in response.templates]
    # The match must remain DECLINED in the database.
    match.refresh_from_db()
    assert match.status == Match.Status.DECLINED
    # The counterpart is the referee — they are NOT the decliner. The template
    # branch for match.declined_by != side omits the "Re-register" button; the
    # decliner's register link (btn--role on the /register/ href) must be absent.
    register_btn_fragment = (
        'href="' + reverse("public:register") + '" class="btn btn--role"'
    ).encode()
    assert register_btn_fragment not in response.content


def test_match_removed_page_has_account_link() -> None:
    """match_removed.html renders a link to the account page (VERB-74: paused)."""
    ambassador_reg = RegistrationFactory.create(
        role=Registration.Role.AMBASSADOR,
        prior_pass=Registration.PriorPass.SEASONAL,
        status=Registration.Status.VERIFIED,
    )
    referee_reg = RegistrationFactory.create(
        referee=True,
        status=Registration.Status.VERIFIED,
    )
    match = MatchFactory.create(
        ambassador_registration=ambassador_reg,
        referee_registration=referee_reg,
    )
    token = make_match_access_token(match.pk, ambassador_reg.pk)
    url = reverse("public:match", args=[token])
    response = Client().post(url, {"action": "decline"})

    assert response.status_code == 200
    assert "public/match_removed.html" in [t.name for t in response.templates]
    # The CTA button must link to the account page.
    account_url = reverse("accounts:detail")
    assert f'href="{account_url}" class="btn btn--role"'.encode() in response.content


def test_declining_pauses_registration_not_deletes_it() -> None:
    """Declining a match pauses the decliner's registration (VERB-74: no deletion).

    The registration is retained in PAUSED status; the user account is preserved.
    This replaces test_register_participant_prior_decline_count_set_on_reregistration
    which tested the now-retired account-deletion-on-decline path.
    """
    from django.contrib.auth.models import User as DjangoUser

    from matching.services import decline_match as svc_decline_match

    referee_reg = RegistrationFactory.create(referee=True)
    ambassador_reg = register_participant(
        role=Registration.Role.AMBASSADOR,
        first_name="Ada",
        last_name="Lovelace",
        email="ada_view_reregister@example.com",
        prior_pass=Registration.PriorPass.SEASONAL,
    )

    from matching.models import Match

    match = Match.objects.get(
        ambassador_registration=ambassador_reg,
        referee_registration=referee_reg,
    )
    svc_decline_match(match, ambassador_reg)

    # Registration must still exist — just PAUSED.
    ambassador_reg.refresh_from_db()
    assert ambassador_reg.status == Registration.Status.PAUSED

    # User account must also still exist.
    assert DjangoUser.objects.filter(pk=ambassador_reg.user_id).exists()


def test_match_accept_requires_htmx() -> None:
    """match_accept returns 400 for a plain (non-HTMX) POST (Invariant 7)."""
    match = MatchFactory.create()
    token = make_match_access_token(match.pk, match.ambassador_registration_id)
    url = reverse("public:match_accept", args=[token])
    response = Client().post(url)
    assert response.status_code == 400


def test_match_decline_requires_htmx() -> None:
    """match_decline returns 400 for a plain (non-HTMX) POST (Invariant 7)."""
    match = MatchFactory.create()
    token = make_match_access_token(match.pk, match.ambassador_registration_id)
    url = reverse("public:match_decline", args=[token])
    response = Client().post(url)
    assert response.status_code == 400


def test_match_accept_htmx_get_is_rejected() -> None:
    """An HTMX GET to match_accept is rejected with 405 Method Not Allowed.

    @require_POST must guard the view even when the HX-Request header is present.
    """
    match = MatchFactory.create()
    token = make_match_access_token(match.pk, match.ambassador_registration_id)
    url = reverse("public:match_accept", args=[token])
    response = Client().get(url, headers={"hx-request": "true"})
    assert response.status_code == 405
    # Match must be unchanged.
    match.refresh_from_db()
    assert match.status == Match.Status.PROPOSED


def test_match_decline_htmx_get_is_rejected() -> None:
    """An HTMX GET to match_decline is rejected with 405 Method Not Allowed.

    @require_POST must guard the view even when the HX-Request header is present,
    since decline is a state mutation (it pauses the decliner's registration,
    VERB-74 / ADR 0013).
    """
    match = MatchFactory.create()
    token = make_match_access_token(match.pk, match.ambassador_registration_id)
    url = reverse("public:match_decline", args=[token])
    response = Client().get(url, headers={"hx-request": "true"})
    assert response.status_code == 405
    # Match must be unchanged and decliner's registration must still exist.
    match.refresh_from_db()
    assert match.status == Match.Status.PROPOSED
    assert match.ambassador_registration is not None


def test_match_withdraw_requires_htmx() -> None:
    """match_withdraw returns 400 for a plain (non-HTMX) POST (Invariant 7)."""
    match = MatchFactory.create()
    token = make_match_access_token(match.pk, match.ambassador_registration_id)
    url = reverse("public:match_withdraw", args=[token])
    response = Client().post(url)
    assert response.status_code == 400


def test_match_withdraw_htmx_get_is_rejected() -> None:
    """An HTMX GET to match_withdraw is rejected with 405 Method Not Allowed.

    @require_POST must guard the view even when the HX-Request header is present,
    so a GET cannot retract an acceptance.
    """
    ambassador_reg = RegistrationFactory.create(
        role=Registration.Role.AMBASSADOR,
        prior_pass=Registration.PriorPass.SEASONAL,
        status=Registration.Status.VERIFIED,
    )
    referee_reg = RegistrationFactory.create(
        referee=True,
        status=Registration.Status.VERIFIED,
    )
    match = MatchFactory.create(
        ambassador_registration=ambassador_reg,
        referee_registration=referee_reg,
    )
    with TestCase.captureOnCommitCallbacks(execute=False):
        accept_match(match, ambassador_reg)

    token = make_match_access_token(match.pk, ambassador_reg.pk)
    url = reverse("public:match_withdraw", args=[token])
    response = Client().get(url, headers={"hx-request": "true"})
    assert response.status_code == 405
    # The acceptance must be unchanged.
    match.refresh_from_db()
    assert match.ambassador_accepted_at is not None


def test_match_withdraw_htmx_returns_to_proposed_view() -> None:
    """HTMX withdraw after a first accept → actionable view; timestamp cleared."""
    ambassador_reg = RegistrationFactory.create(
        role=Registration.Role.AMBASSADOR,
        prior_pass=Registration.PriorPass.SEASONAL,
        status=Registration.Status.VERIFIED,
    )
    referee_reg = RegistrationFactory.create(
        referee=True,
        status=Registration.Status.VERIFIED,
    )
    match = MatchFactory.create(
        ambassador_registration=ambassador_reg,
        referee_registration=referee_reg,
    )
    # First accept by the ambassador (outside HTMX; use the service directly).
    with TestCase.captureOnCommitCallbacks(execute=False):
        accept_match(match, ambassador_reg)
    match.refresh_from_db()
    assert match.ambassador_accepted_at is not None

    token = make_match_access_token(match.pk, ambassador_reg.pk)
    url = reverse("public:match_withdraw", args=[token])
    response = Client().post(url, headers={"hx-request": "true"})

    assert response.status_code == 200
    match.refresh_from_db()
    assert match.status == Match.Status.PROPOSED
    assert match.ambassador_accepted_at is None

    content = response.content.decode()
    # Back in the actionable view: the accept/decline form actions are present,
    # and the waiting/withdraw control is gone.
    assert reverse("public:match_accept", args=[token]) in content
    assert reverse("public:match_decline", args=[token]) in content
    assert reverse("public:match_withdraw", args=[token]) not in content


def test_match_detail_post_fallback_accept_redirects() -> None:
    """A no-JS POST with action=accept performs PRG redirect back to the match page."""
    ambassador_reg = RegistrationFactory.create(
        role=Registration.Role.AMBASSADOR,
        prior_pass=Registration.PriorPass.SEASONAL,
        status=Registration.Status.VERIFIED,
    )
    referee_reg = RegistrationFactory.create(
        referee=True,
        status=Registration.Status.VERIFIED,
    )
    match = MatchFactory.create(
        ambassador_registration=ambassador_reg,
        referee_registration=referee_reg,
    )
    token = make_match_access_token(match.pk, ambassador_reg.pk)
    url = reverse("public:match", args=[token])
    with TestCase.captureOnCommitCallbacks(execute=True):
        response = Client().post(url, {"action": "accept"})

    assert response.status_code == 302
    assert response.url == url


def test_match_detail_post_fallback_decline_renders_removed_page() -> None:
    """A no-JS POST with action=decline renders match_removed.html directly.

    After decline the decliner's registration is paused (VERB-74 / ADR 0013),
    not deleted. The view renders match_removed.html (the paused-confirmation
    page) in-place rather than PRG-redirecting back to the match view.
    """
    ambassador_reg = RegistrationFactory.create(
        role=Registration.Role.AMBASSADOR,
        prior_pass=Registration.PriorPass.SEASONAL,
        status=Registration.Status.VERIFIED,
    )
    referee_reg = RegistrationFactory.create(
        referee=True,
        status=Registration.Status.VERIFIED,
    )
    match = MatchFactory.create(
        ambassador_registration=ambassador_reg,
        referee_registration=referee_reg,
    )
    token = make_match_access_token(match.pk, ambassador_reg.pk)
    url = reverse("public:match", args=[token])
    response = Client().post(url, {"action": "decline"})

    assert response.status_code == 200
    assert "public/match_removed.html" in [t.name for t in response.templates]


# ---------------------------------------------------------------------------
# match_report_no_show (VERB-21)
# ---------------------------------------------------------------------------


def _make_accepted_match() -> tuple[Match, Registration, Registration]:
    """Create a mutually accepted match (VERB-44: both registrations stay VERIFIED)."""
    ambassador_reg = RegistrationFactory.create(
        role=Registration.Role.AMBASSADOR,
        prior_pass=Registration.PriorPass.SEASONAL,
        phone="+41790009999",
    )
    referee_reg = RegistrationFactory.create(
        referee=True,
        phone="+41790008888",
    )
    match = MatchFactory.create(
        accepted=True,
        ambassador_registration=ambassador_reg,
        referee_registration=referee_reg,
    )
    return match, ambassador_reg, referee_reg


def test_match_report_no_show_htmx_post_transitions_to_cancelled() -> None:
    """A valid HTMX POST on an ACCEPTED match transitions it to CANCELLED."""
    match, ambassador_reg, _ = _make_accepted_match()
    token = make_match_access_token(match.pk, ambassador_reg.pk)
    url = reverse("public:match_report_no_show", args=[token])

    with TestCase.captureOnCommitCallbacks(execute=True):
        response = Client().post(url, headers={"hx-request": "true"})

    assert response.status_code == 200
    match.refresh_from_db()
    assert match.status == Match.Status.CANCELLED
    assert match.no_show_reported_by == Match.Side.AMBASSADOR


def test_match_report_no_show_returns_fragment() -> None:
    """The HTMX response renders the match_actions partial (not the full page)."""
    match, ambassador_reg, _ = _make_accepted_match()
    token = make_match_access_token(match.pk, ambassador_reg.pk)
    url = reverse("public:match_report_no_show", args=[token])

    with TestCase.captureOnCommitCallbacks(execute=True):
        response = Client().post(url, headers={"hx-request": "true"})

    assert response.status_code == 200
    assert "public/partials/match_actions.html" in [t.name for t in response.templates]


def test_match_report_no_show_requires_htmx() -> None:
    """match_report_no_show returns 400 for a plain (non-HTMX) POST (Invariant 7)."""
    match, ambassador_reg, _ = _make_accepted_match()
    token = make_match_access_token(match.pk, ambassador_reg.pk)
    url = reverse("public:match_report_no_show", args=[token])

    response = Client().post(url)

    assert response.status_code == 400
    # Match must be unchanged.
    match.refresh_from_db()
    assert match.status == Match.Status.ACCEPTED


def test_match_report_no_show_htmx_get_does_not_report() -> None:
    """An HTMX GET to match_report_no_show does not perform the report.

    The action is irreversible (suspends the accused) so a GET, even with the
    HX header, must be rejected — @require_POST returns 405 Method Not Allowed.
    """
    match, ambassador_reg, _ = _make_accepted_match()
    token = make_match_access_token(match.pk, ambassador_reg.pk)
    url = reverse("public:match_report_no_show", args=[token])

    response = Client().get(url, headers={"hx-request": "true"})

    assert response.status_code == 405
    # Match must be unchanged.
    match.refresh_from_db()
    assert match.status == Match.Status.ACCEPTED


def test_match_report_no_show_on_non_accepted_match_is_noop() -> None:
    """An HTMX POST on a PROPOSED match is a no-op (no state change)."""
    match = MatchFactory.create()  # PROPOSED
    token = make_match_access_token(match.pk, match.ambassador_registration_id)
    url = reverse("public:match_report_no_show", args=[token])

    response = Client().post(url, headers={"hx-request": "true"})

    assert response.status_code == 200
    match.refresh_from_db()
    assert match.status == Match.Status.PROPOSED


def test_match_report_no_show_second_report_is_noop() -> None:
    """A second HTMX POST on an already-CANCELLED match is a no-op."""
    match = MatchFactory.create(cancelled=True)
    # The factory sets no_show_reported_by=REFEREE; try to report as ambassador.
    token = make_match_access_token(match.pk, match.ambassador_registration_id)
    url = reverse("public:match_report_no_show", args=[token])

    response = Client().post(url, headers={"hx-request": "true"})

    assert response.status_code == 200
    match.refresh_from_db()
    # Status and reporter unchanged.
    assert match.status == Match.Status.CANCELLED
    assert match.no_show_reported_by == Match.Side.REFEREE


def test_match_report_no_show_abandoned_fragment_shows_reporter_copy() -> None:
    """After reporting, the fragment shows reassurance copy to the reporter."""
    match, ambassador_reg, _ = _make_accepted_match()
    token = make_match_access_token(match.pk, ambassador_reg.pk)
    url = reverse("public:match_report_no_show", args=[token])

    with TestCase.captureOnCommitCallbacks(execute=True):
        response = Client().post(url, headers={"hx-request": "true"})

    content = response.content.decode()
    # Reporter sees the reassurance copy, not the accused's "contact support" line.
    assert "no-show reported" in content.lower()
    assert "contact support" not in content.lower()


def test_match_report_no_show_abandoned_fragment_shows_accused_copy() -> None:
    """The accused sees the 'contact support' copy on the ABANDONED partial."""
    match, ambassador_reg, referee_reg = _make_accepted_match()
    # Report filed by ambassador; accused is referee.
    with TestCase.captureOnCommitCallbacks(execute=False):
        from matching.services import report_no_show

        report_no_show(match, ambassador_reg)

    # Now load the partial for the accused (referee).
    token = make_match_access_token(match.pk, referee_reg.pk)
    url = reverse("public:match_report_no_show", args=[token])
    response = Client().post(url, headers={"hx-request": "true"})

    content = response.content.decode()
    assert "contact support" in content.lower()


def test_match_detail_post_fallback_report_no_show_redirects() -> None:
    """A no-JS POST with action=report_no_show applies the report and PRG-redirects."""
    match, ambassador_reg, _ = _make_accepted_match()
    token = make_match_access_token(match.pk, ambassador_reg.pk)
    url = reverse("public:match", args=[token])

    with TestCase.captureOnCommitCallbacks(execute=True):
        response = Client().post(url, {"action": "report_no_show"})

    assert response.status_code == 302
    assert response.url == url
    match.refresh_from_db()
    assert match.status == Match.Status.CANCELLED


def test_match_detail_post_fallback_report_no_show_already_reported_noop() -> None:
    """A no-JS report_no_show POST on an already-reported match is a no-op."""
    match = MatchFactory.create(cancelled=True)
    token = make_match_access_token(match.pk, match.ambassador_registration_id)
    url = reverse("public:match", args=[token])

    # The factory creates no_show_reported_by=REFEREE; try to report as ambassador
    # on an already-CANCELLED match.
    response = Client().post(url, {"action": "report_no_show"})

    assert response.status_code == 302
    match.refresh_from_db()
    assert match.status == Match.Status.CANCELLED
    assert match.no_show_reported_by == Match.Side.REFEREE  # unchanged


# ---------------------------------------------------------------------------
# match_detail — auth branch (VERB-32)
# ---------------------------------------------------------------------------


def test_match_detail_anonymous_valid_token_renders_200() -> None:
    """An anonymous visitor with a valid token sees the match page."""
    match = MatchFactory.create()
    url = _make_match_url(match, match.ambassador_registration)
    response = Client().get(url)
    assert response.status_code == 200
    assert "public/match.html" in [t.name for t in response.templates]


def test_match_detail_authenticated_participant_renders_own_side() -> None:
    """An authenticated participant sees the page from their own side, regardless of
    which party's token is in the URL."""
    match = MatchFactory.create()
    # Build URL from the ambassador token.
    token = make_match_access_token(match.pk, match.ambassador_registration_id)
    url = reverse("public:match", args=[token])

    # Log in as the referee — their own side should be rendered.
    client = Client()
    client.force_login(match.referee_registration.user)
    response = client.get(url)

    assert response.status_code == 200
    assert response.context["side"] == Match.Side.REFEREE
    assert response.context["registration"].pk == match.referee_registration_id


def test_match_detail_authenticated_non_participant_returns_403() -> None:
    """An authenticated user who is not a party on the match receives 403."""
    match = MatchFactory.create()
    url = _make_match_url(match, match.ambassador_registration)

    # Third user — not on the match.
    other_user = RegistrationFactory.create().user
    client = Client()
    client.force_login(other_user)
    response = client.get(url)

    assert response.status_code == 403
    assert "public/match_forbidden.html" in [t.name for t in response.templates]


def test_match_detail_authenticated_user_without_registration_returns_403() -> None:
    """An authenticated user with no registration at all receives 403 on match pages."""
    match = MatchFactory.create()
    url = _make_match_url(match, match.ambassador_registration)

    no_reg_user = UserFactory.create()
    client = Client()
    client.force_login(no_reg_user)
    response = client.get(url)

    assert response.status_code == 403
    assert "public/match_forbidden.html" in [t.name for t in response.templates]


def test_match_detail_invalid_token_still_returns_400_for_authenticated_user() -> None:
    """An expired or invalid token returns 400 regardless of auth state."""
    other_user = RegistrationFactory.create().user
    client = Client()
    client.force_login(other_user)
    response = client.get(reverse("public:match", args=["bad-token"]))
    assert response.status_code == 400
    assert "public/match_invalid.html" in [t.name for t in response.templates]


# ---------------------------------------------------------------------------
# Both-sides status panel (VERB-32)
# ---------------------------------------------------------------------------


def test_both_sides_panel_shows_pending_for_proposed_match() -> None:
    """On a PROPOSED match with no responses, both sides show Pending."""
    match = MatchFactory.create()
    url = _make_match_url(match, match.ambassador_registration)
    response = Client().get(url)
    content = response.content.decode()
    # Proposed: the viewer's row reads "Your turn", the partner's reads "Pending".
    assert "Your turn" in content
    assert "Pending" in content


def test_both_sides_panel_shows_accepted_after_ambassador_accepts() -> None:
    """After the ambassador accepts (PENDING), the ambassador row shows Accepted."""
    ambassador_reg = RegistrationFactory.create(
        role=Registration.Role.AMBASSADOR,
        prior_pass=Registration.PriorPass.SEASONAL,
    )
    referee_reg = RegistrationFactory.create(referee=True)
    match = MatchFactory.create(
        ambassador_registration=ambassador_reg,
        referee_registration=referee_reg,
    )
    with TestCase.captureOnCommitCallbacks(execute=False):
        accept_match(match, ambassador_reg)

    match.refresh_from_db()
    # VERB-44: first accept transitions PROPOSED → PENDING.
    assert match.status == Match.Status.PENDING
    url = _make_match_url(match, ambassador_reg)
    response = Client().get(url)
    content = response.content.decode()
    # Ambassador row: Accepted; referee row: Pending.
    assert "Accepted" in content
    assert "Pending" in content


def test_both_sides_panel_shows_declined_for_declining_party() -> None:
    """When a party declines, their row shows Declined in the panel."""
    match = MatchFactory.create(declined=True)  # declined_by=AMBASSADOR
    url = _make_match_url(match, match.ambassador_registration)
    response = Client().get(url)
    content = response.content.decode()
    assert "Declined" in content


def test_both_sides_panel_marks_viewer_with_you() -> None:
    """The viewer's own roster row is labelled 'You'; the partner shows their name."""
    match = MatchFactory.create()
    url = _make_match_url(match, match.ambassador_registration)
    response = Client().get(url)
    content = response.content.decode()
    # The viewer's own row reads "You"; the partner's row shows their first name.
    assert "You" in content
    assert match.referee_registration.user.first_name in content


def test_both_sides_panel_reveals_only_first_name_in_proposed_match() -> None:
    """The roster reveals the counterpart's first name on a PROPOSED match, but
    never their email, phone, or full name (Invariant 1, re-scoped — ADR 0009)."""
    ambassador_reg = RegistrationFactory.create(
        role=Registration.Role.AMBASSADOR,
        prior_pass=Registration.PriorPass.SEASONAL,
        phone="+41790009999",
        status=Registration.Status.VERIFIED,
    )
    referee_reg = RegistrationFactory.create(
        referee=True,
        phone="+41790008888",
        status=Registration.Status.VERIFIED,
    )
    match = MatchFactory.create(
        ambassador_registration=ambassador_reg,
        referee_registration=referee_reg,
    )
    # View from the ambassador side.
    url = _make_match_url(match, ambassador_reg)
    response = Client().get(url)
    content = response.content.decode()
    # First name is revealed early (ADR 0009)...
    assert referee_reg.user.first_name in content
    # ...but email, phone, and full name stay hidden until mutual accept.
    assert referee_reg.phone not in content
    assert referee_reg.user.email not in content
    full_name = referee_reg.user.get_full_name()
    if full_name and referee_reg.user.last_name:
        assert full_name not in content


def test_match_detail_partner_accepted_shows_callout_and_actions() -> None:
    """When the partner has accepted but the viewer has not, the page shows the
    'already accepted' callout and still offers Accept/Decline."""
    ambassador_reg = RegistrationFactory.create(
        role=Registration.Role.AMBASSADOR,
        prior_pass=Registration.PriorPass.SEASONAL,
        status=Registration.Status.VERIFIED,
    )
    referee_reg = RegistrationFactory.create(
        referee=True,
        status=Registration.Status.VERIFIED,
    )
    # Referee (the partner) has accepted; ambassador (the viewer) has not.
    match = MatchFactory.create(
        ambassador_registration=ambassador_reg,
        referee_registration=referee_reg,
        referee_accepted_at=datetime(2026, 9, 2, 10, 0, 0, tzinfo=UTC),
    )
    url = _make_match_url(match, ambassador_reg)
    response = Client().get(url)
    content = response.content.decode()
    assert response.context["view"] == "partner_accepted"
    assert "already accepted" in content.lower()
    assert "Accept match" in content
    assert "Decline" in content


def test_match_detail_expired_match_shows_expired_outcome() -> None:
    """An EXPIRED match renders the expired outcome with no action buttons."""
    match = MatchFactory.create(
        status=Match.Status.EXPIRED,
        expires_at=datetime(2020, 1, 1, 0, 0, 0, tzinfo=UTC),
    )
    url = _make_match_url(match, match.ambassador_registration)
    response = Client().get(url)
    content = response.content.decode()
    assert response.context["view"] == "expired"
    assert "This match expired" in content
    # No accept/decline action controls on a terminal match. (Assert on the
    # action labels, not any <button>: the footer language selector added in
    # VERB-48 has its own submit buttons on every page.)
    assert "Accept" not in content
    assert "Decline" not in content


# ---------------------------------------------------------------------------
# Geolocation on registration POST (VERB-49)
# ---------------------------------------------------------------------------


def test_register_post_stores_geo_country_and_region() -> None:
    """An anonymous registration POST resolves geo and stores country + region."""
    url = _register_url("ambassador")
    with (
        patch("public.services.get_client_ip", return_value="203.0.113.45"),
        patch(
            "public.services.geolocate",
            return_value=("Switzerland", "Valais"),
        ),
    ):
        response = Client().post(
            url,
            {
                "role": "ambassador",
                "first_name": "Ada",
                "last_name": "Lovelace",
                "email": "ada_geo_view@example.com",
                "prior_pass": "SEASONAL",
                "phone": "+41790001234",
                "preferred_language": "en",
                "preferred_location": "",
                "terms_accepted": True,
            },
        )

    # POST should redirect to register_email_sent.
    assert response.status_code == 302

    from matching.models import Registration

    reg = Registration.objects.get(user__email="ada_geo_view@example.com")
    assert reg.registration_country == "Switzerland"
    assert reg.registration_region == "Valais"
    # The raw IP must never be persisted: assert the source IP string appears in
    # no stored field value on the registration (no-IP-storage invariant).
    field_values = [
        str(getattr(reg, field.attname)) for field in Registration._meta.fields
    ]
    assert all("203.0.113.45" not in value for value in field_values)


def test_register_post_geo_empty_when_private_ip() -> None:
    """A registration from a private IP stores empty strings for geo fields."""
    url = _register_url("ambassador")
    with (
        patch("public.services.get_client_ip", return_value="127.0.0.1"),
        patch("public.services.geolocate", return_value=("", "")),
    ):
        response = Client().post(
            url,
            {
                "role": "ambassador",
                "first_name": "Bob",
                "last_name": "Builder",
                "email": "bob_no_geo@example.com",
                "prior_pass": "SEASONAL",
                "phone": "+41790005678",
                "preferred_language": "en",
                "preferred_location": "",
                "terms_accepted": True,
            },
        )

    assert response.status_code == 302

    from matching.models import Registration

    reg = Registration.objects.get(user__email="bob_no_geo@example.com")
    assert reg.registration_country == ""
    assert reg.registration_region == ""


def test_register_post_skips_geolocate_when_no_client_ip() -> None:
    """When no client IP is resolvable, geolocate is not called and geo is empty."""
    url = _register_url("ambassador")
    with (
        patch("public.services.get_client_ip", return_value=None),
        patch("public.services.geolocate") as mock_geolocate,
    ):
        response = Client().post(
            url,
            {
                "role": "ambassador",
                "first_name": "Carol",
                "last_name": "Danvers",
                "email": "carol_no_ip@example.com",
                "prior_pass": "SEASONAL",
                "phone": "+41790009012",
                "preferred_language": "en",
                "preferred_location": "",
                "terms_accepted": True,
            },
        )

    assert response.status_code == 302
    mock_geolocate.assert_not_called()

    reg = Registration.objects.get(user__email="carol_no_ip@example.com")
    assert reg.registration_country == ""
    assert reg.registration_region == ""


# ---------------------------------------------------------------------------
# WCAG 2.1 AA — structural accessibility checks (VERB-69)
# ---------------------------------------------------------------------------


def test_base_template_has_skip_link() -> None:
    """Every page built on base.html includes a skip-to-main-content link."""
    response = Client().get(reverse("public:home"))
    content = response.content
    assert b'href="#main"' in content
    assert b"Skip to main content" in content


def test_base_template_main_has_id() -> None:
    """The <main> element carries id=main so the skip link target resolves."""
    response = Client().get(reverse("public:home"))
    assert b'id="main"' in response.content


# The CSP header assertion that used to live here moved to
# tests/core/test_csp.py (SKI-170) — it matched on directive substrings, and
# django-csp-plus dedupes each directive through a set, so the order of values
# within a directive is no longer stable. The new module asserts on parsed
# sets, and covers the runtime rules and the report endpoint besides.


def test_nav_has_aria_label() -> None:
    """The <nav> element carries an aria-label for landmark disambiguation."""
    response = Client().get(reverse("public:how_it_works"))
    assert b"Main navigation" in response.content


def test_nav_authenticated_shows_account_menu() -> None:
    """A signed-in user sees the profile-icon account menu with My account and
    Sign out (VERB-47).
    """
    user = UserFactory.create()
    client = Client()
    client.force_login(user)
    content = client.get(reverse("public:how_it_works")).content
    assert b"Account menu" in content
    assert b"My account" in content
    assert b"Sign out" in content


def test_nav_anonymous_shows_sign_in() -> None:
    """An anonymous visitor sees Sign in and no account menu (VERB-47)."""
    content = Client().get(reverse("public:how_it_works")).content
    assert b"Sign in" in content
    assert b"Account menu" not in content


def test_register_form_labels_associated_with_inputs() -> None:
    """The registration form renders <label for> matching each input id."""
    response = Client().get(_register_url("ambassador"))
    content = response.content.decode()
    for field_name in ("first_name", "last_name", "email"):
        widget_id = f"id_{field_name}"
        assert f'for="{widget_id}"' in content, (
            f"No <label for='{widget_id}'> found on register page"
        )
        assert f'id="{widget_id}"' in content, (
            f"No input with id='{widget_id}' found on register page"
        )


def test_register_form_error_has_role_alert() -> None:
    """Field error messages carry role=alert so they are announced on injection."""
    response = Client().post(
        _register_url("ambassador"),
        {
            "role": "ambassador",
            "first_name": "",
            "last_name": "Test",
            "email": "test@example.com",
            "prior_pass": "SEASONAL",
            "phone": "",
            "preferred_language": "",
            "preferred_location": "",
            "terms_accepted": "",
        },
    )
    assert response.status_code == 200
    assert b'role="alert"' in response.content


def test_hero_image_has_nonempty_alt() -> None:
    """The homepage hero image has a non-empty alt attribute."""
    import re

    response = Client().get(reverse("public:home"))
    content = response.content.decode()
    assert "images/hero-1280.jpg" in content
    hero_img = re.search(r"<img[^>]+hero-1280\.jpg[^>]*>", content, re.DOTALL)
    assert hero_img is not None, "hero img tag not found"
    alt_match = re.search(r'alt=["\']([^"\']*)["\']', hero_img.group(0))
    assert alt_match is not None, "hero img has no alt attribute"
    assert alt_match.group(1).strip() != "", "hero img alt is empty"


def test_match_actions_container_has_aria_live() -> None:
    """The match-actions container carries aria-live so state changes are announced."""
    amb_reg = RegistrationFactory.create(
        role=Registration.Role.AMBASSADOR,
        status=Registration.Status.VERIFIED,
    )
    ref_reg = RegistrationFactory.create(
        role=Registration.Role.REFEREE,
        status=Registration.Status.VERIFIED,
    )
    match = MatchFactory.create(
        ambassador_registration=amb_reg,
        referee_registration=ref_reg,
        status=Match.Status.PROPOSED,
        expires_at=datetime(2026, 12, 31, tzinfo=UTC),
    )
    token = make_match_access_token(match.pk, amb_reg.pk)
    response = Client().get(reverse("public:match", args=[token]))
    assert response.status_code == 200
    assert b'aria-live="polite"' in response.content
    assert b'id="match-actions"' in response.content


# ---------------------------------------------------------------------------
# Tip (voluntary contribution) flow — standalone, unmounted (VERB-110)
# ---------------------------------------------------------------------------


def test_tip_page_requires_login() -> None:
    """An anonymous request to tip_page is redirected to login."""
    response = Client().get(reverse("public:tip_page"))
    assert response.status_code == 302
    assert reverse("accounts:login") in response.url


def test_tip_page_404s_for_paid_tier() -> None:
    """tip_page 404s when the caller's registration has fee_chf > 0."""
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=5)
    client = Client()
    client.force_login(reg.user)

    response = client.get(reverse("public:tip_page"))

    assert response.status_code == 404


def test_tip_page_404s_for_authenticated_user_with_no_registration() -> None:
    """An authenticated user with no Registration (e.g. staff) 404s."""
    staff = UserFactory.create(username="staff@example.com", email="staff@example.com")
    client = Client()
    client.force_login(staff)

    response = client.get(reverse("public:tip_page"))

    assert response.status_code == 404


def test_tip_page_renders_for_free_tier() -> None:
    """tip_page renders the panel for a free-tier registrant."""
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    client = Client()
    client.force_login(reg.user)

    response = client.get(reverse("public:tip_page"))

    assert response.status_code == 200
    assert "public/tip.html" in [t.name for t in response.templates]


def test_tip_page_disclaimer_defaults_on() -> None:
    """?disclaimer= defaults to on: the refund disclaimer copy is rendered."""
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    client = Client()
    client.force_login(reg.user)

    response = client.get(reverse("public:tip_page"))

    assert response.status_code == 200
    assert b"refunded" in response.content


def test_tip_page_disclaimer_off_via_query_param() -> None:
    """?disclaimer=0 turns the refund disclaimer copy off."""
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    client = Client()
    client.force_login(reg.user)

    response = client.get(reverse("public:tip_page"), {"disclaimer": "0"})

    assert response.status_code == 200
    assert b"refunded" not in response.content


def test_tip_start_requires_login() -> None:
    """An anonymous request to tip_start is redirected to login."""
    response = Client().post(reverse("public:tip_start"), {"amount_chf": 5})
    assert response.status_code == 302
    assert reverse("accounts:login") in response.url


def test_tip_start_404s_for_paid_tier() -> None:
    """tip_start 404s when the caller's registration has fee_chf > 0."""
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=5)
    client = Client()
    client.force_login(reg.user)

    response = client.post(reverse("public:tip_start"), {"amount_chf": 5})

    assert response.status_code == 404


def test_tip_start_404s_for_authenticated_user_with_no_registration() -> None:
    """An authenticated user with no Registration (e.g. staff) 404s."""
    staff = UserFactory.create(username="staff@example.com", email="staff@example.com")
    client = Client()
    client.force_login(staff)

    response = client.post(reverse("public:tip_start"), {"amount_chf": 5})

    assert response.status_code == 404


def test_tip_start_creates_session_and_redirects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A valid POST creates a Checkout session and redirects to it."""
    monkeypatch.setattr(
        stripe.checkout.Session,
        "create",
        lambda **kw: _FakeCheckoutSession(
            url="https://checkout.stripe.com/pay/cs_tip0001"
        ),
    )
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    client = Client()
    client.force_login(reg.user)

    response = client.post(
        reverse("public:tip_start"), {"amount_chf": 10, "message": "Thanks!"}
    )

    assert response.status_code == 302
    assert response.url == "https://checkout.stripe.com/pay/cs_tip0001"


def test_tip_start_invalid_amount_rerenders_form(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An out-of-range amount re-renders tip_page with errors, no Stripe call."""
    calls: list[dict] = []
    monkeypatch.setattr(
        stripe.checkout.Session,
        "create",
        lambda **kw: calls.append(kw) or _FakeCheckoutSession(),
    )
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    client = Client()
    client.force_login(reg.user)

    response = client.post(reverse("public:tip_start"), {"amount_chf": 5000})

    assert response.status_code == 200
    assert "public/tip.html" in [t.name for t in response.templates]
    assert calls == []


def test_tip_start_missing_session_url_renders_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Checkout session with no .url renders the cancelled page defensively."""
    monkeypatch.setattr(
        stripe.checkout.Session,
        "create",
        lambda **kw: _FakeCheckoutSession(url=""),
    )
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    client = Client()
    client.force_login(reg.user)

    response = client.post(reverse("public:tip_start"), {"amount_chf": 5})

    assert response.status_code == 200
    assert "public/tip_cancelled.html" in [t.name for t in response.templates]


def test_tip_start_stripe_failure_renders_cancelled_not_500(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Stripe error while creating the session degrades instead of raising.

    The realistic trigger is an account-level rejection — e.g. a payment
    method requested that the account has not activated (SKI-165) — which
    would otherwise reach the user as a 500.
    """

    def _boom(**kwargs: object) -> None:
        raise stripe.error.StripeError("payment method not activated")

    monkeypatch.setattr(stripe.checkout.Session, "create", _boom)
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    client = Client()
    client.force_login(reg.user)

    response = client.post(reverse("public:tip_start"), {"amount_chf": 5})

    assert response.status_code == 200
    assert "public/tip_cancelled.html" in [t.name for t in response.templates]


def test_register_payment_start_stripe_failure_renders_cancelled_not_500(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deposit flow degrades on a Stripe error the same way the tip does."""

    def _boom(**kwargs: object) -> None:
        raise stripe.error.StripeError("payment method not activated")

    monkeypatch.setattr(stripe.checkout.Session, "create", _boom)
    reg = RegistrationFactory.create(status=Registration.Status.UNVERIFIED, fee_chf=5)
    client = Client()
    client.force_login(reg.user)

    response = client.post(reverse("public:register_payment_start"))

    assert response.status_code == 200
    assert "public/register_payment_cancelled.html" in [
        t.name for t in response.templates
    ]


def test_tip_return_stripe_lookup_failure_does_not_500(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed session lookup degrades, and must not claim nothing was taken.

    The payer may well have paid; this view simply cannot establish it. The
    webhook records a real payment independently, so the honest page is the
    unconfirmed one, never the cancelled page.
    """

    def _boom(*args: object, **kwargs: object) -> None:
        raise stripe.error.StripeError("temporarily unavailable")

    monkeypatch.setattr(stripe.checkout.Session, "retrieve", _boom)
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    client = Client()
    client.force_login(reg.user)

    response = client.get(reverse("public:tip_return"), {"session_id": "cs_tip0009"})
    rendered = [t.name for t in response.templates]

    assert response.status_code == 200
    assert "public/payment_unconfirmed.html" in rendered
    assert "public/tip_cancelled.html" not in rendered
    assert Tip.objects.count() == 0


def test_tip_return_requires_login() -> None:
    """An anonymous request to tip_return is redirected to login."""
    response = Client().get(reverse("public:tip_return"))
    assert response.status_code == 302
    assert reverse("accounts:login") in response.url


def test_tip_return_404s_for_authenticated_user_with_no_registration() -> None:
    """An authenticated user with no Registration (e.g. staff) 404s."""
    staff = UserFactory.create(username="staff@example.com", email="staff@example.com")
    client = Client()
    client.force_login(staff)

    response = client.get(reverse("public:tip_return"), {"session_id": "cs_tip0001"})

    assert response.status_code == 404


def test_tip_return_missing_payment_intent_says_unconfirmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A paid session with no payment_intent id must not claim nothing was taken.

    Stripe reports the session as paid, so money moved; there is simply no id
    to record it against. The cancelled page would be an outright false
    statement about the payer's money (SKI-165).
    """
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    session = _FakeCheckoutSession(
        payment_status="paid",
        payment_intent=None,
        metadata={"purpose": "tip", "registration_pk": str(reg.pk)},
    )
    monkeypatch.setattr(stripe.checkout.Session, "retrieve", lambda session_id: session)
    client = Client()
    client.force_login(reg.user)

    response = client.get(reverse("public:tip_return"), {"session_id": "cs_tip0001"})
    rendered = [t.name for t in response.templates]

    assert response.status_code == 200
    assert "public/payment_unconfirmed.html" in rendered
    assert "public/tip_cancelled.html" not in rendered
    assert Tip.objects.count() == 0


def test_tip_return_unpaid_session_shows_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unpaid tip session renders the cancelled page and records no Tip."""
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    session = _FakeCheckoutSession(
        payment_status="unpaid",
        metadata={"purpose": "tip", "registration_pk": str(reg.pk)},
    )
    monkeypatch.setattr(stripe.checkout.Session, "retrieve", lambda session_id: session)
    client = Client()
    client.force_login(reg.user)

    response = client.get(reverse("public:tip_return"), {"session_id": "cs_tip0001"})

    assert response.status_code == 200
    assert "public/tip_cancelled.html" in [t.name for t in response.templates]
    assert Tip.objects.count() == 0


def test_tip_return_paid_session_records_tip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A paid tip session records one PAID Tip and renders the thanks page."""
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    session = _FakeCheckoutSession(
        payment_status="paid",
        payment_intent="pi_tip",
        metadata={
            "purpose": "tip",
            "registration_pk": str(reg.pk),
            "amount_chf": "10",
            "message": "Cheers!",
        },
    )
    monkeypatch.setattr(stripe.checkout.Session, "retrieve", lambda session_id: session)
    client = Client()
    client.force_login(reg.user)

    response = client.get(reverse("public:tip_return"), {"session_id": "cs_tip0001"})

    assert response.status_code == 200
    assert "public/tip_thanks.html" in [t.name for t in response.templates]
    assert Tip.objects.count() == 1
    tip = Tip.objects.get()
    assert tip.status == Tip.Status.PAID
    assert tip.amount_chf == 10
    assert tip.message == "Cheers!"
    assert tip.stripe_payment_intent_id == "pi_tip"
    # The deposit flow must be untouched by a tip completion.
    assert Payment.objects.count() == 0


def test_tip_return_mismatched_registration_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A session whose metadata points at a different registration is rejected."""
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    other_pk = reg.pk + 1
    session = _FakeCheckoutSession(
        payment_status="paid",
        metadata={
            "purpose": "tip",
            "registration_pk": str(other_pk),
            "amount_chf": "10",
        },
    )
    monkeypatch.setattr(stripe.checkout.Session, "retrieve", lambda session_id: session)
    client = Client()
    client.force_login(reg.user)

    response = client.get(reverse("public:tip_return"), {"session_id": "cs_tip0001"})

    assert response.status_code == 200
    assert "public/tip_cancelled.html" in [t.name for t in response.templates]
    assert Tip.objects.count() == 0


def test_tip_return_non_numeric_amount_metadata_shows_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-numeric amount_chf metadata renders the cancelled page gracefully
    instead of a user-facing 500 (ValueError from int())."""
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    session = _FakeCheckoutSession(
        payment_status="paid",
        payment_intent="pi_bad",
        metadata={
            "purpose": "tip",
            "registration_pk": str(reg.pk),
            "amount_chf": "not-a-number",
        },
    )
    monkeypatch.setattr(stripe.checkout.Session, "retrieve", lambda session_id: session)
    client = Client()
    client.force_login(reg.user)

    response = client.get(reverse("public:tip_return"), {"session_id": "cs_tip0001"})

    assert response.status_code == 200
    assert "public/tip_cancelled.html" in [t.name for t in response.templates]
    assert Tip.objects.count() == 0


@pytest.mark.parametrize("bad_amount", ["0", "-1"])
def test_tip_return_non_positive_amount_metadata_shows_cancelled(
    monkeypatch: pytest.MonkeyPatch,
    bad_amount: str,
) -> None:
    """A zero or negative amount_chf is rejected by the parser rather than
    reaching record_tip_paid, where the Postgres CHECK constraint on
    PositiveIntegerField would surface as a misdiagnosed IntegrityError."""
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    session = _FakeCheckoutSession(
        payment_status="paid",
        payment_intent="pi_bad",
        metadata={
            "purpose": "tip",
            "registration_pk": str(reg.pk),
            "amount_chf": bad_amount,
        },
    )
    monkeypatch.setattr(stripe.checkout.Session, "retrieve", lambda session_id: session)
    client = Client()
    client.force_login(reg.user)

    response = client.get(reverse("public:tip_return"), {"session_id": "cs_tip0001"})

    assert response.status_code == 200
    assert "public/tip_cancelled.html" in [t.name for t in response.templates]
    assert Tip.objects.count() == 0


def test_tip_return_missing_amount_metadata_key_shows_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tip session whose metadata has no 'amount_chf' key at all (rather
    than a non-numeric value) also renders the cancelled page gracefully."""
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    session = _FakeCheckoutSession(
        payment_status="paid",
        payment_intent="pi_noamt",
        metadata={"purpose": "tip", "registration_pk": str(reg.pk)},
    )
    monkeypatch.setattr(stripe.checkout.Session, "retrieve", lambda session_id: session)
    client = Client()
    client.force_login(reg.user)

    response = client.get(reverse("public:tip_return"), {"session_id": "cs_tip0001"})

    assert response.status_code == 200
    assert "public/tip_cancelled.html" in [t.name for t in response.templates]
    assert Tip.objects.count() == 0


def test_tip_return_deposit_session_replayed_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deposit Checkout session (no 'purpose' metadata key) replayed at the
    tip return URL is rejected — it must not be recorded as a Tip."""
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    session = _FakeCheckoutSession(
        payment_status="paid",
        payment_intent="pi_dep",
        # No "purpose" key at all — exactly what create_checkout_session sends.
        metadata={"registration_pk": str(reg.pk)},
    )
    monkeypatch.setattr(stripe.checkout.Session, "retrieve", lambda session_id: session)
    client = Client()
    client.force_login(reg.user)

    response = client.get(reverse("public:tip_return"), {"session_id": "cs_dep0001"})

    assert response.status_code == 200
    assert "public/tip_cancelled.html" in [t.name for t in response.templates]
    assert Tip.objects.count() == 0


def test_tip_return_missing_session_id_shows_cancelled() -> None:
    """No ?session_id= at all renders the cancelled page (no Stripe call)."""
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    client = Client()
    client.force_login(reg.user)

    response = client.get(reverse("public:tip_return"))

    assert response.status_code == 200
    assert "public/tip_cancelled.html" in [t.name for t in response.templates]


def test_tip_cancelled_renders() -> None:
    """tip_cancelled renders the friendly cancel page."""
    response = Client().get(reverse("public:tip_cancelled"))
    assert response.status_code == 200
    assert "public/tip_cancelled.html" in [t.name for t in response.templates]


# ---------------------------------------------------------------------------
# Tip panel mounted on the confirmed-match page (VERB-112)
# ---------------------------------------------------------------------------

_TIP_PANEL_MARKER = b'id="tip-panel"'
_TIP_REFUND_DISCLAIMER = b"your contribution will be refunded"
# The panel's <details> holding the free-amount input and the note. Matched
# exactly (not by index) because base.html renders other <details> elements.
_TIP_DISCLOSURE_CLOSED = b'<details class="tip-more" >'
_TIP_DISCLOSURE_OPEN = b'<details class="tip-more" open>'


def _confirmed_match(fee_chf: int = 0) -> tuple[Match, Registration]:
    """Return an ACCEPTED match and the ambassador registration viewing it.

    ``fee_chf`` sets the *viewer's* tier — 0 (the default) is the free tier
    the tip panel is offered to.
    """
    ambassador_reg = RegistrationFactory.create(
        role=Registration.Role.AMBASSADOR,
        prior_pass=Registration.PriorPass.SEASONAL,
        status=Registration.Status.VERIFIED,
        phone="+41790009999",
        fee_chf=fee_chf,
    )
    referee_reg = RegistrationFactory.create(
        referee=True,
        status=Registration.Status.VERIFIED,
        phone="+41790008888",
    )
    match = MatchFactory.create(
        accepted=True,
        ambassador_registration=ambassador_reg,
        referee_registration=referee_reg,
    )
    return match, ambassador_reg


def test_match_confirmed_tip_disclosure_starts_closed() -> None:
    """On an unbound form the low-traffic controls stay tucked away.

    The counterpart of the bound-form case: nothing is wrong yet, so the amount
    input and the note sit behind the disclosure and the panel stays an aside.
    """
    match, viewer = _confirmed_match()

    content = Client().get(_make_match_url(match, viewer)).content

    assert _TIP_DISCLOSURE_CLOSED in content
    assert _TIP_DISCLOSURE_OPEN not in content


def test_match_confirmed_shows_tip_panel_for_free_tier() -> None:
    """A confirmed match shows the tip panel to a free-tier registrant."""
    match, viewer = _confirmed_match()

    response = Client().get(_make_match_url(match, viewer))

    assert _TIP_PANEL_MARKER in response.content
    assert reverse("public:tip_start").encode() in response.content


def test_tip_panel_presets_load_from_a_same_origin_file() -> None:
    """The preset enhancement is a src script, not an inline nonce'd one.

    The panel is swapped in by htmx on the confirmed-match page, and htmx
    re-creates swapped script nodes without their CSP nonce — an inline script
    would be blocked in production. ``script-src 'self'`` covers a same-origin
    file at both mounts.
    """
    match, viewer = _confirmed_match()

    content = Client().get(_make_match_url(match, viewer)).content

    assert b"js/tip-panel.js" in content
    assert b"tip-chip" in content


def test_match_confirmed_hides_tip_panel_for_paid_tier() -> None:
    """A paid-tier registrant is never asked for a tip — but still sees the reveal."""
    match, viewer = _confirmed_match(fee_chf=5)

    response = Client().get(_make_match_url(match, viewer))
    content = response.content

    assert _TIP_PANEL_MARKER not in content
    # Invariant 1: the contact reveal is unconditional, never gated on the panel.
    assert match.referee_registration.phone.encode() in content
    assert match.referee_registration.user.email.encode() in content


def test_match_confirmed_hides_tip_panel_after_paid_tip() -> None:
    """Don't ask twice: a registrant with a PAID tip sees no panel."""
    match, viewer = _confirmed_match()
    TipFactory.create(registration=viewer, status=Tip.Status.PAID)

    response = Client().get(_make_match_url(match, viewer))

    assert _TIP_PANEL_MARKER not in response.content


def test_match_confirmed_shows_tip_panel_after_refunded_tip() -> None:
    """A REFUNDED tip does not count as paid, so the ask returns."""
    match, viewer = _confirmed_match()
    TipFactory.create(registration=viewer, status=Tip.Status.REFUNDED)

    response = Client().get(_make_match_url(match, viewer))

    assert _TIP_PANEL_MARKER in response.content


def test_match_confirmed_ignores_another_registrations_tip() -> None:
    """A tip paid by someone else does not suppress this viewer's panel."""
    match, viewer = _confirmed_match()
    TipFactory.create(status=Tip.Status.PAID)

    response = Client().get(_make_match_url(match, viewer))

    assert _TIP_PANEL_MARKER in response.content


def test_match_proposed_has_no_tip_panel() -> None:
    """The ask is mounted on the confirmed view only, never before it."""
    match = MatchFactory.create()

    response = Client().get(_make_match_url(match, match.ambassador_registration))

    assert _TIP_PANEL_MARKER not in response.content


def test_match_expired_has_no_tip_panel() -> None:
    """A terminal non-success view carries no tip ask either."""
    match = MatchFactory.create(status=Match.Status.EXPIRED)

    response = Client().get(_make_match_url(match, match.ambassador_registration))

    assert _TIP_PANEL_MARKER not in response.content


def test_match_confirmed_tip_panel_follows_the_contact_reveal() -> None:
    """The panel sits below the contact card, so the reveal stays primary."""
    match, viewer = _confirmed_match()

    content = Client().get(_make_match_url(match, viewer)).content

    assert content.index(b'class="contact-card"') < content.index(_TIP_PANEL_MARKER)
    assert content.index(b'id="next-steps"') < content.index(_TIP_PANEL_MARKER)


def test_match_confirmed_tip_panel_makes_no_refund_promise() -> None:
    """The registration-time refund disclaimer must not follow the panel here.

    It promises a refund if no match is found; at this mount one already has
    been, so rendering it would be a promise the flow cannot keep.
    """
    match, viewer = _confirmed_match()

    content = Client().get(_make_match_url(match, viewer)).content

    assert _TIP_PANEL_MARKER in content
    assert _TIP_REFUND_DISCLAIMER not in content


def test_match_confirmed_tip_panel_posts_the_match_origin() -> None:
    """The panel carries return_to=match and drops the "No thanks" skip link."""
    match, viewer = _confirmed_match()

    content = Client().get(_make_match_url(match, viewer)).content

    assert b'name="return_to" value="match"' in content
    assert b"No thanks" not in content


def test_match_htmx_second_accept_returns_the_tip_panel() -> None:
    """The panel is present in the HTMX-swapped confirmed partial, not just the page."""
    ambassador_reg = RegistrationFactory.create(
        role=Registration.Role.AMBASSADOR,
        prior_pass=Registration.PriorPass.SEASONAL,
        status=Registration.Status.VERIFIED,
    )
    referee_reg = RegistrationFactory.create(
        referee=True, status=Registration.Status.VERIFIED
    )
    match = MatchFactory.create(
        ambassador_registration=ambassador_reg,
        referee_registration=referee_reg,
    )
    with TestCase.captureOnCommitCallbacks(execute=False):
        accept_match(match, ambassador_reg)

    token = make_match_access_token(match.pk, referee_reg.pk)
    with TestCase.captureOnCommitCallbacks(execute=True):
        response = Client().post(
            reverse("public:match_accept", args=[token]),
            headers={"hx-request": "true"},
        )

    assert _TIP_PANEL_MARKER in response.content


def test_tip_start_from_match_returns_to_the_match_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """return_to=match points Stripe's cancel_url at the match page."""
    calls: list[dict] = []
    monkeypatch.setattr(
        stripe.checkout.Session,
        "create",
        lambda **kw: (
            calls.append(kw)
            or _FakeCheckoutSession(url="https://checkout.stripe.com/pay/cs_tip0002")
        ),
    )
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    client = Client()
    client.force_login(reg.user)

    response = client.post(
        reverse("public:tip_start"), {"amount_chf": 5, "return_to": "match"}
    )

    assert response.status_code == 302
    assert calls[0]["cancel_url"].endswith(reverse("accounts:match"))
    # The success target is unchanged — the tip flow still records the payment.
    assert reverse("public:tip_return") in calls[0]["success_url"]


def test_tip_start_unknown_origin_falls_back_to_the_cancelled_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unrecognised return_to is discarded, not honoured as a redirect target."""
    calls: list[dict] = []
    monkeypatch.setattr(
        stripe.checkout.Session,
        "create",
        lambda **kw: calls.append(kw) or _FakeCheckoutSession(),
    )
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    client = Client()
    client.force_login(reg.user)

    client.post(
        reverse("public:tip_start"),
        {"amount_chf": 5, "return_to": "https://evil.example.com/"},
    )

    assert calls[0]["cancel_url"].endswith(reverse("public:tip_cancelled"))


def test_tip_start_invalid_amount_from_match_keeps_the_match_framing() -> None:
    """A bounced submission keeps the no-refund copy and the way back."""
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    client = Client()
    client.force_login(reg.user)

    response = client.post(
        reverse("public:tip_start"), {"amount_chf": 5000, "return_to": "match"}
    )
    content = response.content

    assert response.status_code == 200
    assert _TIP_REFUND_DISCLAIMER not in content
    assert b'name="return_to" value="match"' in content
    assert reverse("accounts:match").encode() in content
    # The amount input lives in a <details>; a bound form must force it open so
    # the error on it is never rendered inside a collapsed panel.
    assert _TIP_DISCLOSURE_OPEN in content


def test_tip_page_keeps_the_skip_link() -> None:
    """The standalone page still offers "No thanks" — the link is mount-supplied."""
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    client = Client()
    client.force_login(reg.user)

    content = client.get(reverse("public:tip_page")).content

    assert b"No thanks" in content
    assert b'name="return_to"' not in content


# ---------------------------------------------------------------------------
# TIPS_ENABLED kill switch (SKI-169)
# ---------------------------------------------------------------------------


@override_settings(TIPS_ENABLED=False)
def test_tips_disabled_hides_the_panel_but_not_the_contact_reveal() -> None:
    """The switch withdraws the ask; Invariant 1's reveal is untouched by it.

    The reveal is the product's core guarantee and is unconditional on an
    ACCEPTED match. Coupling it to an unrelated billing flag would be a
    regression the panel assertion alone would not catch.
    """
    match, viewer = _confirmed_match()

    response = Client().get(_make_match_url(match, viewer))
    content = response.content

    assert response.status_code == 200
    assert _TIP_PANEL_MARKER not in content
    assert match.referee_registration.phone.encode() in content
    assert match.referee_registration.user.email.encode() in content


@override_settings(TIPS_ENABLED=False)
def test_tips_disabled_hides_the_panel_in_the_htmx_partial() -> None:
    """The swapped confirmed partial honours the switch, not just the full page.

    The panel reaches the reader by two routes; gating only the page would
    leave the htmx second-accept swap still asking.
    """
    ambassador_reg = RegistrationFactory.create(
        role=Registration.Role.AMBASSADOR,
        prior_pass=Registration.PriorPass.SEASONAL,
        status=Registration.Status.VERIFIED,
    )
    referee_reg = RegistrationFactory.create(
        referee=True, status=Registration.Status.VERIFIED
    )
    match = MatchFactory.create(
        ambassador_registration=ambassador_reg,
        referee_registration=referee_reg,
    )
    with TestCase.captureOnCommitCallbacks(execute=False):
        accept_match(match, ambassador_reg)

    token = make_match_access_token(match.pk, referee_reg.pk)
    with TestCase.captureOnCommitCallbacks(execute=True):
        response = Client().post(
            reverse("public:match_accept", args=[token]),
            headers={"hx-request": "true"},
        )

    assert response.status_code == 200
    assert _TIP_PANEL_MARKER not in response.content


@override_settings(TIPS_ENABLED=False)
def test_tips_disabled_404s_tip_page_for_a_free_tier_registrant() -> None:
    """The standalone page closes to the audience that would otherwise see it."""
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    client = Client()
    client.force_login(reg.user)

    response = client.get(reverse("public:tip_page"))

    assert response.status_code == 404


@override_settings(TIPS_ENABLED=False)
def test_tips_disabled_404s_tip_start_before_reaching_stripe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A POST straight to tip_start 404s, and no Checkout session is created.

    The switch exists because Stripe is unavailable, so the point is not only
    the status code — it is that the view never calls out at all.
    """
    calls: list[dict] = []
    monkeypatch.setattr(
        stripe.checkout.Session,
        "create",
        lambda **kw: calls.append(kw) or _FakeCheckoutSession(),
    )
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    client = Client()
    client.force_login(reg.user)

    response = client.post(reverse("public:tip_start"), {"amount_chf": 5})

    assert response.status_code == 404
    assert calls == []


@override_settings(TIPS_ENABLED=False)
def test_tips_disabled_still_records_a_tip_paid_in_flight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stripe's return path stays open when the switch is off.

    Someone can be mid-Checkout when the flag flips. Their money has already
    moved, so gating tip_return would strand a paid Stripe session with no
    ``Tip`` row here. The switch turns off the ask, never the recording.
    """
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    session = _FakeCheckoutSession(
        payment_status="paid",
        payment_intent="pi_tip_inflight",
        metadata={
            "purpose": "tip",
            "registration_pk": str(reg.pk),
            "amount_chf": "10",
            "message": "",
        },
    )
    monkeypatch.setattr(stripe.checkout.Session, "retrieve", lambda session_id: session)
    client = Client()
    client.force_login(reg.user)

    response = client.get(reverse("public:tip_return"), {"session_id": "cs_tip0009"})

    assert response.status_code == 200
    assert "public/tip_thanks.html" in [t.name for t in response.templates]
    assert Tip.objects.count() == 1
    assert Tip.objects.get().status == Tip.Status.PAID


@override_settings(TIPS_ENABLED=False)
def test_tips_disabled_keeps_the_cancelled_page_reachable() -> None:
    """Stripe's cancel_url target stays served, so an abandon lands somewhere."""
    response = Client().get(reverse("public:tip_cancelled"))

    assert response.status_code == 200


def _charge_refunded_event(payment_intent: str, *, refunded: bool = True) -> dict:
    """Build a charge.refunded event payload for the webhook tests.

    Carries no ``refunds`` key, matching what Stripe actually delivers: the
    list is absent from the webhook payload and from a plain Charge retrieve
    alike, so the refund id has to be looked up (SKI-166). A fixture that
    included one would model a response Stripe never sends.
    """
    return {
        "type": "charge.refunded",
        "data": {"object": {"payment_intent": payment_intent, "refunded": refunded}},
    }


def _stub_refund_list(
    monkeypatch: pytest.MonkeyPatch, refund_id: str = "re_test0001"
) -> None:
    """Stub ``stripe.Refund.list`` to return one refund with ``refund_id``."""

    class _Listing:
        data = [type("R", (), {"id": refund_id})()]

    monkeypatch.setattr(stripe.Refund, "list", lambda **kwargs: _Listing())


def _post_webhook(event: dict, monkeypatch: pytest.MonkeyPatch) -> object:
    """POST ``event`` to the webhook with signature verification stubbed out."""
    monkeypatch.setattr(stripe.Webhook, "construct_event", lambda *a, **kw: event)
    return Client().post(
        reverse("stripe_webhook"),
        data=b"{}",
        content_type="application/json",
        headers={"stripe-signature": "sig"},
    )


def test_webhook_charge_refunded_reconciles_a_tip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dashboard refund marks the Tip REFUNDED and records the refund id."""
    tip = TipFactory.create(
        status=Tip.Status.PAID, stripe_payment_intent_id="pi_refund01"
    )

    _stub_refund_list(monkeypatch)
    response = _post_webhook(_charge_refunded_event("pi_refund01"), monkeypatch)

    assert response.status_code == 200
    tip.refresh_from_db()
    assert tip.status == Tip.Status.REFUNDED
    assert tip.stripe_refund_id == "re_test0001"


def test_webhook_charge_refunded_reconciles_a_payment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deposit side reconciles too, recording STAFF_REFUND as the reason."""
    payment = PaymentFactory.create(
        status=Payment.Status.HELD, stripe_payment_intent_id="pi_refund02"
    )

    _stub_refund_list(monkeypatch)
    response = _post_webhook(_charge_refunded_event("pi_refund02"), monkeypatch)

    assert response.status_code == 200
    payment.refresh_from_db()
    assert payment.status == Payment.Status.REFUNDED
    assert payment.reason == Payment.Reason.STAFF_REFUND
    assert payment.stripe_refund_id == "re_test0001"


def test_webhook_charge_refunded_records_the_looked_up_refund_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The refund id comes from a lookup, not from the event payload.

    Stripe omits ``charge.refunds`` from the webhook, so a handler that read it
    off the event stored nothing — the audit trail lost the one identifier it
    exists to hold (SKI-166).
    """
    tip = TipFactory.create(
        status=Tip.Status.PAID, stripe_payment_intent_id="pi_refund05"
    )
    _stub_refund_list(monkeypatch, refund_id="re_looked_up")

    _post_webhook(_charge_refunded_event("pi_refund05"), monkeypatch)

    tip.refresh_from_db()
    assert tip.stripe_refund_id == "re_looked_up"


def test_webhook_charge_refunded_survives_a_failed_refund_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed id lookup still reconciles the status, with an empty id.

    The transition matters more than the identifier, and a webhook handler
    must not raise.
    """
    tip = TipFactory.create(
        status=Tip.Status.PAID, stripe_payment_intent_id="pi_refund06"
    )

    def _boom(**kwargs: object) -> None:
        raise stripe.error.StripeError("unavailable")

    monkeypatch.setattr(stripe.Refund, "list", _boom)

    response = _post_webhook(_charge_refunded_event("pi_refund06"), monkeypatch)

    assert response.status_code == 200
    tip.refresh_from_db()
    assert tip.status == Tip.Status.REFUNDED
    assert tip.stripe_refund_id == ""


def test_webhook_charge_refunded_is_idempotent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A redelivered refund event does not transition an already-refunded row."""
    tip = TipFactory.create(
        status=Tip.Status.PAID, stripe_payment_intent_id="pi_refund03"
    )
    event = _charge_refunded_event("pi_refund03")

    _post_webhook(event, monkeypatch)
    tip.refresh_from_db()
    first_updated = tip.updated_at

    _post_webhook(event, monkeypatch)
    tip.refresh_from_db()

    assert tip.status == Tip.Status.REFUNDED
    assert tip.updated_at == first_updated


def test_webhook_partial_refund_is_left_unreconciled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A partial refund must not mark the row REFUNDED.

    Neither model can represent a partial, so recording one would overstate
    what happened; it is logged for a human instead (SKI-164).
    """
    tip = TipFactory.create(
        status=Tip.Status.PAID, stripe_payment_intent_id="pi_refund04"
    )

    response = _post_webhook(
        _charge_refunded_event("pi_refund04", refunded=False), monkeypatch
    )

    assert response.status_code == 200
    tip.refresh_from_db()
    assert tip.status == Tip.Status.PAID


def test_webhook_charge_refunded_for_unknown_intent_returns_200(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unmatched payment intent is logged and ignored, never a 500.

    The webhook has to return 200 or Stripe retries the event indefinitely.
    """
    response = _post_webhook(_charge_refunded_event("pi_nothing_here"), monkeypatch)

    assert response.status_code == 200


def test_stripe_webhook_tip_purpose_creates_tip_not_payment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A checkout.session.completed event with metadata.purpose=tip creates a
    Tip, not a Payment."""
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    fake_event = {
        "type": "checkout.session.completed",
        "data": {
            "object": _FakeCheckoutSession(
                payment_status="paid",
                payment_intent="pi_tip_wh",
                metadata={
                    "purpose": "tip",
                    "registration_pk": str(reg.pk),
                    "amount_chf": "20",
                    "message": "",
                },
            )
        },
    }
    monkeypatch.setattr(stripe.Webhook, "construct_event", lambda *a, **kw: fake_event)

    response = Client().post(
        reverse("stripe_webhook"),
        data=b"{}",
        content_type="application/json",
        headers={"stripe-signature": "sig"},
    )

    assert response.status_code == 200
    assert Tip.objects.count() == 1
    tip = Tip.objects.get()
    assert tip.amount_chf == 20
    assert tip.stripe_payment_intent_id == "pi_tip_wh"
    # Regression guard: the tip branch must not touch the deposit flow.
    assert Payment.objects.count() == 0


def test_stripe_webhook_tip_purpose_non_numeric_amount_returns_200_no_tip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-numeric amount_chf metadata on a tip session is logged and
    returns 200 (the always-200 webhook contract), creating no Tip."""
    reg = RegistrationFactory.create(status=Registration.Status.VERIFIED, fee_chf=0)
    fake_event = {
        "type": "checkout.session.completed",
        "data": {
            "object": _FakeCheckoutSession(
                payment_status="paid",
                payment_intent="pi_tip_bad",
                metadata={
                    "purpose": "tip",
                    "registration_pk": str(reg.pk),
                    "amount_chf": "not-a-number",
                },
            )
        },
    }
    monkeypatch.setattr(stripe.Webhook, "construct_event", lambda *a, **kw: fake_event)

    response = Client().post(
        reverse("stripe_webhook"),
        data=b"{}",
        content_type="application/json",
        headers={"stripe-signature": "sig"},
    )

    assert response.status_code == 200
    assert Tip.objects.count() == 0
    assert Payment.objects.count() == 0


def test_stripe_webhook_without_purpose_still_drives_deposit_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A completed event with no 'purpose' metadata key (every existing
    deposit session) still finalises the deposit flow unchanged — the
    regression guard for webhook coexistence."""
    reg = RegistrationFactory.create(status=Registration.Status.UNVERIFIED, fee_chf=5)
    fake_event = {
        "type": "checkout.session.completed",
        "data": {
            "object": _FakeCheckoutSession(
                payment_status="paid",
                payment_intent="pi_dep_wh",
                metadata={"registration_pk": str(reg.pk)},
            )
        },
    }
    monkeypatch.setattr(stripe.Webhook, "construct_event", lambda *a, **kw: fake_event)

    response = Client().post(
        reverse("stripe_webhook"),
        data=b"{}",
        content_type="application/json",
        headers={"stripe-signature": "sig"},
    )

    assert response.status_code == 200
    reg.refresh_from_db()
    assert reg.status == Registration.Status.VERIFIED
    assert Payment.objects.count() == 1
    payment = Payment.objects.get()
    assert payment.stripe_payment_intent_id == "pi_dep_wh"


# ---------------------------------------------------------------------------
# Standalone live queue visualisation page — unmounted (VERB-145)
# ---------------------------------------------------------------------------


def test_queue_snapshot_page_renders_labels_and_counts() -> None:
    """The standalone queue page renders both columns with the right counts.

    Asserts English source strings only — the tox/CI test env compiles no
    message catalogues, so translated (French) strings never appear.
    """
    # One extra waiting ambassador on top of the matched pair.
    RegistrationFactory.create(status=Registration.Status.VERIFIED)
    MatchFactory.create()  # PROPOSED — one matched ambassador + one matched referee

    response = Client().get(reverse("public:queue_snapshot"))

    assert response.status_code == 200
    content = response.content.decode()
    assert "Ambassadors" in content
    assert "Referees" in content
    assert "Matched" in content
    # Accessible labels on the three pictographs (no visible numeric legend).
    assert "1 ambassador waiting" in content
    # The matched zone reports matched *people* (2 x the single match), not matches.
    assert "2 people matched" in content
    # The referee side is empty while matching is open and ambassadors are
    # queued — so it shows the instant-match message (the common live case).
    assert "Instant match" in content
    assert "Next referee will be matched immediately on registration" in content

    queue = response.context["queue"]
    assert queue["ambassadors"] == {
        "count": 1,
        "glyphs": [0],
        "truncated": False,
        "you_glyph": None,
    }
    assert queue["referees"] == {
        "count": 0,
        "glyphs": [],
        "truncated": False,
        "you_glyph": None,
    }
    assert queue["matches"] == {
        "count": 1,
        "people": 2,
        "glyphs": [0],
        "truncated": False,
        "you_glyph": None,
    }
    assert Tip.objects.count() == 0


@override_settings(MATCHING_OPENS_AT="2099-10-01T00:00:00+00:00")
def test_queue_snapshot_page_shows_open_date_before_matching_opens() -> None:
    """Before matching opens, the page shows the date subheader and a countdown.

    The matched centre zone cannot hold pairs yet (the open-date gate blocks
    proposals), so it renders the "Matching begins in … days" countdown instead.
    """
    response = Client().get(reverse("public:queue_snapshot"))

    assert response.status_code == 200
    content = response.content.decode()
    assert response.context["queue"]["is_open"] is False
    assert "Matching begins on 1st October 2099." in content
    assert "Matching begins in" in content
    # Pre-open, an empty side falls back to the plain empty-state label — it must
    # not claim an instant match (matching has not begun).
    assert "No ambassadors waiting" in content
    assert "Instant match" not in content


# ---------------------------------------------------------------------------
# Homepage link to the standalone tip page
# ---------------------------------------------------------------------------


def test_home_links_donations_for_free_tier_registrant() -> None:
    """A signed-in free-tier registrant sees the donations footnote as a link."""
    registration = RegistrationFactory.create(fee_chf=0)
    client = Client()
    client.force_login(registration.user)
    response = client.get(reverse("public:home"))
    tip_href = f'href="{reverse("public:tip_page")}?disclaimer=0"'
    assert tip_href in response.content.decode()


def test_home_does_not_link_donations_when_signed_out() -> None:
    """Signed-out visitors see the footnote as plain text, not a link."""
    response = Client().get(reverse("public:home"))
    content = response.content.decode()
    assert "Voluntary donations welcome" in content
    assert f'href="{reverse("public:tip_page")}' not in content
