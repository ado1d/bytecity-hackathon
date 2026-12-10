"""Extracting the outcome of a rule from its text.

Rule Language §1.7: the outcome is always said completely, once, with these
words (the form may vary, never the word):

    Decision   approve it | hold it (for the analysts) | decline it
    Reason     "as an account takeover" | "as mule activity" |
               "as a social engineering scam" | "as card testing" |
               "as a dormant reactivation" | NONE: "with no fraud reason"
    Freeze     true: "and freeze the account". Otherwise nothing is said.
    Stop       true: "and don't check any further rules".
               false: "and keep checking the rest". Always said.

The words "stop", "block", "reject", "flag" and "allow" are never used for an
outcome -- so if we see "block" it is not an outcome and must be ignored.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: Decision -> the phrases that say it.
DECISION_PHRASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("DECLINE", ("decline it", "decline the transaction", "decline this")),
    ("HOLD", ("hold it", "hold the transaction", "hold this")),
    ("APPROVE", ("approve it", "approve the transaction", "approve this")),
)

#: Reason code -> the phrases that say it.
#:
#: The reason is said with an article ("as an account takeover"), but the
#: desk may drop it ("as account takeover"). Both are the same outcome, so
#: both are listed -- otherwise the article-less form would leave "account"
#: behind and the leftover text would be read as a condition.
REASON_PHRASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ACCOUNT_TAKEOVER", ("as an account takeover", "as account takeover")),
    ("MULE_ACTIVITY", ("as mule activity",)),
    ("SOCIAL_ENGINEERING_SCAM", ("as a social engineering scam",)),
    ("CARD_TESTING", ("as card testing",)),
    ("DORMANT_REACTIVATION", ("as a dormant reactivation",)),
)

#: The phrase that says the reason is NONE.
NO_REASON_PHRASES: tuple[str, ...] = ("with no fraud reason",)

#: Phrases that say the account must be frozen.
FREEZE_PHRASES: tuple[str, ...] = (
    "freeze the account",
    "freeze that account",
    "freeze their account",
)

#: Phrases that say whether to keep checking further rules.
STOP_PHRASES: tuple[str, ...] = (
    "don't check any further rules",
    "dont check any further rules",
    "do not check any further rules",
)
CONTINUE_PHRASES: tuple[str, ...] = (
    "keep checking the rest",
    "keep checking further rules",
)

#: Words that are never an outcome, even though they look like one.
#: The spec bans them outright, so seeing one means we mis-parsed the
#: condition text rather than that the outcome was banned.
BANNED_OUTCOME_WORDS: tuple[str, ...] = (
    "stop",
    "block",
    "reject",
    "flag",
    "allow",
)


@dataclass
class Outcome:
    """The outcome part of a compiled rule."""

    decision: str = "APPROVE"
    reason: str = "NONE"
    freeze: bool = False
    stop: bool = False


def _find_first(text: str, phrases: tuple[str, ...]) -> int:
    """The index of the earliest matching phrase, or -1.

    The longest phrase wins at the same position, so "as an account takeover"
    beats any shorter prefix that starts in the same place.
    """
    best = -1
    best_len = 0
    for phrase in phrases:
        index = text.find(phrase)
        if index == -1:
            continue
        if best == -1 or index < best or (index == best and len(phrase) > best_len):
            best = index
            best_len = len(phrase)
    return best


def extract_outcome(text: str) -> Outcome:
    """Extract the outcome from a rule's text.

    Every field has a defined default, so extraction never fails. A rule that
    says nothing we recognise gets APPROVE / NONE / no freeze / keep checking,
    which is the ruleset's own default behaviour anyway.
    """
    lowered = text.lower()

    decision = "APPROVE"
    best_index = -1
    for name, phrases in DECISION_PHRASES:
        index = _find_first(lowered, phrases)
        if index != -1 and (best_index == -1 or index < best_index):
            best_index = index
            decision = name

    reason = "NONE"
    best_index = -1
    for name, phrases in REASON_PHRASES:
        index = _find_first(lowered, phrases)
        if index != -1 and (best_index == -1 or index < best_index):
            best_index = index
            reason = name
    # "with no fraud reason" says the reason explicitly is NONE.
    if _find_first(lowered, NO_REASON_PHRASES) != -1:
        reason = "NONE"

    freeze = any(phrase in lowered for phrase in FREEZE_PHRASES)

    if any(phrase in lowered for phrase in STOP_PHRASES):
        stop = True
    elif any(phrase in lowered for phrase in CONTINUE_PHRASES):
        stop = False
    else:
        # The spec says stop is always said, but if it is not, the safe
        # default is to keep checking -- a rule that stops the engine by
        # accident would skip later, higher-priority rules.
        stop = False

    return Outcome(decision=decision, reason=reason, freeze=freeze, stop=stop)
