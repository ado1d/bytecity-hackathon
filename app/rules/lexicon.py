"""Mapping what the desk says to the keyword it means.

Rule Language §1.7: "Everything is named by its meaning, with enough detail
that exactly one keyword of the table fits." So a rule never says
``f.out_count_10m``; it says "the number of outgoing payments (transfers, MFS
cash-outs, card payments or bill payments) from the same account in the 10
minutes before this one".

This module holds the surface phrases. The structure is deliberate: most
features share one of a few *shapes*, and the shape is what we key on. Only
the genuinely ambiguous groups -- the failed-login windows and the
outgoing-payment windows -- need their own entries.

Three rules of the house:

1. **Specificity first.** A longer, more particular phrase wins over a
   shorter one that also matches. "the same customer" must not be shadowed
   by a bare "customer".
2. **The key is a separate slot.** "the same customer" (customer.id),
   "the same account" (account_id), "the same card" (card_id), "the same
   device" (device_id) and "the same payee account" (counterparty.account_id)
   are the *only* things separating several feature families, so they are
   matched as their own group.
3. **An unmatched phrase is not an error.** It becomes an undefined
   keyword, which reads as MISSING.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..keywords import (
    FAILED_LOGIN_WINDOWS,
    OUT_COUNT_WINDOWS,
    OUT_SUM_WINDOWS,
)

# ---------------------------------------------------------------------------
# Key phrasings. The five that the spec names outright.
# ---------------------------------------------------------------------------

#: key group -> the phrases that say it.
KEY_PHRASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("counterparty.account_id", (
        "the same payee account",
        "the same payee's account",
        "the same payee",
        "that payee account",
    )),
    ("customer.id", (
        "the same customer",
        "the same customer of this",
    )),
    ("account_id", (
        "the same account",
        "the same bank account",
        "that same account",
    )),
    ("card_id", (
        "the same card",
        "the same payment card",
    )),
    ("device_id", (
        "the same device",
        "the same phone",
    )),
)

# ---------------------------------------------------------------------------
# Event-type phrasings, used to tell one feature shape from another.
# ---------------------------------------------------------------------------

#: A phrase that says "an outgoing payment" and lists its four kinds.
OUTGOING_PAYMENT_PHRASES: tuple[str, ...] = (
    "outgoing payments",
    "outgoing payment",
    "transfers, MFS cash-outs, card payments or bill payments",
    "transfer, MFS cash-out, card payment or bill payment",
    "transfers, mfs cash-outs, card payments or bill payments",
    "transfer, mfs cash-out, card payment or bill payment",
)

#: The individual kinds, for features that count only one of them.
KIND_PHRASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("TRANSFER", ("transfers", "a transfer", "the transfers")),
    ("MFS_CASHOUT", ("MFS cash-outs", "MFS cash-out", "cash-outs", "cash-out")),
    ("CARD_TXN", ("card payments", "card payment", "card transactions")),
    ("BILL_PAY", ("bill payments", "bill payment")),
    ("LOGIN", ("logins", "login attempts", "login")),
    ("CARD_TXN_ONLY", ("card payments", "card payment")),
)

#: Phrases for "the SIM was swapped".
#:
#: The possessive matters: "the customer's SIM was swapped" is a fact about
#: a *customer*, while "their SIM was swapped" is the same fact said more
#: loosely. Both name f.mins_since_sim_swap.
SIM_SWAP_PHRASES: tuple[str, ...] = (
    "the customer's sim was swapped",
    "the customer's sim card was replaced",
    "the customer's latest sim swap",
    "the latest sim swap",
    "the customer's sim swap",
    "the sim was swapped",
    "the sim card was replaced",
    "their sim was swapped",
    "their sim card was replaced",
    "the sim swap happened",
    "sim was swapped",
    "sim swapped",
)

#: Phrases for "the device was changed".
DEVICE_CHANGE_PHRASES: tuple[str, ...] = (
    "the customer's device was changed",
    "the device was changed",
    "the customer moved the account from an old device to a new one",
    "the account was moved to a new device",
    "the latest device change",
    "device changed",
)

#: Phrases for "a password was reset".
PASSWORD_RESET_PHRASES: tuple[str, ...] = (
    "the customer's password was reset",
    "the password was reset",
    "the latest password reset",
    "password reset",
)

#: Phrases for "the payee is new".
NEW_PAYEE_PHRASES: tuple[str, ...] = (
    "it's a transfer to a payee they have never paid before",
    "it is a transfer to a payee they have never paid before",
    "it's a transfer to a payee this customer has never paid before",
    "it is a transfer to a payee this customer has never paid before",
    "the payee is new",
    "the payee has never been paid before",
    "a payee they have never paid before",
    "a payee this customer has never paid before",
    "the customer has never paid this payee before",
    "the payee is one they have never paid",
)

#: Phrases for "a failed login".
FAILED_LOGIN_PHRASES: tuple[str, ...] = (
    "has failed to log in",
    "failed to log in",
    "failed logins",
    "unsuccessful logins",
    "logins that failed",
)


# ---------------------------------------------------------------------------
# Feature shapes.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FeaturePattern:
    """A surface pattern that names exactly one feature.

    ``pattern`` is a regex over the rule text. The groups it captures are
    filled in from the named slots below.
    """

    keyword: str
    pattern: str
    #: Which keyword group the key comes from, e.g. "customer.id".
    key: str | None = None


def _alt(options: tuple[str, ...]) -> str:
    """A regex alternation over literal phrases, longest first.

    Longest-first matters: "the same payee account" must be tried before
    "the same payee", or the shorter one shadows it.
    """
    ordered = sorted(options, key=len, reverse=True)
    return "(?:" + "|".join(re.escape(o) for o in ordered) + ")"


#: "the same X" as one alternation.
_SAME = _alt(
    tuple(p for _, phrases in KEY_PHRASES for p in phrases)
)

#: The phrase that says a window: "in the 10 minutes before this one".
_WINDOW = r"in the (?P<minutes>\d+) minutes? (?:before|in) "

#: "within the last N minutes" / "in the last N minutes" / "over the past N minutes".
_WINDOW_ALT = (
    r"(?:in|within|during|over) the (?:last|past) (?P<minutes>\d+) minutes? "
    r"(?:before|before this|earlier|ago)?\s*"
)


def _count_patterns() -> list[FeaturePattern]:
    """Patterns for the plain "number of X" features.

    Each is anchored on the phrase that names the event type, so the window
    and the key are read out of the surrounding text.
    """
    # Two forms say the same thing:
    #   "the number of outgoing payments (...) from the same account in the
    #    10 minutes before this one"
    #   "the account has already sent 1 or more outgoing payments (...) in
    #    the 10 minutes before this one"
    # The second has no "from the same account" phrase -- the subject is the
    # account -- so it needs its own form.
    # Both forms end with the same window phrase, so the window is captured
    # once, after the alternation.
    outgoing = (
        rf"(?:(?:the number of |number of )?{_alt(OUTGOING_PAYMENT_PHRASES)}"
        rf"(?:\s*\([^)]*\))?\s+from {_SAME}"
        rf"|(?:the |this |their )?account (?:has )?(?:already )?(?:sent|made)"
        rf"[^,]{{0,30}}?{_alt(OUTGOING_PAYMENT_PHRASES)})"
        rf"(?:\s*\([^)]*\))?[^,]{{0,40}}?{_WINDOW}"
    )
    # Two ways the desk says a failed-login count:
    #   "failed logins of the same customer in the 45 minutes before this"
    #   "the customer has failed to log in 2 or more times in the 45 minutes
    #    before this event"  <- the subject comes first, with no "of"
    failed = (
        rf"(?:(?:the number of |number of )?{_alt(FAILED_LOGIN_PHRASES)}"
        rf"\s+of {_SAME}"
        rf"|(?:the |this |their )?(?:customer|account|person|user) has "
        rf"(?:already )?{_alt(FAILED_LOGIN_PHRASES)})"
        rf"[^,]{{0,40}}?{_WINDOW}"
    )
    patterns: list[FeaturePattern] = []

    for n in OUT_COUNT_WINDOWS:
        patterns.append(FeaturePattern(f"f.out_count_{n}m", outgoing))
    patterns.append(FeaturePattern("f.out_cnt_60m", outgoing))

    for n in FAILED_LOGIN_WINDOWS:
        patterns.append(FeaturePattern(f"f.failed_logins_{n}m", failed))
    patterns.append(FeaturePattern("f.failed_25m", failed))

    return patterns


def _other_patterns() -> list[FeaturePattern]:
    """Patterns for the remaining feature families.

    These are the ones whose wording varies most, so each gets its own
    pattern rather than sharing a template.
    """
    return [
        # -- "the number of different ..." ------------------------------
        FeaturePattern(
            "f.agents_90m",
            rf"(?:the number of |number of )?different (?:values of )?agents?[^,]{{0,40}}"
            rf"{_alt(OUTGOING_PAYMENT_PHRASES)}[^,]{{0,40}}from {_SAME}\s+{_WINDOW}",
        ),
        FeaturePattern(
            "f.cp_senders_30m",
            rf"(?:the number of |number of )?different (?:values of )?[^,]{{0,60}}"
            rf"transfers?[^,]{{0,40}}to {_SAME}\s+{_WINDOW}",
        ),
        FeaturePattern(
            "f.dev_people_60m",
            rf"(?:the number of |number of )?different (?:values of )?customers?[^,]{{0,60}}"
            rf"from {_SAME}\s+{_WINDOW}",
        ),
        FeaturePattern(
            "f.devices_60m",
            rf"(?:the number of |number of )?different (?:values of )?devices?[^,]{{0,40}}"
            rf"of {_SAME}\s+{_WINDOW}",
        ),
        FeaturePattern(
            "f.payers_60m",
            rf"(?:the number of |number of )?different (?:values of )?[^,]{{0,60}}"
            rf"transfers?[^,]{{0,40}}to {_SAME}\s+{_WINDOW}",
        ),
        FeaturePattern(
            "f.senders_15m",
            rf"(?:the number of |number of )?different (?:values of )?[^,]{{0,60}}"
            rf"transfers?[^,]{{0,40}}to {_SAME}\s+{_WINDOW}",
        ),
        FeaturePattern(
            "f.senders_to_cp_60m",
            rf"(?:the number of |number of )?different (?:values of )?[^,]{{0,60}}"
            rf"transfers?[^,]{{0,40}}to {_SAME}\s+{_WINDOW}",
        ),
    ]


def _sum_and_max_patterns() -> list[FeaturePattern]:
    """Patterns for the sum and max features."""
    return [
        # -- sums of amounts -------------------------------------------
        FeaturePattern(
            "f.out_sum_30m_inc",
            rf"(?:the )?(?:total|sum) amount[^,]{{0,60}}"
            rf"{_alt(OUTGOING_PAYMENT_PHRASES)}[^,]{{0,40}}from {_SAME}\s+{_WINDOW}",
        ),
        FeaturePattern(
            "f.cust_amt_60m",
            rf"(?:the )?(?:total|sum) amount[^,]{{0,60}}"
            rf"(?:transfers? or logins?|logins? or transfers?)[^,]{{0,40}}"
            rf"of {_SAME}\s+{_WINDOW}",
        ),
        FeaturePattern(
            "f.out_new_sum_90m",
            rf"(?:the )?(?:total|sum) amount[^,]{{0,80}}transfers?[^,]{{0,60}}"
            rf"never paid before[^,]{{0,40}}from {_SAME}\s+{_WINDOW}",
        ),
        # -- largest amounts ---------------------------------------------
        FeaturePattern(
            "f.card_max_120m",
            rf"(?:the )?largest amount[^,]{{0,60}}card payments?[^,]{{0,40}}"
            rf"of {_SAME}\s+{_WINDOW}",
        ),
        FeaturePattern(
            "f.card_max_30m",
            rf"(?:the )?largest amount[^,]{{0,60}}card payments?[^,]{{0,40}}"
            rf"of {_SAME}\s+{_WINDOW}",
        ),
        FeaturePattern(
            "f.cash_max_45m",
            rf"(?:the )?largest amount[^,]{{0,60}}MFS cash-outs?[^,]{{0,40}}"
            rf"of {_SAME}\s+{_WINDOW}",
        ),
        FeaturePattern(
            "f.tr_max_60m",
            rf"(?:the )?largest amount[^,]{{0,60}}transfers?[^,]{{0,40}}"
            rf"of {_SAME}\s+{_WINDOW}",
        ),
    ]


def _sum_family_patterns() -> list[FeaturePattern]:
    """Patterns for the f.out_sum_{N}m family."""
    patterns: list[FeaturePattern] = []
    for n in OUT_SUM_WINDOWS:
        patterns.append(
            FeaturePattern(
                f"f.out_sum_{n}m",
                rf"(?:the )?(?:total|sum) amount[^,]{{0,60}}"
                rf"{_alt(OUTGOING_PAYMENT_PHRASES)}[^,]{{0,40}}from {_SAME}\s+{_WINDOW}",
            )
        )
    return patterns


def _simple_count_patterns() -> list[FeaturePattern]:
    """Patterns for the features that count one event kind, simply."""
    return [
        FeaturePattern(
            "f.bills_20m",
            rf"(?:the number of |number of )?bill payments?[^,]{{0,40}}"
            rf"from {_SAME}\s+{_WINDOW}",
        ),
        FeaturePattern(
            "f.card_30m",
            rf"(?:the number of |number of )?card payments?[^,]{{0,40}}"
            rf"of {_SAME}\s+{_WINDOW}",
        ),
        FeaturePattern(
            "f.card_cnt_5m",
            rf"(?:the number of |number of )?card payments?[^,]{{0,40}}"
            rf"of {_SAME}\s+{_WINDOW}",
        ),
        FeaturePattern(
            "f.card_count_10m",
            rf"(?:the number of |number of )?card payments?[^,]{{0,40}}"
            rf"of {_SAME}\s+{_WINDOW}",
        ),
        FeaturePattern(
            "f.card_txn_15m",
            rf"(?:the number of |number of )?card payments?[^,]{{0,40}}"
            rf"of {_SAME}\s+{_WINDOW}",
        ),
        FeaturePattern(
            "f.cash_count_60m",
            rf"(?:the number of |number of )?MFS cash-outs?[^,]{{0,40}}"
            rf"of {_SAME}\s+{_WINDOW}",
        ),
        FeaturePattern(
            "f.cashouts_10m",
            rf"(?:the number of |number of )?MFS cash-outs?[^,]{{0,40}}"
            rf"from {_SAME}\s+{_WINDOW}",
        ),
        FeaturePattern(
            "f.dev_big_60m",
            rf"(?:the number of |number of )?(?:transfers? or MFS cash-outs?|"
            rf"MFS cash-outs? or transfers?)[^,]{{0,60}}"
            rf"from {_SAME}[^,]{{0,60}}at least 10000[^,]{{0,20}}{_WINDOW}",
        ),
        FeaturePattern(
            "f.dev_fail_30m",
            rf"(?:the number of |number of )?logins?[^,]{{0,60}}"
            rf"from {_SAME}[^,]{{0,40}}failed[^,]{{0,20}}{_WINDOW}",
        ),
        FeaturePattern(
            "f.small_card_10m",
            rf"(?:the number of |number of )?card payments?[^,]{{0,60}}"
            rf"of {_SAME}[^,]{{0,60}}at most 100[^,]{{0,20}}{_WINDOW}",
        ),
    ]


def _latest_patterns() -> list[FeaturePattern]:
    """Patterns for the "latest" and "minutes since" features.

    These have no window: they look at the whole night and take the most
    recent qualifying event.
    """
    return [
        # "the customer's SIM was swapped 60 minutes ago or less" --
        # the event phrase comes first, then the elapsed time.
        FeaturePattern(
            "f.mins_since_sim_swap",
            rf"{_alt(SIM_SWAP_PHRASES)}[^,]{{0,30}}?(?:\d+\s+)?minutes?\s+ago",
        ),
        FeaturePattern(
            "f.mins_since_device_change",
            rf"{_alt(DEVICE_CHANGE_PHRASES)}[^,]{{0,30}}?(?:\d+\s+)?minutes?\s+ago",
        ),
        FeaturePattern(
            "f.mins_since_reset",
            rf"{_alt(PASSWORD_RESET_PHRASES)}[^,]{{0,30}}?(?:\d+\s+)?minutes?\s+ago",
        ),
        FeaturePattern(
            "f.mins_since_out",
            rf"{_alt(OUTGOING_PAYMENT_PHRASES)}[^,]{{0,30}}?(?:\d+\s+)?minutes?\s+ago",
        ),
        # "the customer has failed to log in 2 or more times in the 45
        # minutes before this event" -- the failed-login *count* with a
        # window is f.failed_logins_45m, not f.mins_since_fail.
        FeaturePattern(
            "f.mins_since_fail",
            rf"failed to log in[^,]{{0,30}}?(?:\d+\s+)?minutes?\s+ago",
        ),
        FeaturePattern(
            "f.mins_since_login",
            rf"successful login[^,]{{0,30}}?(?:\d+\s+)?minutes?\s+ago",
        ),
        FeaturePattern(
            "f.last_memo",
            rf"(?:the )?memo[^,]{{0,60}}of the (?:latest|last) transfer",
        ),
        FeaturePattern(
            "f.last_out_memo",
            rf"(?:the )?memo[^,]{{0,60}}of the (?:latest|last) "
            rf"(?:transfer or MFS cash-out)",
        ),
        FeaturePattern(
            "f.last_reset_method",
            rf"(?:the )?method[^,]{{0,60}}of the (?:latest|last) password reset",
        ),
        FeaturePattern(
            "f.new_device",
            rf"(?:the )?new device[^,]{{0,60}}of the (?:latest|last) device change",
        ),
    ]


def _builtin_patterns() -> list[FeaturePattern]:
    """Patterns for the eight built-in facts."""
    return [
        FeaturePattern(
            "account.balance",
            r"(?:the )?(?:available )?balance(?: of the account)?",
        ),
        FeaturePattern(
            "txn.hour",
            r"(?:the )?hour(?: of the day)?(?: a clock in Dhaka showed)?",
        ),
        FeaturePattern(
            "txn.geo_is_home",
            r"(?:whether )?(?:it|the transaction|this) (?:is|was) (?:made |happened )?in "
            r"(?:the )?(?:customer's |their )?home (?:city|geo|place|location)?",
        ),
        FeaturePattern(
            "txn.amount_pct_of_monthly_avg",
            r"(?:the )?(?:amount|transfer amount)[^,]{0,30}as a percentage of "
            r"(?:the )?(?:customer's |their )?average monthly",
        ),
        FeaturePattern(
            "counterparty.is_new",
            _alt(NEW_PAYEE_PHRASES),
        ),
        FeaturePattern(
            "counterparty.first_seen_days",
            r"(?:how many )?days[^,]{0,60}since[^,]{0,40}first paid[^,]{0,40}this payee",
        ),
        FeaturePattern(
            "counterparty.confirmed_fraud",
            r"(?:whether )?(?:the )?payee[^,]{0,40}(?:is|was) a confirmed fraudster",
        ),
        FeaturePattern(
            "counterparty.mins_since_beneficiary_add",
            r"(?:how many )?minutes[^,]{0,60}since[^,]{0,60}added[^,]{0,40}"
            r"(?:as |this payee as )?(?:a )?beneficiary",
        ),
    ]


def _event_field_patterns() -> list[FeaturePattern]:
    """Patterns for the ``event.*`` paths a rule may read.

    Only the fields that plausibly appear in a rule's text are listed; the
    rest are still resolvable by the deterministic path resolver, but a rule
    that mentions one of these by meaning gets it without the LLM.
    """
    return [
        FeaturePattern("event.amount", r"(?:the )?amount"),
        FeaturePattern("event.rail", r"(?:the )?(?:transfer )?rail"),
        FeaturePattern("event.memo", r"(?:the )?memo"),
        # The bare word "account" appears in phrases that name something
        # else entirely ("the account takeover", "the account balance"), so
        # this only matches when the account is named as the subject or
        # carries an identifier.
        FeaturePattern(
            "event.account_id",
            r"(?:the |this |their )?(?:customer's own )?account(?:'s)?\s+(?:id|identifier|number)"
            r"|(?:the |this |their )?(?:customer's own )?account\b"
            r"(?!\s+has)(?!\s+already)(?!\s+made)(?!\s+takeover)(?!\s+balance)"
            r"(?!\s+was)(?!\s+is)(?!\s+has\b)",
        ),
        # "the customer" on its own is far too short: it shows up inside
        # "the customer's risk score", where the rule is really naming a
        # *risk score* and not the customer. So the pattern demands either
        # the possessive followed by the identifier, or the customer named
        # as the subject on its own.
        FeaturePattern(
            "event.customer.id",
            r"(?:the |this |their )?customer(?:'[’]s)?\s+(?:id|identifier)"
            r"|(?:the |this |their )?customer\s+(?:is|was|themself|themselves)"
            r"|(?:the |this |their )?customer\b(?!['\u2019]s\s+\w)",
        ),
        FeaturePattern("event.customer.segment", r"(?:the )?customer's segment"),
        FeaturePattern("event.customer.age_band", r"(?:the )?customer's age band"),
        FeaturePattern(
            "event.customer.account_age_days",
            r"(?:the )?(?:number of )?days since the account was opened",
        ),
        FeaturePattern(
            "event.customer.last_active_days",
            r"(?:the )?(?:number of )?days since the customer was last active",
        ),
        FeaturePattern(
            "event.customer.avg_monthly_out",
            r"(?:the )?average monthly (?:outgoing )?amount",
        ),
        FeaturePattern("event.customer.home_geo", r"(?:the )?(?:customer's )?home (?:city|geo)"),
        FeaturePattern("event.geo", r"(?:the )?(?:city|district|geo) where[^,]{0,40}(?:made|happened)"),
        FeaturePattern("event.device_id", r"(?:the )?device"),
        FeaturePattern("event.agent_id", r"(?:the )?agent"),
        FeaturePattern("event.card_id", r"(?:the )?card"),
        FeaturePattern("event.merchant.category", r"(?:the )?merchant's category"),
        FeaturePattern("event.merchant.country", r"(?:the )?merchant's country"),
        FeaturePattern("event.entry_mode", r"(?:the )?entry mode"),
        FeaturePattern("event.biller_category", r"(?:the )?biller category"),
        FeaturePattern("event.source", r"(?:the )?source"),
        FeaturePattern("event.source_country", r"(?:the )?source country"),
        FeaturePattern("event.success", r"(?:the login )?(?:succeeded|was successful)"),
        FeaturePattern("event.old_device_id", r"(?:the )?old device"),
        FeaturePattern("event.new_device_id", r"(?:the )?new device"),
        FeaturePattern("event.method", r"(?:the )?(?:reset )?method"),
        FeaturePattern(
            "event.counterparty.account_id",
            r"(?:the )?payee's account",
        ),
        FeaturePattern("event.counterparty.bank", r"(?:the )?payee's bank"),
        FeaturePattern("event.counterparty.name", r"(?:the )?payee's name"),
        FeaturePattern(
            "event.counterparty.first_seen",
            r"(?:the )?date[^,]{0,40}(?:the customer )?first paid this payee",
        ),
        FeaturePattern(
            "event.beneficiary.account_id",
            r"(?:the )?(?:saved )?beneficiary(?:'s)? account",
        ),
        FeaturePattern("event.beneficiary.bank", r"(?:the )?beneficiary(?:'s)? bank"),
        FeaturePattern("event.beneficiary.name", r"(?:the )?beneficiary(?:'s)? name"),
        FeaturePattern("event.ref_seq", r"(?:the )?seq(?:uence)?(?: number)? of the earlier event"),
        FeaturePattern("event.verdict", r"(?:the )?verdict"),
    ]


def build_patterns() -> list[FeaturePattern]:
    """Every surface pattern, most specific first.

    The order matters: the matcher walks the list and takes the first
    pattern that matches, so more particular patterns must come first.

    The grouping is deliberate. Feature patterns come before built-in fact
    patterns, which come before event-field patterns, because a phrase that
    names a *feature* is more specific than a phrase that names a *field*.
    Within the features, the multi-clause patterns come first because they
    carry the most context.
    """
    patterns: list[FeaturePattern] = []
    patterns += _count_patterns()
    patterns += _sum_family_patterns()
    patterns += _sum_and_max_patterns()
    patterns += _other_patterns()
    patterns += _simple_count_patterns()
    patterns += _latest_patterns()
    patterns += _builtin_patterns()
    patterns += _event_field_patterns()
    return patterns


PATTERNS: list[FeaturePattern] = build_patterns()
