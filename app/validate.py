"""Validating an incoming event.

Problem Statement 7.3 lists the fields every event type carries, and
Problem Statement 8.4 says what each failure is called:

    400 MISSING_FIELD  a required field is absent, or present with null
    400 INVALID_FIELD  a wrong type or an impossible value
    400 UNKNOWN_TYPE   the type is not one of the event types

"Each invalid test event has exactly one problem", so the checks are
independent and the first one that fires is the answer.

A validation failure changes no state, is not stored, and does not take
the event's seq turn -- so the checks run *before* the event is admitted.
"""

from __future__ import annotations

from typing import Any

from .errors import ApiError, INVALID_FIELD, MISSING_FIELD, UNKNOWN_TYPE

#: The fourteen event types of Problem Statement 7.3.
EVENT_TYPES: frozenset[str] = frozenset(
    {
        "ANALYST_VERDICT",
        "BENEFICIARY_ADD",
        "BILL_PAY",
        "CARD_TXN",
        "DEVICE_CHANGE",
        "LOGIN",
        "MFS_CASHOUT",
        "PASSWORD_RESET",
        "REMITTANCE_IN",
        "RULES_UPDATE",
        "SALARY_CREDIT",
        "SESSION_END",
        "SESSION_START",
        "SIM_SWAP",
        "TRANSFER",
    }
)

#: The fields each event type carries besides the envelope. The envelope
#: itself (session_id, seq, type, ts, received_at) is required of every
#: event.
TYPE_FIELDS: dict[str, tuple[str, ...]] = {
    "ANALYST_VERDICT": ("ref_seq", "verdict"),
    "BENEFICIARY_ADD": ("customer", "beneficiary"),
    "BILL_PAY": ("customer", "account_id", "amount", "biller_category"),
    "CARD_TXN": ("customer", "account_id", "amount", "card_id", "merchant", "entry_mode"),
    "DEVICE_CHANGE": ("customer", "old_device_id", "new_device_id"),
    "LOGIN": ("customer", "device_id", "geo", "success"),
    "MFS_CASHOUT": ("customer", "account_id", "amount", "agent_id", "geo"),
    "PASSWORD_RESET": ("customer", "device_id", "method"),
    "REMITTANCE_IN": ("customer", "account_id", "amount", "source_country"),
    "RULES_UPDATE": ("rules",),
    "SALARY_CREDIT": ("customer", "account_id", "amount", "source"),
    "SESSION_END": (),
    "SESSION_START": ("config",),
    "SIM_SWAP": ("customer",),
    "TRANSFER": (
        "customer",
        "account_id",
        "amount",
        "rail",
        "device_id",
        "geo",
        "counterparty",
    ),
}

#: The envelope every event carries.
ENVELOPE_FIELDS: tuple[str, ...] = ("session_id", "seq", "type", "ts", "received_at")

#: The rails a transfer may travel on.
RAILS: frozenset[str] = frozenset({"NPSB", "BEFTN", "RTGS", "INTERNAL"})

#: How a card was used.
ENTRY_MODES: frozenset[str] = frozenset({"ONLINE", "POS"})

#: What an analyst verdict can say.
VERDICTS: frozenset[str] = frozenset({"FRAUD", "LEGIT"})

