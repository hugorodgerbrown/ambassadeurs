# Tests for matching admin classes and actions.

import pytest
from django.contrib.auth.models import User
from django.http import HttpResponse
from django.test import Client
from django.urls import reverse

from matching.models import Match, Registration
from tests.accounts.factories import UserFactory
from tests.matching.factories import MatchFactory, RegistrationFactory

pytestmark = pytest.mark.django_db


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def make_staff_user() -> User:
    """Create and return a superuser for admin access in tests."""
    user = UserFactory.create(
        username="staff_admin",
        is_staff=True,
        is_superuser=True,
    )
    user.set_password("password")
    user.save()
    return user


# ---------------------------------------------------------------------------
# Changelist smoke tests
# ---------------------------------------------------------------------------


def test_registration_changelist_returns_200(client: Client) -> None:
    """GET the Registration changelist as a staff user returns HTTP 200."""
    RegistrationFactory.create()
    staff = make_staff_user()
    client.force_login(staff)
    url = reverse("admin:matching_registration_changelist")
    response = client.get(url)
    assert response.status_code == 200


def test_registration_changelist_links_to_view_as(client: Client) -> None:
    """Each Registration row carries a link that starts impersonating its user."""
    registration = RegistrationFactory.create()
    client.force_login(make_staff_user())
    response = client.get(reverse("admin:matching_registration_changelist"))
    url = reverse("admin:matching_registration_view_as", args=[registration.pk])
    assert f'href="{url}"' in response.content.decode()


def test_view_as_redirects_superuser_to_the_public_handoff(client: Client) -> None:
    """The admin "View as" view redirects to the signed public hand-off."""
    registration = RegistrationFactory.create()
    client.force_login(make_staff_user())
    url = reverse("admin:matching_registration_view_as", args=[registration.pk])
    response = client.get(url)
    assert response.status_code == 302
    assert response["Location"].startswith("/impersonate/handoff/")


def test_view_as_is_forbidden_to_non_superuser_staff(client: Client) -> None:
    """Plain staff cannot mint a hand-off token."""
    registration = RegistrationFactory.create()
    client.force_login(UserFactory.create(is_staff=True))
    url = reverse("admin:matching_registration_view_as", args=[registration.pk])
    assert client.get(url).status_code == 403


def test_match_changelist_returns_200(client: Client) -> None:
    """GET the Match changelist as a staff user returns HTTP 200."""
    MatchFactory.create()
    staff = make_staff_user()
    client.force_login(staff)
    url = reverse("admin:matching_match_changelist")
    response = client.get(url)
    assert response.status_code == 200


# ---------------------------------------------------------------------------
# export_abandoned_as_csv action
# ---------------------------------------------------------------------------


def _post_action(client: Client, pks: list[int]) -> HttpResponse:
    """POST the export_cancelled_as_csv action for the given Match PKs."""
    url = reverse("admin:matching_match_changelist")
    return client.post(
        url,
        {
            "action": "export_cancelled_as_csv",
            "_selected_action": [str(pk) for pk in pks],
        },
    )


def test_csv_export_returns_200_and_correct_content_type(client: Client) -> None:
    """The export action returns 200 with a text/csv content type."""
    match = MatchFactory.create(cancelled=True)
    staff = make_staff_user()
    client.force_login(staff)
    response = _post_action(client, [match.pk])
    assert response.status_code == 200
    assert response["Content-Type"].startswith("text/csv")


def test_csv_export_header_row_present(client: Client) -> None:
    """The CSV always contains the expected header row."""
    match = MatchFactory.create(cancelled=True)
    staff = make_staff_user()
    client.force_login(staff)
    response = _post_action(client, [match.pk])
    content = response.content.decode()
    assert "match_id" in content
    assert "ambassador_email" in content
    assert "referee_email" in content


