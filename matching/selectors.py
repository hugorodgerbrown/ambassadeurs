# Read-only presentation/context selectors derived from match and
# registration state.
#
# These functions never mutate state — they only read Match/Registration rows
# and shape them into the dicts the templates consume. Kept separate from
# matching/services.py (the transition-services module, which owns state
# mutation and side-effect dispatch) so that a purely presentational change
# here can never be confused with a domain transition.
#
# status_pill_for and match_status_context (VERB-116) are shared by
# accounts.views.account_detail and public.views.register_done so both
# surfaces render the identical Match status component. match_status_context
# calls matching.services.queue_position, which stays in services.py as a
# query helper alongside the rest of the matching-engine logic.
#
# queue_snapshot_context (VERB-145) shapes matching.services.queue_snapshot
# into the two-column context templates/includes/_queue_snapshot.html reads;
# the aggregate counting logic itself stays in services.py (this module never
# runs its own queries).
#
# queue_you_for (SKI-174) locates the viewer within that picture — which section
# holds them and which glyph to draw in the highlight colour — so the account
# page's queue card shows a participant where they sit rather than only quoting
# an ordinal. It takes the queue position from its caller (match_status_context
# has already computed it for the same page) and reads services.matched_pair_index
# for a viewer who is matched rather than waiting.
#
# queue_standing is the staff-facing counterpart of match_status_context: the
# same queue place a participant reads on their account page, plus the size of
# their queue and, when they are not waiting, why not. The Registration admin
# and the MCP queue_position tool both read it, so staff can answer "where am I
# in the queue?" without impersonating the participant.
#
# pipeline_report_context (SKI-182) shapes matching.services.pipeline_counts
# into the staff pipeline report: the headline figures, a per-stage table, and
# the geometry of the flow (Sankey) diagram. The layout is computed here, in
# Python, so the admin template renders plain SVG with no JavaScript and the
# CSP needs no new source.

from __future__ import annotations

from datetime import datetime
from typing import Literal, TypedDict
from urllib.parse import urlencode

from django.contrib.auth.models import User
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext as _

from .models import Match, Registration
from .pricing_config import matching_opens_at
from .services import (
    PipelineCounts,
    matched_pair_index,
    queue_position,
    queue_snapshot,
)


class StatusPill(TypedDict):
    """The Match status heading pill: a translated label and a tone suffix."""

    label: str
    tone: str


class MatchStatusContext(TypedDict):
    """The full render context for the Match status card (VERB-116).

    Every key that ``templates/accounts/partials/match_status.html`` reads.
    """

    registration: Registration | None
    status_pill: StatusPill
    match_state: str
    partner_first_name: str
    partner_accepted: bool
    queue_position: int | None
    can_rejoin: bool
    can_cancel: bool


def status_pill_for(
    registration: Registration | None,
    match_state: str,
) -> StatusPill:
    """Return the ``{label, tone}`` for the Match status heading pill.

    ``tone`` is the ``.tag-status--<tone>`` suffix; ``label`` is translated.
    ``match_state`` is one of ``none``, ``proposed``, ``pending``, ``accepted``.

    Covers every Registration.Status plus the no-registration and active-match
    cases. VERIFIED with no active match → "Queued" (muted); UNVERIFIED,
    WITHDRAWN, SUSPENDED → muted. An active match overrides the pill regardless
    of Registration.Status.

    Shared by the account page (``accounts.views.account_detail``) and the
    registration-confirmation page (``public.views.register_done``) so both
    surfaces render the same ``.tag-status`` pill from the same mapping
    (VERB-116).
    """
    if registration is None:
        return {"label": _("Queued"), "tone": "muted"}

    # Active-match states override the registration-status pill.
    if match_state == "proposed":
        return {"label": _("Pending"), "tone": "wait"}
    if match_state == "pending":
        return {"label": _("Pending"), "tone": "wait"}
    if match_state == "accepted":
        return {"label": _("Accepted"), "tone": "done"}

    # No active match — derive from pool standing.
    pills: dict[str, tuple[str, str]] = {
        Registration.Status.UNVERIFIED: (_("Unverified"), "muted"),
        Registration.Status.VERIFIED: (_("Queued"), "muted"),
        Registration.Status.PAUSED: (_("Paused"), "muted"),
        Registration.Status.WITHDRAWN: (_("Withdrawn"), "muted"),
        Registration.Status.SUSPENDED: (_("Suspended"), "muted"),
    }
    label, tone = pills.get(
        Registration.Status(registration.status),
        (registration.get_status_display(), "muted"),
    )
    return {"label": str(label), "tone": tone}


