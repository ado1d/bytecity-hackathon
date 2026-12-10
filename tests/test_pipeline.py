"""The decision pipeline of Problem Statement 10.2, step by step.

Night 0 exercises one path through the pipeline. These tests cover the
rest: money in, frozen accounts, insufficient funds, hold capacity,
freezes, INTERNAL transfers and analyst verdicts.
"""

from __future__ import annotations

import json
from typing import Any

from app.night import Night


def _ts(minute: int) -> str:
    """A timestamp in the night of 2026-12-10, 23:00 + minute minutes."""
    hour = 23 + (minute // 60)
    rest = minute % 60
    return f"2026-12-10T{hour:02d}:{rest:02d}:00+06:00"


def _customer(**overrides: Any) -> dict[str, Any]:
    customer = {
        "id": "C-1",
        "segment": "SALARIED",
        "age_band": "26-35",
        "account_age_days": 400,
        "last_active_days": 2,
        "avg_monthly_out": 30000,
        "home_geo": "Rajshahi",
    }
    customer.update(overrides)
    return customer


def _night(
    balance: int = 100000,
    rules: dict[str, Any] | None = None,
    **overrides: Any,
) -> Night:
    night = Night("S-TEST")
    night.hold_capacity_per_hour = 5
    night.ledger.balances["A-1"] = balance
    night.ledger.balances["A-2"] = 0
    if rules is not None:
        night.install_ruleset(rules)
    return night


def _transfer(seq: int, amount: int, minute: int = 0, **overrides: Any) -> dict[str, Any]:
    event = {
        "session_id": "S-TEST",
        "seq": seq,
        "type": "TRANSFER",
        "ts": _ts(minute),
        "received_at": _ts(minute),
        "customer": _customer(),
        "account_id": "A-1",
        "amount": amount,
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
    event.update(overrides)
    return event


def _salary(seq: int, amount: int, minute: int = 0) -> dict[str, Any]:
    return {
        "session_id": "S-TEST",
        "seq": seq,
        "type": "SALARY_CREDIT",
        "ts": _ts(minute),
        "received_at": _ts(minute),
        "customer": _customer(),
        "account_id": "A-1",
        "amount": amount,
        "source": "ACME",
    }


def _body(night: Night, event: dict[str, Any], seq: int) -> dict[str, Any]:
    status, raw = night.decide(event, seq)
    assert status == 200, raw
    return json.loads(raw)


# ------------------------------------------------------------------ step 1


def test_money_in_is_always_credited():
    """Step 1: money coming in is credited, with no rules read."""
    night = _night(balance=0)
    body = _body(night, _salary(1, 50000), 1)

    assert body["decision"] == "APPROVE"
    assert body["reason_codes"] == ["NONE"]
    assert body["matched_rules"] == []
    assert body["actions"] == []
    assert body["balance_after"] == 50000


def test_money_in_is_credited_into_a_frozen_account():
    """A freeze does not stop money coming in."""
    night = _night(balance=1000)
    night.ledger.freeze("A-1")
    body = _body(night, _salary(1, 5000), 1)

    assert body["decision"] == "APPROVE"
    assert body["balance_after"] == 6000


# ------------------------------------------------------------------ step 2


def test_frozen_account_declines_money_out():
    """Step 2: a frozen account declines every later money-out."""
    night = _night(balance=100000)
    night.ledger.freeze("A-1")
    body = _body(night, _transfer(1, 1000), 1)

    assert body["decision"] == "DECLINE"
    assert body["reason_codes"] == ["ACCOUNT_FROZEN"]
    assert body["matched_rules"] == []
    assert body["actions"] == []
    assert body["balance_after"] == 100000


# ------------------------------------------------------------------ step 3


def test_insufficient_funds_declines():
    """Step 3: not enough money declines."""
    night = _night(balance=500)
    body = _body(night, _transfer(1, 1000), 1)

    assert body["decision"] == "DECLINE"
    assert body["reason_codes"] == ["INSUFFICIENT_FUNDS"]
    assert body["matched_rules"] == []
    assert body["actions"] == []
    assert body["balance_after"] == 500


def test_insufficient_funds_ignores_a_reserved_hold():
    """A reserved hold has already left the available balance."""
    night = _night(balance=1000)
    night.ledger.reserve("A-1", 800)
    body = _body(night, _transfer(1, 500), 1)

    assert body["decision"] == "DECLINE"
    assert body["reason_codes"] == ["INSUFFICIENT_FUNDS"]


# ------------------------------------------------------------------ step 4


def test_no_rule_matched_uses_the_ruleset_default():
    """No match means the ruleset own default applies."""
    rules = {
        "version": "R-1",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {
                "id": "R-NEVER",
                "priority": 10,
                "enabled": True,
                "text": (
                    "If the amount is 99999999 Taka or more, decline it as "
                    "mule activity, and keep checking the rest."
                ),
            }
        ],
    }
    night = _night(rules=rules)
    body = _body(night, _transfer(1, 1000), 1)

    assert body["decision"] == "APPROVE"
    assert body["reason_codes"] == ["NONE"]
    assert body["matched_rules"] == []
    assert body["balance_after"] == 99000


def test_a_matching_rule_decides_and_is_reported():
    """The first matching rule decides, and is named in matched_rules."""
    rules = {
        "version": "R-1",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {
                "id": "R-BIG",
                "priority": 10,
                "enabled": True,
                "text": (
                    "If the amount is 5000 Taka or more, decline it as a "
                    "social engineering scam, and keep checking the rest."
                ),
            }
        ],
    }
    night = _night(rules=rules)
    body = _body(night, _transfer(1, 6000), 1)

    assert body["decision"] == "DECLINE"
    assert body["reason_codes"] == ["SOCIAL_ENGINEERING_SCAM"]
    assert body["matched_rules"] == ["R-BIG"]
    assert body["balance_after"] == 100000, "a declined transfer changes nothing"