def test_csv_export_contains_cancelled_match(client: Client) -> None:
    """The CSV body includes a row for each CANCELLED match selected."""
    match = MatchFactory.create(cancelled=True)
    staff = make_staff_user()
    client.force_login(staff)
    response = _post_action(client, [match.pk])
    content = response.content.decode()
    # Primary key and both emails must appear in the CSV body.
    assert str(match.pk) in content
    assert match.ambassador_registration.user.email in content
    assert match.referee_registration.user.email in content


def test_csv_export_excludes_non_cancelled_matches(client: Client) -> None:
    """The CSV body must not include matches that are not CANCELLED."""
    cancelled = MatchFactory.create(cancelled=True)
    proposed = MatchFactory.create()
    staff = make_staff_user()
    client.force_login(staff)
    response = _post_action(client, [cancelled.pk, proposed.pk])
    content = response.content.decode()
    # The proposed match's ambassador email must not appear.
    proposed_email = proposed.ambassador_registration.user.email
    cancelled_email = cancelled.ambassador_registration.user.email
    assert cancelled_email in content
    # Factories create distinct users, so these emails differ.
    assert proposed_email != cancelled_email
    assert proposed_email not in content


def test_csv_export_empty_when_no_cancelled_selected(client: Client) -> None:
    """Selecting only non-CANCELLED matches produces a header-only CSV."""
    match = MatchFactory.create()  # PROPOSED by default
    staff = make_staff_user()
    client.force_login(staff)
    response = _post_action(client, [match.pk])
    assert response.status_code == 200
    assert response["Content-Type"].startswith("text/csv")
    lines = [line for line in response.content.decode().splitlines() if line.strip()]
    # Only the header row; no data rows.
    assert len(lines) == 1
    assert "match_id" in lines[0]


# ---------------------------------------------------------------------------
# Queue position
# ---------------------------------------------------------------------------


def test_registration_changelist_shows_queue_position(client: Client) -> None:
    """A search for one name still shows that person's place in the whole queue."""
    RegistrationFactory.create(priority=1)
    subject = RegistrationFactory.create(user__first_name="Zélie")
    client.force_login(make_staff_user())

    response = client.get(
        reverse("admin:matching_registration_changelist"), {"q": "Zélie"}
    )

    assert '<td class="field-queue_position">#2</td>' in response.content.decode()
    assert response.context["cl"].result_count == 1
    assert response.context["cl"].result_list[0] == subject


def test_registration_changelist_sorts_on_queue_position(client: Client) -> None:
    """The Queue column is sortable, front of the queue first."""
    back = RegistrationFactory.create()
    front = RegistrationFactory.create(priority=5)
    client.force_login(make_staff_user())
    changelist = reverse("admin:matching_registration_changelist")
    response = client.get(changelist)
    column = response.context["cl"].list_display.index("queue_position")

    response = client.get(changelist, {"o": str(column)})

    assert list(response.context["cl"].result_list) == [front, back]


def test_registration_change_form_states_queue_position(client: Client) -> None:
    """The change form spells the position out with the queue's size."""
    subject = RegistrationFactory.create()
    client.force_login(make_staff_user())

    response = client.get(
        reverse("admin:matching_registration_change", args=[subject.pk])
    )

    assert "Number 1 of 1 in the ambassador queue." in response.content.decode()


def test_registration_change_form_links_the_blocking_match(client: Client) -> None:
    """A matched participant's form links the match that keeps them out."""
    match = MatchFactory.create(status=Match.Status.PROPOSED)
    client.force_login(make_staff_user())

    response = client.get(
        reverse(
            "admin:matching_registration_change",
            args=[match.ambassador_registration.pk],
        )
    )

    content = response.content.decode()
    assert "Not in the queue: in a proposed match." in content
    assert reverse("admin:matching_match_change", args=[match.pk]) in content


def test_registration_add_form_has_no_queue_position(client: Client) -> None:
    """The add form renders without a queue place to compute."""
    client.force_login(make_staff_user())
    response = client.get(reverse("admin:matching_registration_add"))
    assert response.status_code == 200
    assert Registration.objects.count() == 0


