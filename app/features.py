"""The 49 ``f.*`` features.

Every feature is the same shape: *count / sum / max / distinct* over the
earlier events of one type, of one key, inside one window, with one
current-event flag. So the 49 features are 49 rows in one table rather than
49 hand-written functions.

Rule Language §1.6, the rules that matter:

1. History is every valid, non-duplicate event already processed, **in seq
   order**. Lost, invalid and duplicate events are excluded.
2. A feature sees everything that happened tonight, including events from
   before a RULES_UPDATE that introduced it.
3. A past event counts only if it shares the current event's value at the
   feature's key. If the current event has no value at that key, the feature
   is **missing**.
4. The window is ``ts in [t - W, t]``, both ends included.
5. Some windows include the current event, some do not.
6. "Different values" counts distinct values, type-sensitively.
7. A missing value is ``null``. "0 if none" applies only where the table says so.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable, Sequence

from .timeutil import parse_ts, whole_minutes_between

# ------------------------------------------------------------------- helpers


def _field(event: dict[str, Any], path: str) -> Any:
    node: Any = event
    for part in path.split("."):
        if not isinstance(node, dict):
            return None
        if part not in node:
            return None
        node = node[part]
    return node


def _has(event: dict[str, Any], path: str) -> bool:
    """Whether the event carries a non-null value at ``path``.

    A key present with value ``None`` counts as absent: the spec says a field
    the event does not have is missing, and an explicit null is missing too.
    """
    value = _field(event, path)
    return value is not None


def _key_value(event: dict[str, Any], key: str) -> Any:
    """The value of ``event`` at the feature's key path."""
    return _field(event, key)


def _types(event: dict[str, Any], allowed: Sequence[str]) -> bool:
    return event.get("type") in allowed


#: How the events in a window are reduced to a single value.
COUNT = "count"
SUM = "sum"
MAX = "max"
DISTINCT = "distinct"
#: A "latest earlier event" lookup -- the value of one field of the most
#: recent qualifying event.
LATEST = "latest"


@dataclass(frozen=True)
class Feature:
    """One row of the feature table."""

    keyword: str
    #: The event types this feature counts over.
    types: tuple[str, ...]
    #: The event field that identifies "the same ..." thing.
    key: str
    #: Window length in minutes.
    window: int
    #: Whether the current event counts toward its own feature.
    include_current: bool
    #: COUNT, SUM, MAX, DISTINCT or LATEST.
    kind: str
    #: For LATEST: the field to read off the winning event.
    value_field: str | None = None
    #: An extra predicate the counted events must satisfy.
    predicate: Callable[[dict[str, Any]], bool] | None = None
    #: For LATEST: an extra predicate narrowing the candidates.
    latest_filter: Callable[[dict[str, Any]], bool] | None = None
    #: Whether "no qualifying events" yields 0 (True) or null (False).
    zero_if_none: bool = True


def _amount_at_least(threshold: int) -> Callable[[dict[str, Any]], bool]:
    def check(event: dict[str, Any]) -> bool:
        amount = event.get("amount")
        return isinstance(amount, int) and not isinstance(amount, bool) and amount >= threshold

    return check


def _amount_at_most(threshold: int) -> Callable[[dict[str, Any]], bool]:
    def check(event: dict[str, Any]) -> bool:
        amount = event.get("amount")
        return isinstance(amount, int) and not isinstance(amount, bool) and amount <= threshold

    return check


def _failed() -> Callable[[dict[str, Any]], bool]:
    def check(event: dict[str, Any]) -> bool:
        return event.get("success") is False

    return check


def _new_payee() -> Callable[[dict[str, Any]], bool]:
    """Transfers whose payee the customer has never paid before."""

    def check(event: dict[str, Any]) -> bool:
        first_seen = _field(event, "counterparty.first_seen")
        return first_seen is None

    return check


#: The event types that count as "outgoing payments" in the spec's wording.
OUTGOING_PAYMENT_TYPES: tuple[str, ...] = (
    "TRANSFER",
    "MFS_CASHOUT",
    "CARD_TXN",
    "BILL_PAY",
)


