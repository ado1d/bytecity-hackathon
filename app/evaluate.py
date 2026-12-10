"""Evaluating a compiled rule against the facts of one event.

Rule Language 1.3: every condition is exactly true or false. There is no
third value and nothing ever raises an error.

Rule Language 1.4 fixes the semantics of every operator. The two rules
that catch people out:

* For every operator except ``is_missing``, the leaf is **false** if the
  fact is missing, null, or of a type the operator or value does not
  accept. That includes ``neq`` and ``not_in``.
* Types are strict. Booleans are not numbers, so ``counterparty.is_new``
  compared with the number 1 never matches.
"""

from __future__ import annotations

import unicodedata
from typing import Any

#: The nine operators of Rule Language 1.4.
OPERATORS = frozenset(
    {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}
)

#: Operators that need a number fact and a number value.
NUMERIC_OPERATORS = frozenset({"gt", "gte", "lt", "lte"})


def _is_number(value: Any) -> bool:
    """True for a JSON number. Booleans are not numbers."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _same_type(fact: Any, value: Any) -> bool:
    """Strict type equality, with booleans kept apart from numbers."""
    if isinstance(fact, bool) or isinstance(value, bool):
        return isinstance(fact, bool) and isinstance(value, bool)
    if _is_number(fact) and _is_number(value):
        return True
    if isinstance(fact, str) and isinstance(value, str):
        return True
    if fact is None or value is None:
        return True
    return type(fact) is type(value)


def _normalize(text: str) -> str:
    """Unicode NFC, then lower-cased (Rule Language 1.4, contains_any)."""
    return unicodedata.normalize("NFC", text).lower()


def evaluate_condition(node: Any, facts: dict[str, Any]) -> bool:
    """Evaluate a condition tree. Never raises."""
    try:
        return _evaluate(node, facts)
    except Exception:
        # A condition that cannot be evaluated is false. An error must never
        # escape into the response.
        return False


def _evaluate(node: Any, facts: dict[str, Any]) -> bool:
    if not isinstance(node, dict):
        return False

    if "all" in node:
        children = node.get("all") or []
        return all(_evaluate(child, facts) for child in children)

    if "any" in node:
        children = node.get("any") or []
        return any(_evaluate(child, facts) for child in children)

    if "not" in node:
        return not _evaluate(node.get("not"), facts)

    if "fact" in node:
        return _evaluate_leaf(node, facts)

    return False


def _evaluate_leaf(node: dict[str, Any], facts: dict[str, Any]) -> bool:
    fact_name = node.get("fact")
    op = node.get("op")
    value = node.get("value")

    if not isinstance(fact_name, str) or op not in OPERATORS:
        return False

    # An undefined keyword is a missing fact (Rule Language 1.5).
    fact = facts.get(fact_name)

    if op == "is_missing":
        return fact is None

    if fact is None:
        # Missing or null: false for every other operator, neq and
        # not_in included.
        return False

    if op == "eq":
        return _same_type(fact, value) and fact == value
    if op == "neq":
        return _same_type(fact, value) and fact != value

    if op in NUMERIC_OPERATORS:
        if not _is_number(fact) or not _is_number(value):
            return False
        if op == "gt":
            return fact > value
        if op == "gte":
            return fact >= value
        if op == "lt":
            return fact < value
        return fact <= value

    if op in ("in", "not_in"):
        if not isinstance(value, list):
            return False
        found = any(_same_type(fact, item) and fact == item for item in value)
        return found if op == "in" else not found

    if op == "contains_any":
        if not isinstance(value, list) or not isinstance(fact, str):
            return False
        haystack = _normalize(fact)
        return any(
            isinstance(item, str) and _normalize(item) in haystack for item in value
        )

    return False
