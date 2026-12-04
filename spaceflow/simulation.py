"""Digital-twin policy simulator: discrete-event historical replay (report section 3.11).

The simulator loads a tenant-scoped snapshot of requests (with their observed
cancellations and arrivals), replays them in time order under a policy, and computes
KPIs. Each run has its own isolated state: it never touches live reservations.

Behavioural assumptions (shown in every report, because results depend on them):
  * a request longer than the policy maximum is shortened to the maximum;
  * a request made earlier than the advance window allows is re-made when the window opens;
  * a member who arrives after the grace period loses the booking (counted as a release);
  * waitlist offers are answered with a seeded random delay and acceptance probability,
    so baseline and candidate policies see the same member responses.
"""

from __future__ import annotations

import hashlib
import heapq
import itertools
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Sequence
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from . import fairness
from .allocation import allocate, rank_waitlist
from .domain import Request, Reservation, ReservationStatus, Resource, WaitlistEntry, WaitlistState
from .policy import Policy
from .reason_codes import Reason


@dataclass(frozen=True)
class SimulationOptions:
    release_no_shows: bool = True     # automatic release after the grace period
    use_waitlist: bool = True         # waitlist + fairness-aware reallocation
    join_waitlist_probability: float = 0.8
    offer_accept_probability: float = 0.75
    mean_offer_response_minutes: float = 4.0
    min_useful_minutes: int = 30      # shorter remaining slots are not offered
    seed: int = 11


FCFS_BASELINE = SimulationOptions(release_no_shows=False, use_waitlist=False)


@dataclass
class SimulationReport:
    label: str
    policy: dict
    options: dict
    period: tuple[str, str]
    kpis: dict[str, Any]
    rejections: dict[str, int]
    assumptions: list[str]
    complete: bool = True
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "label": self.label, "policy": self.policy, "options": self.options,
            "period": list(self.period), "kpis": self.kpis, "rejections": self.rejections,
            "assumptions": self.assumptions, "complete": self.complete, "warnings": self.warnings,
        }


ASSUMPTIONS = [
    "Requests longer than the policy maximum are shortened to the maximum.",
    "Requests made before the advance window opens are re-made when it opens.",
    "Members arriving after the grace period lose the booking.",
    "Waitlist offers are answered with seeded random delays and acceptance, identical across policies.",
    "Members are assumed to behave as they did historically; real behaviour may change after a policy change.",
]


def _unit(*parts: Any) -> float:
    """Deterministic pseudo-random number in [0, 1) from the given parts."""
    h = hashlib.sha256("|".join(map(str, parts)).encode()).digest()
    return int.from_bytes(h[:8], "big") / 2**64