def test_a_stop_rule_ends_the_evaluation():
    """A rule that says stop hides every later rule."""
    rules = {
        "version": "R-1",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {
                "id": "R-FIRST",
                "priority": 10,
                "enabled": True,
                "text": (
                    "If the amount is 1000 Taka or more, hold it for the "
                    "analysts as card testing, and don't check any further rules."
                ),
            },
            {
                "id": "R-SECOND",
                "priority": 20,
                "enabled": True,
                "text": (
                    "If the amount is 1000 Taka or more, decline it as mule "
                    "activity, and keep checking the rest."
                ),
            },
        ],
    }
    night = _night(rules=rules)
    body = _body(night, _transfer(1, 6000), 1)

    assert body["decision"] == "HOLD"
    assert body["reason_codes"] == ["CARD_TESTING"]
    assert body["matched_rules"] == ["R-FIRST"]


def test_a_disabled_rule_is_skipped_completely():
    """A disabled rule is not evaluated and its facts are not echoed."""
    rules = {
        "version": "R-1",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {
                "id": "R-OFF",
                "priority": 10,
                "enabled": False,
                "text": (
                    "If the amount is 1000 Taka or more, decline it as mule "
                    "activity, and keep checking the rest."
                ),
            }
        ],
    }
    night = _night(rules=rules)
    body = _body(night, _transfer(1, 6000), 1)

    assert body["decision"] == "APPROVE"
    assert body["matched_rules"] == []
    assert body["facts"] == {}


def test_the_first_matching_rule_wins_over_a_later_one():
    """A later match is reported but does not change the outcome."""
    rules = {
        "version": "R-1",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {
                "id": "R-FIRST",
                "priority": 10,
                "enabled": True,
                "text": (
                    "If the amount is 1000 Taka or more, decline it as card "
                    "testing, and keep checking the rest."
                ),
            },
            {
                "id": "R-SECOND",
                "priority": 20,
                "enabled": True,
                "text": (
                    "If the amount is 1000 Taka or more, decline it as mule "
                    "activity, and keep checking the rest."
                ),
            },
        ],
    }
    night = _night(rules=rules)
    body = _body(night, _transfer(1, 6000), 1)

    assert body["decision"] == "DECLINE"
    assert body["reason_codes"] == ["CARD_TESTING"]
    assert body["matched_rules"] == ["R-FIRST", "R-SECOND"]


