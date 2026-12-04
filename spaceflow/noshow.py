"""No-show and early-cancellation risk estimation (report section 3.8).

RESPONSIBLE USE: scores are advisory. They may drive optional reminders, admin insight and
aggregate planning. They must never cancel, deny or penalise a booking on their own;
automatic release requires an actual missed check-in deadline (see service.release_due).

Labels
  * no-show: confirmed, not cancelled beforehand, and not checked in within the grace period;
  * early cancellation: cancelled before the start time.
Features use only information available when the booking is made. The user's past
no-show rate is computed from *earlier* bookings only (expanding window, shifted).
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd
from sklearn.ensemble import GradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (average_precision_score, brier_score_loss, f1_score,
                             precision_score, recall_score)
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

NUMERIC = ["lead_time_hours", "duration_min", "hour", "dow", "group_size", "is_exam",
           "is_weekend", "user_prior_rate", "user_prior_count"]
TYPES = ["seat", "group_table", "quiet_zone", "meeting_room", "accessible_space", "equipment_area"]


def build_features(requests: pd.DataFrame, task: str = "no_show", grace_minutes: int = 15,
                   timezone: str = "Asia/Kolkata") -> tuple[pd.DataFrame, pd.Series]:
    """Return (X, y) ordered by request time. task is 'no_show' or 'early_cancel'."""
    df = requests.sort_values("requested_at").reset_index(drop=True).copy()
    cancelled = df["cancel_at"].notna() & (df["cancel_at"] < df["start_at"])
    if task == "no_show":
        df = df[~cancelled].copy()
        delay = df["arrival_delay_min"]
        y = (~df["will_show"].astype(bool)) | (delay.fillna(np.inf) > grace_minutes)
    elif task == "early_cancel":
        y = cancelled
    else:
        raise ValueError("task must be 'no_show' or 'early_cancel'")
    df["label"] = y.astype(int).to_numpy()

    local = df["start_at"].dt.tz_convert(timezone)
    X = pd.DataFrame({
        "lead_time_hours": (df["start_at"] - df["requested_at"]).dt.total_seconds() / 3600,
        "duration_min": (df["end_at"] - df["start_at"]).dt.total_seconds() / 60,
        "hour": local.dt.hour,
        "dow": local.dt.dayofweek,
        "group_size": df["group_size"],
        "is_exam": (df["calendar_flag"] == "exam").astype(int) if "calendar_flag" in df else 0,
        "is_weekend": (local.dt.dayofweek >= 5).astype(int),
    }, index=df.index)
    # leakage-safe user history: only outcomes of earlier bookings
    g = df.groupby("user_id")["label"]
    prior_sum = g.cumsum() - df["label"]
    prior_n = g.cumcount()
    X["user_prior_count"] = prior_n
    X["user_prior_rate"] = np.where(prior_n > 0, (prior_sum + 1) / (prior_n + 4), 0.25)  # smoothed
    for t in TYPES:
        X[f"type_{t}"] = (df["resource_type"] == t).astype(int)
    return X.reset_index(drop=True), df["label"].reset_index(drop=True)


@dataclass
class ClassifierReport:
    model_name: str
    threshold: float
    precision: float
    recall: float
    f1: float
    pr_auc: float
    brier: float
    base_rate: float
    calibration: pd.DataFrame

    def to_dict(self) -> dict:
        d = {k: v for k, v in self.__dict__.items() if k != "calibration"}
        d["calibration"] = self.calibration.to_dict("records")
        return d


def _calibration(y: np.ndarray, p: np.ndarray, bins: int = 5) -> pd.DataFrame:
    edges = np.linspace(0, 1, bins + 1)
    idx = np.clip(np.digitize(p, edges) - 1, 0, bins - 1)
    rows = []
    for b in range(bins):
        m = idx == b
        if m.any():
            rows.append({"bin": f"{edges[b]:.1f}-{edges[b+1]:.1f}", "n": int(m.sum()),
                         "mean_predicted": round(float(p[m].mean()), 3), "observed_rate": round(float(y[m].mean()), 3)})
    return pd.DataFrame(rows)


class RiskModel:
    """Chronological train / validation / test split; threshold tuned on validation only."""

    def __init__(self, kind: str = "logistic", seed: int = 0):
        self.kind = kind
        if kind == "logistic":
            self.model = make_pipeline(StandardScaler(), LogisticRegression(max_iter=1000))
        elif kind == "gradient_boosting":
            self.model = GradientBoostingClassifier(random_state=seed)
        else:
            raise ValueError(kind)
        self.threshold = 0.5
        self.columns: list[str] = []

    def fit_evaluate(self, X: pd.DataFrame, y: pd.Series, train: float = 0.6, valid: float = 0.2) -> ClassifierReport:
        n = len(X)
        a, b = int(n * train), int(n * (train + valid))
        self.columns = list(X.columns)
        self.model.fit(X.iloc[:a], y.iloc[:a])
        pv = self.predict_proba(X.iloc[a:b])
        grid = np.linspace(0.05, 0.95, 91)
        f1s = [f1_score(y.iloc[a:b], pv >= t, zero_division=0) for t in grid]
        self.threshold = float(grid[int(np.argmax(f1s))])
        # refit on train+valid, then report on the untouched, later test window
        self.model.fit(X.iloc[:b], y.iloc[:b])
        yt, pt = y.iloc[b:].to_numpy(), self.predict_proba(X.iloc[b:])
        pred = pt >= self.threshold
        return ClassifierReport(
            model_name=self.kind, threshold=round(self.threshold, 2),
            precision=round(precision_score(yt, pred, zero_division=0), 4),
            recall=round(recall_score(yt, pred, zero_division=0), 4),
            f1=round(f1_score(yt, pred, zero_division=0), 4),
            pr_auc=round(average_precision_score(yt, pt), 4),
            brier=round(brier_score_loss(yt, pt), 4),
            base_rate=round(float(yt.mean()), 4),
            calibration=_calibration(yt, pt),
        )

    def predict_proba(self, X: pd.DataFrame) -> np.ndarray:
        X = X.reindex(columns=self.columns, fill_value=0) if self.columns else X
        return self.model.predict_proba(X)[:, 1]

    def advisory(self, X: pd.DataFrame) -> list[dict]:
        """Scores with a suggested *optional* action. Never 'cancel' or 'deny'."""
        out = []
        for p in self.predict_proba(X):
            out.append({
                "risk": round(float(p), 3),
                "band": "high" if p >= self.threshold else ("medium" if p >= self.threshold / 2 else "low"),
                "suggested_action": "send_reminder" if p >= self.threshold else "none",
                "binding": False,
            })
        return out
