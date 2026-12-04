"""Versioned tenant policy (report Table 12 / Appendix B)."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, replace
from datetime import time

from .domain import OpeningHours


@dataclass(frozen=True)
class PriorityWeights:
    """Weights of P = w1*W + w2*F + w3*C (report section 3.9.2). Must be non-negative."""

    waiting: float = 0.5        # w1: normalised waiting time
    fairness: float = 0.3       # w2: fairness adjustment (less recent usage -> higher)
    compatibility: float = 0.2  # w3: resource compatibility

    def __post_init__(self) -> None:
        for name, value in asdict(self).items():
            if value < 0:
                raise ValueError(f"Priority weight '{name}' must be non-negative")


@dataclass(frozen=True)
class Policy:
    """An immutable policy snapshot. Change it with `with_changes`, which bumps the version."""

    tenant_id: str
    version: int = 1
    max_duration_minutes: int = 180
    checkin_grace_minutes: int = 15
    max_active_bookings: int = 3
    offer_expiry_minutes: int = 10
    advance_window_days: int = 14
    opening_hours: OpeningHours = field(default_factory=OpeningHours)
    timezone: str = "Asia/Kolkata"
    weights: PriorityWeights = field(default_factory=PriorityWeights)
    ageing_enabled: bool = True
    ageing_horizon_minutes: int = 120   # waiting time at which W saturates at 1.0
    fairness_window_days: int = 14      # usage lookback for the fairness term
    max_consecutive_grants: int = 3     # anti-starvation: grants in a row before a forced rotation
    staff_override_enabled: bool = True

    def __post_init__(self) -> None:
        positive = {
            "max_duration_minutes": self.max_duration_minutes,
            "max_active_bookings": self.max_active_bookings,
            "offer_expiry_minutes": self.offer_expiry_minutes,
            "advance_window_days": self.advance_window_days,
            "ageing_horizon_minutes": self.ageing_horizon_minutes,
        }
        for name, value in positive.items():
            if value <= 0:
                raise ValueError(f"Policy field '{name}' must be positive")
        if self.checkin_grace_minutes < 0:
            raise ValueError("checkin_grace_minutes cannot be negative")

    def with_changes(self, **changes) -> "Policy":
        changes.setdefault("version", self.version + 1)
        return replace(self, **changes)

    def to_dict(self) -> dict:
        data = asdict(self)
        data["opening_hours"] = {
            "open": self.opening_hours.open.strftime("%H:%M"),
            "close": self.opening_hours.close.strftime("%H:%M"),
        }
        return data

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True)

    @classmethod
    def from_dict(cls, data: dict) -> "Policy":
        data = dict(data)
        oh = data.pop("opening_hours", None)
        if isinstance(oh, dict):
            data["opening_hours"] = OpeningHours(
                open=time.fromisoformat(oh["open"]), close=time.fromisoformat(oh["close"])
            )
        w = data.pop("weights", None)
        if isinstance(w, dict):
            data["weights"] = PriorityWeights(**w)
        return cls(**data)
