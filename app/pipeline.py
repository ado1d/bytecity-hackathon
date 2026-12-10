"""The decision pipeline of Problem Statement 10.2.

Every valid, new money event goes through these steps in this order. The
first step that produces a response ends the pipeline, except that steps
5-7 always follow step 4.

1. Money coming in. Credit the amount; respond APPROVE with ["NONE"].
   No rules.
2. Frozen account. DECLINE with ["ACCOUNT_FROZEN"].
3. Funds. Available balance lower than amount: DECLINE with
   ["INSUFFICIENT_FUNDS"].
4. Rule engine. Evaluate the live ruleset.
5. Hold capacity. A HOLD whose hour is full becomes APPROVE with
   ["HOLD_CAPACITY_EXCEEDED"]. matched_rules does not change.
6. Freeze. A final DECLINE with a matched freeze rule freezes the account.
7. Apply and store. Apply the money effect, set balance_after.

Non-money events skip all of these steps and are answered with the plain
ACK of Problem Statement 8.2.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

from .evaluate import evaluate_condition
from .money import Hold, Ledger, hold_hour
from .timeutil import parse_ts

#: The plain ACK of Problem Statement 8.2, used for every non-money event.
ACK_BODY: dict[str, Any] = {
    "decision": "ACK",
    "reason_codes": ["NONE"],
    "matched_rules": [],
    "actions": [],
}


@dataclass
class RuleResult:
    """What the rule engine decided."""

    decision: str
    reason: str
    matched_rules: list[str]
    #: The compiled rules that matched, in evaluation order.
    matched: list[Any]
    #: True when a matched rule asked to freeze the account.
    freeze: bool = False


def run_rules(ruleset: Any, facts: dict[str, Any]) -> RuleResult:
    """Step 4: evaluate the live ruleset.

    Rules are evaluated in priority order, lowest first; ties are broken by
    id in ascending code-point order (Rule Language 1.2). A rule that
    matches and says "stop" ends the evaluation -- no later rule is looked
    at.

    The **first** matching rule decides. Later matches are still reported
    in matched_rules, but they do not change the outcome.
    """
    decision = ""
    reason = "NONE"
    matched_ids: list[str] = []
    matched_rules: list[Any] = []
    freeze = False

    for rule in ruleset.ordered_rules():
        if not getattr(rule, "enabled", True):
            continue
        if not evaluate_condition(rule.when, facts):
            continue

        matched_ids.append(rule.id)
        matched_rules.append(rule)

        if not matched_ids[:-1]:
            # The first matching rule decides.
            decision = getattr(rule, "decision", "APPROVE")
            reason = getattr(rule, "reason", "NONE")
            freeze = bool(getattr(rule, "freeze", False))

        if getattr(rule, "stop", False):
            break

    if not matched_ids:
        # No rule matched: the ruleset's own default applies.
        decision = getattr(ruleset, "default_decision", "APPROVE")
        reason = getattr(ruleset, "default_reason", "NONE")

    return RuleResult(
        decision=decision,
        reason=reason,
        matched_rules=matched_ids,
        matched=matched_rules,
        freeze=freeze,
    )


def explain(
    decision: str,
    reasons: Sequence[str],
    matched_rules: Sequence[str],
    facts: dict[str, Any] | None = None,
) -> str:
    """A human-readable explanation of the decision.

    Not scored (Problem Statement 8.2), but it must be faithful to the
    rules and facts that produced it.
    """
    parts = [decision]
    if matched_rules:
        parts.append(" by " + ", ".join(matched_rules))
    head = "".join(parts)
    if reasons and list(reasons) != ["NONE"]:
        head += " (" + ", ".join(reasons) + ")"
    if facts:
        shown = [f"{k}={_show(v)}" for k, v in facts.items() if v is not None]
        if shown:
            head += "; facts: " + ", ".join(shown)
    return head + "."


def _show(value: Any) -> str:
    """A fact value as it is written in the facts object."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def apply_money_out(
    ledger: Ledger,
    account_id: str,
    amount: int,
    decision: str,
    seq: int,
    moment: Any,
    internal_payee: str | None = None,
) -> None:
    """Step 7: apply the money effect of a money-out decision.

    APPROVE debits the amount and, for an INTERNAL transfer, credits the
    receiving account immediately. HOLD reserves the amount, which lowers
    the available balance until an analyst decides. DECLINE changes
    nothing.
    """
    if decision == "APPROVE":
        ledger.debit(account_id, amount)
        if internal_payee is not None:
            ledger.credit(internal_payee, amount)
    elif decision == "HOLD":
        hour = hold_hour(moment)
        ledger.reserve(account_id, amount)
        # A final HOLD uses one slot of the analysts' capacity for the
        # hour it happened in. Capacity never comes back during that hour
        # (Problem Statement 10.3).
        ledger.take_capacity(hour)
        ledger.open_hold(
            Hold(
                seq=seq,
                account_id=account_id,
                amount=amount,
                hour=hour,
                final=True,
                internal_payee=internal_payee,
            )
        )


def apply_hold_over_capacity(
    ledger: Ledger,
    account_id: str,
    amount: int,
    seq: int,
    moment: Any,
    internal_payee: str | None = None,
) -> None:
    """Step 5 turned a HOLD into an APPROVE because capacity ran out.

    The decision becomes APPROVE, so the money is debited outright rather
    than reserved -- and no hold is opened, because only final HOLDs use
    analyst capacity.
    """
    ledger.debit(account_id, amount)
    if internal_payee is not None:
        ledger.credit(internal_payee, amount)