def match_status_context(user: User) -> MatchStatusContext:
    """Build the full render context for the Match status card, for ``user``.

    Returns every key ``templates/accounts/partials/match_status.html`` reads:
    ``registration``, ``status_pill``, ``match_state``, ``partner_first_name``,
    ``partner_accepted``, ``queue_position``, ``can_rejoin``, ``can_cancel``.

    Shared by ``accounts.views.account_detail`` and ``public.views.register_done``
    (VERB-116) so both surfaces render the identical Match status component —
    the registration engine runs synchronously inside ``register_participant``,
    so a user can already hold a PROPOSED (or later) match by the time they
    reach ``register_done``.

    Looks up the user's own ``Registration`` (``None`` if they have none, e.g.
    an admin user). Match progress (``match_state``) is derived from the active
    ``Match`` row (PROPOSED, PENDING, or ACCEPTED via ``Match.objects.active_at``),
    never from ``Registration.status`` (VERB-44 / ADR 0011). ``active_at``
    excludes a PROPOSED/PENDING match whose contact window has lapsed but which
    the hourly ``expire_matches`` sweep has not yet processed, so a lapsed,
    unswept match reads as inactive (VERB-113 parity).

    ``queue_position`` is only computed for a VERIFIED registration with no
    active match. ``can_rejoin``/``can_cancel`` are both True only when the
    registration is PAUSED with no active match.

    Args:
        user: The user whose match status to derive.

    Returns:
        The full Match status card context, keyed as above.
    """
    try:
        registration: Registration | None = Registration.objects.get(user=user)
    except Registration.DoesNotExist:
        registration = None

    active_match: Match | None = (
        Match.objects.active_at(timezone.now())
        .filter(
            Q(ambassador_registration__user=user) | Q(referee_registration__user=user)
        )
        .select_related(
            "ambassador_registration__user",
            "referee_registration__user",
        )
        .first()
    )

    match_state = "none"
    partner_first_name = ""
    partner_accepted = False

    if active_match is not None:
        if active_match.status == Match.Status.ACCEPTED:
            match_state = "accepted"
        elif active_match.status == Match.Status.PENDING:
            match_state = "pending"
        else:
            match_state = "proposed"

        # Identify which side this user is on to find the partner.
        if active_match.ambassador_registration is not None and (
            active_match.ambassador_registration.user_id == user.pk
        ):
            partner = active_match.referee_registration
            partner_accepted = active_match.referee_accepted_at is not None
        else:
            partner = active_match.ambassador_registration
            partner_accepted = active_match.ambassador_accepted_at is not None

        if partner is not None:
            partner_first_name = partner.user.first_name

    # Fall back to a generic noun when the partner has no first name on file.
    if not partner_first_name:
        partner_first_name = _("your partner")

    # Queue position — only computed for VERIFIED registrations without an active
    # match (pool members awaiting a pairing).
    position: int | None = None
    if (
        registration is not None
        and registration.status == Registration.Status.VERIFIED
        and active_match is None
    ):
        position = queue_position(registration)

    # A PAUSED registration with no active match is the recoverable state after
    # a decline or expiry. It drives both the "Rejoin the queue" and the
    # "Cancel & refund" (VERB-88) links on the account page — the same
    # condition, so it is computed once and read into both flags.
    paused_recoverable = (
        registration is not None
        and registration.status == Registration.Status.PAUSED
        and active_match is None
    )
    can_rejoin = paused_recoverable
    can_cancel = paused_recoverable

    return {
        "registration": registration,
        "status_pill": status_pill_for(registration, match_state),
        "match_state": match_state,
        "partner_first_name": partner_first_name,
        "partner_accepted": partner_accepted,
        "queue_position": position,
        "can_rejoin": can_rejoin,
        "can_cancel": can_cancel,
    }


