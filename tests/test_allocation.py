"""Unit tests for the allocation engine, policy and fairness metrics."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from spaceflow import fairness
from spaceflow.allocation import allocate, compatibility, priority, rank_waitlist
from spaceflow.domain import Request, Reservation, Resource, ResourceType, WaitlistEntry
from spaceflow.policy import Policy, PriorityWeights
from spaceflow.reason_codes import Reason

IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 12, 7, 9, 0, tzinfo=IST)
POLICY = Policy(tenant_id="T")


def req(rid="q1", user="u1", start_h=1, dur_h=2, **kw):
    s = NOW + timedelta(hours=start_h)
    return Request(rid, "T", user, s, s + timedelta(hours=dur_h), **kw)


SEAT = Resource("seat", "T", "Seat", ResourceType.SEAT, 1, features=frozenset({"power"}))
TABLE = Resource("table", "T", "Table", ResourceType.GROUP_TABLE, 6)
ACCESS = Resource("acc", "T", "Accessible", ResourceType.ACCESSIBLE_SPACE, 2, accessible=True)


def test_worked_example_priority_matches_report():
    # Report section 3.9.3: weights (0.5, 0.3, 0.2); A=(0.8,0.7,1.0) -> 0.81, B=(0.4,0.9,1.0) -> 0.67
    p = Policy(tenant_id="T", weights=PriorityWeights(0.5, 0.3, 0.2), ageing_horizon_minutes=100)
    assert priority(80, 0.7, 1.0, p) == pytest.approx(0.81)
    assert priority(40, 0.9, 1.0, p) == pytest.approx(0.67)


def test_negative_weights_rejected():
    with pytest.raises(ValueError):
        PriorityWeights(-0.1, 0.5, 0.5)


def test_capacity_must_be_positive():
    with pytest.raises(ValueError):
        Resource("x", "T", "x", ResourceType.SEAT, 0)


def test_tight_fit_preferred_and_accessible_kept_for_those_who_need_it():
    r = allocate(req(group_size=1), [TABLE, SEAT, ACCESS], [], POLICY, NOW)
    assert r.resource.resource_id == "seat"
    assert compatibility(ACCESS, req(group_size=2)) < compatibility(ACCESS, req(group_size=2, needs_accessible=True))


def test_hard_constraints_are_reported_per_resource():
    r = allocate(req(group_size=3, required_features={"power"}), [SEAT], [], POLICY, NOW)
    assert not r.ok
    assert set(r.rejections["seat"]) == {Reason.CAPACITY_EXCEEDED.value}
    r = allocate(req(needs_accessible=True), [SEAT, TABLE], [], POLICY, NOW)
    assert r.reason == Reason.NO_FEASIBLE_RESOURCE
    assert all(Reason.ACCESSIBILITY_MISMATCH.value in v for v in r.rejections.values())


def test_conflict_makes_request_waitlist_eligible():
    taken = Reservation("r1", "T", "u9", "seat", NOW + timedelta(hours=1), NOW + timedelta(hours=3))
    r = allocate(req(), [SEAT], [taken], POLICY, NOW)
    assert r.reason == Reason.WAITLISTED and r.waitlist_eligible


def test_request_level_rules():
    assert allocate(req(dur_h=4), [SEAT], [], POLICY, NOW).reason == Reason.DURATION_EXCEEDED
    assert allocate(req(start_h=24 * 20), [SEAT], [], POLICY, NOW).reason == Reason.ADVANCE_WINDOW_EXCEEDED
    assert allocate(req(start_h=14), [SEAT], [], POLICY, NOW).reason == Reason.OUTSIDE_OPENING_HOURS  # 23:00
    assert allocate(req(start_h=-3, dur_h=1), [SEAT], [], POLICY, NOW).reason == Reason.INVALID_INTERVAL


def test_booking_limit():
    existing = [Reservation(f"r{i}", "T", "u1", "table", NOW + timedelta(days=i + 1), NOW + timedelta(days=i + 1, hours=1))
                for i in range(3)]
    assert allocate(req(), [SEAT], existing, POLICY, NOW).reason == Reason.BOOKING_LIMIT


def test_other_tenant_resources_are_never_candidates():
    other = Resource("x", "OTHER", "x", ResourceType.SEAT, 1)
    assert not allocate(req(), [other], [], POLICY, NOW).ok


def test_waitlist_ranking_ageing_fairness_and_rotation():
    e_old = WaitlistEntry("e1", req("q1", "heavy"), NOW - timedelta(minutes=60))
    e_new = WaitlistEntry("e2", req("q2", "light"), NOW - timedelta(minutes=50))
    usage = {"heavy": 20.0, "light": 0.0}
    ranked = rank_waitlist([e_old, e_new], SEAT, [], POLICY, NOW, usage)
    assert ranked[0].entry.entry_id == "e2"   # fairness outweighs 10 minutes of extra waiting
    ranked = rank_waitlist([e_old, e_new], SEAT, [], POLICY, NOW, {})
    assert ranked[0].entry.entry_id == "e1"   # equal usage: older request first
    ranked = rank_waitlist([e_old, e_new], SEAT, [], POLICY, NOW, {}, recent_grantees=["heavy"] * 3)
    assert ranked[0].entry.entry_id == "e2"   # max consecutive grants -> rotation


def test_waitlist_excludes_ineligible_entries():
    big = WaitlistEntry("e1", req("q1", group_size=4), NOW)
    assert rank_waitlist([big], SEAT, [], POLICY, NOW) == []


def test_policy_versioning_and_roundtrip():
    p2 = POLICY.with_changes(checkin_grace_minutes=10)
    assert p2.version == 2 and POLICY.version == 1
    assert Policy.from_dict(p2.to_dict()) == p2


def test_fairness_metrics():
    assert fairness.jain_index([1, 1, 1, 1]) == pytest.approx(1.0)
    assert fairness.jain_index([1, 0, 0, 0]) == pytest.approx(0.25)
    assert fairness.gini([1, 1, 1]) == pytest.approx(0.0)
    assert fairness.gini([0, 0, 10]) > 0.6
