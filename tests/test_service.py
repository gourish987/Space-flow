"""Planned test cases TC-01 to TC-10 (report Table 20), plus supporting service tests."""

from __future__ import annotations

import hashlib
import sqlite3
import threading
from datetime import timedelta

import pytest

from spaceflow import qr
from spaceflow.demo import seed_demo
from spaceflow.domain import Resource, ResourceType, Role
from spaceflow.noshow import RiskModel, build_features
from spaceflow.service import AccessDenied, Conflict, NotFound, ServiceError, SpaceFlowService
from spaceflow.synthetic import generate_requests

from .conftest import PW_HASH, slot


# TC-01 / FR-01 --------------------------------------------------------------
def test_tc01_cross_tenant_access_denied(svc, clock):
    with pytest.raises(AccessDenied):
        svc.list_resources("m1", "B")
    with pytest.raises(AccessDenied):
        svc.reserve("m1", "B", slot(clock))
    rb = svc.reserve("mb", "B", slot(clock))["reservation"]["reservation_id"]
    # a reservation id alone is not proof of access, and reveals nothing
    with pytest.raises(NotFound):
        svc.cancel("admin-a", "A", rb)
    # tenant A cannot allocate tenant B's resource
    r = svc.reserve("m1", "A", slot(clock, resource_id="b-seat"))
    assert r["outcome"] != "CONFIRMED"
    # members cannot read the audit log or analytics
    with pytest.raises(AccessDenied):
        svc.decisions("m1", "A")
    with pytest.raises(AccessDenied):
        svc.analytics("m1", "A")


# TC-02 / FR-02 --------------------------------------------------------------
def test_tc02_invalid_capacity_rejected(svc, tmp_path):
    with pytest.raises(ValueError):
        Resource("bad", "A", "Bad", ResourceType.SEAT, 0)
    conn = sqlite3.connect(tmp_path / "test.db")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO resources (resource_id, tenant_id, name, type, capacity) VALUES ('x','A','x','seat',-1)")


def test_only_admin_configures_resources(svc):
    with pytest.raises(AccessDenied):
        svc.add_resource("staff-a", "A", Resource("s2", "A", "S2", ResourceType.SEAT, 1))


# TC-03 / FR-03 --------------------------------------------------------------
def test_tc03_concurrent_requests_for_last_seat(tmp_path, clock):
    s = SpaceFlowService(tmp_path / "c.db", "k", clock)
    s.register_user("a@x.test", "a", password_hash=PW_HASH, user_id="adm")
    s.create_tenant("T", "T", "adm")
    s.add_resource("adm", "T", Resource("only-seat", "T", "Only seat", ResourceType.SEAT, 1))
    users = [f"u{i}" for i in range(12)]
    for u in users:
        s.register_user(f"{u}@x.test", u, password_hash=PW_HASH, user_id=u)
        s.add_member("adm", "T", u)
    barrier = threading.Barrier(len(users))
    outcomes = []

    def go(u):
        barrier.wait()
        outcomes.append(s.reserve(u, "T", slot(clock, resource_type="seat"))["outcome"])

    threads = [threading.Thread(target=go, args=(u,)) for u in users]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert outcomes.count("CONFIRMED") == 1
    assert set(outcomes) == {"CONFIRMED", "WAITLISTED"}


# TC-04 / FR-03 --------------------------------------------------------------
def test_tc04_group_larger_than_capacity_excluded_with_reason(svc, clock):
    r = svc.check_availability("m1", "A", slot(clock, group_size=8))
    assert r["ranked_candidates"] == []
    assert all("CAPACITY_EXCEEDED" in codes for codes in r["rejections"].values() if "ACCESSIBILITY" not in codes)
    res = svc.reserve("m1", "A", slot(clock, group_size=8))
    assert res["outcome"] == "NO_FEASIBLE_RESOURCE" and "reservation" not in res
    assert svc.decisions("admin-a", "A")[0]["outcome"] == "REJECTED"


# TC-05 / FR-04 --------------------------------------------------------------
def test_tc05_qr_checkin_recorded_once(svc, clock):
    rid = svc.reserve("m1", "A", slot(clock, start_h=1))["reservation"]["reservation_id"]
    token = svc.checkin_token("m1", "A", rid)["token"]
    with pytest.raises(ServiceError):                    # too early: window opens 15 min before start
        svc.checkin("m1", "A", token=token)
    clock.advance(minutes=55)
    with pytest.raises(AccessDenied):                     # someone else's token
        svc.checkin("m2", "A", token=token)
    with pytest.raises(ServiceError):                     # tampered token
        svc.checkin("m1", "A", token=token[:-3] + "AAA")
    assert svc.checkin("m1", "A", token=token)["outcome"] == "CHECKED_IN"
    assert svc.checkin("m1", "A", token=token)["outcome"] == "ALREADY_CHECKED_IN"


