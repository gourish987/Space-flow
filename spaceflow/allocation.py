"""Constrained, fairness-aware allocation engine (report section 3.9).

Hard constraints are checked first and are never relaxed by a score. Only feasible
candidates are ranked. The same functions are used by the live booking service and by
the digital-twin simulator, so both apply identical rules.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

from .domain import Request, Reservation, Resource, WaitlistEntry
from .policy import Policy
from .reason_codes import Reason


# ---------------------------------------------------------------- hard constraints

def check_request(request: Request, policy: Policy, now: datetime) -> list[Reason]:
    """Request-level rules that do not depend on a particular resource."""
    reasons: list[Reason] = []
    if request.end_at <= request.start_at or request.end_at <= now:
        return [Reason.INVALID_INTERVAL]
    if request.group_size <= 0:
        return [Reason.CAPACITY_EXCEEDED]
    if request.duration_minutes > policy.max_duration_minutes:
        reasons.append(Reason.DURATION_EXCEEDED)
    if request.start_at - now > timedelta(days=policy.advance_window_days):
        reasons.append(Reason.ADVANCE_WINDOW_EXCEEDED)
    if not within_opening_hours(request.start_at, request.end_at, policy):
        reasons.append(Reason.OUTSIDE_OPENING_HOURS)
    return reasons


def within_opening_hours(start: datetime, end: datetime, policy: Policy) -> bool:
    """True when [start, end) lies within one day's opening hours in the tenant timezone."""
    tz = ZoneInfo(policy.timezone)
    ls, le = start.astimezone(tz), end.astimezone(tz)
    oh = policy.opening_hours
    return ls.date() == le.date() and oh.open <= ls.time() and le.time() <= oh.close


def check_resource(
    resource: Resource,
    request: Request,
    reservations: Iterable[Reservation],
    ignore_reservation_id: str | None = None,
) -> list[Reason]:
    """Resource-level hard constraints for one candidate."""
    reasons: list[Reason] = []
    if resource.tenant_id != request.tenant_id or not resource.active:
        return [Reason.RESOURCE_INACTIVE]
    if request.group_size > resource.capacity:
        reasons.append(Reason.CAPACITY_EXCEEDED)
    if not request.required_features <= resource.features:
        reasons.append(Reason.FEATURE_MISMATCH)
    if request.needs_accessible and not resource.accessible:
        reasons.append(Reason.ACCESSIBILITY_MISMATCH)
    for m_start, m_end in resource.maintenance:
        if m_start < request.end_at and request.start_at < m_end:
            reasons.append(Reason.MAINTENANCE_WINDOW)
            break
    for r in reservations:
        if (
            r.resource_id == resource.resource_id
            and r.reservation_id != ignore_reservation_id
            and r.status.holds_capacity
            and r.overlaps(request.start_at, request.end_at)
        ):
            reasons.append(Reason.TIME_CONFLICT)
            break
    return reasons


def active_booking_count(user_id: str, reservations: Iterable[Reservation], now: datetime) -> int:
    return sum(1 for r in reservations if r.user_id == user_id and r.status.holds_capacity and r.end_at > now)


# ---------------------------------------------------------------- scoring

def compatibility(resource: Resource, request: Request) -> float:
    """C in [0, 1]: prefers a tight capacity fit and not wasting special features/accessibility.

    Keeping large rooms for groups and accessible spaces for those who need them is a soft
    preference; it never overrides a hard constraint.
    """
    fit = request.group_size / resource.capacity
    unused = len(resource.features - request.required_features)
    feature_score = 1.0 / (1.0 + unused)
    score = 0.7 * fit + 0.3 * feature_score
    if resource.accessible and not request.needs_accessible:
        score *= 0.8
    return round(min(1.0, max(0.0, score)), 6)


def priority(
    waiting_minutes: float,
    fairness_term: float,
    compat: float,
    policy: Policy,
) -> float:
    """P = w1*W + w2*F + w3*C with W, F, C normalised to [0, 1]."""
    w = policy.weights
    W = min(1.0, max(0.0, waiting_minutes / policy.ageing_horizon_minutes)) if policy.ageing_enabled else 0.0
    F = min(1.0, max(0.0, fairness_term))
    C = min(1.0, max(0.0, compat))
    return w.waiting * W + w.fairness * F + w.compatibility * C


def fairness_terms(usage_hours: Mapping[str, float], user_ids: Iterable[str]) -> dict[str, float]:
    """F = 1 - (user's recent usage / max recent usage among competitors). Unused -> 1.0."""
    ids = list(user_ids)
    top = max((usage_hours.get(u, 0.0) for u in ids), default=0.0)
    if top <= 0:
        return {u: 1.0 for u in ids}
    return {u: 1.0 - usage_hours.get(u, 0.0) / top for u in ids}


# ---------------------------------------------------------------- allocation

def _group_by_resource(reservations: Iterable[Reservation]) -> dict[str, list[Reservation]]:
    grouped: dict[str, list[Reservation]] = {}
    for r in reservations:
        if r.status.holds_capacity:
            grouped.setdefault(r.resource_id, []).append(r)
    return grouped


