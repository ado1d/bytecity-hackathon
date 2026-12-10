"""The golden test: the sample night's rules must compile exactly.

Rule Language publishes the compiled form of both rulesets in the sample
night. That is the one piece of ground truth we have for the compiler, so
we assert on it byte-for-byte.
"""

from __future__ import annotations

from app.rules.compiler import compile_rule
from app.rules.parser import parse_condition

R1_TEXT = (
    "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee "
    "they have never paid before, and on top of both of those either the amount is 50000 Taka or "
    "more or the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, "
    "card payments or bill payments) in the 10 minutes before this one, then decline it as an "
    "account takeover, freeze the account, and don't check any further rules."
)

R2_TEXT = (
    "Decline it as an account takeover and freeze the account when three things come together: "
    "the customer's latest SIM swap was 60 minutes ago or less, it's a transfer to a payee this "
    "customer has never paid before, and either the amount is at least 50000 Taka or this account "
    "already made at least 1 outgoing payment (a transfer, MFS cash-out, card payment or bill "
    "payment) in the 10 minutes before this one. Once that matches, don't check any further rules."
)

R3_TEXT = (
    "If the customer has failed to log in 2 or more times in the 45 minutes before this event, "
    "and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account "
    "takeover, and keep checking the rest."
)

GOLDEN_R1 = {
    "id": "R-ATO-02",
    "when": {
        "all": [
            {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
            {"fact": "counterparty.is_new", "op": "eq", "value": True},
            {
                "any": [
                    {"fact": "event.amount", "op": "gte", "value": 50000},
                    {"fact": "f.out_count_10m", "op": "gte", "value": 1},
                ]
            },
        ]
    },
    "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True},
    "stop": True,
}

GOLDEN_R3 = {
    "id": "R-ATO-03",
    "when": {
        "all": [
            {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
            {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
        ]
    },
    "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER"},
    "stop": False,
}


def test_r1_compiles_to_the_published_tree():
    rule = compile_rule("R-ATO-02", R1_TEXT, priority=10)
    assert rule.to_dict() == GOLDEN_R1


def test_r2_compiles_to_the_published_tree():
    """The same rule, said in other words, must compile identically."""
    rule = compile_rule("R-ATO-02", R2_TEXT, priority=10)
    assert rule.to_dict() == GOLDEN_R1


def test_r3_compiles_to_the_published_tree():
    rule = compile_rule("R-ATO-03", R3_TEXT, priority=20)
    assert rule.to_dict() == GOLDEN_R3


def test_r1_and_r2_read_the_same_keywords():
    """The response's facts object is limited to what the rules read, so the
    two wordings must read exactly the same keywords."""
    one = compile_rule("R-ATO-02", R1_TEXT)
    two = compile_rule("R-ATO-02", R2_TEXT)
    assert one.keywords == two.keywords