class _Replay:
    def __init__(self, requests: pd.DataFrame, resources: Sequence[Resource], policy: Policy,
                 options: SimulationOptions):
        self.policy = policy
        self.opt = options
        self.resources = {r.resource_id: r for r in resources}
        self.res_list = list(resources)
        self.reqs = requests
        self.events: list = []
        self.seq = itertools.count()
        self.active: dict[str, Reservation] = {}      # reservations currently holding capacity
        self.all_res: list[Reservation] = []
        self.meta: dict[str, dict] = {}                # reservation_id -> behaviour of its owner
        self.waitlist: dict[str, WaitlistEntry] = {}
        self.rej = Counter()
        self.c = Counter()
        self.usage: dict[str, list[tuple[datetime, float]]] = defaultdict(list)
        self.recent_grantees: list[str] = []
        self.waits_served: list[float] = []
        self.waits_unserved: list[float] = []
        self.requested_hours: Counter = Counter()
        self.granted_hours: Counter = Counter()
        self.outcomes: dict[str, str] = {}             # request_id -> first allocation outcome
        self.accepted_at: dict[str, datetime] = {}     # waitlist entry_id -> time the offer was accepted

    # ------------------------------------------------------------ helpers
    def push(self, when: datetime, kind: str, payload: Any) -> None:
        heapq.heappush(self.events, (when, next(self.seq), kind, payload))

    def usage_hours(self, now: datetime) -> dict[str, float]:
        cutoff = now - timedelta(days=self.policy.fairness_window_days)
        return {u: sum(h for t, h in v if t >= cutoff) for u, v in self.usage.items()}

    def confirm(self, req: Request, resource_id: str, now: datetime, behaviour: dict, via_waitlist: bool) -> Reservation:
        res = Reservation(
            reservation_id=f"r-{req.request_id}", tenant_id=req.tenant_id, user_id=req.user_id,
            resource_id=resource_id, start_at=req.start_at, end_at=req.end_at,
            group_size=req.group_size, policy_version=self.policy.version, created_at=now,
        )
        self.active[res.reservation_id] = res
        self.all_res.append(res)
        self.meta[res.reservation_id] = behaviour
        hours = (res.end_at - res.start_at).total_seconds() / 3600
        self.granted_hours[req.user_id] += hours
        self.usage[req.user_id].append((now, hours))
        self.c["served_via_waitlist" if via_waitlist else "confirmed_direct"] += 1
        cancel_at = behaviour.get("cancel_at")
        if cancel_at is not None and cancel_at < res.start_at:
            self.push(max(cancel_at, now), "cancel", res.reservation_id)
        self.push(res.start_at + timedelta(minutes=self.policy.checkin_grace_minutes), "deadline", res.reservation_id)
        self.push(res.end_at, "end", res.reservation_id)
        return res

    def free(self, res: Reservation, status: ReservationStatus, now: datetime) -> None:
        res.status = status
        self.active.pop(res.reservation_id, None)
        if self.opt.use_waitlist:
            self.offer(res.resource_id, now)

    # ------------------------------------------------------------ waitlist
    def offer(self, resource_id: str, now: datetime) -> None:
        resource = self.resources[resource_id]
        waiting = []
        for e in self.waitlist.values():
            if e.state != WaitlistState.WAITING:
                continue
            start = max(e.request.start_at, now)
            if (e.request.end_at - start) < timedelta(minutes=self.opt.min_useful_minutes):
                continue
            waiting.append(replace(e, request=replace(e.request, start_at=start)))
        if not waiting:
            return
        ranked = rank_waitlist(waiting, resource, list(self.active.values()), self.policy, now,
                               self.usage_hours(now), self.recent_grantees)
        if not ranked:
            return
        chosen = ranked[0].entry
        entry = self.waitlist[chosen.entry_id]
        entry.state = WaitlistState.OFFERED
        entry.request = chosen.request
        entry.offered_resource_id = resource_id
        entry.hold_expires_at = now + timedelta(minutes=self.policy.offer_expiry_minutes)
        hold = Reservation(f"hold-{entry.entry_id}-{self.c['offers']}", entry.request.tenant_id,
                           entry.request.user_id, resource_id, entry.request.start_at,
                           entry.request.end_at, entry.request.group_size, status=ReservationStatus.HELD)
        self.active[hold.reservation_id] = hold
        self.c["offers"] += 1
        n = self.c["offers"]
        delay = -np.log(1 - _unit(self.opt.seed, entry.entry_id, "delay")) * self.opt.mean_offer_response_minutes
        accept = _unit(self.opt.seed, entry.entry_id, "accept") < self.opt.offer_accept_probability
        if delay > self.policy.offer_expiry_minutes:
            self.push(entry.hold_expires_at, "offer_expire", (entry.entry_id, hold.reservation_id, n))
        else:
            self.push(now + timedelta(minutes=float(delay)), "offer_reply" if accept else "offer_decline",
                      (entry.entry_id, hold.reservation_id, n))

    def close_offer(self, entry_id: str, hold_id: str, now: datetime, state: WaitlistState) -> None:
        entry = self.waitlist[entry_id]
        hold = self.active.pop(hold_id, None)
        entry.state = state
        if hold is not None:
            if state == WaitlistState.ACCEPTED:
                wait = (now - entry.joined_at).total_seconds() / 60
                self.waits_served.append(wait)
                self.accepted_at[entry_id] = now
                req = replace(entry.request, start_at=max(entry.request.start_at, now))
                behaviour = dict(self.meta.get(f"wl-{entry_id}", {}))
                behaviour["cancel_at"] = None
                self.confirm(req, hold.resource_id, now, behaviour, via_waitlist=True)
                self.recent_grantees.append(req.user_id)
                self.recent_grantees = self.recent_grantees[-20:]
            else:
                self.c["offers_expired" if state == WaitlistState.EXPIRED else "offers_declined"] += 1
                self.offer(hold.resource_id, now)

    # ------------------------------------------------------------ main loop
    def run(self) -> None:
        window = timedelta(days=self.policy.advance_window_days)
        maxdur = timedelta(minutes=self.policy.max_duration_minutes)
        for row in self.reqs.itertuples(index=False):
            start, end = row.start_at.to_pydatetime(), row.end_at.to_pydatetime()
            requested = row.requested_at.to_pydatetime()
            if end - start > maxdur:
                end = start + maxdur
                self.c["shortened_requests"] += 1
            if start - requested > window:
                requested = start - window
            req = Request(
                request_id=row.request_id, tenant_id=row.tenant_id, user_id=row.user_id,
                start_at=start, end_at=end, group_size=int(row.group_size),
                required_features=frozenset(f for f in str(row.required_features or "").split(",") if f),
                needs_accessible=bool(row.needs_accessible), resource_type=row.resource_type,
                requested_at=requested,
            )
            cancel = None if pd.isna(row.cancel_at) else row.cancel_at.to_pydatetime()
            behaviour = {
                "will_show": bool(row.will_show),
                "delay": None if pd.isna(row.arrival_delay_min) else float(row.arrival_delay_min),
                "cancel_at": cancel,
            }
            self.push(requested, "request", (req, behaviour))

        while self.events:
            now, _, kind, payload = heapq.heappop(self.events)
            getattr(self, f"on_{kind}")(now, payload)

    def on_request(self, now: datetime, payload) -> None:
        req, behaviour = payload
        self.c["valid_requests"] += 1
        self.requested_hours[req.user_id] += req.duration_minutes / 60
        result = allocate(req, self.res_list, list(self.active.values()), self.policy, now)
        self.outcomes[req.request_id] = result.reason.value
        if result.ok:
            self.confirm(req, result.resource.resource_id, now, behaviour, via_waitlist=False)
            return
        self.rej[result.reason.value] += 1
        if (result.reason == Reason.WAITLISTED and self.opt.use_waitlist
                and _unit(self.opt.seed, req.request_id, "join") < self.opt.join_waitlist_probability):
            eid = f"w-{req.request_id}"
            self.waitlist[eid] = WaitlistEntry(eid, req, joined_at=now)
            self.meta[f"wl-{eid}"] = behaviour
            self.c["waitlist_joins"] += 1
            self.push(req.end_at - timedelta(minutes=self.opt.min_useful_minutes), "waitlist_timeout", eid)

    def on_cancel(self, now: datetime, rid: str) -> None:
        res = self.active.get(rid)
        if res and res.status == ReservationStatus.CONFIRMED:
            res.cancelled_at = now
            self.c["cancellations"] += 1
            self.free(res, ReservationStatus.CANCELLED, now)

    def on_deadline(self, now: datetime, rid: str) -> None:
        res = self.active.get(rid)
        if not res or res.status != ReservationStatus.CONFIRMED:
            return
        b = self.meta[rid]
        if b.get("will_show") and b.get("delay") is not None and b["delay"] <= self.policy.checkin_grace_minutes:
            res.status = ReservationStatus.CHECKED_IN
            res.checked_in_at = res.start_at + timedelta(minutes=b["delay"])
            self.c["check_ins"] += 1
            return
        if b.get("will_show"):
            self.c["late_arrivals"] += 1
        else:
            self.c["no_shows"] += 1
        if self.opt.release_no_shows:
            self.c["no_show_releases"] += 1
            self.free(res, ReservationStatus.RELEASED, now)
        elif b.get("will_show") and b.get("delay") is not None:
            # without automatic release a late member still gets in
            res.status = ReservationStatus.CHECKED_IN
            res.checked_in_at = res.start_at + timedelta(minutes=b["delay"])
            self.c["check_ins"] += 1

    def on_end(self, now: datetime, rid: str) -> None:
        res = self.active.pop(rid, None)
        if res is not None:
            res.status = ReservationStatus.COMPLETED if res.checked_in_at else ReservationStatus.RELEASED

    def on_offer_reply(self, now: datetime, payload) -> None:
        eid, hold, _ = payload
        if self.waitlist[eid].state == WaitlistState.OFFERED:
            self.c["offers_accepted"] += 1
            self.close_offer(eid, hold, now, WaitlistState.ACCEPTED)

    def on_offer_decline(self, now: datetime, payload) -> None:
        eid, hold, _ = payload
        if self.waitlist[eid].state == WaitlistState.OFFERED:
            self.close_offer(eid, hold, now, WaitlistState.DECLINED)

    def on_offer_expire(self, now: datetime, payload) -> None:
        eid, hold, _ = payload
        if self.waitlist[eid].state == WaitlistState.OFFERED:
            self.close_offer(eid, hold, now, WaitlistState.EXPIRED)

    def on_waitlist_timeout(self, now: datetime, eid: str) -> None:
        e = self.waitlist[eid]
        if e.state == WaitlistState.WAITING:
            e.state = WaitlistState.CANCELLED
            self.waits_unserved.append((now - e.joined_at).total_seconds() / 60)