# ------------------------------------------------------------------ step 5


def _hold_rule() -> dict[str, Any]:
    return {
        "version": "R-1",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {
                "id": "R-HOLD",
                "priority": 10,
                "enabled": True,
                "text": (
                    "If the amount is 1000 Taka or more, hold it for the "
                    "analysts as mule activity, and keep checking the rest."
                ),
            }
        ],
    }


def test_a_hold_reserves_the_money():
    """A HOLD lowers the available balance until an analyst decides."""
    night = _night(rules=_hold_rule())
    body = _body(night, _transfer(1, 6000), 1)

    assert body["decision"] == "HOLD"
    assert body["reason_codes"] == ["MULE_ACTIVITY"]
    assert body["balance_after"] == 94000


def test_hold_capacity_makes_the_hold_an_approve():
    """Step 5: a HOLD past capacity becomes an APPROVE."""
    night = _night(rules=_hold_rule())
    night.hold_capacity_per_hour = 1

    first = _body(night, _transfer(1, 6000, minute=0), 1)
    assert first["decision"] == "HOLD"
    assert first["reason_codes"] == ["MULE_ACTIVITY"]
    assert first["matched_rules"] == ["R-HOLD"]

    second = _body(night, _transfer(2, 6000, minute=5), 2)
    assert second["decision"] == "APPROVE"
    assert second["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
    assert second["matched_rules"] == ["R-HOLD"], "matched_rules does not change"


def test_hold_capacity_is_counted_by_the_dhaka_hour():
    """A hold in the next hour gets its own capacity."""
    night = _night(rules=_hold_rule())
    night.hold_capacity_per_hour = 1

    first = _body(night, _transfer(1, 6000, minute=0), 1)
    assert first["decision"] == "HOLD"

    # 23:55 -> 00:05 the next hour is a different hour.
    second = _body(night, _transfer(2, 6000, minute=65), 2)
    assert second["decision"] == "HOLD"


# ------------------------------------------------------------------ step 6


def test_a_freezing_rule_freezes_the_account():
    """Step 6: a DECLINE with freeze freezes the account."""
    rules = {
        "version": "R-1",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {
                "id": "R-FREEZE",
                "priority": 10,
                "enabled": True,
                "text": (
                    "If the amount is 1000 Taka or more, decline it as an "
                    "account takeover and freeze the account, and don't "
                    "check any further rules."
                ),
            }
        ],
    }
    night = _night(rules=rules)
    body = _body(night, _transfer(1, 6000), 1)

    assert body["decision"] == "DECLINE"
    assert body["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
    assert night.ledger.is_frozen("A-1")

    # The next money-out from that account is declined at step 2.
    second = _body(night, _transfer(2, 6000, minute=5), 2)
    assert second["decision"] == "DECLINE"
    assert second["reason_codes"] == ["ACCOUNT_FROZEN"]


def test_a_declined_rule_without_freeze_does_not_freeze():
    """No freeze phrase means no freeze."""
    rules = {
        "version": "R-1",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {
                "id": "R-NOFREEZE",
                "priority": 10,
                "enabled": True,
                "text": (
                    "If the amount is 1000 Taka or more, decline it as an "
                    "account takeover, and keep checking the rest."
                ),
            }
        ],
    }
    night = _night(rules=rules)
    body = _body(night, _transfer(1, 6000), 1)

    assert body["decision"] == "DECLINE"
    assert body["actions"] == []
    assert not night.ledger.is_frozen("A-1")


# ------------------------------------------------------------ internal rail


def _internal_transfer(seq: int, amount: int, minute: int = 0) -> dict[str, Any]:
    event = _transfer(seq, amount, minute)
    event["rail"] = "INTERNAL"
    event["counterparty"] = {
        "account_id": "A-2",
        "bank": "Byte City Bank",
        "name": "Other",
        "first_seen": None,
    }
    return event


def test_an_approved_internal_transfer_credits_the_receiver():
    """An approved INTERNAL transfer credits the receiving A- account."""
    night = _night(balance=100000)
    body = _body(night, _internal_transfer(1, 6000), 1)

    assert body["decision"] == "APPROVE"
    assert body["balance_after"] == 94000
    assert night.ledger.balance("A-2") == 6000