# ---------------------------------------------------------------------------
# Pipeline report and stage filter (SKI-182)
# ---------------------------------------------------------------------------

_PIPELINE_URL = "admin:matching_registration_pipeline"


def test_pipeline_report_returns_200_with_counts(client: Client) -> None:
    """Staff see the report, its figures and a drill-down link per stage."""
    client.force_login(make_staff_user())
    MatchFactory.create(accepted=True)
    RegistrationFactory.create(paused=True)
    response = client.get(reverse(_PIPELINE_URL))
    assert response.status_code == 200
    report = response.context["report"]
    assert report["total"] == 3
    assert report["nodes"]
    assert b"pipeline_stage=PAUSED" in response.content
    assert b'class="pl-chart"' in response.content


def test_pipeline_report_empty_pool(client: Client) -> None:
    """With nobody registered the page says so instead of drawing."""
    client.force_login(make_staff_user())
    response = client.get(reverse(_PIPELINE_URL))
    assert response.status_code == 200
    assert response.context["report"]["nodes"] == []
    assert b"No registrations yet." in response.content


def test_pipeline_report_role_param_narrows_counts(client: Client) -> None:
    """``?role=REFEREE`` counts referees only; an unknown role shows both."""
    client.force_login(make_staff_user())
    RegistrationFactory.create()
    RegistrationFactory.create(referee=True)
    narrowed = client.get(reverse(_PIPELINE_URL), {"role": "REFEREE"})
    assert narrowed.context["report"]["total"] == 1
    assert narrowed.context["role"] == "REFEREE"
    both = client.get(reverse(_PIPELINE_URL), {"role": "nonsense"})
    assert both.context["report"]["total"] == 2


def test_pipeline_report_requires_staff(client: Client) -> None:
    """A signed-in non-staff user is sent to the admin login."""
    client.force_login(UserFactory.create())
    response = client.get(reverse(_PIPELINE_URL))
    assert response.status_code == 302


def test_pipeline_report_forbidden_without_view_permission(client: Client) -> None:
    """Staff without permission to view registrations get a 403."""
    client.force_login(UserFactory.create(is_staff=True))
    response = client.get(reverse(_PIPELINE_URL))
    assert response.status_code == 403


def test_registration_changelist_links_to_pipeline_report(client: Client) -> None:
    """The changelist's object tools link to the report."""
    client.force_login(make_staff_user())
    response = client.get(reverse("admin:matching_registration_changelist"))
    assert reverse(_PIPELINE_URL).encode() in response.content


@pytest.mark.parametrize(
    ("stage", "expected"),
    [
        (Registration.PipelineStage.MATCHED, {"matched_amb", "matched_ref"}),
        (Registration.PipelineStage.WAITING, {"waiting"}),
        (Registration.PipelineStage.PAUSED, {"paused"}),
    ],
)
def test_pipeline_stage_filter_narrows_changelist(
    client: Client, stage: str, expected: set[str]
) -> None:
    """The stage filter returns exactly the registrations in that stage."""
    client.force_login(make_staff_user())
    match = MatchFactory.create(accepted=True)
    named = {
        "matched_amb": match.ambassador_registration,
        "matched_ref": match.referee_registration,
        "waiting": RegistrationFactory.create(),
        "paused": RegistrationFactory.create(paused=True),
    }
    response = client.get(
        reverse("admin:matching_registration_changelist"), {"pipeline_stage": stage}
    )
    shown = {r.pk for r in response.context["cl"].result_list}
    assert shown == {named[key].pk for key in expected}


def test_pipeline_stage_filter_ignores_unknown_value(client: Client) -> None:
    """An unknown stage value leaves the changelist unfiltered."""
    client.force_login(make_staff_user())
    RegistrationFactory.create()
    RegistrationFactory.create(paused=True)
    response = client.get(
        reverse("admin:matching_registration_changelist"), {"pipeline_stage": "NOPE"}
    )
    assert response.status_code == 200
