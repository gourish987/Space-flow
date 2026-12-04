"""Forecasting, risk-model and simulator validation."""

import numpy as np
import pandas as pd
import pytest

from spaceflow import forecasting
from spaceflow.noshow import RiskModel, build_features
from spaceflow.policy import Policy
from spaceflow.simulation import FCFS_BASELINE, SimulationOptions, compare, simulate
from spaceflow.synthetic import TENANT, DemandConfig, demo_resources, generate_requests


@pytest.fixture(scope="module")
def requests():
    return generate_requests(DemandConfig(weeks=4, exam_weeks=(3,)))


def test_metrics():
    y, p = np.array([1, 2, 3]), np.array([1, 2, 5])
    assert forecasting.mae(y, p) == pytest.approx(2 / 3)
    assert forecasting.rmse(y, p) == pytest.approx(np.sqrt(4 / 3))
    assert forecasting.wape(y, p) == pytest.approx(2 / 6)


def test_lag_features_never_look_at_the_future(requests):
    t = forecasting.build_demand_table(requests)
    row = t.dropna(subset=["lag_1w"]).iloc[50]
    week_ago = t[(t.resource_type == row.resource_type) & (t.hour == row.hour)
                 & (pd.to_datetime(t.date) == pd.to_datetime(row.date) - pd.Timedelta(days=7))]
    assert week_ago.observed_demand.iat[0] == row.lag_1w


def test_user_history_feature_is_leakage_safe(requests):
    X, y = build_features(requests, "no_show")
    assert (X["user_prior_count"] >= 0).all()
    first_rows = X[X["user_prior_count"] == 0]
    assert (first_rows["user_prior_rate"] == 0.25).all()   # prior only, no own label


def test_risk_model_beats_base_rate(requests):
    X, y = build_features(requests, "no_show")
    rep = RiskModel("logistic").fit_evaluate(X, y)
    assert rep.pr_auc > rep.base_rate          # better than random ranking
    assert 0 <= rep.brier <= 0.25


def test_simulator_invariants_and_determinism(requests):
    res = demo_resources()
    p = Policy(tenant_id=TENANT)
    a = simulate(requests, res, p, SimulationOptions(), "a")
    b = simulate(requests, res, p, SimulationOptions(), "b")
    assert a.kpis == b.kpis                            # identical inputs -> identical outputs
    assert a.kpis["conflicting_bookings"] == 0
    assert a.kpis["valid_requests"] == len(requests)
    fcfs = simulate(requests, res, p, FCFS_BASELINE, "fcfs")
    assert fcfs.kpis["served_via_waitlist"] == 0 and fcfs.kpis["no_show_releases"] == 0
    assert a.kpis["served_via_waitlist"] > 0
    table = compare(fcfs, a)
    assert set(table.columns) == {"kpi", "fcfs", "a", "change"}


def test_simulator_rejects_mixed_tenants(requests):
    mixed = requests.copy()
    mixed.loc[0, "tenant_id"] = "someone-else"
    with pytest.raises(PermissionError):
        simulate(mixed, demo_resources(), Policy(tenant_id=TENANT))


def test_small_snapshot_marked_incomplete(requests):
    r = simulate(requests.head(50), demo_resources(), Policy(tenant_id=TENANT))
    assert r.complete is False and r.warnings
