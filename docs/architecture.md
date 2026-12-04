# Architecture and traceability

SpaceFlow is a **modular monolith** (report section 3.1). One Python package holds clear module
boundaries. Each module maps to a part of the final report.

```
browser (frontend/)  --HTTPS + bearer token + X-Tenant-ID-->  spaceflow/api.py (FastAPI)
                                                                   |
                                                       spaceflow/service.py  (tenant + role checks, transactions)
                     ______________________________________________|_______________________________________
                    |                 |                |                 |                  |               |
              allocation.py     forecasting.py    noshow.py       simulation.py        qr.py          db.py
          (constraints, P=w1W+  (demand per hour, (advisory risk,  (discrete-event     (signed       (SQLite now,
           w2F+w3C, waitlist    rolling-origin    leakage-safe     replay, isolated    expiring      Postgres schema
           ranking)             evaluation)       features)        state, KPIs)        tokens)       in docs/)
                    \________________________ fairness.py (Jain, Gini, waits) ________________________/
```

The live booking service and the simulator call **the same** `allocate` and `rank_waitlist`
functions. A simulated policy therefore follows exactly the rules the live system would use.

## Module map

| Report section | Code |
|---|---|
| 1.8 terminology, Table 13 entities | `spaceflow/domain.py` |
| 2.3 business rules, 3.9 allocation algorithm, 3.9.2 priority function | `spaceflow/allocation.py` |
| 3.10 waitlist and reallocation, Table 11 states | `allocation.rank_waitlist`, `service._offer_capacity`, `service.respond_offer`, `service.run_maintenance` |
| 3.6–3.7 forecasting and preprocessing, Table 9 candidates | `spaceflow/forecasting.py` |
| 3.8 no-show and early-cancellation prediction | `spaceflow/noshow.py` |
| 3.11 digital twin and policy simulation, Table 12 parameters | `spaceflow/simulation.py`, `spaceflow/policy.py` |
| 4.4, 4.9 database design, Table 15 | `spaceflow/db.py`, `docs/schema.postgres.sql` |
| 4.5 signed expiring QR token | `spaceflow/qr.py` |
| 4.8 multi-tenancy, Table 14 | `service._role` (every call), tenant-scoped queries, simulator tenant check |
| 4.10 REST API, Table 16 | `spaceflow/api.py` |
| 4.11 security controls, Table 17 | `spaceflow/security.py` (PBKDF2 hashing, JWT), parameterised SQL, role checks |
| 5.2 test cases TC-01 to TC-10, Table 20 | `tests/test_service.py` (one test per case, named `test_tcNN_...`) |
| 6.7 metrics, Table 21 | `spaceflow/fairness.py`, `forecasting.mae/rmse/wape`, simulator KPIs |
| Appendix A reason codes | `spaceflow/reason_codes.py` |
| Appendix B policy defaults | `Policy` defaults in `spaceflow/policy.py` |
| 4.6 interface mockups (Figures 20–22) | `frontend/` (Book, My bookings, Dashboard, Policy simulation) |

## Requirement traceability

| Requirement | Where it is enforced | Test |
|---|---|---|
| FR-01 tenants, users, roles | `service._role`; NotFound for other tenants' ids | `test_tc01_*`, `test_only_admin_*` |
| FR-02 resources | `Resource.__post_init__`, `CHECK (capacity > 0)` | `test_tc02_*` |
| FR-03 search and reserve | `allocate` + `BEGIN IMMEDIATE` re-check | `test_tc03_*`, `test_tc04_*` |
| FR-04 QR / staff check-in | `qr.verify`, `service.checkin` | `test_tc05_*`, `test_staff_assisted_*` |
| FR-05 cancellation, no double allocation | idempotent `service.cancel`, holds count as capacity | `test_tc06_*`, `test_reserve_idempotency_key` |
| FR-06 waitlist, expiring offers | `rank_waitlist`, holds, `run_maintenance` | `test_tc07_*`, `test_decline_moves_to_next` |
| FR-07 forecasts and risk | `forecasting.py`, `noshow.py` | `test_tc08_*`, `test_risk_model_*` |
| FR-08 hard constraints never relaxed | `check_request` / `check_resource` run before any score | `test_tc09_*`, `test_hard_constraints_*` |
| FR-09 isolated replay | `simulation.simulate` (own state), read-only snapshot | `test_tc10_*`, `test_simulator_*` |
| FR-10 dashboards and decision logs | `service.analytics`, `decision_log` with policy version and reason codes | `test_decisions_carry_*` |

## Design decisions

* **Stack:** Python + FastAPI + SQLite for the prototype (report Table 8 asks the team to choose one
  stack and record it). Python keeps the API, forecasting and simulator in one language. The
  `docs/schema.postgres.sql` file is the production database design.
* **No solver yet.** Requests arrive one at a time, so a deterministic feasibility filter plus a
  ranking is exact for single-request allocation. OR-Tools is only worth adding for batch or
  recurring multi-resource allocation (report future work).
* **Exclusive resources.** Each resource takes one booking at a time. A group table is booked by a
  group, not shared seat by seat.
* **Predictions are advisory.** The allocator has no risk input. Release needs a real missed deadline.
* **Background job.** `run_maintenance` releases missed check-ins, expires offers, completes finished
  bookings and times out stale waitlist entries. The API runs it every 60 seconds.