# The pictograph fills a fixed grid — one glyph per waiting registrant (side
# columns) or per match (centre column), one glyph = one person/pair. The grid
# holds this many slots; up to the cap every item is drawn, and past it the last
# slot becomes a muted ellipsis glyph ("and more") while the header keeps the
# exact count. No number is shown in the grid — the header is the only figure, so
# there is no drawn-vs-total arithmetic to puzzle over.
# Waiting columns fill a 5-across × 4-row grid (20 slots). The wider pair glyph
# fits 4 across, so the matched column caps at 16 (4 × 4) to stand the same
# 4 rows tall as the side columns.
_QUEUE_MAX_ICONS = 20
_QUEUE_MAX_PAIRS = 16


class QueueColumn(TypedDict):
    """One waiting role column in the queue visualisation (VERB-145).

    A side column shows only the *waiting* (unmatched) registrations of one role
    — matched people move to the central pairs column. ``glyphs`` is a list the
    template iterates to draw one person icon each (length capped at
    ``_QUEUE_MAX_ICONS``); ``count`` is the exact waiting total and stays the
    source of truth. ``truncated`` is True when ``count`` overran the grid, so
    the template draws a trailing ellipsis glyph in the final slot.
    ``you_glyph`` is the index within ``glyphs`` of the current user's own
    slot (drawn in the highlight colour), or ``None`` — only non-``None`` when
    the user's position falls within the drawn (pre-ellipsis) slots.
    """

    count: int
    glyphs: list[int]
    truncated: bool
    you_glyph: int | None


class QueueMatches(TypedDict):
    """The central matched-pairs column in the queue visualisation (VERB-145).

    Each match is one ambassador paired with one referee. ``count`` is the number
    of active matches (== matched ambassadors == matched referees) and drives the
    pair glyphs; ``people`` is ``2 * count`` — the headline figure, since the
    zone reports matched *people*, not matches. ``glyphs`` is a list the template
    iterates to draw one pair icon each (length capped at ``_QUEUE_MAX_PAIRS``);
    ``truncated`` is True when ``count`` overran the grid (trailing ellipsis).
    ``you_glyph`` is the index within ``glyphs`` of the current user's own
    matched pair (drawn in the highlight colour), or ``None`` — only non-``None``
    when the pair falls within the drawn (pre-ellipsis) slots.
    """

    count: int
    people: int
    glyphs: list[int]
    truncated: bool
    you_glyph: int | None


# Which section of the visualisation a viewer occupies; "" means they are not in
# the picture at all.
QueueSection = Literal["", "ambassadors", "referees", "matches"]


class QueueSnapshotContext(TypedDict):
    """The full render context for ``templates/includes/_queue_snapshot.html``.

    Three columns, left to right: ambassadors waiting, matched pairs, referees
    waiting. The ``is_open`` / ``opens_at`` / ``days_until_open`` keys describe
    whether matching has begun (VERB-83 open-date gate): before the open date the
    template shows a "matching begins on …" subheader and a countdown in place of
    the (necessarily empty) matched column.

    ``instant_match_role`` is ``"ambassador"`` or ``"referee"`` when matching is
    open and exactly one side is empty while the other has a queue — i.e. the
    next arrival on the empty side is matched immediately; ``""`` otherwise. It
    drives the persistent "next X will be matched immediately" subheader (which
    is on screen for most of the season, since the scarce side stays empty).
    """

    ambassadors: QueueColumn
    matches: QueueMatches
    referees: QueueColumn
    is_open: bool
    opens_at: datetime
    days_until_open: int
    instant_match_role: str


def _capped(count: int, cap: int) -> tuple[list[int], bool]:
    """Return ``(glyphs, truncated)`` for a grid of ``cap`` slots.

    At or below ``cap`` every item is drawn (``glyphs`` has ``count`` entries,
    ``truncated`` is False). Above ``cap`` the last slot is reserved for an
    ellipsis, so ``glyphs`` has ``cap - 1`` entries and ``truncated`` is True.
    The exact ``count`` lives in the header, not the grid.

    Args:
        count: The exact number of people (or pairs) in this column.
        cap: The number of grid slots (glyphs plus any ellipsis).

    Returns:
        The list of glyph indices to render and whether to draw the ellipsis.
    """
    if count <= cap:
        return list(range(count)), False
    return list(range(cap - 1)), True


