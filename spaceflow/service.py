"""Tenant-aware application service: the business operations behind the REST API.

Every public method takes the acting user and the tenant, and checks membership and role
on the server before doing anything (report section 4.8.1). A resource or reservation id
alone is never proof of access: every query also filters on tenant_id.

Mutations run inside `BEGIN IMMEDIATE` transactions, so availability is re-checked
atomically and two concurrent requests cannot both take the last exclusive resource.
"""

from __future__ import annotations

import json
import secrets
import uuid
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from . import fairness, forecasting, qr
from .allocation import allocate, rank_waitlist
from .db import connect, init_db
from .domain import (Request, Reservation, ReservationStatus, Resource, ResourceType, Role,
                     WaitlistEntry, WaitlistState)
from .policy import Policy
from .reason_codes import Reason
from .security import hash_password, verify_password
from .simulation import FCFS_BASELINE, SimulationOptions, compare, simulate


class ServiceError(Exception):
    status = 400

    def __init__(self, message: str, reason: str | None = None, detail: Any = None):
        super().__init__(message)
        self.message, self.reason, self.detail = message, reason, detail


class AccessDenied(ServiceError):
    status = 403


class NotFound(ServiceError):
    status = 404


class Conflict(ServiceError):
    status = 409


def _iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).isoformat() if dt else None


def _dt(text: str | None) -> datetime | None:
    return datetime.fromisoformat(text) if text else None