def _available_hours(resources: Sequence[Resource], policy: Policy, start: datetime, end: datetime) -> float:
    tz = ZoneInfo(policy.timezone)
    days = (end.astimezone(tz).date() - start.astimezone(tz).date()).days + 1
    oh = policy.opening_hours
    daily = (datetime.combine(start.date(), oh.close) - datetime.combine(start.date(), oh.open)).total_seconds() / 3600
    return days * daily * sum(1 for r in resources if r.active)


def count_conflicts(reservations: Sequence[Reservation]) -> int:
    """Overlapping exclusive bookings that were both used — must always be zero."""
    by_res: dict[str, list[Reservation]] = defaultdict(list)
    for r in reservations:
        if r.status in (ReservationStatus.CHECKED_IN, ReservationStatus.COMPLETED, ReservationStatus.CONFIRMED):
            by_res[r.resource_id].append(r)
    conflicts = 0
    for items in by_res.values():
        items.sort(key=lambda r: r.start_at)
        for a, b in zip(items, items[1:]):
            if b.start_at < a.end_at:
                conflicts += 1
    return conflicts


def run_replay(requests: pd.DataFrame, resources: Sequence[Resource], policy: Policy,
               options: SimulationOptions = SimulationOptions()) -> _Replay:
    """Run a replay and return its full isolated state (used to build demo history)."""
    sim = _Replay(requests, [r for r in resources if r.tenant_id == policy.tenant_id], policy, options)
    sim.run()
    return sim