def _waiting_column(count: int, you_index: int | None = None) -> QueueColumn:
    """Shape one role's waiting count into a ``QueueColumn``.

    Args:
        count: The exact number of waiting (unmatched) registrations.
        you_index: Zero-based position of the current user among this role's
            waiting registrations, or ``None`` if the current user is not a
            waiting member of this role. When it falls within the drawn grid it
            marks the glyph to highlight as "you"; a position beyond the visible
            slots is dropped (``you_glyph`` stays ``None``).

    Returns:
        The fully-shaped waiting column.
    """
    glyphs, truncated = _capped(count, _QUEUE_MAX_ICONS)
    you_glyph = (
        you_index if you_index is not None and 0 <= you_index < len(glyphs) else None
    )
    return {
        "count": count,
        "glyphs": glyphs,
        "truncated": truncated,
        "you_glyph": you_glyph,
    }


def instant_match_role(
    is_open: bool, ambassadors_waiting: int, referees_waiting: int
) -> str:
    """Return the role whose next arrival is matched immediately, or ``""``.

    When matching is open and exactly one side has an empty queue while the other
    side has people waiting, the next registrant on the empty side is paired at
    once. Returns ``"ambassador"`` / ``"referee"`` for that empty side, or ``""``
    when matching is closed, both sides are empty, or both have a queue.

    Args:
        is_open: Whether matching has begun.
        ambassadors_waiting: Count of waiting (unmatched) ambassadors.
        referees_waiting: Count of waiting (unmatched) referees.

    Returns:
        ``"ambassador"``, ``"referee"``, or ``""``.
    """
    if not is_open:
        return ""
    if referees_waiting == 0 and ambassadors_waiting > 0:
        return "referee"
    if ambassadors_waiting == 0 and referees_waiting > 0:
        return "ambassador"
    return ""


def queue_you_for(
    registration: Registration, position: int | None
) -> tuple[QueueSection, int | None]:
    """Return ``(you_role, you_index)`` for ``registration``.

    Locates the viewer within the queue visualisation so their own glyph can be
    drawn in the highlight colour. A VERIFIED registration holding a place in its
    own eligible pool is a waiting glyph in that role's column (``"ambassadors"``
    / ``"referees"``); one holding an active match is a pair in the centre column
    (``"matches"``). Anything else — not VERIFIED, or VERIFIED but kept out of
    the eligible pool by its ``prior_pass`` — is not in the picture and returns
    ``("", None)``.

    ``you_index`` for a waiting registration is its queue position less one. Note
    that the position ranks within the *eligible* pool while the column it indexes
    counts the *waiting* pool (VERIFIED, no active match, unfiltered by
    ``prior_pass``). The eligible pool is a subset, so the index can never overrun
    the column; it may sit a glyph or two off true, which is invisible because the
    glyphs are anonymous and identical — the highlight says "you are in here,
    about here", not "you are exactly the fourth".

    ``position`` is passed in rather than recomputed: the account page has it in
    hand from ``match_status_context``, and ``queue_position`` costs two queries
    for an answer the caller already holds. A caller that supplies ``None`` for a
    registration that does in fact hold a queue place gets no highlight — the
    diagram degrades to the anonymous rendering rather than pointing at the wrong
    person.

    Args:
        registration: The viewer's registration.
        position: The registration's 1-based place in its own eligible queue, as
            returned by ``matching.services.queue_position``, or ``None`` when it
            holds none (not VERIFIED, ineligible, or already matched).

    Returns:
        The role key and the 0-based glyph index within that section.
    """
    if registration.status != Registration.Status.VERIFIED:
        return "", None

    if position is not None:
        role: QueueSection = "ambassadors" if registration.is_ambassador else "referees"
        return role, position - 1

    pair_index = matched_pair_index(registration)
    if pair_index is not None:
        return "matches", pair_index

    return "", None


