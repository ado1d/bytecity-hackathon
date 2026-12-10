"""The operator grammar of the rule language.

Rule Language §1.4 lists the operators and §1.7 fixes the exact phrases:

    eq / neq        "is" / "is not equal to" / "is something other than"
    gt / gte        "more than X" / "X or more" / "at least X"
    lt / lte        "less than X" / "X or less" / "no more than X"
    in / not_in     "is one of" / "is none of"
    contains_any    "contains any of these, ignoring case: ..."
    is_missing      "is missing or null"

The spec bans "over", "under", "above", "below", "up to", "within", "between",
"around" and "about" -- so we never accept them, and we never emit them.

The tricky part is the *comparison* phrases: "50000 Taka or more" puts the
number before the comparator, while "more than X" puts it after. And "60
minutes ago or less" has the number, then a unit, then the comparator. So the
value capture has to allow a short gap between the number and the comparator.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: The nine legal operators.
OPERATORS: frozenset[str] = frozenset(
    {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}
)

#: Operators whose value is a number.
NUMERIC_OPERATORS: frozenset[str] = frozenset({"gt", "gte", "lt", "lte"})

#: Operators whose value is a list.
LIST_OPERATORS: frozenset[str] = frozenset({"in", "not_in"})


@dataclass(frozen=True)
class OperatorMatch:
    """One operator occurrence found in a piece of text."""

    op: str
    #: The numeric value, for numeric operators.
    value: int | None
    #: The span in the original text this match covers.
    start: int
    end: int
    #: For list operators: the raw text of the list body.
    list_body: str | None = None


#: A number, optionally signed, optionally with a unit after it.
_NUMBER = r"-?\d+"

#: The phrases that compare a number that comes *before* the comparator.
#: "X or more" / "X or less" / "at least X" / "no more than X".
_AFTER_NUMBER: tuple[tuple[str, str], ...] = (
    (r"or more", "gte"),
    (r"or less", "lte"),
    (r"or fewer", "lte"),
    (r"at least", "gte"),
    (r"at most", "lte"),
    (r"no more than", "lte"),
    (r"no fewer than", "gte"),
    (r"no less than", "gte"),
)

#: The phrases that compare a number that comes *after* the comparator.
#: "more than X" / "less than X".
_BEFORE_NUMBER: tuple[tuple[str, str], ...] = (
    (r"at least", "gte"),
    (r"at most", "lte"),
    (r"no more than", "lte"),
    (r"no fewer than", "gte"),
    (r"no less than", "gte"),
    (r"more than", "gt"),
    (r"less than", "lt"),
)

#: Words allowed between the number and the comparator.
#: "60 minutes ago or less" -> number, "minutes ago", comparator.
_UNIT_GAP = r"(?:[A-Za-z]+(?:\s+[A-Za-z]+){0,3}\s+)?"

#: A quoted literal, as the desk says open text values.
_QUOTED = r'"([^"]*)"'

#: A bare literal in a list.
_BARE = r"([^,;:]+)"


def _numeric_matches(text: str) -> list[OperatorMatch]:
    """Every numeric comparison in ``text``.

    Both orders are recognised, and the longest unit gap wins so that
    "60 minutes ago or less" is not read as "60 or less".
    """
    out: list[OperatorMatch] = []

    for phrase, op in _AFTER_NUMBER:
        pattern = re.compile(
            rf"(?P<num>{_NUMBER})\s*(?P<unit>{_UNIT_GAP})?(?P<cmp>{phrase})\b",
            re.IGNORECASE,
        )
        for m in pattern.finditer(text):
            out.append(
                OperatorMatch(
                    op=op,
                    value=int(m.group("num")),
                    start=m.start(),
                    end=m.end(),
                )
            )

    for phrase, op in _BEFORE_NUMBER:
        pattern = re.compile(
            rf"(?P<cmp>{phrase})\s+(?P<num>{_NUMBER})\b",
            re.IGNORECASE,
        )
        for m in pattern.finditer(text):
            out.append(
                OperatorMatch(
                    op=op,
                    value=int(m.group("num")),
                    start=m.start(),
                    end=m.end(),
                )
            )

    return out
