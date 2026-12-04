from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from spaceflow.domain import Resource, ResourceType, Role
from spaceflow.security import hash_password
from spaceflow.service import SpaceFlowService

IST = ZoneInfo("Asia/Kolkata")
PW = "test-password"
PW_HASH = hash_password(PW)


class Clock:
    def __init__(self, t: datetime):
        self.t = t

    def __call__(self) -> datetime:
        return self.t

    def advance(self, **kw) -> None:
        self.t = self.t + timedelta(**kw)


@pytest.fixture
def clock() -> Clock:
    return Clock(datetime(2026, 12, 7, 9, 0, tzinfo=IST))  # a Monday morning


@pytest.fixture
def svc(tmp_path, clock) -> SpaceFlowService:
    s = SpaceFlowService(tmp_path / "test.db", "test-secret", clock)
    for uid in ["admin-a", "staff-a", "m1", "m2", "m3", "admin-b", "mb"]:
        s.register_user(f"{uid}@x.test", uid, password_hash=PW_HASH, user_id=uid)
    s.create_tenant("A", "Library A", "admin-a")
    s.create_tenant("B", "Lab B", "admin-b")
    s.add_member("admin-a", "A", "staff-a", Role.STAFF)
    for m in ("m1", "m2", "m3"):
        s.add_member("admin-a", "A", m, Role.MEMBER)
    s.add_member("admin-b", "B", "mb", Role.MEMBER)
    s.add_resource("admin-a", "A", Resource("seat-1", "A", "Seat 1", ResourceType.SEAT, 1, features=frozenset({"power"})))
    s.add_resource("admin-a", "A", Resource("room-1", "A", "Room 1", ResourceType.MEETING_ROOM, 6, features=frozenset({"projector"})))
    s.add_resource("admin-a", "A", Resource("access-1", "A", "Accessible desk", ResourceType.ACCESSIBLE_SPACE, 2, accessible=True))
    s.add_resource("admin-b", "B", Resource("b-seat", "B", "B seat", ResourceType.SEAT, 1))
    return s


def slot(clock: Clock, start_h: float = 1, dur_h: float = 2, **extra) -> dict:
    start = clock.t + timedelta(hours=start_h)
    return {"start_at": start.isoformat(), "end_at": (start + timedelta(hours=dur_h)).isoformat(), **extra}
