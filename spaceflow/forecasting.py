"""Demand forecasting (report sections 3.6-3.7 and 6.7.1).

Target: number of valid requests per tenant, resource group and hourly time bucket
(requested demand, not occupancy: completed bookings under-count demand when capacity
is limited). Every feature is available at prediction time for horizons up to 7 days:
calendar fields are known in advance and lag features look back at least one week.

Model selection is evidence-driven: candidates are compared with time-ordered,
rolling-origin evaluation and the seasonal baseline is kept unless a model beats it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from sklearn.ensemble import GradientBoostingRegressor, RandomForestRegressor
from sklearn.linear_model import Ridge

FEATURES = ["hour", "dow", "is_weekend", "is_exam", "lag_1w", "lag_2w", "same_slot_mean_2w"]
OPEN_HOURS = range(8, 22)
HORIZON_DAYS = 7


# ---------------------------------------------------------------- metrics

def mae(y: np.ndarray, yhat: np.ndarray) -> float:
    return float(np.mean(np.abs(np.asarray(y) - np.asarray(yhat))))


def rmse(y: np.ndarray, yhat: np.ndarray) -> float:
    return float(np.sqrt(np.mean(np.square(np.asarray(y) - np.asarray(yhat)))))


def wape(y: np.ndarray, yhat: np.ndarray) -> float:
    y = np.asarray(y, dtype=float)
    denom = np.abs(y).sum()
    return float(np.abs(y - np.asarray(yhat)).sum() / denom) if denom else float("nan")


# ---------------------------------------------------------------- data preparation

def build_demand_table(requests: pd.DataFrame, timezone: str = "Asia/Kolkata",
                       calendar: dict[str, str] | None = None, until=None) -> pd.DataFrame:
    """Aggregate request events into hourly buckets per resource group.

    Deduplicates on request_id, drops invalid intervals, fills empty open-hour buckets
    with zero and attaches a calendar flag per local date (`calendar` overrides the
    flags found in the events). `until` (a date) extends the table with zero-demand days
    up to that date, so a forecast made today starts today.
    """
    df = requests.drop_duplicates("request_id")
    df = df[df["end_at"] > df["start_at"]].copy()
    local = df["start_at"].dt.tz_convert(timezone)
    df["date"] = local.dt.date
    df["hour"] = local.dt.hour
    counts = df.groupby(["tenant_id", "resource_type", "date", "hour"]).size().rename("observed_demand")

    flags = {}
    if "calendar_flag" in df:
        flags = df.groupby("date")["calendar_flag"].agg(lambda s: s.mode().iat[0]).to_dict()
    if calendar:
        flags.update({pd.Timestamp(k).date(): v for k, v in calendar.items()})

    last = max(max(df["date"]), until) if until else max(df["date"])
    dates = pd.date_range(min(df["date"]), last, freq="D").date
    idx = pd.MultiIndex.from_product(
        [sorted(df["tenant_id"].unique()), sorted(df["resource_type"].unique()), dates, list(OPEN_HOURS)],
        names=["tenant_id", "resource_type", "date", "hour"],
    )
    table = counts.reindex(idx, fill_value=0).reset_index()
    table["calendar_flag"] = table["date"].map(flags).fillna("regular")
    return add_features(table)


def add_features(table: pd.DataFrame) -> pd.DataFrame:
    t = table.sort_values(["tenant_id", "resource_type", "date", "hour"]).copy()
    d = pd.to_datetime(t["date"])
    t["dow"] = d.dt.dayofweek
    t["is_weekend"] = (t["dow"] >= 5).astype(int)
    t["is_exam"] = (t["calendar_flag"] == "exam").astype(int)
    t["time_bucket"] = d + pd.to_timedelta(t["hour"], unit="h")
    g = t.groupby(["tenant_id", "resource_type", "dow", "hour"])["observed_demand"]
    # one row per (group, dow, hour) per week, so a shift of 1 inside the group = one week back
    t["lag_1w"] = g.shift(1)
    t["lag_2w"] = g.shift(2)
    t["same_slot_mean_2w"] = (t["lag_1w"] + t["lag_2w"]) / 2
    return t


# ---------------------------------------------------------------- models

class SeasonalMovingAverage:
    """Transparent baseline: mean of the same hour-of-week over the previous two weeks."""

    def fit(self, X: pd.DataFrame, y: pd.Series) -> "SeasonalMovingAverage":
        return self

    def predict(self, X: pd.DataFrame) -> np.ndarray:
        return X["same_slot_mean_2w"].to_numpy()


def candidate_models(seed: int = 0) -> dict[str, Callable[[], object]]:
    return {
        "seasonal_moving_average": SeasonalMovingAverage,
        "linear_regression": lambda: Ridge(alpha=1.0),
        "random_forest": lambda: RandomForestRegressor(n_estimators=150, min_samples_leaf=3, random_state=seed, n_jobs=-1),
        "gradient_boosting": lambda: GradientBoostingRegressor(random_state=seed),
    }


def _model_matrix(t: pd.DataFrame) -> pd.DataFrame:
    X = t[FEATURES].copy()
    X = pd.concat([X, pd.get_dummies(t["resource_type"], prefix="type", dtype=float)], axis=1)
    return X


@dataclass
class EvaluationResult:
    scores: pd.DataFrame                 # model x fold metrics
    summary: pd.DataFrame                # mean metrics per model
    best_model: str
    residual_quantiles: dict[str, tuple[float, float]] = field(default_factory=dict)


def rolling_origin_evaluation(table: pd.DataFrame, min_train_weeks: int = 1, seed: int = 0) -> EvaluationResult:
    """Train on all weeks before each origin, test on the following 7 days."""
    t = table.dropna(subset=["lag_2w"]).copy()
    if t.empty:
        raise ValueError("Need at least three weeks of history for evaluation")
    start = pd.Timestamp(min(t["date"]))
    end = pd.Timestamp(max(t["date"]))
    origins = []
    origin = start + pd.Timedelta(weeks=min_train_weeks)
    while origin + pd.Timedelta(days=HORIZON_DAYS - 1) <= end:
        origins.append(origin)
        origin += pd.Timedelta(weeks=1)
    if not origins:
        raise ValueError("Not enough history for a rolling-origin split")

    dates = pd.to_datetime(t["date"])
    X_all, y_all = _model_matrix(t), t["observed_demand"].astype(float)
    rows, residuals = [], {}
    for name, factory in candidate_models(seed).items():
        res_list = []
        for o in origins:
            tr = dates < o
            te = (dates >= o) & (dates < o + pd.Timedelta(days=HORIZON_DAYS))
            model = factory().fit(X_all[tr], y_all[tr])
            pred = np.clip(model.predict(X_all[te]), 0, None)
            y = y_all[te].to_numpy()
            res_list.append(y - pred)
            rows.append({"model": name, "origin": o.date(), "n": int(te.sum()),
                         "MAE": mae(y, pred), "RMSE": rmse(y, pred), "WAPE": wape(y, pred)})
        r = np.concatenate(res_list)
        residuals[name] = (float(np.quantile(r, 0.1)), float(np.quantile(r, 0.9)))
    scores = pd.DataFrame(rows)
    summary = scores.groupby("model")[["MAE", "RMSE", "WAPE"]].mean().sort_values("WAPE")
    best = summary.index[0]
    return EvaluationResult(scores, summary.round(4), best, residuals)


@dataclass
class Forecast:
    model_name: str
    model_version: str
    trained_until: str
    generated_at: str
    horizon_days: int
    predictions: pd.DataFrame  # time_bucket, resource_type, predicted_demand, lower, upper


def forecast_next_week(table: pd.DataFrame, evaluation: EvaluationResult,
                       future_calendar: dict[str, str] | None = None, seed: int = 0) -> Forecast:
    """Fit the selected model on all history and forecast the next 7 days.

    Intervals are empirical 10th-90th percentile residual bands from the evaluation.
    """
    hist = table.copy()
    last = pd.Timestamp(max(hist["date"]))
    future_dates = [(last + pd.Timedelta(days=i)).date() for i in range(1, HORIZON_DAYS + 1)]
    future_calendar = {pd.Timestamp(k).date(): v for k, v in (future_calendar or {}).items()}
    fut = pd.DataFrame([
        {"tenant_id": tid, "resource_type": rt, "date": d, "hour": h, "observed_demand": np.nan,
         "calendar_flag": future_calendar.get(d, "regular")}
        for tid in hist["tenant_id"].unique() for rt in hist["resource_type"].unique()
        for d in future_dates for h in OPEN_HOURS
    ])
    both = add_features(pd.concat([hist[fut.columns], fut], ignore_index=True))
    is_future = both["observed_demand"].isna()
    train = both[~is_future].dropna(subset=["lag_2w"])
    model = candidate_models(seed)[evaluation.best_model]().fit(_model_matrix(train), train["observed_demand"])
    Xf = _model_matrix(both[is_future]).reindex(columns=_model_matrix(train).columns, fill_value=0.0)
    pred = np.clip(model.predict(Xf), 0, None)
    lo, hi = evaluation.residual_quantiles[evaluation.best_model]
    out = both.loc[is_future, ["tenant_id", "resource_type", "time_bucket", "calendar_flag"]].copy()
    out["predicted_demand"] = pred.round(2)
    out["lower"] = np.clip(pred + lo, 0, None).round(2)
    out["upper"] = (pred + hi).round(2)
    now = datetime.now(ZoneInfo("UTC")).isoformat(timespec="seconds")
    return Forecast(evaluation.best_model, f"{evaluation.best_model}@{last.date()}", str(last.date()), now,
                    HORIZON_DAYS, out.reset_index(drop=True))


def peak_windows(forecast: Forecast, top: int = 5) -> pd.DataFrame:
    """Highest predicted-demand buckets across resource groups (peak risk windows)."""
    agg = forecast.predictions.groupby("time_bucket")[["predicted_demand"]].sum()
    return agg.sort_values("predicted_demand", ascending=False).head(top).reset_index()
