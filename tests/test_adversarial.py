"""Adversarial tests: the spec plants undefined concepts on purpose.

Rule Language §1.4: "Anything the keyword table does not define counts as
missing." And §1.8 says 422 COMPILATION_FAILED is "never the expected
answer". So a rule that names something undefined must still compile, and
the undefined part must read as a MISSING fact -- which evaluates false,
not as an error.
"""

from __future__ import annotations

from app.rules.compiler import compile_rule
from app.rules.parser import UNDEFINED_PREFIX


def test_undefined_concept_compiles_and_is_undefined():
    rule = compile_rule(
        "R-X",
        "If the customer's risk score is above 70, decline it as account takeover.",
    )
    assert rule.when is not None
    facts = [rule.when]
    while facts:
        node = facts.pop()
        if "fact" in node:
            assert node["fact"].startswith(UNDEFINED_PREFIX)
        else:
            for key in ("all", "any"):
                facts.extend(node.get(key) or [])
            if "not" in node:
                facts.append(node["not"])


def test_outcome_words_do_not_leak_into_the_condition():
    """The reason phrase belongs to the outcome, not the condition.

    "as account takeover" contains the bare word "account", which the
    event.account_id pattern would otherwise read as the account id -- and
    the rule would fire on every event instead of never.
    """
    rule = compile_rule(
        "R-X",
        "If the customer's risk score is above 70, decline it as account takeover.",
    )
    for leaf in _leaves(rule.when):
        assert leaf.get("fact", "").startswith(UNDEFINED_PREFIX), leaf


def test_a_generic_noun_is_not_read_as_a_field():
    """"the customer" and "the account" are too common to match on their own."""
    rule = compile_rule(
        "R-X",
        "If the customer's loyalty tier is gold, decline it as mule activity.",
    )
    for leaf in _leaves(rule.when):
        assert leaf.get("fact", "").startswith(UNDEFINED_PREFIX), leaf


def test_undefined_window_is_undefined_not_an_error():
    """A 40-minute failed-login window is not one the spec defines."""
    rule = compile_rule(
        "R-X",
        "If the customer has failed to log in 2 or more times in the 40 minutes "
        "before this event, decline it as account takeover.",
    )
    assert rule.when is not None
    assert any(
        leaf.get("fact", "").startswith(UNDEFINED_PREFIX)
        for leaf in _leaves(rule.when)
    )


def test_undefined_rule_still_has_an_outcome():
    """The outcome is read even when the condition cannot be."""
    rule = compile_rule(
        "R-X",
        "If the customer's zodiac sign is a tiger, hold it for the analysts as "
        "mule activity.",
    )
    assert rule.decision == "HOLD"
    assert rule.reason == "MULE_ACTIVITY"


def test_empty_text_compiles_without_raising():
    rule = compile_rule("R-X", "")
    assert rule.when is not None


def test_gibberish_compiles_without_raising():
    rule = compile_rule("R-X", "asdf qwerty zxcv")
    assert rule.when is not None


def test_a_rule_never_raises_on_any_text():
    """The compiler is total. No input may produce an exception."""
    texts = [
        "",
        ".",
        ",,,,",
        "if",
        "if then",
        "either",
        "both",
        "not",
        "is one of",
        "contains any of these, ignoring case:",
        "50",
        "50000 Taka or more",
        "the amount is 50000 Taka or more",
        "x" * 5000,
    ]
    for text in texts:
        rule = compile_rule("R-X", text)
        assert rule.when is not None


def _leaves(node):
    out = []
    if not isinstance(node, dict):
        return out
    if "fact" in node:
        out.append(node)
        return out
    for key in ("all", "any"):
        for child in node.get(key) or []:
            out.extend(_leaves(child))
    if "not" in node:
        out.extend(_leaves(node["not"]))
    return out