# --------------------------------------------------------------- the table


def _build_table() -> dict[str, Feature]:
    rows: list[Feature] = [
        # -- agents / distinct people -------------------------------------
        Feature(
            "f.agents_90m", ("MFS_CASHOUT",), "account_id", 90, True, DISTINCT,
            value_field="agent_id",
        ),
        # -- bills ---------------------------------------------------------
        Feature("f.bills_20m", ("BILL_PAY",), "account_id", 20, False, COUNT),
        # -- card ----------------------------------------------------------
        Feature("f.card_30m", ("CARD_TXN",), "card_id", 30, False, COUNT),
        Feature("f.card_cnt_5m", ("CARD_TXN",), "card_id", 5, False, COUNT),
        Feature("f.card_count_10m", ("CARD_TXN",), "card_id", 10, False, COUNT),
        Feature("f.card_max_120m", ("CARD_TXN",), "card_id", 120, True, MAX,
                value_field="amount"),
        Feature("f.card_max_30m", ("CARD_TXN",), "card_id", 30, False, MAX,
                value_field="amount"),
        Feature("f.card_txn_15m", ("CARD_TXN",), "card_id", 15, False, COUNT),
        # -- cash ----------------------------------------------------------
        # f.cash_count_60m is keyed by *customer*, not account.
        Feature("f.cash_count_60m", ("MFS_CASHOUT",), "customer.id", 60, False, COUNT),
        Feature("f.cash_max_45m", ("MFS_CASHOUT",), "account_id", 45, False, MAX,
                value_field="amount"),
        Feature("f.cashouts_10m", ("MFS_CASHOUT",), "account_id", 10, False, COUNT),
        # -- counterparty --------------------------------------------------
        Feature("f.cp_senders_30m", ("TRANSFER",), "counterparty.account_id", 30, True,
                DISTINCT, value_field="account_id"),
        # -- customer amount ------------------------------------------------
        Feature("f.cust_amt_60m", ("TRANSFER", "LOGIN"), "customer.id", 60, False, SUM,
                value_field="amount"),
        # -- device ---------------------------------------------------------
        Feature("f.dev_big_60m", ("TRANSFER", "MFS_CASHOUT"), "device_id", 60, False, COUNT,
                predicate=_amount_at_least(10000)),
        Feature("f.dev_fail_30m", ("LOGIN",), "device_id", 30, False, COUNT,
                predicate=_failed()),
        Feature("f.dev_people_60m", ("LOGIN", "TRANSFER"), "device_id", 60, False, DISTINCT,
                value_field="customer.id"),
        Feature("f.devices_60m", ("LOGIN",), "customer.id", 60, False, DISTINCT,
                value_field="device_id"),
        # -- failed logins ---------------------------------------------------
        Feature("f.failed_25m", ("LOGIN",), "customer.id", 25, False, COUNT,
                predicate=_failed()),
        # -- last / most recent ----------------------------------------------
        Feature("f.last_memo", ("TRANSFER",), "account_id", 0, False, LATEST,
                value_field="memo", zero_if_none=False),
        Feature("f.last_out_memo", ("TRANSFER", "MFS_CASHOUT"), "account_id", 0, False,
                LATEST, value_field="memo", zero_if_none=False),
        Feature("f.last_reset_method", ("PASSWORD_RESET",), "customer.id", 0, False, LATEST,
                value_field="method", zero_if_none=False),
        # -- minutes since ----------------------------------------------------
        Feature("f.mins_since_device_change", ("DEVICE_CHANGE",), "customer.id", 0, False,
                LATEST, value_field="__mins_since__", zero_if_none=False),
        Feature("f.mins_since_fail", ("LOGIN",), "customer.id", 0, False, LATEST,
                value_field="__mins_since__", zero_if_none=False,
                latest_filter=_failed()),
        Feature("f.mins_since_login", ("LOGIN",), "customer.id", 0, False, LATEST,
                value_field="__mins_since__", zero_if_none=False,
                latest_filter=lambda e: e.get("success") is True),
        Feature("f.mins_since_out", OUTGOING_PAYMENT_TYPES, "account_id", 0, False, LATEST,
                value_field="__mins_since__", zero_if_none=False),
        Feature("f.mins_since_reset", ("PASSWORD_RESET",), "customer.id", 0, False, LATEST,
                value_field="__mins_since__", zero_if_none=False),
        Feature("f.mins_since_sim_swap", ("SIM_SWAP",), "customer.id", 0, False, LATEST,
                value_field="__mins_since__", zero_if_none=False),
        # -- new device --------------------------------------------------------
        Feature("f.new_device", ("DEVICE_CHANGE",), "customer.id", 0, False, LATEST,
                value_field="new_device_id", zero_if_none=False),
        # -- outgoing ----------------------------------------------------------
        Feature("f.out_cnt_60m", OUTGOING_PAYMENT_TYPES, "account_id", 60, False, COUNT),
        Feature("f.out_new_sum_90m", ("TRANSFER",), "account_id", 90, False, SUM,
                value_field="amount", predicate=_new_payee()),
        Feature("f.out_sum_30m_inc", OUTGOING_PAYMENT_TYPES, "account_id", 30, True, SUM,
                value_field="amount"),
        # -- payees -----------------------------------------------------------
        Feature("f.payers_60m", ("TRANSFER",), "counterparty.account_id", 60, False,
                DISTINCT, value_field="account_id"),
        Feature("f.senders_15m", ("TRANSFER",), "counterparty.account_id", 15, True,
                DISTINCT, value_field="account_id"),
        Feature("f.senders_to_cp_60m", ("TRANSFER",), "counterparty.account_id", 60, False,
                DISTINCT, value_field="account_id"),
        # -- small card --------------------------------------------------------
        Feature("f.small_card_10m", ("CARD_TXN",), "card_id", 10, False, COUNT,
                predicate=_amount_at_most(100)),
        # -- transfer max -------------------------------------------------------
        Feature("f.tr_max_60m", ("TRANSFER",), "account_id", 60, False, MAX,
                value_field="amount"),
    ]

    # -- the {N} families ---------------------------------------------------
    for n in (20, 30, 45, 60):
        rows.append(
            Feature(f"f.failed_logins_{n}m", ("LOGIN",), "customer.id", n, False, COUNT,
                    predicate=_failed())
        )
    for n in (10, 15, 20, 25, 30):
        rows.append(
            Feature(f"f.out_count_{n}m", OUTGOING_PAYMENT_TYPES, "account_id", n, False, COUNT)
        )
    for n in (15, 30, 60, 90):
        rows.append(
            Feature(f"f.out_sum_{n}m", OUTGOING_PAYMENT_TYPES, "account_id", n, False, SUM,
                    value_field="amount")
        )

    return {row.keyword: row for row in rows}


