"""The keyword table: every fact and feature a rule is allowed to read.

Rule Language §1.5 / §1.6 item 5: a rule may name something that is not in
this table. That is *not* an error -- the fact is simply MISSING. So this
module is an allow-list for the compiler, never a source of 422s.

The {N} families expand into one keyword per legal window. The spec fixes
those windows exactly:

    f.failed_logins_{N}m   N in {20, 30, 45, 60}
    f.out_count_{N}m       N in {10, 15, 20, 25, 30}
    f.out_sum_{N}m         N in {15, 30, 60, 90}
"""

from __future__ import annotations

# ---------------------------------------------------------------- event fields

#: ``event.*`` paths, read from the current event. A field the event does not
#: have is missing (Rule Language Keyword Table, "Event fields").
EVENT_KEYWORDS: tuple[str, ...] = (
    "event.type",
    "event.amount",
    "event.account_id",
    "event.customer.id",
    "event.customer.segment",
    "event.customer.age_band",
    "event.customer.account_age_days",
    "event.customer.last_active_days",
    "event.customer.avg_monthly_out",
    "event.customer.home_geo",
    "event.geo",
    "event.device_id",
    "event.rail",
    "event.memo",
    "event.counterparty.account_id",
    "event.counterparty.bank",
    "event.counterparty.name",
    "event.counterparty.first_seen",
    "event.agent_id",
    "event.card_id",
    "event.merchant.id",
    "event.merchant.category",
    "event.merchant.country",
    "event.entry_mode",
    "event.biller_category",
    "event.source",
    "event.source_country",
    "event.success",
    "event.old_device_id",
    "event.new_device_id",
    "event.method",
    "event.beneficiary.account_id",
    "event.beneficiary.bank",
    "event.beneficiary.name",
    "event.ref_seq",
    "event.verdict",
)

# ------------------------------------------------------------- built-in facts

#: The eight built-in facts (Rule Language, "Built-in facts").
BUILTIN_FACT_KEYWORDS: tuple[str, ...] = (
    "account.balance",
    "txn.hour",
    "txn.geo_is_home",
    "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new",
    "counterparty.first_seen_days",
    "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
)

# ------------------------------------------------------------------ features

#: Window sets for the {N} families. A window outside these sets is not a
#: defined feature, so the keyword resolves to MISSING rather than erroring.
FAILED_LOGIN_WINDOWS: tuple[int, ...] = (20, 30, 45, 60)
OUT_COUNT_WINDOWS: tuple[int, ...] = (10, 15, 20, 25, 30)
OUT_SUM_WINDOWS: tuple[int, ...] = (15, 30, 60, 90)

#: Features with a fixed window.
FIXED_FEATURE_KEYWORDS: tuple[str, ...] = (
    "f.agents_90m",
    "f.bills_20m",
    "f.card_30m",
    "f.card_cnt_5m",
    "f.card_count_10m",
    "f.card_max_120m",
    "f.card_max_30m",
    "f.card_txn_15m",
    "f.cash_count_60m",
    "f.cash_max_45m",
    "f.cashouts_10m",
    "f.cp_senders_30m",
    "f.cust_amt_60m",
    "f.dev_big_60m",
    "f.dev_fail_30m",
    "f.dev_people_60m",
    "f.devices_60m",
    "f.failed_25m",
    "f.last_memo",
    "f.last_out_memo",
    "f.last_reset_method",
    "f.mins_since_device_change",
    "f.mins_since_fail",
    "f.mins_since_login",
    "f.mins_since_out",
    "f.mins_since_reset",
    "f.mins_since_sim_swap",
    "f.new_device",
    "f.out_cnt_60m",
    "f.out_new_sum_90m",
    "f.out_sum_30m_inc",
    "f.payers_60m",
    "f.senders_15m",
    "f.senders_to_cp_60m",
    "f.small_card_10m",
    "f.tr_max_60m",
)


def _expand_family(prefix: str, suffix: str, windows: tuple[int, ...]) -> list[str]:
    return [f"{prefix}{n}{suffix}" for n in windows]


def _all_feature_keywords() -> tuple[str, ...]:
    names: list[str] = list(FIXED_FEATURE_KEYWORDS)
    names += _expand_family("f.failed_logins_", "m", FAILED_LOGIN_WINDOWS)
    names += _expand_family("f.out_count_", "m", OUT_COUNT_WINDOWS)
    names += _expand_family("f.out_sum_", "m", OUT_SUM_WINDOWS)
    return tuple(sorted(names))


FEATURE_KEYWORDS: tuple[str, ...] = _all_feature_keywords()

#: Every fact or feature a rule may read.
ALL_FACT_KEYWORDS: frozenset[str] = frozenset(
    EVENT_KEYWORDS + BUILTIN_FACT_KEYWORDS + FEATURE_KEYWORDS
)

#: Facts and features (everything except ``event.*``), which are what the
#: response's ``facts`` object is allowed to carry.
NON_EVENT_KEYWORDS: frozenset[str] = frozenset(
    BUILTIN_FACT_KEYWORDS + FEATURE_KEYWORDS
)

# ------------------------------------------------------------------ outcomes

DECISIONS: frozenset[str] = frozenset({"APPROVE", "HOLD", "DECLINE", "ACK"})
REASON_CODES: frozenset[str] = frozenset(
    {
        "ACCOUNT_TAKEOVER",
        "MULE_ACTIVITY",
        "SOCIAL_ENGINEERING_SCAM",
        "CARD_TESTING",
        "DORMANT_REACTIVATION",
        "NONE",
    }
)
