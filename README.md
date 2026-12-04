# SpaceFlow

**Demand forecasting, fair allocation and policy simulation for shared spaces.**

SpaceFlow is a multi-tenant reservation and decision-support platform for libraries, labs,
coworking spaces and study centres. Members search, reserve, cancel, check in and join waitlists.
Administrators get demand forecasts, fairness-aware waitlist reallocation, explainable decision
logs, and a digital-twin simulator for testing policy changes before they go live.

> UCS503 Software Engineering Lab, Thapar Institute of Engineering and Technology. Team **Error 404** (3C81):
> Bhargav (1024031112), Gourish (1024031115), Anmol Vats (1024031110), Anhad (1024031108).
> Submitted to Sukhpal Singh, November 2026.
> The full report and slides are in [`docs/report/`](docs/report/).

## What it does

| Capability | How |
|---|---|
| Heterogeneous resources | Seats, group tables, quiet zones, meeting rooms, accessible spaces and equipment areas, each with capacity, features and accessibility. |
| Constrained allocation | Hard constraints first (capacity, features, accessibility, opening hours, duration, advance window, booking limit, maintenance, overlaps), and they are never relaxed. Feasible spaces are then ranked by fit. |
| Fair waitlist | Released capacity goes to the eligible entry with the highest `P = w1·W + w2·F + w3·C` (waiting time with ageing, recent-usage fairness, compatibility). Ties go to the oldest request. A max-consecutive-grants rule prevents starvation. Offers are expiring holds. |
| QR check-in and automatic release | Signed, expiring, booking-specific HMAC tokens. Staff-assisted check-in is also supported. Bookings without a check-in are released after the tenant's grace period and offered on. |
| Demand forecasting | Hourly requests per resource group. A seasonal moving average, ridge regression, random forest and gradient boosting are compared with rolling-origin evaluation (MAE, RMSE, WAPE). Forecasts include 10th to 90th percentile bands. |
| No-show and cancellation risk | Logistic regression and gradient boosting with leakage-safe features. Reports precision, recall, F1, PR-AUC, Brier score and calibration. **Advisory only:** a score never cancels, denies or penalises a booking. |
| Policy simulation | Discrete-event replay of recorded history under a FCFS baseline, the active policy and a candidate policy, all in isolated state. It reports utilisation, acceptance, no-shows, waits, reallocation, Jain's index, Gini and a conflict check. |
| Multi-tenancy and audit | Every call checks membership and role. Every query is tenant-scoped. Policies are immutable versions. Every decision logs its policy version and reason codes. |

## Quick start

Requires Python 3.10 or newer.

```bash
git clone https://github.com/gourish987/Space-flow.git
cd Space-flow
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt

# run the web app with a demo tenant and 6 weeks of SYNTHETIC history
SPACEFLOW_SEED_DEMO=1 SPACEFLOW_SECRET=change-me uvicorn spaceflow.api:app --reload
```

On Windows PowerShell, set the variables first: `$env:SPACEFLOW_SEED_DEMO="1"; $env:SPACEFLOW_SECRET="change-me"`.

Open <http://127.0.0.1:8000>. The API docs are at <http://127.0.0.1:8000/docs>.

| Demo account (local only) | Password | Can |
|---|---|---|
| `member@demo.local` | `spaceflow-demo` | Search, book, cancel, check in, waitlist |
| `staff@demo.local` | `spaceflow-demo` | Plus the dashboard, staff check-in and the release job |
| `admin@demo.local` | `spaceflow-demo` | Plus policies and policy simulation |

### Other commands

```bash
pytest -q                          # 40 tests, including TC-01 to TC-10 from the report
python scripts/run_experiment.py   # offline evaluation -> docs/results.md and results/*.csv
python scripts/seed_demo.py        # create spaceflow.db without starting the server
docker build -t spaceflow . && docker run -p 8000:8000 -e SPACEFLOW_SECRET=change-me spaceflow
```

### Configuration

| Variable | Default | Meaning |
|---|---|---|
| `SPACEFLOW_DB` | `spaceflow.db` | SQLite database file |
| `SPACEFLOW_SECRET` | random per start | Signs login and QR tokens. **Set it** outside development. |
| `SPACEFLOW_SEED_DEMO` | unset | `1` seeds the demo tenant into an empty database |
| `SPACEFLOW_MAINTENANCE_SECONDS` | `60` | How often missed check-ins are released and offers expired |

## Project layout

```
spaceflow/
  domain.py        entities: Resource, Request, Reservation, WaitlistEntry, roles and states
  policy.py        versioned tenant policy and priority weights (report Table 12, Appendix B)
  reason_codes.py  decision reason codes (Appendix A)
  allocation.py    hard constraints, compatibility, priority function, waitlist ranking
  fairness.py      Jain's index, Gini, allocation share, percentiles
  forecasting.py   demand table, features, candidate models, rolling-origin evaluation
  noshow.py        no-show and early-cancellation risk models (advisory)
  simulation.py    digital-twin discrete-event replay and KPI comparison
  qr.py            signed, expiring check-in tokens
  security.py      PBKDF2 password hashing, JWT access tokens
  db.py            SQLite schema (the Postgres version is in docs/schema.postgres.sql)
  service.py       tenant-aware business operations and transactions
  api.py           FastAPI REST API (report Table 16)
  synthetic.py     synthetic demand generator (demo and tests only)
  demo.py          seeds the demo tenant
frontend/          web client: plain HTML, CSS and JS with no build step
tests/             unit, service, model, simulator and API tests
scripts/           seed_demo.py, run_experiment.py
docs/              architecture and traceability, API, Postgres schema, results, report and slides
```

## Documentation

* [Architecture and requirement traceability](docs/architecture.md) maps each report section and FR to code and tests.
* [REST API](docs/api.md)
* [Results on synthetic data](docs/results.md)
* [PostgreSQL schema](docs/schema.postgres.sql), with an exclusion constraint against double booking and row-level security.

## Honest status

* **Data is synthetic.** The demo history and `docs/results.md` come from a seeded generator. They
  show that the pipeline works. They are not pilot results, and nothing here claims a real-world improvement.
* **Prototype database.** The app runs on SQLite. `docs/schema.postgres.sql` is the production design
  and has not been wired into the app yet.
* **Not yet included:** email and push notifications (offers show in the app), calendar import, SSO,
  native mobile apps, and drawing the QR image (the signed token is shown as text).

## Team

| Member | Area (report Table 22) |
|---|---|
| Bhargav | Backend, tenant and resource data model |
| Gourish | Frontend screens and booking workflow |
| Anmol Vats | Forecasting, allocation logic and evaluation |
| Anhad | Testing, simulation, documentation and integration |

## License

MIT. See [LICENSE](LICENSE).
