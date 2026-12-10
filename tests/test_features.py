"""Tests for the facts and features engines."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from app.features import FEATURES, compute_feature, compute_features
from app.facts import NightState, builtin_facts
from app.keywords import FEATURE_KEYWORDS
from app.timeutil import DHAKA, parse_ts

T0 = datetime(2026, 12, 10, 22, 30, tzinfo=DHAKA)


def ev(ts: str, event_type: str, **fields):
    """Build an event with a customer and the given fields."""
    event = {
        "session_id": "S-T",
        "seq": 1,
        "type": event_type,
        "ts": ts,
        "received_at": ts,
    }
    if "customer" not in fields:
        fields["customer"] = {"id": "C-1"}
    event.update(fields)
    return event


def at(minutes: float) -> str:
    """A timestamp ``minutes`` after T0, as a Dhaka ISO string."""
    moment = T0 + timedelta(minutes=minutes)
    return moment.isoformat()


# ---------------------------------------------------------------- structure


def test_every_keyword_has_a_row():
    assert set(FEATURES) == set(FEATURE_KEYWORDS)
    assert len(FEATURES) == 49


def test_unknown_keyword_is_missing_not_an_error():
    out = compute_features(["f.not_a_real_feature"], ev(at(0), "LOGIN"), [], T0)
    assert out == {"f.not_a_real_feature": None}


# ------------------------------------------------------------- window rules


def test_window_includes_both_ends():
    """The window is [t - W, t], both ends included.

    An event exactly 60 minutes earlier (the lower bound) counts, and one
    exactly 61 minutes earlier (just outside) does not.
    """
    history = [
        ev(at(0), "TRANSFER", account_id="A-1", amount=100, counterparty={"account_id": "X-1"}),
        ev(at(-1), "TRANSFER", account_id="A-1", amount=200, counterparty={"account_id": "X-1"}),
    ]
    current = ev(at(60), "TRANSFER", account_id="A-1", amount=300,
                 counterparty={"account_id": "X-1"})
    value = compute_feature(
        FEATURES["f.out_cnt_60m"], current, history, parse_ts(current["ts"])
    )
    # The at(-1) event is 61 minutes before, so it falls outside.
    assert value == 1


def test_event_outside_window_is_excluded():
    history = [
        ev(at(0), "TRANSFER", account_id="A-1", amount=100, counterparty={"account_id": "X-1"}),
    ]
    current = ev(at(61), "TRANSFER", account_id="A-1", amount=300,
                 counterparty={"account_id": "X-1"})
    value = compute_feature(
        FEATURES["f.out_cnt_60m"], current, history, parse_ts(current["ts"])
    )
    assert value == 0


def test_current_event_inclusion_flag():
    """f.out_count_60m excludes the current event; f.out_sum_30m_inc includes it."""
    current = ev(at(0), "TRANSFER", account_id="A-1", amount=500,
                 counterparty={"account_id": "X-1"})
    now = parse_ts(current["ts"])
    assert compute_feature(FEATURES["f.out_cnt_60m"], current, [], now) == 0
    assert compute_feature(FEATURES["f.out_sum_30m_inc"], current, [], now) == 500


def test_count_versus_sum_versus_max():
    history = [
        ev(at(-10), "TRANSFER", account_id="A-1", amount=100, counterparty={"account_id": "X-1"}),
        ev(at(-5), "TRANSFER", account_id="A-1", amount=300, counterparty={"account_id": "X-1"}),
    ]
    current = ev(at(0), "TRANSFER", account_id="A-1", amount=1000,
                 counterparty={"account_id": "X-1"})
    now = parse_ts(current["ts"])
    assert compute_feature(FEATURES["f.out_cnt_60m"], current, history, now) == 2
    assert compute_feature(FEATURES["f.out_sum_30m_inc"], current, history, now) == 1400
    assert compute_feature(FEATURES["f.tr_max_60m"], current, history, now) == 300


def test_max_is_missing_when_no_candidate():
    current = ev(at(0), "TRANSFER", account_id="A-1", amount=100,
                 counterparty={"account_id": "X-1"})
    now = parse_ts(current["ts"])
    assert compute_feature(FEATURES["f.tr_max_60m"], current, [], now) is None


# ------------------------------------------------------------------- keys


def test_key_selection_customer_versus_account():
    """f.cash_count_60m is keyed by customer; f.cashouts_10m by account."""
    history = [
        ev(at(-5), "MFS_CASHOUT", account_id="A-1", customer={"id": "C-1"}, amount=100),
    ]
    other_account = ev(at(0), "MFS_CASHOUT", account_id="A-2", customer={"id": "C-1"}, amount=50)
    now = parse_ts(other_account["ts"])
    assert compute_feature(FEATURES["f.cash_count_60m"], other_account, history, now) == 1
    assert compute_feature(FEATURES["f.cashouts_10m"], other_account, history, now) == 0

    other_customer = ev(at(0), "MFS_CASHOUT", account_id="A-1", customer={"id": "C-2"}, amount=50)
    now = parse_ts(other_customer["ts"])
    assert compute_feature(FEATURES["f.cash_count_60m"], other_customer, history, now) == 0
    assert compute_feature(FEATURES["f.cashouts_10m"], other_customer, history, now) == 1


def test_missing_key_makes_feature_missing():
    """The current event has no value at the key, so the feature is missing."""
    current = ev(at(0), "LOGIN", customer={"id": "C-1"})
    now = parse_ts(current["ts"])
    assert compute_feature(FEATURES["f.card_30m"], current, [], now) is None


def test_counterparty_keyed_features_use_the_payee():
    history = [
        ev(at(-5), "TRANSFER", account_id="A-1", amount=100,
           counterparty={"account_id": "X-9"}),
        ev(at(-5), "TRANSFER", account_id="A-2", amount=200,
           counterparty={"account_id": "X-9"}),
    ]
    current = ev(at(0), "TRANSFER", account_id="A-3", amount=300,
                 counterparty={"account_id": "X-9"})
    now = parse_ts(current["ts"])
    assert compute_feature(FEATURES["f.payers_60m"], current, history, now) == 2
    # f.senders_15m includes the current event, which is a third sender.
    assert compute_feature(FEATURES["f.senders_15m"], current, history, now) == 3


# ------------------------------------------------------------- distinctness


def test_distinct_counts_distinct_values_type_sensitively():
    history = [
        ev(at(-10), "LOGIN", customer={"id": "C-1"}, device_id="D-1"),
        ev(at(-5), "LOGIN", customer={"id": "C-1"}, device_id="D-1"),
        ev(at(-2), "LOGIN", customer={"id": "C-1"}, device_id="D-2"),
    ]
    current = ev(at(0), "LOGIN", customer={"id": "C-1"}, device_id="D-9")
    now = parse_ts(current["ts"])
    assert compute_feature(FEATURES["f.devices_60m"], current, history, now) == 2


# ------------------------------------------------------- latest / since


def test_mins_since_sim_swap():
    history = [ev(at(-15), "SIM_SWAP", customer={"id": "C-1"})]
    current = ev(at(0), "TRANSFER", account_id="A-1", amount=100,
                 customer={"id": "C-1"}, counterparty={"account_id": "X-1"})
    now = parse_ts(current["ts"])
    assert compute_feature(FEATURES["f.mins_since_sim_swap"], current, history, now) == 15


def test_mins_since_is_missing_without_history():
    current = ev(at(0), "TRANSFER", account_id="A-1", amount=100,
                 customer={"id": "C-1"}, counterparty={"account_id": "X-1"})
    now = parse_ts(current["ts"])
    assert compute_feature(FEATURES["f.mins_since_sim_swap"], current, [], now) is None


def test_mins_since_picks_the_latest_qualifying_event():
    history = [
        ev(at(-40), "LOGIN", customer={"id": "C-1"}, success=False),
        ev(at(-10), "LOGIN", customer={"id": "C-1"}, success=False),
    ]
    current = ev(at(0), "LOGIN", customer={"id": "C-1"}, success=True)
    now = parse_ts(current["ts"])
    assert compute_feature(FEATURES["f.mins_since_fail"], current, history, now) == 10


def test_mins_since_login_only_counts_success():
    history = [ev(at(-10), "LOGIN", customer={"id": "C-1"}, success=False)]
    current = ev(at(0), "LOGIN", customer={"id": "C-1"}, success=True)
    now = parse_ts(current["ts"])
    assert compute_feature(FEATURES["f.mins_since_login"], current, history, now) is None


# ------------------------------------------------------------- predicates


def test_failed_login_count():
    history = [
        ev(at(-30), "LOGIN", customer={"id": "C-1"}, success=False),
        ev(at(-20), "LOGIN", customer={"id": "C-1"}, success=True),
        ev(at(-10), "LOGIN", customer={"id": "C-1"}, success=False),
    ]
    current = ev(at(0), "LOGIN", customer={"id": "C-1"}, success=True)
    now = parse_ts(current["ts"])
    assert compute_feature(FEATURES["f.failed_25m"], current, history, now) == 1
    assert compute_feature(FEATURES["f.failed_logins_45m"], current, history, now) == 2


def test_amount_filtered_counts():
    history = [
        ev(at(-5), "CARD_TXN", card_id="K-1", amount=5000),
        ev(at(-4), "CARD_TXN", card_id="K-1", amount=20000),
    ]
    current = ev(at(0), "CARD_TXN", card_id="K-1", amount=100)
    now = parse_ts(current["ts"])
    assert compute_feature(FEATURES["f.small_card_10m"], current, history, now) == 0
    assert compute_feature(FEATURES["f.card_count_10m"], current, history, now) == 2


def test_new_payee_sum():
    history = [
        ev(at(-10), "TRANSFER", account_id="A-1", amount=100,
           counterparty={"account_id": "X-1", "first_seen": None}),
        ev(at(-9), "TRANSFER", account_id="A-1", amount=200,
           counterparty={"account_id": "X-2", "first_seen": "2026-12-01"}),
    ]
    current = ev(at(0), "TRANSFER", account_id="A-1", amount=999,
                 counterparty={"account_id": "X-3", "first_seen": None})
    now = parse_ts(current["ts"])
    assert compute_feature(FEATURES["f.out_new_sum_90m"], current, history, now) == 100


def test_dev_big_counts_large_amounts_only():
    history = [
        ev(at(-5), "TRANSFER", account_id="A-1", customer={"id": "C-1"}, device_id="D-1",
           amount=5000),
        ev(at(-4), "TRANSFER", account_id="A-1", customer={"id": "C-1"}, device_id="D-1",
           amount=20000),
    ]
    current = ev(at(0), "TRANSFER", account_id="A-1", customer={"id": "C-1"}, device_id="D-1",
                 amount=100)
    now = parse_ts(current["ts"])
    assert compute_feature(FEATURES["f.dev_big_60m"], current, history, now) == 1


# ------------------------------------------------------------ built-in facts


def test_builtin_facts_on_a_transfer():
    customer = {"id": "C-1", "home_geo": "Rajshahi", "avg_monthly_out": 30000}
    event = ev(at(0), "TRANSFER", customer=customer, account_id="A-1", amount=15000,
               geo="Dhaka", counterparty={"account_id": "X-771", "first_seen": None})
    state = NightState(balances={"A-1": 80000})
    facts = builtin_facts(event, state, parse_ts(event["ts"]))
    assert facts["account.balance"] == 80000
    assert facts["txn.hour"] == 22
    assert facts["txn.geo_is_home"] is False
    assert facts["txn.amount_pct_of_monthly_avg"] == 50
    assert facts["counterparty.is_new"] is True
    assert facts["counterparty.first_seen_days"] is None


def test_builtin_facts_missing_on_the_wrong_event_type():
    event = ev(at(0), "LOGIN", customer={"id": "C-1"})
    facts = builtin_facts(event, NightState(), parse_ts(event["ts"]))
    assert facts["account.balance"] is None
    assert facts["txn.hour"] is None
    assert facts["txn.amount_pct_of_monthly_avg"] is None
    assert facts["counterparty.is_new"] is None


def test_amount_pct_uses_max_one_guard():
    customer = {"id": "C-1", "avg_monthly_out": 0}
    event = ev(at(0), "TRANSFER", customer=customer, account_id="A-1", amount=500)
    facts = builtin_facts(event, NightState(), parse_ts(event["ts"]))
    assert facts["txn.amount_pct_of_monthly_avg"] == 500 * 100


def test_geo_is_home_true():
    customer = {"id": "C-1", "home_geo": "Dhaka"}
    event = ev(at(0), "TRANSFER", customer=customer, account_id="A-1", amount=100, geo="Dhaka")
    facts = builtin_facts(event, NightState(), parse_ts(event["ts"]))
    assert facts["txn.geo_is_home"] is True


# --------------------------------------------- ground truth: the sample night


def test_night0_seq6_facts_match_the_grader():
    """Replay the sample night's history and check our facts against the
    grader's own recorded values for seq 6.

    This is the only ground truth available: the problem set ships one night
    with the expected responses. It exercises the window arithmetic, the
    customer key, the SIM-swap clock and the built-in counterparty fact all
    at once.
    """
    import json
    from pathlib import Path

    from app.facts import compute_facts

    problem_set = (
        Path(__file__).resolve().parent.parent.parent
        / "BYTECITY_AIHackathon_RUET_CSEFEST_2K27"
        / "problem_set"
        / "Night_Watch_Night_0.json"
    )
    if not problem_set.exists():
        pytest.skip("sample night not available")

    night = json.loads(problem_set.read_text(encoding="utf-8"))
    state = NightState()
    history: list = []

    for delivery in sorted(night["deliveries"], key=lambda d: d["event"]["seq"]):
        event = dict(delivery["event"])
        for account in (event.get("config") or {}).get("accounts", []):
            state.balances.setdefault(account["account_id"], account["balance"])
        expected = delivery.get("body", {})
        if "facts" in expected:
            got = compute_facts(
                expected["facts"].keys(), event, history, state, parse_ts(event["ts"])
            )
            assert got == expected["facts"]
        history.append(event)
