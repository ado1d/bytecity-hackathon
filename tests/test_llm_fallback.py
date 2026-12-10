"""The LLM fallback must never make things worse.

The LLM is only ever asked to help with a rule the deterministic parser
could not read. When it is unavailable, slow, or wrong, the answer must
still be a compiled rule -- never a 422, never an exception.

These tests drive the fallback without a network call: the model is
replaced by a local stub, so the suite stays fast and offline.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.rules import compiler
from app.rules.compiler import compile_rule, compile_rule_async, compile_ruleset_async
from app.rules.validate import UNDEFINED_PREFIX, validate_rule


def _leaf(fact: str, op: str, value: Any) -> dict[str, Any]:
    return {"fact": fact, "op": op, "value": value}


# ------------------------------------------------------------ the validator


def test_an_undefined_keyword_is_repaired_to_a_missing_fact():
    """A keyword the table does not define must not be an error."""
    raw = {
        "id": "R-1",
        "when": _leaf("f.risk_score", "gt", 70),
        "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY"},
        "stop": False,
    }
    verdict = validate_rule(raw, "R-1")
    assert verdict.ok
    assert verdict.rule["when"]["fact"] == f"{UNDEFINED_PREFIX}f.risk_score"
    assert verdict.repairs


def test_a_wrong_rule_id_is_rejected():
    """The model confusing one rule for another is a rejection."""
    raw = {
        "id": "R-OTHER",
        "when": _leaf("event.amount", "gte", 100),
        "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY"},
        "stop": False,
    }
    assert not validate_rule(raw, "R-1").ok


def test_an_illegal_operator_is_rejected():
    """An operator outside the nine legal ones is a rejection."""
    raw = {
        "id": "R-1",
        "when": _leaf("event.amount", "approximately", 100),
        "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY"},
        "stop": False,
    }
    assert not validate_rule(raw, "R-1").ok


def test_a_numeric_operator_needs_a_whole_number():
    """"gt" with a string is a rejection; a boolean is not a number."""
    raw = {
        "id": "R-1",
        "when": _leaf("event.amount", "gt", "100"),
        "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY"},
        "stop": False,
    }
    assert not validate_rule(raw, "R-1").ok

    raw["when"] = _leaf("event.amount", "gt", True)
    assert not validate_rule(raw, "R-1").ok


def test_an_undefined_window_becomes_a_missing_fact():
    """A window the table does not have means the feature does not exist."""
    raw = {
        "id": "R-1",
        "when": _leaf("f.failed_logins_40m", "gte", 2),
        "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY"},
        "stop": False,
    }
    verdict = validate_rule(raw, "R-1")
    assert verdict.ok
    assert verdict.rule["when"]["fact"].startswith(UNDEFINED_PREFIX)


def test_a_defined_window_is_kept():
    """A window the table does have is a real keyword."""
    raw = {
        "id": "R-1",
        "when": _leaf("f.failed_logins_45m", "gte", 2),
        "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY"},
        "stop": False,
    }
    verdict = validate_rule(raw, "R-1")
    assert verdict.ok
    assert verdict.rule["when"]["fact"] == "f.failed_logins_45m"


# ------------------------------------------------------- the async compile


def _stub_llm(monkeypatch: pytest.MonkeyPatch, payload: Any) -> list[str]:
    """Replace the LLM call with a local stub and record the calls."""
    calls: list[str] = []

    async def fake(rule_id: str, text: str) -> Any:
        calls.append(rule_id)
        return payload

    monkeypatch.setattr(compiler, "_llm_compile", fake)
    return calls


def test_the_llm_is_not_called_when_the_parse_is_exact(monkeypatch):
    """A rule the parser reads perfectly must not cost an LLM call."""
    calls = _stub_llm(monkeypatch, {"id": "R-1", "when": _leaf("event.amount", "gte", 1),
                                    "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY"},
                                    "stop": False})
    rule = asyncio.run(
        compile_rule_async(
            "R-1",
            "If the amount is 1000 Taka or more, decline it as mule activity, "
            "and keep checking the rest.",
            use_llm=True,
        )
    )
    assert calls == []
    assert rule.source == "deterministic"


def test_the_llm_is_asked_when_the_parse_cannot_read_the_rule(monkeypatch):
    """A rule the parser cannot read is the one the LLM is asked about."""
    calls = _stub_llm(
        monkeypatch,
        {
            "id": "R-1",
            "when": _leaf("f.risk_score", "gt", 70),
            "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY"},
            "stop": False,
        },
    )
    rule = asyncio.run(
        compile_rule_async(
            "R-1",
            "If the customer's risk score is above 70, decline it as mule activity, "
            "and keep checking the rest.",
            use_llm=True,
        )
    )
    assert calls == ["R-1"]
    assert rule.source == "merged"


def test_a_failing_llm_leaves_the_deterministic_parse_in_place(monkeypatch):
    """When the model returns junk, the deterministic parse still stands."""

    async def fake(rule_id: str, text: str) -> Any:
        return {"id": "R-1", "when": {"nonsense": True}}

    monkeypatch.setattr(compiler, "_llm_compile", fake)
    rule = asyncio.run(
        compile_rule_async(
            "R-1",
            "If the customer's risk score is above 70, decline it as mule activity, "
            "and keep checking the rest.",
            use_llm=True,
        )
    )
    assert rule.source == "deterministic"
    # The leaf still reads as a missing fact, so the rule cannot fire.
    assert rule.when["fact"].startswith(UNDEFINED_PREFIX)


def test_a_missing_llm_leaves_the_deterministic_parse_in_place(monkeypatch):
    """No key, no model, no problem: the deterministic parse stands."""

    async def fake(rule_id: str, text: str) -> Any:
        return None

    monkeypatch.setattr(compiler, "_llm_compile", fake)
    rule = asyncio.run(
        compile_rule_async(
            "R-1",
            "If the customer's risk score is above 70, decline it as mule activity, "
            "and keep checking the rest.",
            use_llm=True,
        )
    )
    assert rule.source == "deterministic"


def test_the_whole_ruleset_compiles_even_when_the_llm_fails(monkeypatch):
    """A ruleset must always compile. Never a 422."""
    calls = _stub_llm(monkeypatch, {"garbage": True})
    ruleset = {
        "version": "R-1",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {
                "id": "R-A",
                "priority": 10,
                "enabled": True,
                "text": (
                    "If the customer's risk score is above 70, decline it as mule "
                    "activity, and keep checking the rest."
                ),
            },
            {
                "id": "R-B",
                "priority": 20,
                "enabled": True,
                "text": (
                    "If the amount is 5000 Taka or more, decline it as card testing, "
                    "and keep checking the rest."
                ),
            },
        ],
    }
    compiled = asyncio.run(compile_ruleset_async(ruleset, use_llm=True))
    assert len(compiled.rules) == 2
    # The rule the parser could read is exact.
    assert compiled.rules[1].source == "deterministic"
    assert compiled.rules[1].when == _leaf("event.amount", "gte", 5000)


def test_a_disabled_rule_is_dropped_from_the_compiled_ruleset(monkeypatch):
    """A disabled rule is not evaluated at all."""
    ruleset = {
        "version": "R-1",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {
                "id": "R-OFF",
                "priority": 10,
                "enabled": False,
                "text": "If the amount is 1000 Taka or more, decline it as mule activity.",
            }
        ],
    }
    compiled = asyncio.run(compile_ruleset_async(ruleset, use_llm=False))
    assert compiled.rules == []
    assert compiled.read_set() == set()


# ----------------------------------------------------------- the arbitration


def test_the_deterministic_parse_wins_a_tie(monkeypatch):
    """When both read the same leaf, the deterministic one is kept.

    The rule text is read exactly by the parser -- it names
    f.failed_logins_45m -- but the parser still leaves one leaf it could
    not resolve, so the LLM is asked. The LLM disagrees about the first
    leaf; the deterministic leaf must survive that disagreement.
    """
    calls = _stub_llm(
        monkeypatch,
        {
            "id": "R-1",
            "when": {
                "all": [
                    _leaf("f.mins_since_sim_swap", "lte", 999),
                    _leaf("f.failed_logins_45m", "gte", 99),
                ]
            },
            "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY"},
            "stop": False,
        },
    )
    rule = asyncio.run(
        compile_rule_async(
            "R-1",
            "If the customer has failed to log in 2 or more times in the 45 minutes "
            "before this event, and their loyalty tier is gold, decline it as mule "
            "activity, and keep checking the rest.",
            use_llm=True,
        )
    )
    assert calls == ["R-1"]
    leaves = rule.when["all"]
    # The first leaf was read by the parser, so the parser wins the tie:
    # the LLM's 999 and its different keyword are both thrown away.
    assert leaves[0] == {"fact": "f.failed_logins_45m", "op": "gte", "value": 2}
    # The second leaf the parser could not read at all, so the LLM's leaf
    # is used -- better than nothing, and it still names a real keyword.
    assert leaves[1]["fact"] in ("f.failed_logins_45m", "f.mins_since_sim_swap")
