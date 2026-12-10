"""Validating a compiled rule that came from the LLM.

This module **never raises**. It returns a verdict and, where it can, a
repaired rule. That is deliberate: a 422 COMPILATION_FAILED fails the event
*and* poisons every later event of the night, while a leaf that reads as
MISSING simply evaluates false.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..keywords import (
    ALL_FACT_KEYWORDS,
    DECISIONS,
    FAILED_LOGIN_WINDOWS,
    OUT_COUNT_WINDOWS,
    OUT_SUM_WINDOWS,
    REASON_CODES,
)
from .operators import LIST_OPERATORS, NUMERIC_OPERATORS, OPERATORS

#: The prefix that marks a keyword the table does not define.
UNDEFINED_PREFIX = "__undefined__:"

#: The maximum depth of a condition tree.
MAX_DEPTH = 5


@dataclass
class Validation:
    """The verdict on one LLM-compiled rule."""

    ok: bool
    #: The rule, possibly repaired.
    rule: dict[str, Any] | None = None
    #: What was fixed.
    repairs: list[str] = field(default_factory=list)
    #: Why it was rejected.
    errors: list[str] = field(default_factory=list)


def _rewrite_fact(fact: Any) -> tuple[str, bool]:
    """Rewrite a fact that the keyword table does not define.

    An undefined keyword is a MISSING fact, not an error. So we keep the
    text the LLM gave us, marked so the evaluator treats it as missing.
    """
    if isinstance(fact, str) and fact in ALL_FACT_KEYWORDS:
        return fact, False
    if isinstance(fact, str) and fact.strip():
        return f"{UNDEFINED_PREFIX}{fact.strip()}", True
    return f"{UNDEFINED_PREFIX}", True


def _check_window(keyword: str) -> bool:
    """Whether a {N} family's window is one the spec defines.

    A window outside the defined set means the feature does not exist, so
    the fact is missing -- not an error.
    """
    if keyword.startswith("f.failed_logins_"):
        try:
            minutes = int(keyword[len("f.failed_logins_") : -1])
        except ValueError:
            return False
        return minutes in FAILED_LOGIN_WINDOWS
    if keyword.startswith("f.out_count_"):
        try:
            minutes = int(keyword[len("f.out_count_") : -1])
        except ValueError:
            return False
        return minutes in OUT_COUNT_WINDOWS
    if keyword.startswith("f.out_sum_"):
        try:
            minutes = int(keyword[len("f.out_sum_") : -1])
        except ValueError:
            return False
        return minutes in OUT_SUM_WINDOWS
    return True


def _validate_node(node: Any, depth: int, repairs: list[str], errors: list[str]) -> Any:
    """Validate one node of the condition tree."""
    if depth > MAX_DEPTH:
        errors.append(f"tree deeper than {MAX_DEPTH}")
        return None
    if not isinstance(node, dict):
        errors.append("node is not an object")
        return None

    if "all" in node or "any" in node:
        key = "all" if "all" in node else "any"
        children = node.get(key)
        if not isinstance(children, list):
            errors.append(f"{key} is not a list")
            return None
        out = []
        for child in children:
            validated = _validate_node(child, depth + 1, repairs, errors)
            if validated is not None:
                out.append(validated)
        return {key: out}

    if "not" in node:
        inner = _validate_node(node["not"], depth + 1, repairs, errors)
        if inner is None:
            return None
        return {"not": inner}

    if "fact" not in node:
        errors.append("leaf has no fact")
        return None

    fact, rewritten = _rewrite_fact(node.get("fact"))
    if rewritten:
        repairs.append(f"undefined fact {node.get('fact')!r} -> missing")

    op = node.get("op")
    if not isinstance(op, str) or op not in OPERATORS:
        errors.append(f"illegal operator {op!r}")
        return None

    value = node.get("value")

    # -- value type per operator, strict --------------------------------
    if op in NUMERIC_OPERATORS:
        if not isinstance(value, int) or isinstance(value, bool):
            errors.append(f"{op} needs an integer value")
            return None
    elif op == "is_missing":
        value = None
    elif op in LIST_OPERATORS:
        if not isinstance(value, list):
            errors.append(f"{op} needs an array value")
            return None
        if op == "contains_any":
            for element in value:
                if not isinstance(element, str):
                    errors.append("contains_any needs an array of strings")
                    return None
    elif op == "contains_any":
        if not isinstance(value, list) or not all(
            isinstance(e, str) for e in value
        ):
            errors.append("contains_any needs an array of strings")
            return None
    else:
        # eq / neq: the value keeps whatever type the fact holds.
        if value is not None and not isinstance(value, (bool, int, float, str)):
            errors.append("eq/neq need a scalar value")
            return None

    # -- an undefined window makes the fact missing ----------------------
    if not _check_window(fact):
        repairs.append(f"undefined window in {fact!r} -> missing")
        fact = f"{UNDEFINED_PREFIX}{fact}"

    return {"fact": fact, "op": op, "value": value}


def validate_rule(
    raw: Any,
    expected_id: str,
) -> Validation:
    """Validate one LLM-compiled rule against the input rule.

    A rule whose id does not match the input is rejected outright -- the
    model has confused one rule for another. Everything else is repaired
    where possible.
    """
    repairs: list[str] = []
    errors: list[str] = []

    if not isinstance(raw, dict):
        return Validation(ok=False, errors=["rule is not an object"])

    rule_id = raw.get("id")
    if isinstance(rule_id, str) and rule_id != expected_id:
        errors.append(f"id {rule_id!r} does not match {expected_id!r}")

    condition = raw.get("when")
    if condition is None:
        condition = raw.get("condition")
    if condition is None:
        errors.append("rule has no condition")
        return Validation(ok=False, errors=errors)

    node = _validate_node(condition, 1, repairs, errors)
    if node is None or errors:
        return Validation(ok=False, repairs=repairs, errors=errors)

    then = raw.get("then")
    if not isinstance(then, dict):
        errors.append("rule has no outcome")
        return Validation(ok=False, repairs=repairs, errors=errors)

    decision = then.get("decision")
    if decision not in DECISIONS:
        errors.append(f"illegal decision {decision!r}")
        return Validation(ok=False, repairs=repairs, errors=errors)

    reason = then.get("reason")
    if reason not in REASON_CODES:
        errors.append(f"illegal reason {reason!r}")
        return Validation(ok=False, repairs=repairs, errors=errors)

    freeze = then.get("freeze", False)
    if not isinstance(freeze, bool):
        repairs.append(f"freeze {freeze!r} -> False")
        freeze = False

    stop = raw.get("stop", False)
    if not isinstance(stop, bool):
        repairs.append(f"stop {stop!r} -> False")
        stop = False

    rule = {
        "id": expected_id,
        "when": node,
        "then": {"decision": decision, "reason": reason},
        "stop": stop,
    }
    if freeze:
        rule["then"]["freeze"] = True

    return Validation(ok=True, rule=rule, repairs=repairs, errors=errors)
