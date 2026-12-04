"""End-to-end tests of the REST API. Skipped when FastAPI / httpx are not installed."""

import importlib
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("SPACEFLOW_DB", str(tmp_path / "api.db"))
    monkeypatch.setenv("SPACEFLOW_SECRET", "api-test-secret")
    monkeypatch.setenv("SPACEFLOW_SEED_DEMO", "1")
    sys.modules.pop("spaceflow.api", None)
    api = importlib.import_module("spaceflow.api")
    from fastapi.testclient import TestClient
    with TestClient(api.app) as c:
        yield c


def login(client, who):
    r = client.post("/api/auth/login", json={"email": f"{who}@demo.local", "password": "spaceflow-demo"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}", "X-Tenant-ID": "demo-library"}


def test_member_flow(client):
    assert client.get("/api/health").json()["status"] == "ok"
    assert client.get("/api/resources").status_code == 401
    h = login(client, "member")
    assert len(client.get("/api/resources", headers=h).json()) > 10
    start = (datetime.now(timezone.utc) + timedelta(days=1)).replace(hour=5, minute=0, second=0, microsecond=0)
    body = {"start_at": start.isoformat(), "end_at": (start + timedelta(hours=2)).isoformat(), "resource_type": "seat"}
    avail = client.get("/api/availability", headers=h, params={"start_at": body["start_at"], "end_at": body["end_at"]})
    assert avail.status_code == 200
    r = client.post("/api/reservations", headers={**h, "Idempotency-Key": "abc"}, json=body)
    assert r.status_code == 201, r.text
    rid = r.json()["reservation"]["reservation_id"]
    again = client.post("/api/reservations", headers={**h, "Idempotency-Key": "abc"}, json=body)
    assert again.json()["reservation"]["reservation_id"] == rid
    assert client.get(f"/api/reservations/{rid}/checkin-token", headers=h).status_code == 200
    assert client.post(f"/api/reservations/{rid}/cancel", headers=h).json()["outcome"] == "CANCELLED"


def test_roles_and_tenant_header(client):
    h = login(client, "member")
    assert client.get("/api/analytics", headers=h).status_code == 403
    assert client.get("/api/resources", headers={**h, "X-Tenant-ID": "other"}).status_code == 403
    a = login(client, "admin")
    assert client.get("/api/analytics", headers=a).json()["requests"] > 0
    assert client.get("/api/forecast", headers=a).json()["status"] == "ok"
    sim = client.post("/api/simulate", headers=a, json={"changes": {"checkin_grace_minutes": 10}})
    assert sim.status_code == 200 and sim.json()["live_data_modified"] is False
    assert client.get("/").status_code == 200   # web client is served
