"""Fairness and access metrics (report Table 21)."""

from __future__ import annotations

from typing import Iterable, Mapping, Sequence

import numpy as np


def jain_index(values: Iterable[float]) -> float:
    """Jain's fairness index: (sum x)^2 / (n * sum x^2). 1.0 = perfectly equal, 1/n = one user gets all."""
    x = np.asarray(list(values), dtype=float)
    if x.size == 0 or not np.any(x):
        return 1.0
    return float(x.sum() ** 2 / (x.size * np.square(x).sum()))


def gini(values: Iterable[float]) -> float:
    """Gini coefficient of allocations: 0 = equal, approaching 1 = concentrated."""
    x = np.sort(np.asarray(list(values), dtype=float))
    if x.size == 0 or x.sum() == 0:
        return 0.0
    n = x.size
    cum = np.cumsum(x)
    return float((n + 1 - 2 * (cum.sum() / cum[-1])) / n)


def allocation_share(granted_hours: Mapping[str, float], requested_hours: Mapping[str, float]) -> dict[str, float]:
    """Per-user fraction of requested hours that was granted."""
    return {
        u: (granted_hours.get(u, 0.0) / req if req > 0 else 1.0)
        for u, req in requested_hours.items()
    }


def percentile(values: Sequence[float], q: float) -> float:
    return float(np.percentile(values, q)) if len(values) else 0.0


def wait_time_gap(waits_by_group: Mapping[str, Sequence[float]]) -> float:
    """Largest difference between group median waits (minutes)."""
    medians = [float(np.median(v)) for v in waits_by_group.values() if len(v)]
    return max(medians) - min(medians) if len(medians) >= 2 else 0.0


def starvation_count(waits: Sequence[float], threshold_minutes: float) -> int:
    """Entries that waited longer than the threshold without being served."""
    return int(sum(1 for w in waits if w >= threshold_minutes))