class SpaceFlowService:
    def __init__(self, db_path: str | Path, secret: str, clock: Callable[[], datetime] | None = None):
        self.db_path = str(db_path)
        self.secret = secret
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        init_db(self.db_path)

    # ------------------------------------------------------------ plumbing
    @contextmanager
    def _tx(self) -> Iterator[Any]:
        conn = connect(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @contextmanager
    def _read(self) -> Iterator[Any]:
        conn = connect(self.db_path)
        try:
            yield conn
        finally:
            conn.close()

    def now(self) -> datetime:
        return self.clock()

    def _role(self, conn, actor: str, tenant_id: str, allowed: Sequence[Role] = tuple(Role)) -> Role:
        row = conn.execute(
            "SELECT role FROM memberships WHERE tenant_id=? AND user_id=? AND status='active'",
            (tenant_id, actor)).fetchone()
        if row is None:
            raise AccessDenied("No active membership in this tenant", Reason.NOT_A_MEMBER.value)
        role = Role(row["role"])
        if role not in allowed:
            raise AccessDenied(f"Role '{role.value}' is not allowed to perform this action")
        return role

    def _log(self, conn, tenant_id: str, actor: str | None, action: str, subject: str | None,
             policy_version: int | None, outcome: str, reasons: Sequence[str], detail: Any = None) -> None:
        conn.execute(
            "INSERT INTO decision_log (tenant_id, actor_id, action, subject_id, policy_version, outcome,"
            " reason_codes, detail_json, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (tenant_id, actor, action, subject, policy_version, outcome, ",".join(reasons),
             json.dumps(detail, default=str) if detail is not None else None, _iso(self.now())))

    # ------------------------------------------------------------ tenants, users, roles
    def create_tenant(self, tenant_id: str, name: str, admin_user_id: str, timezone_name: str = "Asia/Kolkata",
                      policy: Policy | None = None) -> None:
        """Platform-operator action: provision a tenant with its first admin and policy v1."""
        with self._tx() as conn:
            conn.execute("INSERT INTO tenants (tenant_id, name, timezone) VALUES (?,?,?)",
                         (tenant_id, name, timezone_name))
            conn.execute("INSERT INTO memberships (tenant_id, user_id, role) VALUES (?,?,?)",
                         (tenant_id, admin_user_id, Role.ADMIN.value))
            p = policy or Policy(tenant_id=tenant_id, timezone=timezone_name)
            p = replace(p, tenant_id=tenant_id, version=1)
            conn.execute("INSERT INTO policies VALUES (?,?,?,?,?,1)",
                         (tenant_id, 1, p.to_json(), admin_user_id, _iso(self.now())))

    def register_user(self, email: str, display_name: str, password: str | None = None,
                      password_hash: str | None = None, user_id: str | None = None) -> str:
        if not password and not password_hash:
            raise ServiceError("A password is required")
        uid = user_id or f"u-{uuid.uuid4().hex[:12]}"
        with self._tx() as conn:
            try:
                conn.execute("INSERT INTO users VALUES (?,?,?,?)",
                             (uid, email.lower(), display_name, password_hash or hash_password(password)))
            except Exception as exc:
                raise Conflict("Email already registered") from exc
        return uid

    def authenticate(self, email: str, password: str) -> str | None:
        with self._read() as conn:
            row = conn.execute("SELECT user_id, password_hash FROM users WHERE email=?", (email.lower(),)).fetchone()
        if row and verify_password(password, row["password_hash"]):
            return row["user_id"]
        return None

    def add_member(self, actor: str, tenant_id: str, user_id: str, role: Role = Role.MEMBER) -> None:
        with self._tx() as conn:
            self._role(conn, actor, tenant_id, [Role.ADMIN])
            conn.execute("INSERT OR REPLACE INTO memberships (tenant_id, user_id, role) VALUES (?,?,?)",
                         (tenant_id, user_id, Role(role).value))
            self._log(conn, tenant_id, actor, "membership", user_id, None, "OK", [], {"role": Role(role).value})

    def me(self, user_id: str) -> dict:
        with self._read() as conn:
            u = conn.execute("SELECT user_id, email, display_name FROM users WHERE user_id=?", (user_id,)).fetchone()
            if u is None:
                raise NotFound("User not found")
            ms = conn.execute(
                "SELECT m.tenant_id, t.name, m.role FROM memberships m JOIN tenants t USING (tenant_id)"
                " WHERE m.user_id=? AND m.status='active' ORDER BY t.name", (user_id,)).fetchall()
        return {**dict(u), "memberships": [dict(m) for m in ms]}

    # ------------------------------------------------------------ resources and policy
    def add_resource(self, actor: str, tenant_id: str, resource: Resource) -> None:
        if resource.tenant_id != tenant_id:
            raise AccessDenied("Resource tenant does not match")
        with self._tx() as conn:
            self._role(conn, actor, tenant_id, [Role.ADMIN])
            conn.execute(
                "INSERT INTO resources (resource_id, tenant_id, location_id, name, type, capacity, features,"
                " accessible, active) VALUES (?,?,?,?,?,?,?,?,?)",
                (resource.resource_id, tenant_id, resource.location_id, resource.name, resource.type.value,
                 resource.capacity, ",".join(sorted(resource.features)), int(resource.accessible), int(resource.active)))

    def _resources(self, conn, tenant_id: str) -> list[Resource]:
        rows = conn.execute("SELECT * FROM resources WHERE tenant_id=? ORDER BY resource_id", (tenant_id,)).fetchall()
        return [Resource(r["resource_id"], r["tenant_id"], r["name"], ResourceType(r["type"]), r["capacity"],
                         r["location_id"], frozenset(f for f in r["features"].split(",") if f),
                         bool(r["accessible"]), bool(r["active"])) for r in rows]

    def list_resources(self, actor: str, tenant_id: str) -> list[dict]:
        with self._read() as conn:
            self._role(conn, actor, tenant_id)
            return [{"resource_id": r.resource_id, "name": r.name, "type": r.type.value, "capacity": r.capacity,
                     "location_id": r.location_id, "features": sorted(r.features), "accessible": r.accessible,
                     "active": r.active} for r in self._resources(conn, tenant_id)]

    def _policy(self, conn, tenant_id: str) -> Policy:
        row = conn.execute("SELECT config_json FROM policies WHERE tenant_id=? AND active=1", (tenant_id,)).fetchone()
        if row is None:
            raise NotFound("Tenant has no active policy")
        return Policy.from_dict(json.loads(row["config_json"]))

    def get_policy(self, actor: str, tenant_id: str) -> dict:
        with self._read() as conn:
            self._role(conn, actor, tenant_id)
            return self._policy(conn, tenant_id).to_dict()

    def update_policy(self, actor: str, tenant_id: str, changes: dict) -> dict:
        """Create and activate a new immutable policy version (old versions are kept)."""
        with self._tx() as conn:
            self._role(conn, actor, tenant_id, [Role.ADMIN])
            current = self._policy(conn, tenant_id)
            data = current.to_dict()
            data.update({k: v for k, v in changes.items() if k not in ("tenant_id", "version")})
            data["version"] = current.version + 1
            new = Policy.from_dict(data)
            conn.execute("UPDATE policies SET active=0 WHERE tenant_id=?", (tenant_id,))
            conn.execute("INSERT INTO policies VALUES (?,?,?,?,?,1)",
                         (tenant_id, new.version, new.to_json(), actor, _iso(self.now())))
            self._log(conn, tenant_id, actor, "policy_update", str(new.version), new.version, "OK", [], changes)
            return new.to_dict()

    # ------------------------------------------------------------ reservations
    def _active_reservations(self, conn, tenant_id: str, since: datetime) -> list[Reservation]:
        rows = conn.execute(
            "SELECT * FROM reservations WHERE tenant_id=? AND status IN ('held','confirmed','checked_in') AND end_at > ?",
            (tenant_id, _iso(since))).fetchall()
        return [self._row_to_res(r) for r in rows]

    @staticmethod
    def _row_to_res(r) -> Reservation:
        return Reservation(r["reservation_id"], r["tenant_id"], r["user_id"], r["resource_id"], _dt(r["start_at"]),
                           _dt(r["end_at"]), r["group_size"], ReservationStatus(r["status"]), r["policy_version"],
                           _dt(r["created_at"]), _dt(r["checked_in_at"]), _dt(r["cancelled_at"]))

    @staticmethod
    def _res_dict(r) -> dict:
        d = dict(r)
        d.pop("request_id", None)
        return d

    def _build_request(self, tenant_id: str, actor: str, body: dict, now: datetime) -> Request:
        try:
            start, end = _dt(body["start_at"]), _dt(body["end_at"])
        except (KeyError, ValueError) as exc:
            raise ServiceError("start_at and end_at must be ISO-8601 timestamps", Reason.INVALID_INTERVAL.value) from exc
        if start.tzinfo is None or end.tzinfo is None:
            raise ServiceError("Timestamps must include a timezone offset", Reason.INVALID_INTERVAL.value)
        return Request(
            request_id=f"q-{uuid.uuid4().hex[:12]}", tenant_id=tenant_id, user_id=actor,
            start_at=start, end_at=end, group_size=int(body.get("group_size", 1)),
            required_features=frozenset(body.get("required_features") or []),
            needs_accessible=bool(body.get("needs_accessible", False)),
            resource_type=body.get("resource_type") or None, resource_id=body.get("resource_id") or None,
            requested_at=now)

    def _store_request(self, conn, req: Request, outcome: str) -> None:
        conn.execute(
            "INSERT INTO requests VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (req.request_id, req.tenant_id, req.user_id, _iso(req.requested_at), _iso(req.start_at), _iso(req.end_at),
             req.group_size, req.resource_type.value if req.resource_type else None, req.resource_id,
             ",".join(sorted(req.required_features)), int(req.needs_accessible), outcome))

    def check_availability(self, actor: str, tenant_id: str, body: dict) -> dict:
        """Dry run of the allocator: which resources are feasible, and why others are not."""
        now = self.now()
        with self._read() as conn:
            self._role(conn, actor, tenant_id)
            req = self._build_request(tenant_id, actor, body, now)
            policy = self._policy(conn, tenant_id)
            result = allocate(req, self._resources(conn, tenant_id),
                              self._active_reservations(conn, tenant_id, now - timedelta(days=1)), policy, now)
        out = result.explain()
        out["waitlist_eligible"] = result.waitlist_eligible
        out["policy_version"] = policy.version
        return out

    def reserve(self, actor: str, tenant_id: str, body: dict, idempotency_key: str | None = None) -> dict:
        now = self.now()
        with self._tx() as conn:
            self._role(conn, actor, tenant_id)
            if idempotency_key:
                prev = conn.execute("SELECT response_json FROM idempotency_keys WHERE tenant_id=? AND user_id=? AND key=?",
                                    (tenant_id, actor, idempotency_key)).fetchone()
                if prev:
                    return json.loads(prev["response_json"])
            req = self._build_request(tenant_id, actor, body, now)
            policy = self._policy(conn, tenant_id)
            # load and allocate inside the write transaction = atomic re-check (section 3.9.1 step 5)
            result = allocate(req, self._resources(conn, tenant_id),
                              self._active_reservations(conn, tenant_id, now - timedelta(days=1)), policy, now)
            self._store_request(conn, req, result.reason.value)
            response: dict = {"outcome": result.reason.value, "policy_version": policy.version,
                              "explanation": result.explain(), "waitlist_eligible": result.waitlist_eligible}
            if result.ok:
                rid = f"r-{uuid.uuid4().hex[:12]}"
                conn.execute(
                    "INSERT INTO reservations (reservation_id, tenant_id, user_id, resource_id, request_id, start_at,"
                    " end_at, group_size, status, policy_version, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (rid, tenant_id, actor, result.resource.resource_id, req.request_id, _iso(req.start_at),
                     _iso(req.end_at), req.group_size, ReservationStatus.CONFIRMED.value, policy.version, _iso(now)))
                response["reservation"] = self._res_dict(conn.execute(
                    "SELECT * FROM reservations WHERE reservation_id=?", (rid,)).fetchone())
                subject = rid
            else:
                subject = req.request_id
            self._log(conn, tenant_id, actor, "reserve", subject, policy.version,
                      "CONFIRMED" if result.ok else "REJECTED", [result.reason.value], result.explain())
            if idempotency_key:
                conn.execute("INSERT INTO idempotency_keys VALUES (?,?,?,?)",
                             (tenant_id, actor, idempotency_key, json.dumps(response, default=str)))
            return response

    def _get_reservation(self, conn, tenant_id: str, reservation_id: str):
        row = conn.execute("SELECT * FROM reservations WHERE tenant_id=? AND reservation_id=?",
                           (tenant_id, reservation_id)).fetchone()
        if row is None:
            raise NotFound("Reservation not found")  # same answer for 'other tenant' and 'missing'
        return row

    def list_reservations(self, actor: str, tenant_id: str, scope: str = "mine") -> list[dict]:
        with self._read() as conn:
            role = self._role(conn, actor, tenant_id)
            if scope == "all" and role in (Role.STAFF, Role.ADMIN):
                rows = conn.execute("SELECT * FROM reservations WHERE tenant_id=? AND status!='held'"
                                    " ORDER BY start_at DESC LIMIT 500", (tenant_id,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM reservations WHERE tenant_id=? AND user_id=? AND status!='held'"
                                    " ORDER BY start_at DESC LIMIT 200", (tenant_id, actor)).fetchall()
            return [self._res_dict(r) for r in rows]

    def cancel(self, actor: str, tenant_id: str, reservation_id: str) -> dict:
        """Idempotent: cancelling twice returns the same cancelled reservation."""
        now = self.now()
        with self._tx() as conn:
            role = self._role(conn, actor, tenant_id)
            row = self._get_reservation(conn, tenant_id, reservation_id)
            if row["user_id"] != actor and role == Role.MEMBER:
                raise NotFound("Reservation not found")
            status = ReservationStatus(row["status"])
            if status == ReservationStatus.CANCELLED:
                return {"outcome": "ALREADY_CANCELLED", "reservation": self._res_dict(row)}
            if status != ReservationStatus.CONFIRMED:
                raise Conflict(f"A {status.value} reservation cannot be cancelled")
            conn.execute("UPDATE reservations SET status='cancelled', cancelled_at=? WHERE reservation_id=?",
                         (_iso(now), reservation_id))
            policy = self._policy(conn, tenant_id)
            self._log(conn, tenant_id, actor, "cancel", reservation_id, policy.version, "CANCELLED",
                      [Reason.CANCELLED_BY_MEMBER.value])
            offer = None
            if _dt(row["end_at"]) > now:
                offer = self._offer_capacity(conn, tenant_id, row["resource_id"], policy, now)
            return {"outcome": "CANCELLED", "reservation": self._res_dict(self._get_reservation(conn, tenant_id, reservation_id)),
                    "waitlist_offer": offer}

    # ------------------------------------------------------------ check-in
    def checkin_token(self, actor: str, tenant_id: str, reservation_id: str) -> dict:
        with self._read() as conn:
            self._role(conn, actor, tenant_id)
            row = self._get_reservation(conn, tenant_id, reservation_id)
            if row["user_id"] != actor:
                raise NotFound("Reservation not found")
            policy = self._policy(conn, tenant_id)
        start = _dt(row["start_at"])
        claims = qr.CheckinClaims(reservation_id, tenant_id, row["resource_id"],
                                  start - timedelta(minutes=15), start + timedelta(minutes=policy.checkin_grace_minutes))
        return {"token": qr.issue(self.secret, claims), "valid_from": _iso(claims.not_before),
                "valid_until": _iso(claims.expires_at)}

    def checkin(self, actor: str, tenant_id: str, token: str | None = None, reservation_id: str | None = None) -> dict:
        """QR check-in by the member (token), or staff-assisted check-in (reservation id)."""
        now = self.now()
        with self._tx() as conn:
            role = self._role(conn, actor, tenant_id)
            if token:
                try:
                    claims = qr.verify(self.secret, token, now)
                except qr.InvalidToken as exc:
                    raise ServiceError(f"Invalid check-in token: {exc}", "INVALID_TOKEN") from exc
                if claims.tenant_id != tenant_id:
                    raise AccessDenied("Token belongs to another tenant")
                rid, method = claims.reservation_id, "qr"
            elif reservation_id and role in (Role.STAFF, Role.ADMIN):
                rid, method = reservation_id, "staff"
            else:
                raise AccessDenied("Staff role required for check-in without a token")
            row = self._get_reservation(conn, tenant_id, rid)
            if method == "qr" and (row["user_id"] != actor or row["resource_id"] != claims.resource_id):
                raise AccessDenied("Token does not match this member's booking")
            status = ReservationStatus(row["status"])
            if status == ReservationStatus.CHECKED_IN:
                return {"outcome": "ALREADY_CHECKED_IN", "reservation": self._res_dict(row)}
            if status != ReservationStatus.CONFIRMED:
                raise Conflict(f"A {status.value} reservation cannot be checked in")
            policy = self._policy(conn, tenant_id)
            start = _dt(row["start_at"])
            if not (start - timedelta(minutes=15) <= now <= start + timedelta(minutes=policy.checkin_grace_minutes)):
                raise ServiceError("Outside the permitted check-in window", "OUTSIDE_CHECKIN_WINDOW")
            conn.execute("UPDATE reservations SET status='checked_in', checked_in_at=?, checkin_method=? WHERE reservation_id=?",
                         (_iso(now), method, rid))
            self._log(conn, tenant_id, actor, "checkin", rid, policy.version, "CHECKED_IN", [], {"method": method})
            return {"outcome": "CHECKED_IN", "reservation": self._res_dict(self._get_reservation(conn, tenant_id, rid))}

    # ------------------------------------------------------------ waitlist
    def join_waitlist(self, actor: str, tenant_id: str, body: dict) -> dict:
        now = self.now()
        with self._tx() as conn:
            self._role(conn, actor, tenant_id)
            req = self._build_request(tenant_id, actor, body, now)
            policy = self._policy(conn, tenant_id)
            result = allocate(req, self._resources(conn, tenant_id),
                              self._active_reservations(conn, tenant_id, now - timedelta(days=1)), policy, now)
            if result.ok:
                raise Conflict("Capacity is available: reserve directly instead", "CAPACITY_AVAILABLE")
            if not result.waitlist_eligible:
                raise ServiceError("Request is not eligible for the waitlist", result.reason.value, result.explain())
            self._store_request(conn, req, Reason.WAITLISTED.value)
            eid = f"w-{uuid.uuid4().hex[:12]}"
            conn.execute("INSERT INTO waitlist (entry_id, tenant_id, request_id, user_id, joined_at, state) VALUES (?,?,?,?,?,?)",
                         (eid, tenant_id, req.request_id, actor, _iso(now), WaitlistState.WAITING.value))
            self._log(conn, tenant_id, actor, "waitlist_join", eid, policy.version, "WAITING", [Reason.WAITLISTED.value])
            return {"entry_id": eid, "state": WaitlistState.WAITING.value, "joined_at": _iso(now)}

    def list_waitlist(self, actor: str, tenant_id: str) -> list[dict]:
        with self._read() as conn:
            role = self._role(conn, actor, tenant_id)
            q = ("SELECT w.*, r.start_at, r.end_at, r.resource_type, r.group_size FROM waitlist w"
                 " JOIN requests r USING (request_id) WHERE w.tenant_id=?")
            args: tuple = (tenant_id,)
            if role == Role.MEMBER:
                q += " AND w.user_id=?"
                args += (actor,)
            return [dict(r) for r in conn.execute(q + " ORDER BY w.joined_at DESC LIMIT 200", args).fetchall()]

    def _waiting_entries(self, conn, tenant_id: str, now: datetime) -> list[WaitlistEntry]:
        rows = conn.execute(
            "SELECT w.entry_id, w.joined_at, r.* FROM waitlist w JOIN requests r USING (request_id)"
            " WHERE w.tenant_id=? AND w.state='waiting'", (tenant_id,)).fetchall()
        entries = []
        for r in rows:
            req = Request(r["request_id"], tenant_id, r["user_id"], max(_dt(r["start_at"]), now), _dt(r["end_at"]),
                          r["group_size"], frozenset(f for f in r["required_features"].split(",") if f),
                          bool(r["needs_accessible"]), r["resource_type"], r["resource_id"], _dt(r["requested_at"]))
            if req.end_at - req.start_at >= timedelta(minutes=30):
                entries.append(WaitlistEntry(r["entry_id"], req, _dt(r["joined_at"])))
        return entries

    def _usage_hours(self, conn, tenant_id: str, now: datetime, days: int) -> dict[str, float]:
        rows = conn.execute(
            "SELECT user_id, start_at, end_at FROM reservations WHERE tenant_id=? AND status IN"
            " ('confirmed','checked_in','completed') AND created_at >= ?",
            (tenant_id, _iso(now - timedelta(days=days)))).fetchall()
        usage: dict[str, float] = {}
        for r in rows:
            usage[r["user_id"]] = usage.get(r["user_id"], 0.0) + (_dt(r["end_at"]) - _dt(r["start_at"])).total_seconds() / 3600
        return usage

    def _offer_capacity(self, conn, tenant_id: str, resource_id: str, policy: Policy, now: datetime) -> dict | None:
        """Offer released capacity to the highest-priority eligible waitlist entry (expiring hold)."""
        entries = self._waiting_entries(conn, tenant_id, now)
        if not entries:
            return None
        resource = next((r for r in self._resources(conn, tenant_id) if r.resource_id == resource_id), None)
        if resource is None:
            return None
        recent = [r["actor_id"] for r in conn.execute(
            "SELECT actor_id FROM decision_log WHERE tenant_id=? AND action='offer_accept' ORDER BY decision_id DESC LIMIT 20",
            (tenant_id,)).fetchall()][::-1]
        ranked = rank_waitlist(entries, resource, self._active_reservations(conn, tenant_id, now - timedelta(days=1)),
                               policy, now, self._usage_hours(conn, tenant_id, now, policy.fairness_window_days), recent)
        if not ranked:
            return None
        top = ranked[0]
        e = top.entry
        hold_id = f"h-{uuid.uuid4().hex[:12]}"
        expires = now + timedelta(minutes=policy.offer_expiry_minutes)
        conn.execute(
            "INSERT INTO reservations (reservation_id, tenant_id, user_id, resource_id, request_id, start_at, end_at,"
            " group_size, status, policy_version, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (hold_id, tenant_id, e.request.user_id, resource_id, e.request.request_id, _iso(e.request.start_at),
             _iso(e.request.end_at), e.request.group_size, ReservationStatus.HELD.value, policy.version, _iso(now)))
        conn.execute("UPDATE waitlist SET state='offered', offered_resource_id=?, hold_reservation_id=?, hold_expires_at=?"
                     " WHERE entry_id=?", (resource_id, hold_id, _iso(expires), e.entry_id))
        detail = {"score": round(top.score, 4), "components": top.components,
                  "ranked": [{"entry_id": x.entry.entry_id, "score": round(x.score, 4)} for x in ranked[:10]]}
        self._log(conn, tenant_id, None, "offer", e.entry_id, policy.version, "OFFERED", [Reason.OFFERED.value], detail)
        # Notification delivery (email/push) is out of scope for the prototype; the member sees it in the app.
        return {"entry_id": e.entry_id, "user_id": e.request.user_id, "resource_id": resource_id,
                "hold_expires_at": _iso(expires), **detail}

    def respond_offer(self, actor: str, tenant_id: str, entry_id: str, accept: bool) -> dict:
        now = self.now()
        with self._tx() as conn:
            self._role(conn, actor, tenant_id)
            w = conn.execute("SELECT * FROM waitlist WHERE tenant_id=? AND entry_id=?", (tenant_id, entry_id)).fetchone()
            if w is None or w["user_id"] != actor:
                raise NotFound("Waitlist entry not found")
            state = WaitlistState(w["state"])
            policy = self._policy(conn, tenant_id)
            if state == WaitlistState.ACCEPTED and accept:   # idempotent repeat
                return {"outcome": "ALREADY_ACCEPTED", "reservation": self._res_dict(
                    self._get_reservation(conn, tenant_id, w["hold_reservation_id"]))}
            if state != WaitlistState.OFFERED:
                raise Conflict(f"No open offer (entry is {state.value})")
            if now > _dt(w["hold_expires_at"]):
                self._close_offer(conn, tenant_id, w, WaitlistState.EXPIRED, policy, now)
                raise Conflict("Offer has expired", Reason.OFFER_EXPIRED.value)
            if accept:
                conn.execute("UPDATE reservations SET status='confirmed', created_at=? WHERE reservation_id=?",
                             (_iso(now), w["hold_reservation_id"]))
                conn.execute("UPDATE waitlist SET state='accepted' WHERE entry_id=?", (entry_id,))
                self._log(conn, tenant_id, actor, "offer_accept", entry_id, policy.version, "CONFIRMED",
                          [Reason.OFFER_ACCEPTED.value], {"waited_minutes": round((now - _dt(w["joined_at"])).total_seconds() / 60, 1)})
                return {"outcome": "ACCEPTED", "reservation": self._res_dict(
                    self._get_reservation(conn, tenant_id, w["hold_reservation_id"]))}
            nxt = self._close_offer(conn, tenant_id, w, WaitlistState.DECLINED, policy, now)
            return {"outcome": "DECLINED", "next_offer": nxt}

    def _close_offer(self, conn, tenant_id: str, w, state: WaitlistState, policy: Policy, now: datetime) -> dict | None:
        conn.execute("UPDATE reservations SET status='cancelled', cancelled_at=? WHERE reservation_id=?",
                     (_iso(now), w["hold_reservation_id"]))
        conn.execute("UPDATE waitlist SET state=? WHERE entry_id=?", (state.value, w["entry_id"]))
        reason = Reason.OFFER_EXPIRED if state == WaitlistState.EXPIRED else Reason.OFFER_DECLINED
        self._log(conn, tenant_id, w["user_id"], f"offer_{state.value}", w["entry_id"], policy.version, state.value.upper(),
                  [reason.value])
        return self._offer_capacity(conn, tenant_id, w["offered_resource_id"], policy, now)

    def cancel_waitlist(self, actor: str, tenant_id: str, entry_id: str) -> dict:
        now = self.now()
        with self._tx() as conn:
            self._role(conn, actor, tenant_id)
            w = conn.execute("SELECT * FROM waitlist WHERE tenant_id=? AND entry_id=?", (tenant_id, entry_id)).fetchone()
            if w is None or w["user_id"] != actor:
                raise NotFound("Waitlist entry not found")
            if w["state"] == "offered":
                self._close_offer(conn, tenant_id, w, WaitlistState.CANCELLED, self._policy(conn, tenant_id), now)
            elif w["state"] == "waiting":
                conn.execute("UPDATE waitlist SET state='cancelled' WHERE entry_id=?", (entry_id,))
            return {"entry_id": entry_id, "state": "cancelled"}

    # ------------------------------------------------------------ background job
    def run_maintenance(self, tenant_id: str) -> dict:
        """Release missed check-ins, expire offers, complete finished bookings, time out stale waitlist entries.

        Release requires an actual missed deadline on a verified booking state; risk scores play no part.
        """
        now = self.now()
        summary = {"released": 0, "offers_expired": 0, "completed": 0, "waitlist_timed_out": 0, "offers_made": 0}
        with self._tx() as conn:
            policy = self._policy(conn, tenant_id)
            deadline = _iso(now - timedelta(minutes=policy.checkin_grace_minutes))
            for r in conn.execute("SELECT * FROM reservations WHERE tenant_id=? AND status='confirmed' AND start_at < ?",
                                  (tenant_id, deadline)).fetchall():
                conn.execute("UPDATE reservations SET status='released', cancelled_at=? WHERE reservation_id=?",
                             (_iso(now), r["reservation_id"]))
                self._log(conn, tenant_id, None, "release", r["reservation_id"], policy.version, "RELEASED",
                          [Reason.RELEASED_NO_SHOW.value])
                summary["released"] += 1
                if _dt(r["end_at"]) > now and self._offer_capacity(conn, tenant_id, r["resource_id"], policy, now):
                    summary["offers_made"] += 1
            for w in conn.execute("SELECT * FROM waitlist WHERE tenant_id=? AND state='offered' AND hold_expires_at < ?",
                                  (tenant_id, _iso(now))).fetchall():
                summary["offers_expired"] += 1
                if self._close_offer(conn, tenant_id, w, WaitlistState.EXPIRED, policy, now):
                    summary["offers_made"] += 1
            summary["completed"] = conn.execute(
                "UPDATE reservations SET status='completed' WHERE tenant_id=? AND status='checked_in' AND end_at <= ?",
                (tenant_id, _iso(now))).rowcount
            stale = conn.execute(
                "SELECT w.entry_id FROM waitlist w JOIN requests r USING (request_id) WHERE w.tenant_id=?"
                " AND w.state='waiting' AND r.end_at <= ?", (tenant_id, _iso(now + timedelta(minutes=30)))).fetchall()
            for s in stale:
                conn.execute("UPDATE waitlist SET state='cancelled' WHERE entry_id=?", (s["entry_id"],))
            summary["waitlist_timed_out"] = len(stale)
        return summary

    # ------------------------------------------------------------ admin: audit, analytics, forecasts, simulation
    def decisions(self, actor: str, tenant_id: str, limit: int = 100) -> list[dict]:
        with self._read() as conn:
            self._role(conn, actor, tenant_id, [Role.STAFF, Role.ADMIN])
            rows = conn.execute("SELECT * FROM decision_log WHERE tenant_id=? ORDER BY decision_id DESC LIMIT ?",
                                (tenant_id, limit)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["reason_codes"] = [x for x in d["reason_codes"].split(",") if x]
            d["detail"] = json.loads(d.pop("detail_json")) if d.get("detail_json") else None
            out.append(d)
        return out

    def analytics(self, actor: str, tenant_id: str, days: int = 28) -> dict:
        """Aggregate measures only; no individual histories are returned."""
        now = self.now()
        since = now - timedelta(days=days)
        with self._read() as conn:
            self._role(conn, actor, tenant_id, [Role.STAFF, Role.ADMIN])
            policy = self._policy(conn, tenant_id)
            resources = self._resources(conn, tenant_id)
            res = pd.read_sql_query(
                "SELECT user_id, resource_id, start_at, end_at, status, checked_in_at FROM reservations"
                " WHERE tenant_id=? AND status!='held' AND start_at >= ? AND start_at < ?",
                conn, params=(tenant_id, _iso(since), _iso(now)))
            req = pd.read_sql_query(
                "SELECT user_id, start_at, end_at, outcome FROM requests WHERE tenant_id=? AND requested_at >= ?",
                conn, params=(tenant_id, _iso(since)))
            wl = pd.read_sql_query("SELECT state FROM waitlist WHERE tenant_id=? AND joined_at >= ?",
                                   conn, params=(tenant_id, _iso(since)))
            waits = [json.loads(r["detail_json"])["waited_minutes"] for r in conn.execute(
                "SELECT detail_json FROM decision_log WHERE tenant_id=? AND action='offer_accept' AND created_at >= ?",
                (tenant_id, _iso(since))).fetchall()]
        oh = policy.opening_hours
        open_hours = (oh.close.hour + oh.close.minute / 60) - (oh.open.hour + oh.open.minute / 60)
        available = open_hours * days * sum(r.active for r in resources)
        attended = 0.0
        by_type: dict[str, float] = {}
        rtype = {r.resource_id: r.type.value for r in resources}
        if not res.empty:
            used = res[res["checked_in_at"].notna()]
            hrs = (pd.to_datetime(used["end_at"], format="ISO8601") - pd.to_datetime(used["checked_in_at"], format="ISO8601")
                   ).dt.total_seconds().clip(lower=0) / 3600
            attended = float(hrs.sum())
            by_type = hrs.groupby(used["resource_id"].map(rtype)).sum().round(1).to_dict()
        counts = res["status"].value_counts().to_dict() if not res.empty else {}
        used_n = counts.get("checked_in", 0) + counts.get("completed", 0)
        released = counts.get("released", 0)
        granted = req[req["outcome"] == "CONFIRMED"]
        dur = lambda d: (pd.to_datetime(d["end_at"], format="ISO8601") - pd.to_datetime(d["start_at"], format="ISO8601")).dt.total_seconds() / 3600
        share = fairness.allocation_share(
            dur(granted).groupby(granted["user_id"]).sum().to_dict() if not granted.empty else {},
            dur(req).groupby(req["user_id"]).sum().to_dict() if not req.empty else {})
        return {
            "period_days": days,
            "policy_version": policy.version,
            "requests": int(len(req)),
            "requests_by_outcome": req["outcome"].value_counts().to_dict() if not req.empty else {},
            "acceptance_rate_pct": round(100 * float((req["outcome"] == "CONFIRMED").mean()), 2) if len(req) else None,
            "reservations_by_status": counts,
            "utilisation_pct": round(100 * attended / available, 2) if available else None,
            "attended_hours_by_type": by_type,
            "no_show_rate_pct": round(100 * released / (released + used_n), 2) if (released + used_n) else None,
            "waitlist_by_state": wl["state"].value_counts().to_dict() if not wl.empty else {},
            "median_wait_min": round(fairness.percentile(waits, 50), 1) if waits else None,
            "p90_wait_min": round(fairness.percentile(waits, 90), 1) if waits else None,
            "jain_index_allocation_share": round(fairness.jain_index(share.values()), 4) if share else None,
        }

    def _history_frame(self, conn, tenant_id: str, start: datetime | None = None, end: datetime | None = None) -> pd.DataFrame:
        """Tenant-scoped event snapshot: requests joined with what actually happened."""
        q = ("SELECT q.request_id, q.tenant_id, q.user_id, q.requested_at, q.start_at, q.end_at, q.group_size,"
             " COALESCE(q.resource_type, res.type) AS resource_type, q.required_features, q.needs_accessible, q.outcome,"
             " r.checked_in_at, r.cancelled_at, r.status AS reservation_status"
             " FROM requests q LEFT JOIN reservations r ON r.request_id = q.request_id AND r.status != 'held'"
             " LEFT JOIN resources res ON res.tenant_id = q.tenant_id AND res.resource_id = q.resource_id"
             " WHERE q.tenant_id=?")
        args: list = [tenant_id]
        if start:
            q += " AND q.start_at >= ?"
            args.append(_iso(start))
        if end:
            q += " AND q.start_at < ?"
            args.append(_iso(end))
        df = pd.read_sql_query(q, conn, params=args)
        if df.empty:
            return df
        for c in ("requested_at", "start_at", "end_at", "checked_in_at", "cancelled_at"):
            df[c] = pd.to_datetime(df[c], utc=True, format="ISO8601")
        df["resource_type"] = df["resource_type"].fillna("seat")
        df["will_show"] = df["checked_in_at"].notna()
        df["arrival_delay_min"] = ((df["checked_in_at"] - df["start_at"]).dt.total_seconds() / 60).clip(lower=0)
        df["cancel_at"] = df["cancelled_at"].where(df["reservation_status"] == "cancelled")
        # behaviour of members whose request was never granted is unobserved: assume they would have come
        unobserved = df["reservation_status"].isna()
        median_delay = float(df.loc[df["will_show"], "arrival_delay_min"].median()) if df["will_show"].any() else 5.0
        df.loc[unobserved, "will_show"] = True
        df.loc[unobserved, "arrival_delay_min"] = median_delay
        df["calendar_flag"] = "regular"
        return df.sort_values("requested_at").reset_index(drop=True)

    def forecast(self, actor: str, tenant_id: str, calendar: dict[str, str] | None = None) -> dict:
        with self._read() as conn:
            self._role(conn, actor, tenant_id, [Role.STAFF, Role.ADMIN])
            policy = self._policy(conn, tenant_id)
            hist = self._history_frame(conn, tenant_id)
        if hist.empty:
            return {"status": "insufficient_history", "detail": "No requests recorded yet."}
        yesterday = (self.now().astimezone(ZoneInfo(policy.timezone)) - timedelta(days=1)).date()
        hist = hist[hist["start_at"].dt.tz_convert(policy.timezone).dt.date <= yesterday]
        if hist.empty:
            return {"status": "insufficient_history", "detail": "No completed days of history yet."}
        table = forecasting.build_demand_table(hist, policy.timezone, calendar, until=yesterday)
        try:
            ev = forecasting.rolling_origin_evaluation(table)
        except ValueError as exc:
            return {"status": "insufficient_history", "detail": str(exc)}
        fc = forecasting.forecast_next_week(table, ev, calendar)
        preds = fc.predictions.copy()
        preds["time_bucket"] = preds["time_bucket"].dt.strftime("%Y-%m-%dT%H:00")
        return {
            "status": "ok", "model": fc.model_name, "model_version": fc.model_version,
            "trained_until": fc.trained_until, "generated_at": fc.generated_at, "horizon_days": fc.horizon_days,
            "evaluation": ev.summary.reset_index().to_dict("records"),
            "peak_windows": [{"time_bucket": str(r.time_bucket), "predicted_demand": round(float(r.predicted_demand), 1)}
                             for r in forecasting.peak_windows(fc).itertuples()],
            "predictions": preds.drop(columns=["tenant_id"]).to_dict("records"),
            "note": "Predicted demand (requests per hour), shown separately from observed bookings; bands are 10th-90th percentile.",
        }

    def simulate(self, actor: str, tenant_id: str, candidate_changes: dict, start: str | None = None,
                 end: str | None = None) -> dict:
        """Replay history under the active policy, a FCFS baseline and the candidate. Read-only on live data."""
        with self._read() as conn:
            self._role(conn, actor, tenant_id, [Role.ADMIN])
            policy = self._policy(conn, tenant_id)
            resources = self._resources(conn, tenant_id)
            hist = self._history_frame(conn, tenant_id, _dt(start), _dt(end))
        if hist.empty:
            return {"status": "incomplete", "warnings": ["No historical events in the selected period."]}
        data = policy.to_dict()
        data.update({k: v for k, v in candidate_changes.items() if k not in ("tenant_id", "version")})
        data["version"] = policy.version  # a candidate is not a live version until approved
        candidate = Policy.from_dict(data)
        fcfs = simulate(hist, resources, policy, FCFS_BASELINE, "fcfs_baseline")
        base = simulate(hist, resources, policy, SimulationOptions(), "active_policy")
        cand = simulate(hist, resources, candidate, SimulationOptions(), "candidate_policy")
        table = compare(base, cand)
        table.insert(1, "fcfs_baseline", table["kpi"].map(fcfs.kpis))
        report = {
            "status": "ok" if base.complete else "incomplete",
            "run_id": f"sim-{secrets.token_hex(6)}",
            "period": base.period,
            "active_policy_version": policy.version,
            "candidate_changes": candidate_changes,
            "comparison": table.replace({np.nan: None}).to_dict("records"),
            "rejections": {"fcfs_baseline": fcfs.rejections, "active_policy": base.rejections,
                           "candidate_policy": cand.rejections},
            "assumptions": base.assumptions + [
                "Members whose requests were never granted are assumed to have arrived at the median delay."],
            "warnings": base.warnings,
            "live_data_modified": False,
        }
        with self._tx() as conn:
            conn.execute("INSERT INTO simulation_runs VALUES (?,?,?,?,?)",
                         (report["run_id"], tenant_id, actor, _iso(self.now()), json.dumps(report, default=str)))
        return report