def test_staff_assisted_checkin_and_members_cannot_use_it(svc, clock):
    rid = svc.reserve("m1", "A", slot(clock, start_h=0.1))["reservation"]["reservation_id"]
    with pytest.raises(AccessDenied):
        svc.checkin("m2", "A", reservation_id=rid)
    assert svc.checkin("staff-a", "A", reservation_id=rid)["reservation"]["checkin_method"] == "staff"


def test_qr_token_expiry():
    from datetime import datetime, timezone
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    t = qr.issue("s", qr.CheckinClaims("r", "T", "x", now, now + timedelta(minutes=15)))
    assert qr.verify("s", t, now + timedelta(minutes=5)).reservation_id == "r"
    with pytest.raises(qr.InvalidToken):
        qr.verify("s", t, now + timedelta(minutes=16))
    with pytest.raises(qr.InvalidToken):
        qr.verify("other-secret", t, now)


# TC-06 / FR-05 --------------------------------------------------------------
def test_tc06_cancel_is_idempotent(svc, clock):
    rid = svc.reserve("m1", "A", slot(clock))["reservation"]["reservation_id"]
    assert svc.cancel("m1", "A", rid)["outcome"] == "CANCELLED"
    assert svc.cancel("m1", "A", rid)["outcome"] == "ALREADY_CANCELLED"
    with pytest.raises(NotFound):
        svc.cancel("m2", "A", rid)  # another member's booking


def test_reserve_idempotency_key(svc, clock):
    a = svc.reserve("m1", "A", slot(clock), idempotency_key="k1")
    b = svc.reserve("m1", "A", slot(clock), idempotency_key="k1")
    assert a == b
    assert len(svc.list_reservations("m1", "A")) == 1


# TC-07 / FR-06 --------------------------------------------------------------
def test_tc07_released_capacity_offered_to_eligible_waitlist(svc, clock):
    seat = slot(clock, resource_type="seat")
    rid = svc.reserve("m1", "A", seat)["reservation"]["reservation_id"]
    assert svc.reserve("m2", "A", seat)["outcome"] == "WAITLISTED"
    e2 = svc.join_waitlist("m2", "A", seat)["entry_id"]
    clock.advance(minutes=5)
    e3 = svc.join_waitlist("m3", "A", seat)["entry_id"]
    # ineligible entry (needs a projector) must never be offered the seat
    with pytest.raises(ServiceError):
        svc.join_waitlist("m3", "A", slot(clock, resource_type="seat", required_features=["projector"]))

    out = svc.cancel("m1", "A", rid)
    assert out["waitlist_offer"]["entry_id"] == e2          # older request first, equal usage
    # while the hold exists nobody else can take the seat
    assert svc.reserve("m1", "A", seat)["outcome"] == "WAITLISTED"
    # offer expires -> next eligible member
    clock.advance(minutes=11)
    summary = svc.run_maintenance("A")
    assert summary["offers_expired"] == 1 and summary["offers_made"] == 1
    with pytest.raises(Conflict):
        svc.respond_offer("m2", "A", e2, True)
    acc = svc.respond_offer("m3", "A", e3, True)
    assert acc["outcome"] == "ACCEPTED" and acc["reservation"]["status"] == "confirmed"
    assert svc.respond_offer("m3", "A", e3, True)["outcome"] == "ALREADY_ACCEPTED"   # idempotent


def test_decline_moves_to_next(svc, clock):
    seat = slot(clock, resource_type="seat")
    rid = svc.reserve("m1", "A", seat)["reservation"]["reservation_id"]
    e2 = svc.join_waitlist("m2", "A", seat)["entry_id"]
    clock.advance(minutes=1)
    e3 = svc.join_waitlist("m3", "A", seat)["entry_id"]
    svc.cancel("m1", "A", rid)
    nxt = svc.respond_offer("m2", "A", e2, False)["next_offer"]
    assert nxt["entry_id"] == e3


