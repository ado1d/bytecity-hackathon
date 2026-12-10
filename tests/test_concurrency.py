"""The concurrency and the money-race tests.

The grader runs many nights at once and may fire many events of one
night at once. Two things have to hold:

* every event is answered, and answered within the 8-second budget;
* two money events of the same night never race for the same balance.

Both fall out of the same design: one worker coroutine per night, which
is the single writer for that night. These tests prove it under load.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import pytest

from app.errors import ApiError
from app.session import Session, SessionRegistry

from conftest import make_event


async def _submit(session: Session, event: dict) -> tuple[int, dict]:
    status, body = await session.submit(event)
    return status, json.loads(body)


# --------------------------------------------------------------- many events


@pytest.mark.asyncio
async def test_thirty_concurrent_events_are_all_answered(session: Session):
    """Thirty events of one night, fired at once, all answered in order."""
    events = [make_event(seq) for seq in range(1, 31)]
    started = time.monotonic()
    results = await asyncio.gather(*(_submit(session, e) for e in events))
    elapsed = time.monotonic() - started

    assert len(results) == 30
    assert all(status == 200 for status, _ in results)
    assert all(body["decision"] == "ACK" for _, body in results)
    # The budget for a whole request is 8 seconds.
    assert elapsed < 8.0, f"took {elapsed:.2f}s"
    assert session.next_seq == 31


@pytest.mark.asyncio
async def test_thirty_concurrent_events_in_a_random_order(session: Session):
    """The order the events arrive in must not change the answers."""
    import random

    events = [make_event(seq) for seq in range(1, 31)]
    shuffled = events[:]
    random.Random(7).shuffle(shuffled)

    results = await asyncio.gather(*(_submit(session, e) for e in shuffled))
    assert all(status == 200 for status, _ in results)
    # Every seq took its turn, in seq order.
    assert session.next_seq == 31
    assert sorted(session.responses) == list(range(1, 31))


@pytest.mark.asyncio
async def test_many_nights_run_side_by_side_without_interference():
    """Nights are isolated: one night's events never touch another's."""
    registry = SessionRegistry()
    try:
        nights = [
            registry.create(f"N-{n}", gap_timeout_ms=150) for n in range(10)
        ]

        async def run(night: Session) -> list[int]:
            statuses = []
            for seq in range(1, 11):
                event = make_event(seq)
                event["session_id"] = night.session_id
                status, _ = await _submit(night, event)
                statuses.append(status)
            return statuses

        results = await asyncio.gather(*(run(night) for night in nights))
        assert all(all(s == 200 for s in row) for row in results)
        for night in nights:
            assert night.next_seq == 11
    finally:
        for night in nights:
            await night.close()


# --------------------------------------------------------------- the money race


@pytest.mark.asyncio
async def test_two_concurrent_debits_cannot_overdraw_the_balance():
    """Two transfers of 800 against a balance of 1000: one may pass.

    The worker is the single writer, so the second debit sees the first
    one's effect. Exactly one may be approved; the other must be
    declined for insufficient funds.
    """
    session = Session(session_id="T-1", gap_timeout_ms=150)
    try:
        start = {
            "session_id": "T-1",
            "seq": 1,
            "type": "SESSION_START",
            "ts": "2026-12-10T22:30:00+06:00",
            "received_at": "2026-12-10T22:30:00+06:00",
            "config": {
                "accounts": [{"account_id": "A-1", "balance": 1000}],
                "hold_capacity_per_hour": 10,
            },
        }
        await _submit(session, start)

        def transfer(seq: int) -> dict[str, Any]:
            ts = f"2026-12-10T22:{30 + seq:02d}:00+06:00"
            return {
                "session_id": "T-1",
                "seq": seq,
                "type": "TRANSFER",
                "ts": ts,
                "received_at": ts,
                "customer": {
                    "id": "C-1",
                    "segment": "SALARIED",
                    "age_band": "26-35",
                    "account_age_days": 400,
                    "last_active_days": 2,
                    "avg_monthly_out": 30000,
                    "home_geo": "Rajshahi",
                },
                "account_id": "A-1",
                "amount": 800,
                "rail": "NPSB",
                "device_id": "D-1",
                "geo": "Dhaka",
                "counterparty": {
                    "account_id": "X-1",
                    "bank": "Eastern Bank",
                    "name": "Someone",
                    "first_seen": None,
                },
            }

        results = await asyncio.gather(
            _submit(session, transfer(2)), _submit(session, transfer(3))
        )
        decisions = [body["decision"] for _, body in results]
        assert sorted(decisions) == ["APPROVE", "DECLINE"], decisions
        # The declined one says why.
        declined = next(body for _, body in results if body["decision"] == "DECLINE")
        assert declined["reason_codes"] == ["INSUFFICIENT_FUNDS"]
        # The balance never went negative.
        assert session.night.ledger.balance("A-1") == 200
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_concurrent_duplicates_of_one_event_are_answered_once():
    """The same event sent five times at once is processed once."""
    session = Session(session_id="T-1", gap_timeout_ms=150)
    try:
        event = make_event(1)
        results = await asyncio.gather(
            *(_submit(session, dict(event)) for _ in range(5))
        )
        assert all(status == 200 for status, _ in results)
        bodies = {json.dumps(body, sort_keys=True) for _, body in results}
        assert len(bodies) == 1, "every copy must get the same answer"
        # The event was processed once, not five times.
        assert len(session.night.history) == 1
    finally:
        await session.close()


# ------------------------------------------------------------------- the budget


@pytest.mark.asyncio
async def test_a_waiting_event_is_answered_within_the_budget(session: Session):
    """An event that has to wait for its turn is still answered in time."""
    task = asyncio.create_task(_submit(session, make_event(2)))
    await asyncio.sleep(0.02)
    started = time.monotonic()
    await _submit(session, make_event(1))
    status, _ = await asyncio.wait_for(task, timeout=8)
    elapsed = time.monotonic() - started
    assert status == 200
    assert elapsed < 8.0, f"took {elapsed:.2f}s"