def test_a_held_internal_transfer_credits_nothing_yet():
    """A held INTERNAL transfer only credits on a LEGIT verdict."""
    night = _night(rules=_hold_rule())
    body = _body(night, _internal_transfer(1, 6000), 1)

    assert body["decision"] == "HOLD"
    assert body["balance_after"] == 94000
    assert night.ledger.balance("A-2") == 0


# ----------------------------------------------------------------- verdicts


def _verdict(seq: int, ref_seq: int, verdict: str) -> dict[str, Any]:
    return {
        "session_id": "S-TEST",
        "seq": seq,
        "type": "ANALYST_VERDICT",
        "ts": _ts(70),
        "received_at": _ts(70),
        "ref_seq": ref_seq,
        "verdict": verdict,
    }


def test_a_fraud_verdict_releases_the_reserved_money():
    """FRAUD gives the reserved money back to the sender."""
    night = _night(rules=_hold_rule())
    _body(night, _transfer(1, 6000), 1)
    assert night.ledger.balance("A-1") == 94000

    night.decide(_verdict(2, 1, "FRAUD"), 2)

    assert night.ledger.balance("A-1") == 100000


def test_a_legit_verdict_captures_the_reserved_money():
    """LEGIT turns the reservation into a final debit."""
    night = _night(rules=_hold_rule())
    _body(night, _transfer(1, 6000), 1)

    night.decide(_verdict(2, 1, "LEGIT"), 2)

    assert night.ledger.balance("A-1") == 94000


def test_a_legit_verdict_credits_an_internal_transfer():
    """LEGIT credits the receiver of an INTERNAL transfer."""
    night = _night(rules=_hold_rule())
    _body(night, _internal_transfer(1, 6000), 1)

    night.decide(_verdict(2, 1, "LEGIT"), 2)

    assert night.ledger.balance("A-1") == 94000
    assert night.ledger.balance("A-2") == 6000


def test_a_verdict_on_an_unknown_event_has_no_money_effect():
    """A verdict about an event that was never held changes nothing."""
    night = _night(rules=_hold_rule())
    _body(night, _transfer(1, 6000), 1)

    night.decide(_verdict(2, 99, "FRAUD"), 2)

    assert night.ledger.balance("A-1") == 94000


def test_a_verdict_on_an_approved_event_has_no_money_effect():
    """Only a HOLD that is still open can be resolved."""
    night = _night()
    _body(night, _transfer(1, 6000), 1)
    assert night.ledger.balance("A-1") == 94000

    night.decide(_verdict(2, 1, "FRAUD"), 2)

    assert night.ledger.balance("A-1") == 94000


def test_a_fraud_verdict_marks_the_payee_as_a_fraudster():
    """A FRAUD verdict on a TRANSFER marks its payee, whatever we decided."""
    from app.facts import builtin_facts

    night = _night(rules=_hold_rule())
    _body(night, _transfer(1, 6000), 1)

    night.decide(_verdict(2, 1, "FRAUD"), 2)

    assert night.ledger.is_confirmed_fraud("C-1", "X-1")

    # The next transfer to that payee sees the flag.
    facts = builtin_facts(_transfer(3, 6000, minute=80), night._night_state())
    assert facts["counterparty.confirmed_fraud"] is True


def test_a_repeated_verdict_changes_nothing_more():
    """A second verdict on the same hold does not move the money again."""
    night = _night(rules=_hold_rule())
    _body(night, _transfer(1, 6000), 1)

    night.decide(_verdict(2, 1, "FRAUD"), 2)
    assert night.ledger.balance("A-1") == 100000

    night.decide(_verdict(3, 1, "FRAUD"), 3)
    assert night.ledger.balance("A-1") == 100000


# --------------------------------------------------------------- isolation


def test_two_nights_do_not_share_state():
    """Nights are fully isolated from each other."""
    one = _night(balance=100000)
    two = _night(balance=100000)

    one.ledger.freeze("A-1")
    one.ledger.credit("A-1", 1000)

    assert two.ledger.balance("A-1") == 100000
    assert not two.ledger.is_frozen("A-1")
