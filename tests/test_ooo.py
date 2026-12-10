"""Ordering, concurrency and idempotency tests for the session worker.

Covers Problem Statement 6 (how a night is run), 8.2 (response schema),
8.4 (error responses) and Rule Language 1.8 (422 takes its turn).
"""

from __future__ import annotations

import asyncio
import json

import pytest

from app.errors import ApiError
from app.session import Session

from conftest import make_event


async def _submit(session: Session, event: dict) -> tuple[int, dict]:
    status, body = await session.submit(event)
    return status, json.loads(body)


@pytest.mark.asyncio
async def test_events_process_in_seq_order(session: Session):
    """A future seq is buffered until its turn comes."""
    task2 = asyncio.create_task(_submit(session, make_event(2)))
    await asyncio.sleep(0.02)
    # seq 2 cannot be answered yet: seq 1 has not been seen.
    assert not task2.done()
    status, body = await _submit(session, make_event(1))
    assert status == 200
    assert body["decision"] == "ACK"
    # Now seq 1 is done, so seq 2 unblocks and is processed.
    status2, body2 = await asyncio.wait_for(task2, timeout=2)
    assert status2 == 200
    assert body2["decision"] == "ACK"
    assert session.next_seq == 3


@pytest.mark.asyncio
async def test_out_of_order_delivery(session: Session):
    """Night 0 delivers seq 4 before seq 3; both must be answered."""
    task4 = asyncio.create_task(_submit(session, make_event(4)))
    await asyncio.sleep(0.02)
    task3 = asyncio.create_task(_submit(session, make_event(3)))
    await asyncio.sleep(0.02)
    for seq in (1, 2):
        st, bd = await _submit(session, make_event(seq))
        assert st == 200
    st3, _ = await asyncio.wait_for(task3, timeout=2)
    st4, _ = await asyncio.wait_for(task4, timeout=2)
    assert st3 == 200 and st4 == 200
    assert session.next_seq == 5


@pytest.mark.asyncio
async def test_duplicate_replays_identical_bytes(session: Session):
    """A duplicate must return exactly the first response."""
    event = make_event(1)
    status, body = await session.submit(event)
    status2, body2 = await session.submit(dict(event))
    assert status == status2 == 200
    assert body == body2, "duplicate body must be byte-identical"


@pytest.mark.asyncio
async def test_duplicate_with_different_payload_is_mismatch(session: Session):
    event = make_event(1)
    await session.submit(event)
    other = make_event(1)
    other["geo"] = "Chattogram"
    with pytest.raises(ApiError) as excinfo:
        await session.submit(other)
    assert excinfo.value.code == "PAYLOAD_MISMATCH"
    assert excinfo.value.status == 409


@pytest.mark.asyncio
async def test_stale_seq_after_gap_expiry(session: Session):
    """A dropped event gives up its slot; a late copy is stale."""
    await _submit(session, make_event(1))
    # seq 2 never arrives. The gap timer expires its slot.
    await asyncio.sleep(0.35)
    assert session.next_seq >= 3
    with pytest.raises(ApiError) as excinfo:
        await session.submit(make_event(2))
    assert excinfo.value.code == "STALE_SEQ"
    assert excinfo.value.status == 409


@pytest.mark.asyncio
async def test_future_seq_blocks_until_turn_then_answers(session: Session):
    """A seq that arrives early waits, it is not rejected."""
    task = asyncio.create_task(_submit(session, make_event(2)))
    await asyncio.sleep(0.05)
    assert not task.done(), "must wait for its turn, not be rejected"
    await _submit(session, make_event(1))
    status, body = await asyncio.wait_for(task, timeout=2)
    assert status == 200
    assert body["decision"] == "ACK"