def queue_snapshot_context(
    now: datetime,
    registration: Registration | None = None,
    position: int | None = None,
) -> QueueSnapshotContext:
    """Build the render context for the queue visualisation.

    Calls ``matching.services.queue_snapshot`` and shapes it into three columns:
    ambassadors waiting, matched pairs, referees waiting. The two side columns
    carry only their waiting (unmatched) counts — matched registrations are
    represented once each as a pair in the centre column. The match count is the
    matched-ambassador count, which equals the matched-referee count and the
    active-match count (an active match always has exactly one VERIFIED
    ambassador and one VERIFIED referee); the matched column reports ``people``
    (``2 * matches``), not the number of matches.

    ``now`` is passed in (inversion of control, VERB-100) rather than read via
    ``timezone.now()`` so the open-date countdown is a pure function of its
    arguments and deterministic in tests. Matching is "open" once ``now`` reaches
    ``matching_opens_at()``; ``days_until_open`` is the whole-day countdown to
    that date (0 once open), computed in the active timezone.

    ``registration`` is the viewer's own, when there is one (SKI-174). Given it,
    the viewer's own glyph is drawn in the highlight colour, so they can see where
    in the pool they sit. Omitted — or given a registration that is not in the
    picture — nothing is highlighted and the component renders exactly as it does
    for an anonymous visitor. A caller passing ``registration`` should pass
    ``position`` with it (see ``queue_you_for``); omitting it costs the highlight,
    not correctness.

    Args:
        now: The tz-aware instant to evaluate the open-date gate against.
        registration: The viewer's registration, or ``None``.
        position: That registration's queue position, when the caller already
            holds it; ``None`` when it has no queue place.

    Returns:
        The full render context, including the open-date keys.
    """
    snapshot = queue_snapshot()

    you_role: QueueSection = ""
    you_index: int | None = None
    if registration is not None:
        you_role, you_index = queue_you_for(registration, position)

    opens_at = matching_opens_at()
    is_open = now >= opens_at
    days_until_open = max(
        (timezone.localtime(opens_at).date() - timezone.localtime(now).date()).days,
        0,
    )

    return build_queue_context(
        ambassadors_waiting=snapshot.ambassadors_unmatched,
        referees_waiting=snapshot.referees_unmatched,
        matches=snapshot.ambassadors_matched,
        is_open=is_open,
        opens_at=opens_at,
        days_until_open=days_until_open,
        you_role=you_role,
        you_index=you_index,
    )


def build_queue_context(
    *,
    ambassadors_waiting: int,
    referees_waiting: int,
    matches: int,
    is_open: bool,
    opens_at: datetime,
    days_until_open: int,
    you_role: QueueSection = "",
    you_index: int | None = None,
) -> QueueSnapshotContext:
    """Shape explicit counts + open-state into a ``QueueSnapshotContext``.

    The single place the render context is assembled, shared by
    ``queue_snapshot_context`` (live counts) and the DEBUG component gallery
    (synthetic counts), so the two never drift. Pure — no DB, no clock.

    Args:
        ambassadors_waiting: Waiting (unmatched) ambassador count.
        referees_waiting: Waiting (unmatched) referee count.
        matches: Active-match count (pairs); the matched column shows ``2 *``
            this as ``people``.
        is_open: Whether matching has begun.
        opens_at: The matching open instant (rendered in the pre-open subheader).
        days_until_open: Whole-day countdown to ``opens_at`` (0 once open).
        you_role: Which section holds the current user — one of
            ``"ambassadors"``, ``"referees"``, ``"matches"``, or ``""`` (no
            highlight). Routes ``you_index`` to that section only.
        you_index: The current user's zero-based position within ``you_role``'s
            glyphs; highlighted only when it falls within the drawn grid.

    Returns:
        The full render context.
    """
    match_glyphs, match_truncated = _capped(matches, _QUEUE_MAX_PAIRS)
    match_you = (
        you_index
        if you_role == "matches"
        and you_index is not None
        and 0 <= you_index < len(match_glyphs)
        else None
    )
    return {
        "ambassadors": _waiting_column(
            ambassadors_waiting, you_index if you_role == "ambassadors" else None
        ),
        "matches": {
            "count": matches,
            "people": matches * 2,
            "glyphs": match_glyphs,
            "truncated": match_truncated,
            "you_glyph": match_you,
        },
        "referees": _waiting_column(
            referees_waiting, you_index if you_role == "referees" else None
        ),
        "is_open": is_open,
        "opens_at": opens_at,
        "days_until_open": days_until_open,
        "instant_match_role": instant_match_role(
            is_open, ambassadors_waiting, referees_waiting
        ),
    }