#: The segments a customer may have.
SEGMENTS: frozenset[str] = frozenset(
    {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
)

#: The age bands a customer may have.
AGE_BANDS: frozenset[str] = frozenset({"18-25", "26-35", "36-45", "46-59", "60+"})

#: The customer block, and what each of its fields must be.
CUSTOMER_FIELDS: dict[str, str] = {
    "id": "string",
    "segment": "segment",
    "age_band": "age_band",
    "account_age_days": "int",
    "last_active_days": "int",
    "avg_monthly_out": "int",
    "home_geo": "string",
}


def _is_int(value: Any) -> bool:
    """Whether a value is a whole number. Booleans are not numbers."""
    return isinstance(value, int) and not isinstance(value, bool)


def _is_str(value: Any) -> bool:
    return isinstance(value, str)


def _require(event: dict[str, Any], field: str) -> Any:
    """The value of a required field, or the error it deserves."""
    if field not in event or event[field] is None:
        raise ApiError(MISSING_FIELD)
    return event[field]


def _check_timestamp(event: dict[str, Any], field: str) -> None:
    """A timestamp must be a real instant."""
    from .timeutil import parse_ts

    value = _require(event, field)
    if not _is_str(value) or parse_ts(value) is None:
        raise ApiError(INVALID_FIELD)


def _check_customer(event: dict[str, Any]) -> None:
    """The customer block must be present and well formed."""
    customer = _require(event, "customer")
    if not isinstance(customer, dict):
        raise ApiError(INVALID_FIELD)
    for field, kind in CUSTOMER_FIELDS.items():
        if field not in customer or customer[field] is None:
            raise ApiError(MISSING_FIELD)
        value = customer[field]
        if kind == "string":
            if not _is_str(value):
                raise ApiError(INVALID_FIELD)
        elif kind == "int":
            if not _is_int(value):
                raise ApiError(INVALID_FIELD)
        elif kind == "segment":
            if value not in SEGMENTS:
                raise ApiError(INVALID_FIELD)
        elif kind == "age_band":
            if value not in AGE_BANDS:
                raise ApiError(INVALID_FIELD)


def _check_string(event: dict[str, Any], field: str) -> None:
    """A text field must be text."""
    value = _require(event, field)
    if not _is_str(value):
        raise ApiError(INVALID_FIELD)


def _check_amount(event: dict[str, Any]) -> None:
    """The amount must be a positive whole number of Taka."""
    value = _require(event, "amount")
    if not _is_int(value) or value <= 0:
        raise ApiError(INVALID_FIELD)


def _check_transfer(event: dict[str, Any]) -> None:
    """A transfer carries a rail, and a counterparty."""
    rail = _require(event, "rail")
    if not _is_str(rail) or rail not in RAILS:
        raise ApiError(INVALID_FIELD)

    counterparty = _require(event, "counterparty")
    if not isinstance(counterparty, dict):
        raise ApiError(INVALID_FIELD)
    for field in ("account_id", "bank", "name"):
        if field not in counterparty or counterparty[field] is None:
            raise ApiError(MISSING_FIELD)
        if not _is_str(counterparty[field]):
            raise ApiError(INVALID_FIELD)
    # first_seen may be null -- that is what "never paid before" means.
    if "first_seen" in counterparty and counterparty["first_seen"] is not None:
        if not _is_str(counterparty["first_seen"]):
            raise ApiError(INVALID_FIELD)


#: The text fields each event type carries besides the envelope.
TYPE_STRING_FIELDS: dict[str, tuple[str, ...]] = {
    "ANALYST_VERDICT": (),
    "BENEFICIARY_ADD": (),
    "BILL_PAY": ("account_id", "biller_category"),
    "CARD_TXN": ("account_id", "card_id", "merchant"),
    "DEVICE_CHANGE": ("old_device_id", "new_device_id"),
    "LOGIN": ("device_id", "geo"),
    "MFS_CASHOUT": ("account_id", "agent_id", "geo"),
    "PASSWORD_RESET": ("device_id", "method"),
    "REMITTANCE_IN": ("account_id", "source_country"),
    "SALARY_CREDIT": ("account_id", "source"),
    "SESSION_END": (),
    "SESSION_START": (),
    "SIM_SWAP": (),
    "TRANSFER": ("account_id", "device_id", "geo"),
}


def _check_type_specific(event: dict[str, Any], event_type: str) -> None:
    """The checks that only apply to one event type."""
    for field in TYPE_STRING_FIELDS.get(event_type, ()):
        _check_string(event, field)

    if event_type == "TRANSFER":
        _check_amount(event)
        _check_transfer(event)
    elif event_type in ("SALARY_CREDIT", "REMITTANCE_IN", "BILL_PAY", "MFS_CASHOUT", "CARD_TXN"):
        _check_amount(event)

    if event_type == "CARD_TXN":
        entry_mode = _require(event, "entry_mode")
        if entry_mode not in ENTRY_MODES:
            raise ApiError(INVALID_FIELD)
    elif event_type == "ANALYST_VERDICT":
        ref_seq = _require(event, "ref_seq")
        if not _is_int(ref_seq):
            raise ApiError(INVALID_FIELD)
        verdict = _require(event, "verdict")
        if verdict not in VERDICTS:
            raise ApiError(INVALID_FIELD)
    elif event_type == "SESSION_START":
        config = _require(event, "config")
        if not isinstance(config, dict):
            raise ApiError(INVALID_FIELD)
    elif event_type == "RULES_UPDATE":
        rules = _require(event, "rules")
        if not isinstance(rules, dict):
            raise ApiError(INVALID_FIELD)
    elif event_type == "BENEFICIARY_ADD":
        beneficiary = _require(event, "beneficiary")
        if not isinstance(beneficiary, dict):
            raise ApiError(INVALID_FIELD)


def validate_event(event: dict[str, Any]) -> None:
    """Check an event, raising the right error for the first problem.

    Every check is independent, and the spec says each invalid test event
    has exactly one problem, so the order here only decides which error
    is reported when a test event breaks more than one rule.
    """
    event_type = event.get("type")
    if not _is_str(event_type) or event_type not in EVENT_TYPES:
        raise ApiError(UNKNOWN_TYPE)

    # -- the envelope ----------------------------------------------------
    for field in ENVELOPE_FIELDS:
        _require(event, field)

    seq = event["seq"]
    if not _is_int(seq) or seq < 1:
        raise ApiError(INVALID_FIELD)

    _check_timestamp(event, "ts")
    _check_timestamp(event, "received_at")

    # -- the fields of this type -----------------------------------------
    for field in TYPE_FIELDS[event_type]:
        _require(event, field)

    if event_type in ("LOGIN", "SIM_SWAP", "DEVICE_CHANGE", "PASSWORD_RESET",
                      "BENEFICIARY_ADD", "BILL_PAY", "MFS_CASHOUT",
                      "CARD_TXN", "REMITTANCE_IN", "SALARY_CREDIT", "TRANSFER"):
        _check_customer(event)

    _check_type_specific(event, event_type)
