"""Replay Night 0 against the service and compare every answer.

Night 0 (night P-03) is the practice night the organiser released. It
lists every delivery in the order the grader sends it, with its wave and
the exact expected status and body. Replaying it end to end is the only
end-to-end ground truth we have: it exercises the ordering, the features,
the rules, the ledger and the response shape at once.

The expected bodies in the file are compared field by field, exactly as
the grader does. The ``explanation`` string is not graded
(Problem Statement 8.2), so it is checked for presence only.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest

NIGHT0 = Path(
    "D:/hackathon/ByteCity/BYTECITY_AIHackathon_RUET_CSEFEST_2K27"
    "/problem_set/Night_Watch_Night_0.json"
)

#: Fields the grader compares field by field (Problem Statement 11).
GRADED_FIELDS = (
    "decision",
    "reason_codes",
    "matched_rules",
    "actions",
    "balance_after",
    "facts",
)


def _load_night() -> dict[str, Any]:
    if not NIGHT0.exists():
        pytest.skip("Night 0 problem file is not available")
    return json.loads(NIGHT0.read_text(encoding="utf-8"))


def _expected_without_explanation(body: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in body.items() if key != "explanation"}


@pytest.fixture()
def client():
    """A test client with a fresh registry, so nights never leak."""
    from fastapi.testclient import TestClient

    from app import main

    main.registry = main.SessionRegistry()
    with TestClient(main.app) as test_client:
        yield test_client


def _deliver(client, event: dict[str, Any]):
    response = client.post("/decide", json=event)
    return response.status_code, response.json()


def test_night0_replays_exactly(client):
    """Every delivery of Night 0 gets the expected status and body."""
    night = _load_night()
    deliveries = night["deliveries"]

    for delivery in deliveries:
        event = delivery["event"]
        expected_status = delivery["status"]
        expected_body = delivery["body"]

        status, body = _deliver(client, event)

        assert status == expected_status, (
            f"seq {event['seq']} ({event['type']}): "
            f"expected {expected_status}, got {status}"
        )

        for field in GRADED_FIELDS:
            if field not in expected_body:
                continue
            assert field in body, f"seq {event['seq']}: missing {field}"
            assert body[field] == expected_body[field], (
                f"seq {event['seq']} ({event['type']}): {field} differs\n"
                f"  expected: {expected_body[field]!r}\n"
                f"  got:      {body[field]!r}"
            )

        if "explanation" in expected_body:
            assert body.get("explanation"), (
                f"seq {event['seq']}: explanation is required on money events"
            )


def test_night0_money_event_body_matches_exactly(client):
    """The one money event of Night 0 matches field for field.

    This is the sharpest end-to-end signal we have: the transfer is held
    by R-ATO-03 for an account takeover, the balance is 65000, and the
    facts object holds exactly the four keywords the live ruleset reads.
    """
    night = _load_night()
    deliveries = night["deliveries"]
    money = [d for d in deliveries if d["event"]["type"] == "TRANSFER"]
    assert money, "Night 0 should contain a transfer"

    # The whole night has to be delivered: the transfer needs the night's
    # accounts, its history and its live ruleset.
    for delivery in deliveries:
        status, body = _deliver(client, delivery["event"])
        expected = delivery["body"]
        assert status == delivery["status"], f"seq {delivery['event']['seq']}"
        if delivery["event"]["type"] != "TRANSFER":
            continue
        assert _expected_without_explanation(body) == _expected_without_explanation(
            expected
        )


def test_night0_duplicate_replays_the_same_bytes(client):
    """A duplicate gets exactly the bytes of the first answer."""
    night = _load_night()
    deliveries = night["deliveries"]

    # Deliver everything up to and including the transfer.
    money = None
    for delivery in deliveries:
        status, body = _deliver(client, delivery["event"])
        if delivery["event"]["type"] == "TRANSFER":
            money = (status, body)
            break

    assert money is not None, "Night 0 should contain a transfer"
    first_status, first_body = money
    second_status, second_body = _deliver(client, next(
        d for d in deliveries if d["event"]["type"] == "TRANSFER"
    )["event"])

    assert first_status == second_status == 200
    assert first_body == second_body


def test_night0_out_of_order_wave_is_handled(client):
    """The [4, 3] wave is delivered out of order and still works.

    seq 4 is sent before seq 3, so seq 4 has to wait for its turn. The
    gap timeout is 1500 ms; the grader staggers by at most 100 ms, so
    seq 3 arrives well inside the window.
    """
    night = _load_night()
    deliveries = night["deliveries"]

    by_seq = {d["event"]["seq"]: d for d in deliveries}

    # The wave tells us the delivery order: Night 0 sends seq 4 before
    # seq 3, so seq 4 has to wait for its turn.
    waves = night.get("waves") or []
    ooo_order = []
    for wave in waves:
        if wave.get("kind") == "ooo":
            ooo_order = list(wave.get("order") or [])
    assert ooo_order == [4, 3], f"Night 0's ooo wave is [4, 3], got {ooo_order}"

    # Everything before the wave, in seq order.
    for delivery in deliveries:
        if delivery["event"]["seq"] >= min(ooo_order):
            break
        status, body = _deliver(client, delivery["event"])
        assert status == delivery["status"], f"seq {delivery['event']['seq']}"

    # The wave itself, out of order. The grader sends these concurrently,
    # so we do too: seq 4 has to wait for its turn while seq 3 arrives.
    results: dict[int, tuple[int, dict[str, Any]]] = {}

    def send(seq: int) -> None:
        delivery = by_seq[seq]
        results[seq] = _deliver(client, delivery["event"])

    threads = [threading.Thread(target=send, args=(seq,)) for seq in ooo_order]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    for seq in ooo_order:
        assert seq in results, f"seq {seq} never got an answer"
        status, body = results[seq]
        assert status == by_seq[seq]["status"], f"seq {seq}"
        assert body["decision"] == "ACK"

    # The rest of the night, in seq order.
    for delivery in deliveries:
        seq = delivery["event"]["seq"]
        if seq <= max(ooo_order):
            continue
        status, body = _deliver(client, delivery["event"])
        assert status == delivery["status"], f"seq {seq}"
        for field in GRADED_FIELDS:
            if field in delivery["body"]:
                assert body.get(field) == delivery["body"][field], (
                    f"seq {seq}: {field} differs"
                )