class QueueStanding(TypedDict):
    """Where one registration stands in its queue, for staff (admin and MCP).

    ``position`` is the number the participant sees on their account page
    (``matching.services.queue_position``), or ``None`` when they are not
    waiting. ``waiting`` is the size of their role's eligible pool. ``summary``
    is one translated sentence saying either, and ``active_match`` is the match
    that keeps them out of the queue, if that is the reason.
    """

    position: int | None
    waiting: int
    summary: str
    active_match: Match | None


def queue_standing(registration: Registration) -> QueueStanding:
    """Return where ``registration`` stands in its queue, and why if it is not in it.

    The position comes from ``matching.services.queue_position`` — the same
    call the account page makes — so staff and participant always read the same
    number. When there is no position, the reason is, in order: the
    registration is not VERIFIED (its status is named), it holds an active
    (PROPOSED / PENDING / ACCEPTED) match, or its ``prior_pass`` makes it
    ineligible for its role.

    Args:
        registration: The registration to place.

    Returns:
        The registration's ``QueueStanding``.
    """
    if registration.is_ambassador:
        pool = Registration.objects.eligible_ambassadors()
        queue_name = _("ambassador")
    else:
        pool = Registration.objects.eligible_referees()
        queue_name = _("referee")
    waiting = pool.count()

    position = queue_position(registration)
    active_match: Match | None = None
    if position is not None:
        summary = _("Number %(position)d of %(waiting)d in the %(queue)s queue.") % {
            "position": position,
            "waiting": waiting,
            "queue": queue_name,
        }
    elif registration.status != Registration.Status.VERIFIED:
        summary = _("Not in the queue: the registration is %(status)s.") % {
            "status": registration.get_status_display().lower()
        }
    else:
        active_match = (
            Match.objects.active()
            .filter(
                Q(ambassador_registration=registration)
                | Q(referee_registration=registration)
            )
            .first()
        )
        if active_match is not None:
            summary = _("Not in the queue: in a %(status)s match.") % {
                "status": active_match.get_status_display().lower()
            }
        else:
            summary = _(
                "Not in the queue: their prior pass (%(prior_pass)s) is not "
                "eligible for the %(queue)s side."
            ) % {
                "prior_pass": registration.get_prior_pass_display(),
                "queue": queue_name,
            }

    return {
        "position": position,
        "waiting": waiting,
        "summary": summary,
        "active_match": active_match,
    }


# ---------------------------------------------------------------------------
# Staff pipeline report (SKI-182)
# ---------------------------------------------------------------------------

# The flow diagram is drawn in a fixed SVG coordinate space and scaled to the
# page width by the browser (viewBox), so the layout never needs the client's
# width. Side margins leave room for the column labels.
SANKEY_WIDTH = 1000
SANKEY_HEIGHT = 440
_NODE_WIDTH = 14
_NODE_GAP = 14
_LEFT = 150
_RIGHT = 210
_LABEL_LINE = 20

# Stages on the right of the diagram: everyone whose email is confirmed ends
# in exactly one of these. UNVERIFIED stops in the middle column.
_OUTCOME_STAGES = [
    Registration.PipelineStage.WAITING,
    Registration.PipelineStage.PROPOSED,
    Registration.PipelineStage.PENDING,
    Registration.PipelineStage.MATCHED,
    Registration.PipelineStage.PAUSED,
    Registration.PipelineStage.WITHDRAWN,
    Registration.PipelineStage.SUSPENDED,
]


class PipelineKpi(TypedDict):
    """One headline figure: the number, its name and a line of context."""

    value: int
    label: str
    detail: str
    highlight: bool


class PipelineNode(TypedDict):
    """A bar in the flow diagram, with its label placed beside it."""

    label: str
    count: int
    x: float
    y: float
    height: float
    label_x: float
    label_y: float
    anchor: Literal["start", "end"]
    css_class: str
    href: str


class PipelineLink(TypedDict):
    """A band in the flow diagram: one role's people moving between two bars."""

    path: str
    count: int
    css_class: str


class PipelineRow(TypedDict):
    """A row of the per-stage table under the diagram."""

    label: str
    ambassadors: int
    referees: int
    total: int
    href: str


class PipelineReportContext(TypedDict):
    """Everything templates/admin/matching/registration/pipeline.html reads."""

    kpis: list[PipelineKpi]
    nodes: list[PipelineNode]
    links: list[PipelineLink]
    rows: list[PipelineRow]
    total: int
    width: int
    height: int