@dataclass
class Candidate:
    resource: Resource
    compatibility: float


@dataclass
class AllocationResult:
    resource: Resource | None
    reason: Reason
    candidates: list[Candidate] = field(default_factory=list)
    rejections: dict[str, list[str]] = field(default_factory=dict)  # resource_id -> reason codes
    request_reasons: list[Reason] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.resource is not None

    @property
    def waitlist_eligible(self) -> bool:
        """Eligible to wait when the only obstacle is that capacity is taken right now."""
        if self.ok or self.request_reasons:
            return False
        return bool(self.rejections) and any(
            codes == [Reason.TIME_CONFLICT.value] for codes in self.rejections.values()
        )

    def explain(self) -> dict:
        return {
            "outcome": self.reason.value,
            "resource_id": self.resource.resource_id if self.resource else None,
            "request_reasons": [r.value for r in self.request_reasons],
            "rejections": self.rejections,
            "ranked_candidates": [
                {"resource_id": c.resource.resource_id, "compatibility": c.compatibility}
                for c in self.candidates
            ],
        }


def allocate(
    request: Request,
    resources: Sequence[Resource],
    reservations: Sequence[Reservation],
    policy: Policy,
    now: datetime,
) -> AllocationResult:
    """Pick the best feasible resource for a single request (steps 1-4 of section 3.9.1).

    The caller must re-check availability atomically before confirming (step 5).
    """
    request_reasons = check_request(request, policy, now)
    if active_booking_count(request.user_id, reservations, now) >= policy.max_active_bookings:
        request_reasons.append(Reason.BOOKING_LIMIT)
    if request_reasons:
        return AllocationResult(None, request_reasons[0], request_reasons=request_reasons)

    pool = [
        r for r in resources
        if r.tenant_id == request.tenant_id
        and (request.resource_id is None or r.resource_id == request.resource_id)
        and (request.resource_type is None or r.type == request.resource_type)
    ]
    by_resource = _group_by_resource(reservations)
    rejections: dict[str, list[str]] = {}
    feasible: list[Candidate] = []
    for res in pool:
        reasons = check_resource(res, request, by_resource.get(res.resource_id, ()))
        if reasons:
            rejections[res.resource_id] = [x.value for x in reasons]
        else:
            feasible.append(Candidate(res, compatibility(res, request)))

    feasible.sort(key=lambda c: (-c.compatibility, c.resource.resource_id))
    if feasible:
        return AllocationResult(feasible[0].resource, Reason.CONFIRMED, feasible, rejections)

    result = AllocationResult(None, Reason.NO_FEASIBLE_RESOURCE, [], rejections)
    if result.waitlist_eligible:
        result.reason = Reason.WAITLISTED
    elif len(rejections) == 1:
        result.reason = Reason(next(iter(rejections.values()))[0])
    return result


# ---------------------------------------------------------------- waitlist ranking

@dataclass
class RankedEntry:
    entry: WaitlistEntry
    score: float
    components: dict[str, float]


def rank_waitlist(
    entries: Sequence[WaitlistEntry],
    resource: Resource,
    reservations: Sequence[Reservation],
    policy: Policy,
    now: datetime,
    usage_hours: Mapping[str, float] | None = None,
    recent_grantees: Sequence[str] = (),
) -> list[RankedEntry]:
    """Rank eligible waitlist entries for released capacity on `resource`.

    Eligibility re-checks every hard constraint. Ties break on the oldest request, then a
    stable identifier. A user who received the last `max_consecutive_grants` grants in a
    row is moved behind everyone else (anti-starvation rotation).
    """
    usage_hours = usage_hours or {}
    on_resource = [r for r in reservations if r.resource_id == resource.resource_id and r.status.holds_capacity]
    eligible: list[WaitlistEntry] = []
    for e in entries:
        req = e.request
        if req.resource_id and req.resource_id != resource.resource_id:
            continue
        if req.resource_type is not None and req.resource_type != resource.type:
            continue
        if req.end_at <= now:
            continue
        if check_resource(resource, req, on_resource):
            continue
        if active_booking_count(req.user_id, reservations, now) >= policy.max_active_bookings:
            continue
        eligible.append(e)

    F = fairness_terms(usage_hours, [e.request.user_id for e in eligible])
    streak_user = None
    k = policy.max_consecutive_grants
    if k > 0 and len(recent_grantees) >= k and len(set(recent_grantees[-k:])) == 1:
        streak_user = recent_grantees[-1]

    ranked = []
    for e in eligible:
        wait = (now - e.joined_at).total_seconds() / 60.0
        c = compatibility(resource, e.request)
        score = priority(wait, F[e.request.user_id], c, policy)
        ranked.append(RankedEntry(e, score, {
            "W": round(min(1.0, wait / policy.ageing_horizon_minutes) if policy.ageing_enabled else 0.0, 4),
            "F": round(F[e.request.user_id], 4),
            "C": round(c, 4),
        }))
    ranked.sort(key=lambda x: (
        x.entry.request.user_id == streak_user,
        -round(x.score, 9),
        x.entry.joined_at,
        x.entry.entry_id,
    ))
    return ranked
