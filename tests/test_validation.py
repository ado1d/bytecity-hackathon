"""The validation of an incoming event.

Problem Statement 8.4 grades both the status and the code of an error
response, so each test here names the exact body it expects.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)

#: Every test gets its own night, so the seq numbers of one test never
#: collide with the seq numbers of another.
_counter = 0


def _fresh_session() -> str:
    """Start a night that no other test has used."""
    global _counter
    _counter += 1
    return f"S-VALIDATE-{_counter}"


SESSION = ""


def _event(**overrides: Any) -> dict[str, Any]:
    """A well-formed LOGIN, the simplest event type."""
    ts = "2026-12-10T22:30:00+06:00"
    event: dict[str, Any] = {
        "session_id": SESSION,
        "seq": 1,
        "type": "LOGIN",
        "ts": ts,
        "received_at": ts,
        "customer": {
            "id": "C-1",
            "segment": "SALARIED",
            "age_band": "26-35",
            "account_age_days": 1460,
            "last_active_days": 1,
            "avg_monthly_out": 30000,
            "home_geo": "Rajshahi",
        },
        "device_id": "D-1",
        "geo": "Dhaka",
        "success": True,
    }
    event.update(overrides)
    return event


@pytest.fixture(autouse=True)
def _one_night_per_test():
    """Every test gets its own night, so no test sees another's seqs."""
    global SESSION
    SESSION = _fresh_session()
    yield


