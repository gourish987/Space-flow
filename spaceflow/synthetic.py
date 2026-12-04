"""Synthetic shared-space demand for demos and tests.

SYNTHETIC DATA ONLY. It demonstrates the pipeline; it cannot establish real-world
performance (report section 3.7). Replace with authorised, de-identified pilot data.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from .domain import Resource, ResourceType

TENANT = "demo-library"
TZ = "Asia/Kolkata"


def demo_resources(tenant_id: str = TENANT) -> list[Resource]:
    res: list[Resource] = []
    for i in range(1, 25):
        feats = {"power"} if i % 2 == 0 else set()
        if i > 16:
            feats |= {"quiet"}
        res.append(Resource(f"seat-{i:02d}", tenant_id, f"Seat {i}", ResourceType.SEAT, 1, "reading-hall", frozenset(feats)))
    for i, cap in enumerate([4, 4, 6, 6], 1):
        res.append(Resource(f"table-{i}", tenant_id, f"Group table {i}", ResourceType.GROUP_TABLE, cap, "reading-hall", frozenset({"whiteboard"} if i > 2 else set())))
    for i in range(1, 4):
        res.append(Resource(f"room-{i}", tenant_id, f"Meeting room {i}", ResourceType.MEETING_ROOM, 8, "first-floor", frozenset({"projector", "whiteboard"})))
    for i in range(1, 3):
        res.append(Resource(f"access-{i}", tenant_id, f"Accessible desk {i}", ResourceType.ACCESSIBLE_SPACE, 2, "ground-floor", frozenset({"power"}), accessible=True))
    for i in range(1, 3):
        res.append(Resource(f"lab-{i}", tenant_id, f"Workstation {i}", ResourceType.EQUIPMENT_AREA, 1, "lab", frozenset({"workstation", "power"})))
    return res


@dataclass
class DemandConfig:
    start: date = date(2026, 8, 3)       # a Monday
    weeks: int = 6
    n_users: int = 400
    base_requests_per_day: float = 240.0
    exam_weeks: tuple[int, ...] = (4, 5)  # zero-based week numbers with exam demand
    exam_multiplier: float = 1.6
    weekend_multiplier: float = 0.45
    seed: int = 7


_TYPE_MIX = [
    (ResourceType.SEAT, 0.70),
    (ResourceType.GROUP_TABLE, 0.13),
    (ResourceType.MEETING_ROOM, 0.07),
    (ResourceType.ACCESSIBLE_SPACE, 0.04),
    (ResourceType.EQUIPMENT_AREA, 0.06),
]
# relative demand by local start hour (08..21)
_HOUR_PROFILE = np.array([0.5, 0.9, 1.2, 1.3, 1.1, 0.9, 1.0, 1.2, 1.2, 1.0, 0.8, 0.6, 0.4, 0.25])


def generate_requests(config: DemandConfig | None = None, tenant_id: str = TENANT) -> pd.DataFrame:
    """One row per booking request, including ground-truth behaviour used by the simulator.

    Columns: request_id, tenant_id, user_id, requested_at, start_at, end_at, group_size,
    resource_type, required_features, needs_accessible, calendar_flag, lead_time_hours,
    will_show, arrival_delay_min, cancel_at.
    """
    cfg = config or DemandConfig()
    rng = np.random.default_rng(cfg.seed)
    tz = ZoneInfo(TZ)

    # user traits: activity (some heavy bookers) and reliability
    activity = rng.pareto(3.0, cfg.n_users) + 0.5
    activity /= activity.sum()
    reliability = np.clip(rng.beta(6, 1.6, cfg.n_users), 0.2, 0.99)
    accessible_user = rng.random(cfg.n_users) < 0.04

    rows = []
    rid = 0
    for d in range(cfg.weeks * 7):
        day = cfg.start + timedelta(days=d)
        week = d // 7
        exam = week in cfg.exam_weeks
        mult = cfg.base_requests_per_day
        if day.weekday() >= 5:
            mult *= cfg.weekend_multiplier
        if exam:
            mult *= cfg.exam_multiplier
        n = rng.poisson(mult)
        hours = rng.choice(np.arange(8, 22), size=n, p=_HOUR_PROFILE / _HOUR_PROFILE.sum())
        users = rng.choice(cfg.n_users, size=n, p=activity)
        for h, u in zip(hours, users):
            rid += 1
            if accessible_user[u]:
                rtype = ResourceType.ACCESSIBLE_SPACE
            else:
                rtype = _TYPE_MIX[rng.choice(len(_TYPE_MIX), p=[p for _, p in _TYPE_MIX])][0]
            minute = int(rng.choice([0, 30]))
            start_local = datetime.combine(day, time(int(h), minute), tz)
            dur = int(rng.choice([60, 90, 120, 180, 240], p=[0.25, 0.2, 0.3, 0.17, 0.08]))
            close = datetime.combine(day, time(22, 0), tz)
            end_local = min(start_local + timedelta(minutes=dur), close)
            if end_local <= start_local:
                continue
            lead_h = float(min(rng.exponential(20.0), 13 * 24))
            requested = start_local - timedelta(hours=lead_h)
            if rtype == ResourceType.GROUP_TABLE:
                group = int(rng.integers(2, 7))
            elif rtype == ResourceType.MEETING_ROOM:
                group = int(rng.integers(3, 9))
            elif rtype == ResourceType.ACCESSIBLE_SPACE:
                group = int(rng.integers(1, 3))
            else:
                group = 1
            feats: list[str] = []
            if rtype == ResourceType.SEAT and rng.random() < 0.35:
                feats.append("power")
            if rtype == ResourceType.MEETING_ROOM and rng.random() < 0.5:
                feats.append("projector")
            if rtype == ResourceType.EQUIPMENT_AREA:
                feats.append("workstation")

            # no-show propensity rises with lead time, early mornings and late evenings
            p_show = reliability[u] - 0.004 * lead_h - (0.08 if h <= 9 else 0) - (0.06 if h >= 19 else 0) + (0.05 if exam else 0)
            p_show = float(np.clip(p_show, 0.05, 0.99))
            will_show = bool(rng.random() < p_show)
            cancel_at = pd.NaT
            if not will_show and rng.random() < 0.45 and lead_h > 1:
                cancel_at = requested + (start_local - requested) * float(rng.uniform(0.2, 0.95))
            arrival = float(abs(rng.normal(4, 6))) if will_show else np.nan
            rows.append({
                "request_id": f"q{rid:06d}",
                "tenant_id": tenant_id,
                "user_id": f"u{u:04d}",
                "requested_at": requested,
                "start_at": start_local,
                "end_at": end_local,
                "group_size": group,
                "resource_type": rtype.value,
                "required_features": ",".join(feats),
                "needs_accessible": bool(accessible_user[u]),
                "calendar_flag": "exam" if exam else ("weekend" if day.weekday() >= 5 else "regular"),
                "lead_time_hours": round(lead_h, 3),
                "will_show": will_show,
                "arrival_delay_min": round(arrival, 2) if will_show else np.nan,
                "cancel_at": cancel_at,
            })
    df = pd.DataFrame(rows)
    for col in ("requested_at", "start_at", "end_at", "cancel_at"):
        df[col] = pd.to_datetime(df[col], utc=True)
    return df.sort_values(["requested_at", "request_id"]).reset_index(drop=True)
