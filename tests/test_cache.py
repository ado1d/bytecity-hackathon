"""The compiled-ruleset cache.

The cache key is the *content* of the ruleset, not its version string:
the desk may keep the version and change the wording, and the compiled
form must change with it.
"""

from __future__ import annotations

import asyncio

import pytest

from app.night import Night
from app.rules import cache
from app.rules.compiler import compile_rule_async


@pytest.fixture(autouse=True)
def _clean_cache():
    cache.clear_cache()
    yield
    cache.clear_cache()


def _ruleset(text: str, version: str = "R-1") -> dict:
    return {
        "version": version,
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {
                "id": "R-A",
                "priority": 10,
                "enabled": True,
                "text": text,
            }
        ],
    }


def test_the_same_ruleset_is_compiled_once():
    """A ruleset sent twice is compiled once."""
    night = Night("S-1")
    rules = _ruleset(
        "If the amount is 5000 Taka or more, decline it as card testing, "
        "and keep checking the rest."
    )
    night.install_ruleset(rules)
    assert cache.cache_size() == 1

    night.install_ruleset(rules)
    assert cache.cache_size() == 1


def test_a_changed_text_is_a_different_cache_entry():
    """The version string may stay while the wording changes."""
    night = Night("S-1")
    night.install_ruleset(
        _ruleset(
            "If the amount is 5000 Taka or more, decline it as card testing, "
            "and keep checking the rest."
        )
    )
    night.install_ruleset(
        _ruleset(
            "If the amount is 9000 Taka or more, decline it as card testing, "
            "and keep checking the rest."
        )
    )
    assert cache.cache_size() == 2


def test_the_same_version_with_a_new_text_is_not_reused():
    """The content hash, not the version, is the key."""
    night = Night("S-1")
    night.install_ruleset(
        _ruleset(
            "If the amount is 5000 Taka or more, decline it as card testing, "
            "and keep checking the rest.",
            version="R-1",
        )
    )
    night.install_ruleset(
        _ruleset(
            "If the amount is 9000 Taka or more, decline it as card testing, "
            "and keep checking the rest.",
            version="R-1",
        )
    )
    assert cache.cache_size() == 2
    leaf = night.ruleset.ordered_rules()[0].when
    assert leaf["value"] == 9000


def test_a_repeated_ruleset_costs_only_one_llm_call(monkeypatch):
    """The LLM is the slow part, so a repeated ruleset must not pay it twice."""
    calls: list[str] = []

    async def fake(rule_id: str, text: str):
        calls.append(rule_id)
        return {
            "id": rule_id,
            "when": {"fact": "f.risk_score", "op": "gt", "value": 70},
            "then": {"decision": "DECLINE", "reason": "MULE_ACTIVITY"},
            "stop": False,
        }

    from app.rules import compiler

    monkeypatch.setattr(compiler, "_llm_compile", fake)

    night = Night("S-1")
    rules = _ruleset(
        "If the customer's risk score is above 70, decline it as mule activity, "
        "and keep checking the rest."
    )
    asyncio.run(night.install_ruleset_async(rules))
    assert calls == ["R-A"]

    asyncio.run(night.install_ruleset_async(rules))
    assert calls == ["R-A"], "the second install must come from the cache"