# TC-08 / FR-07 --------------------------------------------------------------
def test_tc08_forecast_evaluation_with_baseline():
    from spaceflow import forecasting
    df = generate_requests()
    table = forecasting.build_demand_table(df)
    ev = forecasting.rolling_origin_evaluation(table)
    assert {"MAE", "RMSE", "WAPE"} <= set(ev.summary.columns)
    assert "seasonal_moving_average" in ev.summary.index
    assert ev.best_model in ev.summary.index
    fc = forecasting.forecast_next_week(table, ev)
    assert len(fc.predictions) == 7 * 14 * table["resource_type"].nunique()
    assert (fc.predictions["lower"] <= fc.predictions["predicted_demand"]).all()
    assert (fc.predictions["predicted_demand"] <= fc.predictions["upper"]).all()


# TC-09 / FR-08 --------------------------------------------------------------
def test_tc09_predicted_risk_never_denies_or_penalises(svc, clock):
    df = generate_requests()
    X, y = build_features(df, "no_show")
    model = RiskModel("logistic")
    model.fit_evaluate(X, y)
    risky = X.copy()
    risky["user_prior_rate"] = 0.99
    advice = model.advisory(risky.head(50))
    assert all(a["binding"] is False and a["suggested_action"] in ("none", "send_reminder") for a in advice)
    # allocation has no risk input: a member is served however risky a model thinks they are
    rid = svc.reserve("m1", "A", slot(clock, start_h=1))["reservation"]["reservation_id"]
    # release happens only after the real check-in deadline passes, never before
    clock.advance(minutes=60 + 14)
    assert svc.run_maintenance("A")["released"] == 0
    clock.advance(minutes=2)
    assert svc.run_maintenance("A")["released"] == 1
    assert svc.list_reservations("m1", "A")[0]["status"] == "released"


# TC-10 / FR-09 --------------------------------------------------------------
def _fingerprint(path) -> str:
    conn = sqlite3.connect(path)
    h = hashlib.sha256()
    for table in ("reservations", "requests", "waitlist", "policies"):
        for row in conn.execute(f"SELECT * FROM {table} ORDER BY 1"):
            h.update(repr(row).encode())
    conn.close()
    return h.hexdigest()


def test_tc10_simulation_does_not_modify_live_data(tmp_path):
    from datetime import datetime, timezone
    s = SpaceFlowService(tmp_path / "sim.db", "k", lambda: datetime(2026, 12, 5, 6, 0, tzinfo=timezone.utc))
    seed_demo(s, weeks=3)
    before = _fingerprint(tmp_path / "sim.db")
    report = s.simulate("admin", "demo-library", {"checkin_grace_minutes": 10, "max_active_bookings": 2})
    assert report["live_data_modified"] is False
    assert _fingerprint(tmp_path / "sim.db") == before
    kpis = {row["kpi"]: row for row in report["comparison"]}
    assert kpis["conflicting_bookings"]["active_policy"] == 0
    assert kpis["conflicting_bookings"]["candidate_policy"] == 0
    assert s.get_policy("admin", "demo-library")["version"] == 1   # candidate not applied
    with pytest.raises(AccessDenied):
        s.simulate("member", "demo-library", {})


# FR-10: explainable decisions and analytics ----------------------------------
def test_decisions_carry_policy_version_and_reason_codes(svc, clock):
    svc.reserve("m1", "A", slot(clock))
    svc.update_policy("admin-a", "A", {"checkin_grace_minutes": 10})
    svc.reserve("m2", "A", slot(clock, group_size=50))
    log = svc.decisions("admin-a", "A")
    assert log[0]["policy_version"] == 2 and log[0]["reason_codes"] == ["NO_FEASIBLE_RESOURCE"]
    assert any(d["action"] == "reserve" and d["policy_version"] == 1 and d["reason_codes"] == ["CONFIRMED"] for d in log)
    with pytest.raises(AccessDenied):
        svc.update_policy("staff-a", "A", {"checkin_grace_minutes": 5})


def test_authentication(svc):
    assert svc.authenticate("m1@x.test", "test-password") == "m1"
    assert svc.authenticate("m1@x.test", "wrong") is None
    assert [m["tenant_id"] for m in svc.me("m1")["memberships"]] == ["A"]


def test_seeded_demo_supports_dashboard(tmp_path):
    from datetime import datetime, timezone
    s = SpaceFlowService(tmp_path / "d.db", "k", lambda: datetime(2026, 12, 5, 6, 0, tzinfo=timezone.utc))
    seed_demo(s, weeks=4)
    a = s.analytics("staff", "demo-library")
    assert a["requests"] > 1000 and 0 < a["utilisation_pct"] < 100
    f = s.forecast("admin", "demo-library")
    assert f["status"] == "ok" and f["predictions"][0]["time_bucket"].startswith("2026-12-05")
