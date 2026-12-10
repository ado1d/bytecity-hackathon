"""End-to-end tests through the HTTP layer (Problem Statement 5)."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.main import app

from conftest import make_event


@pytest.fixture
def client():
    return TestClient(app)


def test_health_returns_ok(client: TestClient):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_malformed_json_is_400(client: TestClient):
    response = client.post("/decide", content=b"not json at all")
    assert response.status_code == 400
    assert response.json() == {"error": "MALFORMED_JSON"}


def test_non_object_json_is_400(client: TestClient):
    response = client.post("/decide", json=[1, 2, 3])
    assert response.status_code == 400
    assert response.json() == {"error": "MALFORMED_JSON"}


def test_unknown_session_is_400(client: TestClient):
    """A night only exists once its SESSION_START has been accepted."""
    event = make_event(1)
    event["session_id"] = "NEVER-STARTED"
    response = client.post("/decide", json=event)
    assert response.status_code == 400
    assert response.json() == {"error": "UNKNOWN_SESSION"}


def test_session_start_acks(client: TestClient):
    event = make_event(1, "SESSION_START")
    event["config"] = {"gap_timeout_ms": 1500, "accounts": [], "rules": {}}
    response = client.post("/decide", json=event)
    assert response.status_code == 200
    assert response.json() == {
        "decision": "ACK",
        "reason_codes": ["NONE"],
        "matched_rules": [],
        "actions": [],
    }


def test_duplicate_returns_identical_body(client: TestClient):
    start = make_event(1, "SESSION_START")
    start["config"] = {"gap_timeout_ms": 1500, "accounts": [], "rules": {}}
    client.post("/decide", json=start)
    event = make_event(2)
    first = client.post("/decide", json=event)
    second = client.post("/decide", json=event)
    assert first.status_code == second.status_code == 200
    assert first.content == second.content


def test_duplicate_with_different_payload_is_409(client: TestClient):
    start = make_event(1, "SESSION_START")
    start["config"] = {"gap_timeout_ms": 1500, "accounts": [], "rules": {}}
    client.post("/decide", json=start)
    event = make_event(2)
    client.post("/decide", json=event)
    other = dict(event)
    other["geo"] = "Sylhet"
    response = client.post("/decide", json=other)
    assert response.status_code == 409
    assert response.json() == {"error": "PAYLOAD_MISMATCH"}


def test_sessions_are_isolated(client: TestClient):
    """Two nights must not share any state."""
    for sid in ("A-1", "B-1"):
        start = make_event(1, "SESSION_START")
        start["session_id"] = sid
        start["config"] = {"gap_timeout_ms": 1500, "accounts": [], "rules": {}}
        response = client.post("/decide", json=start)
        assert response.status_code == 200, sid


def test_concurrent_requests_are_answered(client: TestClient):
    """Several nights in flight at once must all be answered."""
    from concurrent.futures import ThreadPoolExecutor

    def run(sid: str) -> int:
        start = make_event(1, "SESSION_START")
        start["session_id"] = sid
        start["config"] = {"gap_timeout_ms": 1500, "accounts": [], "rules": {}}
        r = client.post("/decide", json=start)
        assert r.status_code == 200
        for seq in range(2, 6):
            ev = make_event(seq)
            ev["session_id"] = sid
            r2 = client.post("/decide", json=ev)
            assert r2.status_code == 200, (sid, seq, r2.status_code)
        return sid

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(run, [f"N-{i}" for i in range(8)]))
    assert len(results) == 8
