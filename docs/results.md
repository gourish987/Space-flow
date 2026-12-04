# Evaluation on synthetic data

> **Synthetic data only.** These numbers come from `spaceflow/synthetic.py`, generated with a fixed seed.
> They show that the pipeline works end to end. They are **not** pilot results and do not
> establish real-world performance (report sections 3.7 and 6.2). Regenerate with
> `python scripts/run_experiment.py`.

Data: 9955 booking requests over 6 weeks (exam weeks [4, 5]) for 35 resources.

## 1. Demand forecasting (rolling-origin, 7-day horizon)

Target: valid requests per resource group per hour. Mean over test folds; selected model: **gradient_boosting**.

| model | MAE | RMSE | WAPE |
|---|---|---|---|
| gradient_boosting | 1.7049 | 2.8832 | 0.4292 |
| seasonal_moving_average | 1.7701 | 2.952 | 0.4466 |
| random_forest | 1.7827 | 3.0207 | 0.4472 |
| linear_regression | 1.7944 | 2.9045 | 0.45 |

## 2. No-show and early-cancellation risk (chronological 60/20/20 split)

Threshold chosen on the validation window only. `base_rate` is the share of positives in the test window,
which is what PR-AUC should be compared with. These scores are advisory and never cancel a booking.

| task | model_name | threshold | precision | recall | f1 | pr_auc | brier | base_rate |
|---|---|---|---|---|---|---|---|---|
| no_show | logistic | 0.22 | 0.3319 | 0.438 | 0.3776 | 0.3443 | 0.1517 | 0.2012 |
| no_show | gradient_boosting | 0.23 | 0.3227 | 0.3804 | 0.3492 | 0.3245 | 0.1538 | 0.2012 |
| early_cancel | logistic | 0.12 | 0.1905 | 0.5505 | 0.283 | 0.1966 | 0.0944 | 0.1095 |
| early_cancel | gradient_boosting | 0.15 | 0.1967 | 0.4404 | 0.272 | 0.1943 | 0.0954 | 0.1095 |

## 3. Policy simulation (same demand replayed three ways)

* **FCFS baseline:** first come, first served, no automatic release, no waitlist.
* **SpaceFlow, baseline policy:** report Table 12 baseline (3 h max, 15 min grace, 3 active bookings, 10 min offers, 14-day window).
* **SpaceFlow, candidate policy:** Table 12 candidate (2 h, 10 min, 2, 5 min, 7 days).

| kpi | FCFS baseline | SpaceFlow, baseline policy | SpaceFlow, candidate policy |
|---|---|---|---|
| acceptance_rate_pct | 74.85 | 80.0 | 76.79 |
| utilisation_pct | 42.0 | 43.31 | 32.31 |
| no_show_rate_pct | 20.05 | 20.5 | 29.89 |
| no_show_releases | 0.0 | 1633.0 | 2285.0 |
| served_via_waitlist | 0.0 | 579.0 | 346.0 |
| reallocation_success_pct | 0.0 | 70.1 | 55.01 |
| median_wait_min | 0.0 | 256.6 | 228.2 |
| p90_wait_min | 0.0 | 847.5 | 830.5 |
| unserved_waitlist_entries | 0.0 | 722.0 | 296.0 |
| jain_index_allocation_share | 0.9725 | 0.9817 | 0.9816 |
| gini_granted_hours | 0.3226 | 0.31 | 0.2724 |
| conflicting_bookings | 0.0 | 0.0 | 0.0 |

How to read it: under FCFS there is no waitlist, so its wait and reallocation figures are 0 (not applicable).
Its `no_show_releases` is 0 because no-shows keep their space empty for the whole booking.
Utilisation counts attended hours over all open hours, including weekends.

Assumptions:
* Requests longer than the policy maximum are shortened to the maximum.
* Requests made before the advance window opens are re-made when it opens.
* Members arriving after the grace period lose the booking.
* Waitlist offers are answered with seeded random delays and acceptance, identical across policies.
* Members are assumed to behave as they did historically; real behaviour may change after a policy change.
