"""Shared fixtures for the Night Watch tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.session import Session, SessionRegistry

PROBLEM_SET_DIR = Path(__file__).resolve().parent.parent / "problem_set"


@pytest.fixture
def registry() -> SessionRegistry:
    return SessionRegistry()


@pytest.fixture
async def session():
    """A night with a short gap timeout so tests stay fast."""
    s = Session(session_id="T-1", gap_timeout_ms=150)
    try:
        yield s
    finally:
        # Stop the worker before the event loop closes, otherwise asyncio
        # complains that a task was destroyed while pending.
        await s.close()


def make_event(seq: int, event_type: str = "LOGIN", **extra: Any) -> dict[str, Any]:
    """A minimal well-formed event."""
    ts = f"2026-12-10T22:{29 + seq:02d}:00+06:00"
    event: dict[str, Any] = {
        "session_id": "T-1",
        "seq": seq,
        "type": event_type,
        "ts": ts,
        "received_at": ts,
        "customer": {"id": "C-1", "segment": "SALARIED", "age_band": "26-35",
                    "account_age_days": 1460, "last_active_days": 1,
                    "avg_monthly_out": 30000, "home_geo": "Rajshahi"},
        "device_id": "D-1",
        "geo": "Dhaka",
        "success": True,
    }
    event.update(extra)
    return event


def load_night0() -> dict[str, Any]:
    """The practice night P-03 shipped with the problem statement."""
    path = PROBLEM_SET_DIR / "Night_Watch_Night_0.json"
    if not path.exists():
        pytest.skip(f"practice night not found at {path}")
    with path.open(encoding="utf-8") as fh:
        return json.load(fh)