def simulate(requests: pd.DataFrame, resources: Sequence[Resource], policy: Policy,
             options: SimulationOptions = SimulationOptions(), label: str = "policy") -> SimulationReport:
    """Replay `requests` under `policy` in an isolated state and return KPIs."""
    warnings: list[str] = []
    complete = True
    required = {"request_id", "tenant_id", "user_id", "requested_at", "start_at", "end_at", "group_size",
                "resource_type", "will_show", "arrival_delay_min", "cancel_at"}
    missing = required - set(requests.columns)
    if missing:
        raise ValueError(f"event snapshot is missing columns: {sorted(missing)}")
    if requests.empty:
        return SimulationReport(label, policy.to_dict(), options.__dict__, ("", ""), {}, {}, ASSUMPTIONS,
                                complete=False, warnings=["No historical events in the selected period."])
    tenants = set(requests["tenant_id"])
    if tenants != {policy.tenant_id}:
        raise PermissionError("snapshot must contain exactly the policy's tenant")
    if len(requests) < 200:
        complete = False
        warnings.append("Fewer than 200 historical requests: results are indicative only.")

    sim = _Replay(requests, [r for r in resources if r.tenant_id == policy.tenant_id], policy, options)
    sim.run()
    c = sim.c
    start = requests["start_at"].min().to_pydatetime()
    end = requests["end_at"].max().to_pydatetime()
    attended = sum(
        (r.end_at - r.checked_in_at).total_seconds() / 3600
        for r in sim.all_res if r.checked_in_at is not None
    )
    blocked_unused = sum(
        (r.end_at - r.start_at).total_seconds() / 3600
        for r in sim.all_res if r.checked_in_at is None and r.status == ReservationStatus.RELEASED
        and not sim.opt.release_no_shows
    )
    avail = _available_hours(sim.res_list, policy, start, end)
    served = c["confirmed_direct"] + c["served_via_waitlist"]
    users = list(sim.requested_hours)
    share = fairness.allocation_share(sim.granted_hours, sim.requested_hours)
    kpis = {
        "valid_requests": c["valid_requests"],
        "confirmed_direct": c["confirmed_direct"],
        "served_via_waitlist": c["served_via_waitlist"],
        "acceptance_rate_pct": round(100 * served / max(1, c["valid_requests"]), 2),
        "utilisation_pct": round(100 * attended / avail, 2) if avail else 0.0,
        "attended_hours": round(attended, 1),
        "booked_but_unused_hours": round(blocked_unused, 1),
        "no_shows": c["no_shows"],
        "late_arrivals": c["late_arrivals"],
        "no_show_releases": c["no_show_releases"],
        "no_show_rate_pct": round(100 * (c["no_shows"] + c["late_arrivals"]) / max(1, served), 2),
        "cancellations": c["cancellations"],
        "waitlist_joins": c["waitlist_joins"],
        "offers": c["offers"],
        "offers_accepted": c["offers_accepted"],
        "offers_declined": c["offers_declined"],
        "offers_expired": c["offers_expired"],
        "reallocation_success_pct": round(100 * c["offers_accepted"] / c["offers"], 2) if c["offers"] else 0.0,
        "median_wait_min": round(fairness.percentile(sim.waits_served, 50), 1),
        "p90_wait_min": round(fairness.percentile(sim.waits_served, 90), 1),
        "unserved_waitlist_entries": len(sim.waits_unserved),
        "jain_index_allocation_share": round(fairness.jain_index(share[u] for u in users), 4),
        "gini_granted_hours": round(fairness.gini(sim.granted_hours.get(u, 0.0) for u in users), 4),
        "shortened_requests": c["shortened_requests"],
        "conflicting_bookings": count_conflicts(sim.all_res),
    }
    return SimulationReport(
        label=label, policy=policy.to_dict(),
        options={k: v for k, v in options.__dict__.items()},
        period=(start.isoformat(), end.isoformat()), kpis=kpis,
        rejections=dict(sim.rej.most_common()), assumptions=ASSUMPTIONS,
        complete=complete, warnings=warnings,
    )


def compare(baseline: SimulationReport, candidate: SimulationReport) -> pd.DataFrame:
    """Side-by-side KPI table with the change from baseline to candidate."""
    rows = []
    for k, b in baseline.kpis.items():
        cnd = candidate.kpis.get(k)
        delta = (cnd - b) if isinstance(b, (int, float)) and isinstance(cnd, (int, float)) else None
        rows.append({"kpi": k, baseline.label: b, candidate.label: cnd,
                     "change": round(delta, 4) if delta is not None else None})
    return pd.DataFrame(rows)
