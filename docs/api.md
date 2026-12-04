# REST API

Interactive OpenAPI docs are generated at `http://127.0.0.1:8000/docs` when the server runs.

Every call except login and health needs `Authorization: Bearer <token>`. Every tenant-scoped call
also needs `X-Tenant-ID: <tenant>`. The server checks the membership and role on every call.

| Method | Endpoint | Role | Purpose |
|---|---|---|---|
| POST | `/api/auth/login` | public | Email and password in, bearer token out |
| GET | `/api/me` | any | Profile and memberships |
| GET | `/api/resources` | member | List resources |
| POST | `/api/resources` | admin | Add a resource |
| POST | `/api/members` | admin | Add a user to the tenant with a role |
| GET | `/api/availability` | member | Dry run: feasible resources ranked, and why others are not |
| POST | `/api/reservations` | member | Reserve. Send `Idempotency-Key` to make retries safe |
| GET | `/api/reservations?scope=mine\|all` | member / staff | Bookings (`all` needs staff) |
| POST | `/api/reservations/{id}/cancel` | owner or staff | Cancel (idempotent) and offer the space to the waitlist |
| GET | `/api/reservations/{id}/checkin-token` | owner | Signed QR token, valid from 15 min before start until the grace period ends |
| POST | `/api/checkin` | member (token) / staff (id) | Check in |
| POST | `/api/waitlist` | member | Join when the only obstacle is that capacity is taken |
| GET | `/api/waitlist` | member / staff | Waitlist entries |
| POST | `/api/waitlist/{id}/respond` | owner | `{"accept": true}` or `false` |
| POST | `/api/waitlist/{id}/cancel` | owner | Leave the waitlist |
| GET | `/api/forecast` | staff | Next-7-day demand forecast with model evaluation |
| GET | `/api/analytics?days=28` | staff | Aggregate KPIs (no individual histories) |
| POST | `/api/simulate` | admin | `{"changes": {...}, "start": ..., "end": ...}`, an isolated replay |
| GET / PUT | `/api/policy` | member / admin | Read the active policy, or publish a new version |
| GET | `/api/decisions` | staff | Decision log with policy version and reason codes |
| POST | `/api/admin/maintenance` | staff | Run the release and expiry job now |

## Status codes

`200`/`201` success · `400` invalid input · `401` not signed in · `403` no membership or wrong role ·
`404` not found (also returned for another tenant's ids, so nothing leaks) · `409` conflict, such as no
capacity (the body says whether the request can join the waitlist) or an offer has expired.

Errors look like `{"error": "...", "reason": "REASON_CODE", "detail": {...}}`.

## Example

```bash
TOKEN=$(curl -s -X POST localhost:8000/api/auth/login -H 'Content-Type: application/json' \
  -d '{"email":"member@demo.local","password":"spaceflow-demo"}' | python -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s -X POST localhost:8000/api/reservations \
  -H "Authorization: Bearer $TOKEN" -H 'X-Tenant-ID: demo-library' -H 'Idempotency-Key: 1' \
  -H 'Content-Type: application/json' \
  -d '{"start_at":"2026-12-08T10:00:00+05:30","end_at":"2026-12-08T12:00:00+05:30","resource_type":"seat"}'
```

A rejected request returns its reason and the per-resource explanation:

```json
{"outcome": "WAITLISTED", "waitlist_eligible": true, "policy_version": 1,
 "explanation": {"rejections": {"seat-01": ["TIME_CONFLICT"], "...": []}, "ranked_candidates": []}}
```