FEATURES: dict[str, Feature] = _build_table()


# ------------------------------------------------------------- evaluation


def _distinct(values: Iterable[Any]) -> int:
    """Count distinct values, type-sensitively.

    Rule Language §1.6 item 6: "values of different types differ". So the
    integer 1 and the string "1" are two different values. Python's set does
    the right thing here already -- ``1 == True`` but ``1 != "1"`` -- with one
    caveat: ``1`` and ``True`` hash equal. We therefore tag the type.
    """
    seen: set[tuple[str, Any]] = set()
    for value in values:
        seen.add((type(value).__name__, value))
    return len(seen)


def _candidates(
    feature: Feature,
    event: dict[str, Any],
    history: Sequence[dict[str, Any]],
    now: datetime,
) -> list[dict[str, Any]]:
    """The earlier events that this feature counts over.

    A candidate must:
      * be of one of the feature's event types,
      * share the current event's value at the feature's key,
      * fall inside the window (both ends included),
      * satisfy the feature's predicate, if it has one.

    Events whose ``ts`` is unparseable are skipped: we cannot place them in a
    window, so they cannot be inside one.
    """
    key_value = _key_value(event, feature.key)
    if key_value is None:
        # The current event has no value at the key, so no past event can
        # share it -- the feature is missing, not zero.
        return []

    window_start = now - timedelta(minutes=feature.window)
    out: list[dict[str, Any]] = []
    for past in history:
        if not _types(past, feature.types):
            continue
        if _key_value(past, feature.key) != key_value:
            continue
        past_ts = parse_ts(past.get("ts"))
        if past_ts is None:
            continue
        if not (window_start <= past_ts <= now):
            continue
        if feature.predicate is not None and not feature.predicate(past):
            continue
        out.append(past)
    return out


