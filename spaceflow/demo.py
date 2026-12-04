"""Seed a database with a demo tenant, accounts and SYNTHETIC booking history.

The history is produced by replaying synthetic demand through the real allocation and
waitlist logic, so forecasts, analytics and simulations have something to work on.
It is clearly synthetic and must not be presented as pilot results.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from .domain import ReservationStatus, Role
from .policy import Policy
from .security import hash_password
from .service import SpaceFlowService, _iso
from .simulation import SimulationOptions, run_replay
from .synthetic import TENANT, TZ, DemandConfig, demo_resources, generate_requests

DEMO_PASSWORD = "spaceflow-demo"   # local development only
DEMO_ACCOUNTS = {
    "admin": ("admin@demo.local", "Demo Admin", Role.ADMIN),
    "staff": ("staff@demo.local", "Front Desk", Role.STAFF),
    "member": ("member@demo.local", "Demo Member", Role.MEMBER),
}


def seed_demo(service: SpaceFlowService, weeks: int = 6, seed: int = 7) -> dict:
    now = service.now()
    ids = {}
    ids["admin"] = service.register_user(*DEMO_ACCOUNTS["admin"][:2], password=DEMO_PASSWORD, user_id="admin")
    policy = Policy(tenant_id=TENANT, timezone=TZ)
    service.create_tenant(TENANT, "Demo Central Library", ids["admin"], TZ, policy)
    for key in ("staff", "member"):
        email, name, role = DEMO_ACCOUNTS[key]
        ids[key] = service.register_user(email, name, password=DEMO_PASSWORD, user_id=key)
        service.add_member(ids["admin"], TENANT, ids[key], role)
    resources = demo_resources(TENANT)
    for r in resources:
        service.add_resource(ids["admin"], TENANT, r)

    # synthetic history ending yesterday
    from zoneinfo import ZoneInfo
    start_day = (now.astimezone(ZoneInfo(TZ)) - timedelta(days=weeks * 7)).date()
    cfg = DemandConfig(start=start_day, weeks=weeks, seed=seed, exam_weeks=(weeks - 2, weeks - 1))
    df = generate_requests(cfg, TENANT)
    df = df[df["start_at"] < now - timedelta(hours=1)]
    sim = run_replay(df, resources, policy, SimulationOptions())

    shared_hash = hash_password("synthetic-user-no-login")
    users = sorted(df["user_id"].unique())
    reservations = {r.reservation_id: r for r in sim.all_res}
    with service._tx() as conn:
        conn.executemany("INSERT INTO users VALUES (?,?,?,?)",
                         [(u, f"{u}@synthetic.local", f"Synthetic {u}", shared_hash) for u in users])
        conn.executemany("INSERT INTO memberships (tenant_id, user_id, role) VALUES (?,?,?)",
                         [(TENANT, u, Role.MEMBER.value) for u in users])
        for row in df.itertuples(index=False):
            outcome = sim.outcomes.get(row.request_id)
            if outcome is None:
                continue
            conn.execute("INSERT INTO requests VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (
                row.request_id, TENANT, row.user_id, _iso(row.requested_at.to_pydatetime()),
                _iso(row.start_at.to_pydatetime()), _iso(row.end_at.to_pydatetime()), int(row.group_size),
                row.resource_type, None, row.required_features or "", int(row.needs_accessible), outcome))
            res = reservations.get(f"r-{row.request_id}")
            if res is None:
                continue
            status = res.status
            if status == ReservationStatus.CHECKED_IN:
                status = ReservationStatus.COMPLETED
            conn.execute(
                "INSERT INTO reservations (reservation_id, tenant_id, user_id, resource_id, request_id, start_at, end_at,"
                " group_size, status, policy_version, created_at, checked_in_at, checkin_method, cancelled_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (res.reservation_id, TENANT, res.user_id, res.resource_id, row.request_id, _iso(res.start_at),
                 _iso(res.end_at), res.group_size, status.value, 1, _iso(res.created_at),
                 _iso(res.checked_in_at), "qr" if res.checked_in_at else None, _iso(res.cancelled_at)))
        for e in sim.waitlist.values():
            conn.execute("INSERT INTO waitlist (entry_id, tenant_id, request_id, user_id, joined_at, state) VALUES (?,?,?,?,?,?)",
                         (e.entry_id, TENANT, e.request.request_id, e.request.user_id, _iso(e.joined_at), e.state.value))
            if e.entry_id in sim.accepted_at:
                at = sim.accepted_at[e.entry_id]
                conn.execute(
                    "INSERT INTO decision_log (tenant_id, actor_id, action, subject_id, policy_version, outcome,"
                    " reason_codes, detail_json, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (TENANT, e.request.user_id, "offer_accept", e.entry_id, 1, "CONFIRMED", "OFFER_ACCEPTED",
                     json.dumps({"waited_minutes": round((at - e.joined_at).total_seconds() / 60, 1)}), _iso(at)))
        conn.execute(
            "INSERT INTO decision_log (tenant_id, actor_id, action, subject_id, policy_version, outcome, reason_codes,"
            " detail_json, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (TENANT, ids["admin"], "seed", None, 1, "OK", "", json.dumps({"synthetic_requests": len(df)}), _iso(now)))
    return {"tenant_id": TENANT, "accounts": {k: v[0] for k, v in DEMO_ACCOUNTS.items()},
            "password": DEMO_PASSWORD, "synthetic_requests": len(df), "resources": len(resources)}