class _Bar:
    """Mutable layout state for one node while links are stacked onto it."""

    def __init__(
        self, label: str, count: int, x: float, y: float, height: float
    ) -> None:
        """Place a bar; ``in_y`` / ``out_y`` track where the next band attaches."""
        self.label = label
        self.count = count
        self.x = x
        self.y = y
        self.height = height
        self.in_y = y
        self.out_y = y


def _changelist_href(changelist_url: str, **params: str) -> str:
    """Return the Registration changelist URL filtered by ``params``."""
    return f"{changelist_url}?{urlencode(params)}"


def _stack(column: list[tuple[str, int]], x: float, scale: float) -> list[_Bar]:
    """Lay ``(label, count)`` pairs top to bottom at ``x``, ``scale`` px a person."""
    bars = []
    y = 0.0
    for label, count in column:
        height = count * scale
        bars.append(_Bar(label, count, x, y, height))
        y += height + _NODE_GAP
    return bars


def _band(source: _Bar, target: _Bar, count: int, scale: float) -> str:
    """Return the SVG path of a band of ``count`` people, advancing both ends."""
    width = count * scale
    x0, x1 = source.x + _NODE_WIDTH, target.x
    mid = (x0 + x1) / 2
    y0, y1 = source.out_y, target.in_y
    source.out_y += width
    target.in_y += width
    return (
        f"M{x0:.1f} {y0:.1f}C{mid:.1f} {y0:.1f} {mid:.1f} {y1:.1f} {x1:.1f} {y1:.1f}"
        f"L{x1:.1f} {y1 + width:.1f}C{mid:.1f} {y1 + width:.1f} {mid:.1f} "
        f"{y0 + width:.1f} {x0:.1f} {y0 + width:.1f}Z"
    )


def _place_labels(bars: list[_Bar]) -> list[float]:
    """Return a label baseline per bar, pushed down so no two labels overlap."""
    baselines = []
    floor = float("-inf")
    for bar in bars:
        baseline = max(bar.y + bar.height / 2 + 5, floor + _LABEL_LINE)
        baselines.append(baseline)
        floor = baseline
    return baselines