def _post(event: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    response = client.post("/decide", json=event)
    return response.status_code, response.json()


# --------------------------------------------------------------- unknown type


def test_an_unknown_type_is_rejected():
    status, body = _post(_event(type="TELEPORT"))
    assert status == 400
    assert body == {"error": "UNKNOWN_TYPE"}


def test_a_missing_type_is_rejected():
    event = _event()
    del event["type"]
    status, body = _post(event)
    assert status == 400
    assert body == {"error": "UNKNOWN_TYPE"}


# -------------------------------------------------------------- missing field


@pytest.mark.parametrize(
    "field", ["session_id", "seq", "ts", "received_at", "customer", "device_id", "geo"]
)
def test_a_missing_envelope_field_is_rejected(field: str):
    event = _event()
    del event[field]
    status, body = _post(event)
    assert status == 400
    assert body == {"error": "MISSING_FIELD"}


@pytest.mark.parametrize(
    "field", ["session_id", "seq", "ts", "received_at", "customer", "device_id", "geo"]
)
def test_a_null_envelope_field_is_rejected(field: str):
    """A field present with the value null is missing."""
    status, body = _post(_event(**{field: None}))
    assert status == 400
    assert body == {"error": "MISSING_FIELD"}


def test_a_missing_customer_field_is_rejected():
    event = _event()
    del event["customer"]["segment"]
    status, body = _post(event)
    assert status == 400
    assert body == {"error": "MISSING_FIELD"}


def test_a_missing_type_specific_field_is_rejected():
    """A TRANSFER without its counterparty is missing that field."""
    ts = "2026-12-10T22:31:00+06:00"
    event = {
        "session_id": SESSION,
        "seq": 2,
        "type": "TRANSFER",
        "ts": ts,
        "received_at": ts,
        "customer": _event()["customer"],
        "account_id": "A-1",
        "amount": 1000,
        "rail": "NPSB",
        "device_id": "D-1",
        "geo": "Dhaka",
    }
    status, body = _post(event)
    assert status == 400
    assert body == {"error": "MISSING_FIELD"}


# -------------------------------------------------------------- invalid field


def test_a_non_integer_amount_is_rejected():
    ts = "2026-12-10T22:31:00+06:00"
    event = {
        "session_id": SESSION,
        "seq": 2,
        "type": "SALARY_CREDIT",
        "ts": ts,
        "received_at": ts,
        "customer": _event()["customer"],
        "account_id": "A-1",
        "amount": "1000",
        "source": "ACME",
    }
    status, body = _post(event)
    assert status == 400
    assert body == {"error": "INVALID_FIELD"}


def test_a_non_positive_amount_is_rejected():
    ts = "2026-12-10T22:31:00+06:00"
    event = {
        "session_id": SESSION,
        "seq": 2,
        "type": "SALARY_CREDIT",
        "ts": ts,
        "received_at": ts,
        "customer": _event()["customer"],
        "account_id": "A-1",
        "amount": 0,
        "source": "ACME",
    }
    status, body = _post(event)
    assert status == 400
    assert body == {"error": "INVALID_FIELD"}


def test_an_unknown_rail_is_rejected():
    ts = "2026-12-10T22:31:00+06:00"
    event = {
        "session_id": SESSION,
        "seq": 2,
        "type": "TRANSFER",
        "ts": ts,
        "received_at": ts,
        "customer": _event()["customer"],
        "account_id": "A-1",
        "amount": 1000,
        "rail": "CARRIER_PIGEON",
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {
            "account_id": "X-1",
            "bank": "Eastern Bank",
            "name": "Someone",
            "first_seen": None,
        },
    }
    status, body = _post(event)
    assert status == 400
    assert body == {"error": "INVALID_FIELD"}


def test_a_malformed_timestamp_is_rejected():
    status, body = _post(_event(ts="not a timestamp"))
    assert status == 400
    assert body == {"error": "INVALID_FIELD"}


def test_a_boolean_seq_is_rejected():
    """A boolean is not an integer."""
    status, body = _post(_event(seq=True))
    assert status == 400
    assert body == {"error": "INVALID_FIELD"}


def test_an_unknown_segment_is_rejected():
    event = _event()
    event["customer"]["segment"] = "GOBLIN"
    status, body = _post(event)
    assert status == 400
    assert body == {"error": "INVALID_FIELD"}


def test_an_unknown_age_band_is_rejected():
    event = _event()
    event["customer"]["age_band"] = "99"
    status, body = _post(event)
    assert status == 400
    assert body == {"error": "INVALID_FIELD"}


# -------------------------------------------------------------- malformed json


def test_a_malformed_body_is_rejected():
    response = client.post(
        "/decide",
        content=b"{not json",
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 400
    assert response.json() == {"error": "MALFORMED_JSON"}


def test_a_json_array_is_rejected():
    response = client.post(
        "/decide", content=b"[1, 2, 3]", headers={"content-type": "application/json"}
    )
    assert response.status_code == 400
    assert response.json() == {"error": "MALFORMED_JSON"}


# ------------------------------------------------------------- unknown session


def test_an_event_without_a_session_start_is_rejected():
    status, body = _post(_event(session_id="S-NEVER-STARTED"))
    assert status == 400
    assert body == {"error": "UNKNOWN_SESSION"}


# ------------------------------------------------------- the seq turn is not taken


def test_an_invalid_event_does_not_take_its_seq_turn():
    """The grader sends a valid event with the same seq afterwards."""
    ts = "2026-12-10T22:30:00+06:00"
    start = {
        "session_id": SESSION,
        "seq": 1,
        "type": "SESSION_START",
        "ts": ts,
        "received_at": ts,
        "config": {"accounts": [{"account_id": "A-1", "balance": 5000}]},
    }
    assert _post(start)[0] == 200

    # seq 2 is invalid, so the night is still waiting for seq 2.
    status, _ = _post(_event(seq=2, geo=None))
    assert status == 400

    # The same seq, now valid, must be accepted.
    status, body = _post(_event(seq=2))
    assert status == 200
    assert body["decision"] == "ACK"


def test_an_invalid_event_changes_no_state():
    """A rejected money event must not move the balance."""
    ts = "2026-12-10T22:30:00+06:00"
    start = {
        "session_id": SESSION,
        "seq": 1,
        "type": "SESSION_START",
        "ts": ts,
        "received_at": ts,
        "config": {
            "accounts": [{"account_id": "A-1", "balance": 5000}],
            "hold_capacity_per_hour": 5,
        },
    }
    assert _post(start)[0] == 200

    # An invalid transfer: the amount is not a number.
    bad = {
        "session_id": SESSION,
        "seq": 2,
        "type": "TRANSFER",
        "ts": "2026-12-10T22:31:00+06:00",
        "received_at": "2026-12-10T22:31:00+06:00",
        "customer": _event()["customer"],
        "account_id": "A-1",
        "amount": "500",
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
    assert _post(bad)[0] == 400

    # A valid transfer of the same seq is accepted, and the balance is
    # still the opening one.
    good = dict(bad)
    good["amount"] = 500
    status, body = _post(good)
    assert status == 200
    assert body["decision"] == "APPROVE"
    assert body["balance_after"] == 4500


# ------------------------------------------------------------ unknown account


def _start_night(accounts: list[dict[str, Any]]) -> str:
    """Open a night with the given accounts."""
    ts = "2026-12-10T22:30:00+06:00"
    event = {
        "session_id": SESSION,
        "seq": 1,
        "type": "SESSION_START",
        "ts": ts,
        "received_at": ts,
        "config": {"accounts": accounts, "hold_capacity_per_hour": 5},
    }
    assert _post(event)[0] == 200
    return ts


def test_a_money_event_on_an_unknown_account_is_rejected():
    ts = _start_night([{"account_id": "A-1", "balance": 5000}])
    event = {
        "session_id": SESSION,
        "seq": 2,
        "type": "SALARY_CREDIT",
        "ts": ts,
        "received_at": ts,
        "customer": _event()["customer"],
        "account_id": "A-NOPE",
        "amount": 100,
        "source": "ACME",
    }
    status, body = _post(event)
    assert status == 400
    assert body == {"error": "UNKNOWN_ACCOUNT"}


def test_an_internal_transfer_to_an_unknown_payee_is_rejected():
    """The money would be debited and credited to nobody."""
    ts = _start_night([{"account_id": "A-1", "balance": 5000}])
    event = {
        "session_id": SESSION,
        "seq": 2,
        "type": "TRANSFER",
        "ts": ts,
        "received_at": ts,
        "customer": _event()["customer"],
        "account_id": "A-1",
        "amount": 100,
        "rail": "INTERNAL",
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {
            "account_id": "A-NOPE",
            "bank": "Byte City Bank",
            "name": "Someone",
            "first_seen": None,
        },
    }
    status, body = _post(event)
    assert status == 400
    assert body == {"error": "UNKNOWN_ACCOUNT"}


# ---------------------------------------------------- a broken ruleset is safe


def test_a_malformed_ruleset_does_not_poison_the_night():
    """A ruleset the desk got wrong must not fail the night.

    The parser cannot fail: a rule it cannot read becomes one leaf that
    reads as missing, and that leaf never fires. So the night keeps the
    ruleset it had and answers the events that follow.
    """
    ts = _start_night([{"account_id": "A-1", "balance": 5000}])

    broken = {
        "session_id": SESSION,
        "seq": 2,
        "type": "RULES_UPDATE",
        "ts": ts,
        "received_at": ts,
        "rules": {"version": "Y", "rules": ["not a rule", 42, None]},
    }
    assert _post(broken)[0] == 200

    empty = {
        "session_id": SESSION,
        "seq": 3,
        "type": "RULES_UPDATE",
        "ts": ts,
        "received_at": ts,
        "rules": {"version": "Z", "rules": []},
    }
    assert _post(empty)[0] == 200

    # The night is still alive and still moves the money.
    money = {
        "session_id": SESSION,
        "seq": 4,
        "type": "SALARY_CREDIT",
        "ts": ts,
        "received_at": ts,
        "customer": _event()["customer"],
        "account_id": "A-1",
        "amount": 100,
        "source": "ACME",
    }
    status, body = _post(money)
    assert status == 200
    assert body["decision"] == "APPROVE"
    assert body["balance_after"] == 5100


def test_a_rule_the_desk_wrote_nonsense_is_never_fired():
    """A rule the parser cannot read is one leaf that reads as missing."""
    ts = _start_night([{"account_id": "A-1", "balance": 5000}])

    rules = {
        "session_id": SESSION,
        "seq": 2,
        "type": "RULES_UPDATE",
        "ts": ts,
        "received_at": ts,
        "rules": {
            "version": "R-1",
            "rules": [
                {
                    "id": "R-NONSENSE",
                    "priority": 10,
                    "enabled": True,
                    "text": (
                        "If the wibble of the frobnicator is zorky, "
                        "HOLD the transfer and freeze the account."
                    ),
                }
            ],
        },
    }
    assert _post(rules)[0] == 200

    # The rule cannot fire, so the transfer is approved normally.
    transfer = {
        "session_id": SESSION,
        "seq": 3,
        "type": "TRANSFER",
        "ts": ts,
        "received_at": ts,
        "customer": _event()["customer"],
        "account_id": "A-1",
        "amount": 100,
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
    status, body = _post(transfer)
    assert status == 200
    assert body["decision"] == "APPROVE"
    assert body["matched_rules"] == []
    assert body["actions"] == []
