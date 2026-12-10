"""Built-in facts and ``event.*`` path resolution.

Rule Language "Built-in facts" defines eight facts that are computed rather
than read off the event. This module computes them.

Two rules govern every value here:

* A fact the current event does not support is **missing** (``None``), never a
  zero and never an error.
* "Money-out events only" / "Transfers only" means the fact is missing on
  every other event type -- not zero.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Iterable, Sequence

from .timeutil import (
    DHAKA,
    days_between_dates,
    dhaka_date,
    dhaka_hour,
    parse_ts,
    whole_minutes_between,
)

#: Event types that move money *out* of the customer's account.
MONEY_OUT_TYPES: frozenset[str] = frozenset(
    {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
)

#: Event types that move money *into* the customer's account.
MONEY_IN_TYPES: frozenset[str] = frozenset({"SALARY_CREDIT", "REMITTANCE"})

MONEY_TYPES: frozenset[str] = MONEY_OUT_TYPES | MONEY_IN_TYPES


@dataclass
class NightState:
    """Mutable per-night state the fact engine reads.

    Kept deliberately small: the facts engine only needs the balance, the
    confirmed-fraud payees and the beneficiary-add history. Everything else
    about the night lives in the session and the pipeline.
    """

    #: account_id -> available balance just before the current event.
    balances: dict[str, int] = field(default_factory=dict)
    #: account_id -> payee account ids the analysts confirmed as fraudsters.
    confirmed_fraud: dict[str, set[str]] = field(default_factory=dict)
    #: (customer_id, payee_account_id) -> ts of the beneficiary add.
    beneficiary_adds: dict[tuple[str, str], datetime] = field(default_factory=dict)

    def available_balance(self, account_id: str | None) -> int | None:
        if account_id is None:
            return None
        return self.balances.get(account_id)

    def is_confirmed_fraud(self, customer_id: str | None, payee: str | None) -> bool | None:
        if customer_id is None or payee is None:
            return None
        return payee in self.confirmed_fraud.get(customer_id, set())


def _get(event: dict[str, Any], path: str) -> Any:
    """Read a dotted path off the event, returning ``None`` when absent."""
    node: Any = event
    for part in path.split("."):
        if not isinstance(node, dict):
            return None
        if part not in node:
            return None
        node = node[part]
    return node


def resolve_event_path(event: dict[str, Any], path: str) -> Any:
    """Resolve an ``event.*`` keyword against the current event.

    A field the event does not have is missing. An explicit ``null`` is also
    missing -- the two are indistinguishable to a rule, and both are ``None``.
    """
    value = _get(event, path[len("event.") :] if path.startswith("event.") else path)
    return value


def _is_money_out(event: dict[str, Any]) -> bool:
    return event.get("type") in MONEY_OUT_TYPES


def _is_transfer(event: dict[str, Any]) -> bool:
    return event.get("type") == "TRANSFER"


def _parse_date(value: Any) -> date | None:
    """Parse a ``YYYY-MM-DD`` date."""
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not value:
        return None
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None


def builtin_facts(
    event: dict[str, Any],
    state: NightState,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute the eight built-in facts for one event.

    ``now`` is the event's own ``ts``; it is passed in so the caller controls
    the clock and the computation stays deterministic.
    """
    facts: dict[str, Any] = {}
    event_type = event.get("type")
    customer = event.get("customer") if isinstance(event.get("customer"), dict) else {}
    counterparty = (
        event.get("counterparty") if isinstance(event.get("counterparty"), dict) else {}
    )
    moment = now or parse_ts(event.get("ts"))

    # -- account.balance: money-out events only.
    if _is_money_out(event):
        facts["account.balance"] = state.available_balance(event.get("account_id"))
    else:
        facts["account.balance"] = None

    # -- txn.hour: money-out events only.
    if _is_money_out(event) and moment is not None:
        facts["txn.hour"] = dhaka_hour(moment)
    else:
        facts["txn.hour"] = None

    # -- txn.geo_is_home: money-out events that carry a geo.
    geo = event.get("geo")
    home_geo = customer.get("home_geo")
    if _is_money_out(event) and geo is not None and home_geo is not None:
        facts["txn.geo_is_home"] = geo == home_geo
    else:
        facts["txn.geo_is_home"] = None

    # -- txn.amount_pct_of_monthly_avg: money-out events only.
    amount = event.get("amount")
    avg_out = customer.get("avg_monthly_out")
    if _is_money_out(event) and isinstance(amount, int) and not isinstance(amount, bool):
        if isinstance(avg_out, int) and not isinstance(avg_out, bool):
            facts["txn.amount_pct_of_monthly_avg"] = (amount * 100) // max(1, avg_out)
        else:
            facts["txn.amount_pct_of_monthly_avg"] = None
    else:
        facts["txn.amount_pct_of_monthly_avg"] = None

    # The four counterparty facts: transfers only.
    if _is_transfer(event):
        first_seen_raw = counterparty.get("first_seen")
        first_seen = _parse_date(first_seen_raw)

        # counterparty.is_new: first_seen is null.
        facts["counterparty.is_new"] = first_seen_raw is None or first_seen is None

        # counterparty.first_seen_days: missing if first_seen is null.
        if first_seen is not None and moment is not None:
            facts["counterparty.first_seen_days"] = days_between_dates(
                first_seen, dhaka_date(moment)
            )
        else:
            facts["counterparty.first_seen_days"] = None

        # counterparty.confirmed_fraud: whether analysts confirmed this payee.
        facts["counterparty.confirmed_fraud"] = state.is_confirmed_fraud(
            customer.get("id"), counterparty.get("account_id")
        )

        # counterparty.mins_since_beneficiary_add: full minutes since this
        # customer last added this payee as a beneficiary.
        key = (customer.get("id"), counterparty.get("account_id"))
        added_at = state.beneficiary_adds.get(key) if all(key) else None
        if added_at is not None and moment is not None:
            facts["counterparty.mins_since_beneficiary_add"] = whole_minutes_between(
                added_at, moment
            )
        else:
            facts["counterparty.mins_since_beneficiary_add"] = None
    else:
        facts["counterparty.is_new"] = None
        facts["counterparty.first_seen_days"] = None
        facts["counterparty.confirmed_fraud"] = None
        facts["counterparty.mins_since_beneficiary_add"] = None

    return facts


def compute_facts(
    keywords: Iterable[str],
    event: dict[str, Any],
    history: Sequence[dict[str, Any]],
    state: NightState,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute every requested fact or feature for the current event.

    ``keywords`` is the read-set of the live ruleset: the facts and features
    that its enabled rules actually mention. Only those are computed, because
    the response's ``facts`` object must not echo unread keywords
    (Problem Statement §8.2).

    A keyword that is neither a defined feature nor a defined built-in fact
    resolves to ``None`` -- an undefined keyword is a MISSING fact, never an
    error (Rule Language §1.4, §1.5).
    """
    from .features import compute_features

    moment = now or parse_ts(event.get("ts"))
    wanted = list(keywords)

    values = compute_features(wanted, event, history, moment)
    builtins = builtin_facts(event, state, moment)

    out: dict[str, Any] = {}
    for keyword in wanted:
        if keyword in values and values[keyword] is not None:
            out[keyword] = values[keyword]
        elif keyword in builtins:
            out[keyword] = builtins[keyword]
        elif keyword.startswith("event."):
            # An event field: read it off the event by its dotted path. A
            # field the event does not have, or whose value is null, is
            # missing (Rule Language 1.5).
            out[keyword] = resolve_event_path(event, keyword)
        else:
            out[keyword] = None
    return out