def pipeline_report_context(
    counts: PipelineCounts, role: str | None, changelist_url: str
) -> PipelineReportContext:
    """Shape ``counts`` into the staff pipeline report (SKI-182).

    Pure: no queries, no clock. ``role`` is the ``Registration.Role`` value the
    page is narrowed to (or ``None`` for both) and is carried into every
    drill-down link, so a click lands on the same people the bar counts.
    ``changelist_url`` is the Registration changelist to link to.
    """
    stage = Registration.PipelineStage
    amb = counts.stages[Registration.Role.AMBASSADOR]
    ref = counts.stages[Registration.Role.REFEREE]
    both = {value: amb[value] + ref[value] for value in stage.values}
    total = sum(both.values())
    role_params = {"role__exact": role} if role else {}

    def stage_href(value: str) -> str:
        """Changelist link for one stage, keeping the page's role filter."""
        return _changelist_href(changelist_url, pipeline_stage=value, **role_params)

    def pairs(value: str) -> int:
        """Pairs in a match stage: one of each role, so the larger side counts."""
        return max(amb[value], ref[value])

    kpis: list[PipelineKpi] = [
        {
            "value": total,
            "label": _("Registered"),
            "detail": _("+%(n)d in the last 7 days") % {"n": counts.registered_since},
            "highlight": False,
        },
        {
            "value": both[stage.WAITING],
            "label": _("Waiting in queue"),
            "detail": _("%(a)d ambassadors · %(r)d referees")
            % {"a": amb[stage.WAITING], "r": ref[stage.WAITING]},
            "highlight": True,
        },
        {
            "value": pairs(stage.PROPOSED) + pairs(stage.PENDING),
            "label": _("Live matches"),
            "detail": _("%(p)d proposed · %(q)d pending")
            % {"p": pairs(stage.PROPOSED), "q": pairs(stage.PENDING)},
            "highlight": False,
        },
        {
            "value": pairs(stage.MATCHED),
            "label": _("Matched pairs"),
            "detail": _("+%(n)d pairs in the last 7 days")
            % {"n": counts.matched_pairs_since},
            "highlight": False,
        },
        {
            "value": both[stage.PAUSED],
            "label": _("Paused"),
            "detail": _("declined or did not reply"),
            "highlight": False,
        },
    ]

    rows: list[PipelineRow] = [
        {
            "label": str(stage(value).label),
            "ambassadors": amb[value],
            "referees": ref[value],
            "total": both[value],
            "href": stage_href(value),
        }
        for value in stage.values
    ]

    context: PipelineReportContext = {
        "kpis": kpis,
        "nodes": [],
        "links": [],
        "rows": rows,
        "total": total,
        "width": SANKEY_WIDTH,
        "height": SANKEY_HEIGHT,
    }
    if total == 0:
        return context

    # Scale so the busiest column (the outcomes, with the most gaps) fits.
    scale = (SANKEY_HEIGHT - _NODE_GAP * (len(_OUTCOME_STAGES) - 1)) / total
    x_mid = _LEFT + (SANKEY_WIDTH - _LEFT - _RIGHT) * 0.42
    x_right = SANKEY_WIDTH - _RIGHT

    by_role = [
        (Registration.Role.AMBASSADOR, amb, "ambassador", _("Ambassadors")),
        (Registration.Role.REFEREE, ref, "referee", _("Referees")),
    ]
    by_role = [entry for entry in by_role if sum(entry[1].values())]
    left = _stack(
        [(label, sum(c.values())) for _r, c, _css, label in by_role], _LEFT, scale
    )
    confirmed = total - both[stage.UNVERIFIED]
    middle = _stack(
        [
            (str(stage.UNVERIFIED.label), both[stage.UNVERIFIED]),
            (str(_("Email confirmed")), confirmed),
        ],
        x_mid,
        scale,
    )
    right = _stack(
        [(str(stage(value).label), both[value]) for value in _OUTCOME_STAGES],
        x_right,
        scale,
    )

    links: list[PipelineLink] = []

    def add_band(source: _Bar, target: _Bar, count: int, css: str) -> None:
        """Append a band unless it carries nobody."""
        if count:
            links.append(
                {
                    "path": _band(source, target, count, scale),
                    "count": count,
                    "css_class": f"pl-band pl-{css}",
                }
            )

    for bar, (_role, role_counts, css, _label) in zip(left, by_role, strict=True):
        add_band(bar, middle[0], role_counts[stage.UNVERIFIED], css)
        add_band(
            bar,
            middle[1],
            sum(role_counts.values()) - role_counts[stage.UNVERIFIED],
            css,
        )
    for bar, value in zip(right, _OUTCOME_STAGES, strict=True):
        for _role, role_counts, css, _label in by_role:
            add_band(middle[1], bar, role_counts[value], css)

    nodes: list[PipelineNode] = []

    def add_nodes(
        bars: list[_Bar],
        side: Literal["start", "end"],
        classes: list[str],
        hrefs: list[str],
    ) -> None:
        """Append one column's bars with their labels on ``side``."""
        for bar, baseline, css, href in zip(
            bars, _place_labels(bars), classes, hrefs, strict=True
        ):
            nodes.append(
                {
                    "label": bar.label,
                    "count": bar.count,
                    "x": round(bar.x, 1),
                    "y": round(bar.y, 1),
                    "height": round(max(bar.height, 2.0), 1),
                    "label_x": round(
                        bar.x + _NODE_WIDTH + 8 if side == "start" else bar.x - 8, 1
                    ),
                    "label_y": round(baseline, 1),
                    "anchor": side,
                    "css_class": f"pl-node pl-{css}",
                    "href": href,
                }
            )

    add_nodes(
        left,
        "end",
        [css for _r, _c, css, _l in by_role],
        [
            _changelist_href(changelist_url, role__exact=r)
            for r, _c, _css, _l in by_role
        ],
    )
    add_nodes(
        middle,
        "end",
        ["muted", "neutral"],
        [stage_href(stage.UNVERIFIED), ""],
    )
    add_nodes(
        right,
        "start",
        [f"stage-{value.lower()}" for value in _OUTCOME_STAGES],
        [stage_href(value) for value in _OUTCOME_STAGES],
    )
    context["nodes"] = nodes
    context["links"] = links
    return context