def compute_feature(
    feature: Feature,
    event: dict[str, Any],
    history: Sequence[dict[str, Any]],
    now: datetime,
) -> Any:
    """Compute one feature's value for the current event.

    ``history`` is the list of earlier processed events **in seq order**; it
    must not include the current event.
    """
    # The current event must carry a value at the feature's key, otherwise
    # the feature simply does not apply to this event and is missing.
    # Rule Language 1.4: "A fact that does not apply to the event ... is
    # missing." "0 if none" refers to no qualifying *past* events, not to a
    # current event that lacks the key.
    if _key_value(event, feature.key) is None:
        return None

    # A LATEST feature has no window -- it looks at the whole night, taking
    # the most recent qualifying event. It still needs the key to line up.
    if feature.kind == LATEST:
        key_value = _key_value(event, feature.key)
        if key_value is None:
            return None
        best: dict[str, Any] | None = None
        best_ts: datetime | None = None
        for past in history:
            if not _types(past, feature.types):
                continue
            if _key_value(past, feature.key) != key_value:
                continue
            if feature.latest_filter is not None and not feature.latest_filter(past):
                continue
            past_ts = parse_ts(past.get("ts"))
            if past_ts is None:
                continue
            if best_ts is None or past_ts > best_ts:
                best = past
                best_ts = past_ts
        if best is None or best_ts is None:
            return None
        if feature.value_field == "__mins_since__":
            return whole_minutes_between(best_ts, now)
        value = _field(best, feature.value_field or "")
        return value

    candidates = _candidates(feature, event, history, now)

    # The current event counts toward its own feature only for some features.
    if feature.include_current:
        self_ok = _types(event, feature.types)
        if self_ok:
            key_value = _key_value(event, feature.key)
            self_ts = parse_ts(event.get("ts"))
            if (
                self_ok
                and key_value is not None
                and self_ts is not None
                and (feature.predicate is None or feature.predicate(event))
            ):
                candidates = list(candidates) + [event]

    if feature.kind == COUNT:
        return len(candidates)
    if feature.kind == DISTINCT:
        return _distinct(_field(c, feature.value_field or "") for c in candidates)
    if feature.kind == SUM:
        total = 0
        for c in candidates:
            amount = c.get("amount")
            if isinstance(amount, int) and not isinstance(amount, bool):
                total += amount
        return total
    if feature.kind == MAX:
        amounts = [
            c.get("amount")
            for c in candidates
            if isinstance(c.get("amount"), int) and not isinstance(c.get("amount"), bool)
        ]
        if not amounts:
            # Every MAX feature in the table says "Missing if none", so this
            # is null rather than zero.
            return None
        return max(amounts)
    raise AssertionError(f"unknown feature kind {feature.kind!r}")


def compute_features(
    keywords: Iterable[str],
    event: dict[str, Any],
    history: Sequence[dict[str, Any]],
    now: datetime,
) -> dict[str, Any]:
    """Compute the requested features, keyed by keyword.

    A keyword with no row in the table is not a defined feature, so its value
    is missing. This is the graceful degradation the spec asks for: an
    undefined keyword is a MISSING fact, never an error.
    """
    out: dict[str, Any] = {}
    for keyword in keywords:
        feature = FEATURES.get(keyword)
        if feature is None:
            out[keyword] = None
            continue
        out[keyword] = compute_feature(feature, event, history, now)
    return out
