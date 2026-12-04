"""Offline evaluation on SYNTHETIC data: forecasting, risk models and policy simulation.

Writes docs/results.md and CSV files under results/. No server or database needed.
Usage:  python scripts/run_experiment.py
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402

from spaceflow import forecasting  # noqa: E402
from spaceflow.noshow import RiskModel, build_features  # noqa: E402
from spaceflow.policy import Policy  # noqa: E402
from spaceflow.simulation import FCFS_BASELINE, ASSUMPTIONS, SimulationOptions, simulate  # noqa: E402
from spaceflow.synthetic import TENANT, DemandConfig, demo_resources, generate_requests  # noqa: E402

KPIS = ["acceptance_rate_pct", "utilisation_pct", "no_show_rate_pct", "no_show_releases", "served_via_waitlist",
        "reallocation_success_pct", "median_wait_min", "p90_wait_min", "unserved_waitlist_entries",
        "jain_index_allocation_share", "gini_granted_hours", "conflicting_bookings"]


def md(df: pd.DataFrame) -> str:
    cols = list(df.columns)
    lines = ["| " + " | ".join(map(str, cols)) + " |", "|" + "---|" * len(cols)]
    lines += ["| " + " | ".join("" if pd.isna(v) else str(v) for v in row) + " |" for row in df.itertuples(index=False)]
    return "\n".join(lines)


def main() -> None:
    out = ROOT / "results"
    out.mkdir(exist_ok=True)
    cfg = DemandConfig()
    df = generate_requests(cfg)
    res = demo_resources()
    print(f"{len(df)} synthetic requests over {cfg.weeks} weeks, {len(res)} resources")

    table = forecasting.build_demand_table(df)
    ev = forecasting.rolling_origin_evaluation(table)
    ev.scores.to_csv(out / "forecast_folds.csv", index=False)
    fc_md = md(ev.summary.reset_index())

    risk_rows = []
    for task in ("no_show", "early_cancel"):
        X, y = build_features(df, task)
        for kind in ("logistic", "gradient_boosting"):
            r = RiskModel(kind).fit_evaluate(X, y).to_dict()
            r.pop("calibration")
            risk_rows.append({"task": task, **r})
    risk = pd.DataFrame(risk_rows)
    risk.to_csv(out / "risk_models.csv", index=False)

    base = Policy(tenant_id=TENANT)
    cand = base.with_changes(max_duration_minutes=120, checkin_grace_minutes=10, max_active_bookings=2,
                             offer_expiry_minutes=5, advance_window_days=7)
    runs = [
        simulate(df, res, base, FCFS_BASELINE, "FCFS baseline"),
        simulate(df, res, base, SimulationOptions(), "SpaceFlow, baseline policy"),
        simulate(df, res, cand, SimulationOptions(), "SpaceFlow, candidate policy"),
    ]
    sim = pd.DataFrame({r.label: r.kpis for r in runs}).loc[KPIS].reset_index().rename(columns={"index": "kpi"})
    sim.to_csv(out / "simulation.csv", index=False)
    (out / "simulation_reports.json").write_text(json.dumps([r.to_dict() for r in runs], indent=2, default=str))

    text = f"""# Evaluation on synthetic data

> **Synthetic data only.** These numbers come from `spaceflow/synthetic.py`, generated with a fixed seed.
> They show that the pipeline works end to end. They are **not** pilot results and do not
> establish real-world performance (report sections 3.7 and 6.2). Regenerate with
> `python scripts/run_experiment.py`.

Data: {len(df)} booking requests over {cfg.weeks} weeks (exam weeks {list(cfg.exam_weeks)}) for {len(res)} resources.

## 1. Demand forecasting (rolling-origin, 7-day horizon)

Target: valid requests per resource group per hour. Mean over test folds; selected model: **{ev.best_model}**.

{fc_md}

## 2. No-show and early-cancellation risk (chronological 60/20/20 split)

Threshold chosen on the validation window only. `base_rate` is the share of positives in the test window,
which is what PR-AUC should be compared with. These scores are advisory and never cancel a booking.

{md(risk)}

## 3. Policy simulation (same demand replayed three ways)

* **FCFS baseline:** first come, first served, no automatic release, no waitlist.
* **SpaceFlow, baseline policy:** report Table 12 baseline (3 h max, 15 min grace, 3 active bookings, 10 min offers, 14-day window).
* **SpaceFlow, candidate policy:** Table 12 candidate (2 h, 10 min, 2, 5 min, 7 days).

{md(sim)}

How to read it: under FCFS there is no waitlist, so its wait and reallocation figures are 0 (not applicable).
Its `no_show_releases` is 0 because no-shows keep their space empty for the whole booking.
Utilisation counts attended hours over all open hours, including weekends.

Assumptions:
""" + "\n".join(f"* {a}" for a in ASSUMPTIONS) + "\n"
    (ROOT / "docs" / "results.md").write_text(text)
    print(text)


if __name__ == "__main__":
    main()
