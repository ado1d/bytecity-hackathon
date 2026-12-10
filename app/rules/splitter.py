"""Splitting a rule's condition text into its parts.

Rule Language §1.7 fixes the connective vocabulary and its precedence:

    explicit marker (either/both)  >  list marker ("N things:", "all of
    these:", "any one of these:")  >  bare "or"  >  bare "and"

So "either A or B" binds tighter than the surrounding "and", producing
``all[..., any[A, B]]`` rather than a flat ``any``.

Two traps this module exists to avoid:

1. **A bare " or " inside an operator phrase.** "50000 Taka or more" is one
   comparison, not a disjunction. So operator phrases are *masked* before
   any splitting happens.
2. **"on top of both of those"** is a suffix connective, not a prefix. It
   binds the right-hand clause to the group built so far, so it is handled
   at the clause-list level before the general "and" split -- otherwise the
   nested "any" gets flattened.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: A sentinel that cannot occur in rule text.
MASK = "\x00MASK{}\x00"

#: Operator phrases that contain a bare " or " and must be masked first.
#: Longest first so "no more than" is masked before "more than".
_OPERATOR_PHRASES: tuple[str, ...] = (
    "no more than",
    "no fewer than",
    "no less than",
    "at least",
    "at most",
    "or more",
    "or less",
    "or fewer",
    "more than",
    "less than",
    "is not equal to",
    "is something other than",
    "is missing or null",
    "is one of",
    "is none of",
    "contains any of these, ignoring case:",
    "is not the case that",
)

#: Connectives that bind tightest.
EXPLICIT_MARKERS: tuple[str, ...] = ("either", "both")

#: List markers: "three things:", "all of these:", "any one of these:".
LIST_MARKER = re.compile(
    r"(?:all of these|any one of these|one of these|"
    r"(?:one|two|three|four|five|six|seven|eight|nine|ten) things)"
    r"(?:\s+(?:come\s+together|are\s+true|hold|apply))?\s*:",
    re.IGNORECASE,
)

#: The suffix connective that binds the right clause to the group so far.
ON_TOP_OF = re.compile(
    r"\bon top of (?:both of those|both|those|either of those)\b", re.IGNORECASE
)

#: A leading "if" or "when" that opens the condition.
_LEAD_IF = re.compile(r"^\s*(?:if|when|whenever)\s+", re.IGNORECASE)


@dataclass
class Masked:
    """A piece of text with its operator phrases masked out."""

    text: str
    #: The masked text, with operator phrases replaced by sentinels.
    masked: str
    #: The sentinels, in order, so the original text can be restored.
    saved: list[str]

    def restore(self, masked_text: str) -> str:
        """Put the operator phrases back into a masked fragment.

        The sentinels are numbered globally, so the registry is the source
        of truth here -- not this object's own ``saved`` list.
        """
        return restore_mask(masked_text)


#: Every sentinel we have handed out, mapped to the phrase it replaced.
#: The registry is global because masking happens in nested calls -- a
#: splitter may split text that an outer splitter already masked -- and the
#: saved phrases have to survive all of them.
_MASK_SAVED: dict[str, str] = {}

#: The shape of a sentinel.
_MASK_SENTINEL = re.compile(re.escape(MASK).replace(r"\{\}", r"\d+"))


def mask_operators(text: str) -> Masked:
    """Replace operator phrases with sentinels.

    The phrases are matched case-insensitively but restored with their
    original spelling.
    """
    saved: list[str] = []
    out = text
    for phrase in _OPERATOR_PHRASES:
        index = 0
        while True:
            found = out.lower().find(phrase.lower(), index)
            if found == -1:
                break
            original = out[found : found + len(phrase)]
            sentinel = MASK.format(len(_MASK_SAVED))
            _MASK_SAVED[sentinel] = original
            out = out[:found] + sentinel + out[found + len(phrase) :]
            saved.append(original)
            index = found + len(sentinel)
    return Masked(text=text, masked=out, saved=saved)


def restore_mask(text: str) -> str:
    """Put the operator phrases back into a masked fragment."""
    return _MASK_SENTINEL.sub(lambda m: _MASK_SAVED.get(m.group(0), m.group(0)), text)


def is_masked(text: str) -> bool:
    """Whether ``text`` already carries mask sentinels."""
    return _MASK_SENTINEL.search(text) is not None


def strip_lead(text: str) -> str:
    """Drop a leading "if" / "when" and surrounding whitespace."""
    return _LEAD_IF.sub("", text).strip()


def split_top_level(text: str, separator: str) -> list[str]:
    """Split ``text`` on ``separator``, ignoring separators inside brackets.

    Brackets matter because the desk writes lists as "is one of: "BD", "US""
    and conditions as "all of these: ...".
    """
    parts: list[str] = []
    depth = 0
    current: list[str] = []
    index = 0
    lowered = text.lower()
    needle = separator.lower()

    while index < len(text):
        char = text[index]
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth = max(0, depth - 1)

        if depth == 0 and lowered.startswith(needle, index):
            parts.append("".join(current).strip())
            current = []
            index += len(needle)
            continue

        current.append(char)
        index += 1

    parts.append("".join(current).strip())
    return [p for p in parts if p]


def split_on_top_level(text: str, separator: str) -> list[str]:
    """Like :func:`split_top_level` but on masked text."""
    masked = mask_operators(text)
    parts = split_top_level(masked.masked, separator)
    return [masked.restore(p) for p in parts]


def find_list_marker(text: str) -> tuple[str | None, str]:
    """Find a list marker in ``text``.

    Returns the marker's kind ("all", "any", "count") and the text after it.
    """
    match = LIST_MARKER.search(text)
    if match is None:
        return None, text
    marker = match.group(0).lower()
    if marker.startswith("all of these"):
        kind = "all"
    elif marker.startswith("any one of these") or marker.startswith("one of these"):
        kind = "any"
    else:
        kind = "count"
    return kind, text[match.end() :]
