"""Core domain model (report Figure 9 / Table 13)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time
from enum import Enum


class Role(str, Enum):
    MEMBER = "member"
    STAFF = "staff"
    ADMIN = "admin"


class ResourceType(str, Enum):
    SEAT = "seat"                    # individual seat, single occupancy
    GROUP_TABLE = "group_table"      # variable group size
    QUIET_ZONE = "quiet_zone"
    MEETING_ROOM = "meeting_room"
    ACCESSIBLE_SPACE = "accessible_space"
    EQUIPMENT_AREA = "equipment_area"  # seat + equipment bundle


class ReservationStatus(str, Enum):
    HELD = "held"           # temporary hold for a pending waitlist offer
    CONFIRMED = "confirmed"
    CHECKED_IN = "checked_in"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    RELEASED = "released"   # released after missed check-in

    @property
    def holds_capacity(self) -> bool:
        return self in (ReservationStatus.HELD, ReservationStatus.CONFIRMED, ReservationStatus.CHECKED_IN)


class WaitlistState(str, Enum):
    WAITING = "waiting"
    OFFERED = "offered"
    ACCEPTED = "accepted"
    DECLINED = "declined"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class OpeningHours:
    """Daily opening hours in the tenant's local timezone."""

    open: time = time(8, 0)
    close: time = time(22, 0)


@dataclass
class Resource:
    resource_id: str
    tenant_id: str
    name: str
    type: ResourceType
    capacity: int
    location_id: str = "main"
    features: frozenset[str] = field(default_factory=frozenset)
    accessible: bool = False
    active: bool = True
    # (start, end) datetimes during which the resource cannot be booked
    maintenance: list[tuple[datetime, datetime]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.capacity <= 0:
            raise ValueError("Resource capacity must be a positive integer")
        self.features = frozenset(self.features)
        self.type = ResourceType(self.type)


@dataclass
class Request:
    """A member's request for a resource and time interval."""

    request_id: str
    tenant_id: str
    user_id: str
    start_at: datetime
    end_at: datetime
    group_size: int = 1
    required_features: frozenset[str] = field(default_factory=frozenset)
    needs_accessible: bool = False
    resource_type: ResourceType | None = None
    resource_id: str | None = None   # a specific resource, if the member chose one
    requested_at: datetime | None = None

    def __post_init__(self) -> None:
        self.required_features = frozenset(self.required_features)
        if self.resource_type is not None:
            self.resource_type = ResourceType(self.resource_type)

    @property
    def duration_minutes(self) -> float:
        return (self.end_at - self.start_at).total_seconds() / 60.0


@dataclass
class Reservation:
    reservation_id: str
    tenant_id: str
    user_id: str
    resource_id: str
    start_at: datetime
    end_at: datetime
    group_size: int = 1
    status: ReservationStatus = ReservationStatus.CONFIRMED
    policy_version: int = 1
    created_at: datetime | None = None
    checked_in_at: datetime | None = None
    cancelled_at: datetime | None = None

    def overlaps(self, start: datetime, end: datetime) -> bool:
        return self.start_at < end and start < self.end_at


@dataclass
class WaitlistEntry:
    entry_id: str
    request: Request
    joined_at: datetime
    state: WaitlistState = WaitlistState.WAITING
    offered_resource_id: str | None = None
    hold_expires_at: datetime | None = None
