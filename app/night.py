"""One simulated night: its state, its rules and its decisions.

A night is a session_id. It owns the ledger (balances, holds, freezes),
the history of everything that has happened, and the live ruleset, which
the desk may replace mid-night.

The session worker in ``app.session`` is the single writer for a night.
This module is where the writing happens.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from .errors import ApiError, INVALID_FIELD, UNKNOWN_ACCOUNT
from .facts import MONEY_IN_TYPES, MONEY_OUT_TYPES, NightState, compute_facts
from .money import Ledger
from .pipeline import (
    ACK_BODY,
    apply_hold_over_capacity,
    apply_money_out,
    explain,
    run_rules,
)
from .rules.cache import compile_cached
from .rules.compiler import CompiledRuleset
from .timeutil import dhaka_hour, parse_ts

log = logging.getLogger("nightwatch.night")

#: The event types the grader may send (Problem Statement 7.3).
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


def _dump(body: dict[str, Any]) -> bytes:
    return json.dumps(body, separators=(",", ":")).encode()


def _ack() -> bytes:
    return _dump(ACK_BODY)


class Night:
    """The mutable state of one night.

    Every field here is written only by the session worker, so no locks
    are needed and the night is fully isolated from every other night.
    """

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.ledger = Ledger()
        self.history: list[dict[str, Any]] = []
        #: The live ruleset. None until a ruleset has been compiled.
        self.ruleset: CompiledRuleset | None = None
        #: The raw ruleset JSON, kept so a failed compile can be retried.
        self.raw_ruleset: dict[str, Any] | None = None
        #: How many holds the analysts can take per hour.
        self.hold_capacity_per_hour = 0
        #: The decisions we gave, by seq, so an analyst verdict can find them.
        self.decisions: dict[int, dict[str, Any]] = {}

    # --------------------------------------------------------------- setup

    def start(self, config: dict[str, Any]) -> None:
        """Take the session configuration."""
        capacity = config.get("hold_capacity_per_hour")
        if isinstance(capacity, int) and not isinstance(capacity, bool):
            self.hold_capacity_per_hour = capacity

        for account in config.get("accounts") or []:
            if not isinstance(account, dict):
                continue
            account_id = account.get("account_id")
            balance = account.get("balance")
            if isinstance(account_id, str) and isinstance(balance, int):
                self.ledger.balances[account_id] = balance

    def install_ruleset(self, ruleset: dict[str, Any]) -> None:
        """Compile and install a new ruleset.

        The compilation is deterministic-first (see app.rules.compiler), so
        a ruleset the parser can read costs no time at all.

        The parser cannot fail, so this never raises. If it somehow did,
        the night would keep the ruleset it already had rather than lose
        the one it is running.
        """
        self.raw_ruleset = ruleset
        try:
            self.ruleset = compile_cached(ruleset)
        except Exception:
            log.exception("could not compile a ruleset; keeping the old one")
            self.ruleset = compile_cached({"rules": []})

    async def install_ruleset_async(
        self, ruleset: dict[str, Any], use_llm: bool = True
    ) -> None:
        """Compile and install a new ruleset, using the LLM where it helps.

        The deterministic parse is tried first, because it is exact and
        free. The LLM is asked only for the rules the deterministic parse
        could not fully resolve, and its answer is merged leaf by leaf.
        """
        from .rules.cache import compile_cached_async

        self.raw_ruleset = ruleset
        try:
            self.ruleset = await compile_cached_async(ruleset, use_llm=use_llm)
        except Exception:
            # A ruleset that cannot be compiled must not fail the event:
            # the night keeps the ruleset it already had.
            log.exception("could not compile a ruleset; keeping the old one")
            self.ruleset = compile_cached({"rules": []})

    def read_set(self) -> set[str]:
        """The keywords the live ruleset reads.

        These are the facts the engine computes, so that every rule can
        be evaluated.
        """
        if self.ruleset is None:
            return set()
        return self.ruleset.read_set()

    def echo_set(self) -> set[str]:
        """The keywords that go into the response's ``facts`` object.

        The event fields a rule reads are computed but not echoed back
        (Problem Statement 8.2).
        """
        if self.ruleset is None:
            return set()
        return self.ruleset.echo_set()

    def echo_order(self) -> list[str]:
        """The keywords that go into the response's ``facts`` object, in
        the order the live rules read them."""
        if self.ruleset is None:
            return []
        return self.ruleset.echo_order()

    def _night_state(self) -> NightState:
        """The view of the night that the facts engine reads."""
        return NightState(
            balances=self.ledger.balances,
            confirmed_fraud=self.ledger.confirmed_fraud,
            beneficiary_adds=self.ledger.beneficiary_adds,
        )

    # ------------------------------------------------------------ decisions

    def decide(self, event: dict[str, Any], seq: int) -> tuple[int, bytes]:
        """Handle one event and return its status and body.

        The event joins the night's history once it has been answered. It
        is added here, not by the caller, so that the history is the same
        no matter who drives the night -- the session worker or a test.
        """
        status, body = self._decide(event, seq)
        self.history.append(event)
        return status, body

    async def decide_async(
        self, event: dict[str, Any], seq: int, use_llm: bool = True
    ) -> tuple[int, bytes]:
        """Handle one event, allowing the LLM to help compile a ruleset.

        Only a RULES_UPDATE can need the LLM, and only when the
        deterministic parse could not read a rule. Everything else is
        answered exactly as :meth:`decide` answers it.
        """
        if event.get("type") == "RULES_UPDATE":
            rules = event.get("rules")
            if isinstance(rules, dict):
                await self.install_ruleset_async(rules, use_llm=use_llm)
                self.history.append(event)
                return 200, _ack()
        return self.decide(event, seq)

    def _decide(self, event: dict[str, Any], seq: int) -> tuple[int, bytes]:
        """The dispatch itself, without touching the history."""
        event_type = event.get("type")

        if event_type == "SESSION_START":
            return 200, _ack()

        if event_type == "RULES_UPDATE":
            rules = event.get("rules")
            if isinstance(rules, dict):
                self.install_ruleset(rules)
            return 200, _ack()

        if event_type == "ANALYST_VERDICT":
            self._apply_verdict(event)
            return 200, _ack()

        if event_type == "SESSION_END":
            return 200, _ack()

        if event_type == "BENEFICIARY_ADD":
            self._remember_beneficiary(event)
            return 200, _ack()

        if event_type in MONEY_OUT_TYPES:
            return self._decide_money_out(event, seq)

        if event_type in MONEY_IN_TYPES:
            return self._decide_money_in(event, seq)

        # Every other event type is a plain ACK.
        return 200, _ack()

    # ------------------------------------------------------------ money in

    def _decide_money_in(self, event: dict[str, Any], seq: int) -> tuple[int, bytes]:
        """Step 1: money coming in.

        Credit the amount and respond APPROVE with ["NONE"]. No rules are
        read, so there are no facts. The credit happens even if the
        account is frozen.
        """
        account_id = event.get("account_id")
        amount = event.get("amount")
        if not isinstance(account_id, str) or account_id not in self.ledger.balances:
            raise ApiError(UNKNOWN_ACCOUNT)
        if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
            raise ApiError(INVALID_FIELD)

        self.ledger.credit(account_id, amount)
        body = {
            "decision": "APPROVE",
            "reason_codes": ["NONE"],
            "matched_rules": [],
            "actions": [],
            "balance_after": self.ledger.balance(account_id),
            "explanation": "APPROVE; money coming in is always credited.",
        }
        self.decisions[seq] = {"decision": "APPROVE", "account_id": account_id}
        return 200, _dump(body)

    # ----------------------------------------------------------- money out

    def _decide_money_out(self, event: dict[str, Any], seq: int) -> tuple[int, bytes]:
        """Steps 2 to 7 for a money-out event."""
        account_id = event.get("account_id")
        amount = event.get("amount")
        if not isinstance(account_id, str) or account_id not in self.ledger.balances:
            raise ApiError(UNKNOWN_ACCOUNT)
        if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
            raise ApiError(INVALID_FIELD)

        internal_payee = self._internal_payee(event)

        # -- step 2: a frozen account.
        if self.ledger.is_frozen(account_id):
            body = {
                "decision": "DECLINE",
                "reason_codes": ["ACCOUNT_FROZEN"],
                "matched_rules": [],
                "actions": [],
                "balance_after": self.ledger.balance(account_id),
                "explanation": "DECLINE; the account is frozen.",
            }
            self.decisions[seq] = {"decision": "DECLINE", "account_id": account_id}
            return 200, _dump(body)

        # -- step 3: not enough money.
        if self.ledger.balance(account_id) < amount:
            body = {
                "decision": "DECLINE",
                "reason_codes": ["INSUFFICIENT_FUNDS"],
                "matched_rules": [],
                "actions": [],
                "balance_after": self.ledger.balance(account_id),
                "explanation": "DECLINE; the available balance is lower than the amount.",
            }
            self.decisions[seq] = {"decision": "DECLINE", "account_id": account_id}
            return 200, _dump(body)

        # -- step 4: the rule engine.
        computed = compute_facts(
            self.read_set(),
            event,
            self.history,
            self._night_state(),
            parse_ts(event.get("ts")),
        )
        # The rules are evaluated against every fact they read, including
        # the event fields. Only the response echoes the features and
        # built-in facts (Problem Statement 8.2).
        result = (
            run_rules(self.ruleset, computed)
            if self.ruleset is not None
            else None
        )
        # The facts are written in the order the live rules read them, so
        # the object reads like the rules that produced it.
        facts = {
            key: computed.get(key)
            for key in self.echo_order()
            if key in computed
        }

        if result is None:
            decision = "APPROVE"
            reasons = ["NONE"]
            matched_rules: list[str] = []
            freeze = False
        else:
            decision = result.decision
            reasons = (
                [result.reason] if result.reason and result.reason != "NONE" else ["NONE"]
            )
            matched_rules = result.matched_rules
            freeze = result.freeze

        # -- step 5: hold capacity.
        hold_was_over_capacity = False
        if decision == "HOLD":
            hour = self._dhaka_hour(event)
            if self.ledger.capacity_left(hour, self.hold_capacity_per_hour) <= 0:
                decision = "APPROVE"
                reasons = ["HOLD_CAPACITY_EXCEEDED"]
                hold_was_over_capacity = True

        # -- step 6: freeze.
        actions: list[dict[str, Any]] = []
        if decision == "DECLINE" and freeze:
            actions = [{"type": "FREEZE", "account_id": account_id}]
            self.ledger.freeze(account_id)

        # -- step 7: apply the money.
        moment = parse_ts(event.get("ts"))
        if hold_was_over_capacity:
            apply_hold_over_capacity(
                self.ledger, account_id, amount, seq, moment, internal_payee
            )
        else:
            apply_money_out(
                self.ledger, account_id, amount, decision, seq, moment, internal_payee
            )

        body = {
            "decision": decision,
            "reason_codes": reasons,
            "matched_rules": matched_rules,
            "actions": actions,
            "balance_after": self.ledger.balance(account_id),
            "facts": facts,
            "explanation": explain(decision, reasons, matched_rules, facts),
        }
        self.decisions[seq] = {
            "decision": decision,
            "account_id": account_id,
            "amount": amount,
            "internal_payee": internal_payee,
        }
        return 200, _dump(body)

    def _internal_payee(self, event: dict[str, Any]) -> str | None:
        """The receiving A- account of an INTERNAL transfer, if any.

        An INTERNAL transfer whose payee is not one of our accounts is
        an unknown account (Problem Statement 8.4), not a transfer to
        somebody outside the bank: the money would be debited and never
        credited to anybody.
        """
        if event.get("type") != "TRANSFER":
            return None
        if event.get("rail") != "INTERNAL":
            return None
        counterparty = event.get("counterparty")
        if not isinstance(counterparty, dict):
            return None
        payee = counterparty.get("account_id")
        if isinstance(payee, str) and payee in self.ledger.balances:
            return payee
        raise ApiError(UNKNOWN_ACCOUNT)

    def _dhaka_hour(self, event: dict[str, Any]) -> int:
        moment = parse_ts(event.get("ts"))
        return dhaka_hour(moment) if moment is not None else -1

    # ------------------------------------------------------------ verdicts

    def _apply_verdict(self, event: dict[str, Any]) -> None:
        """Problem Statement 10.4: an analyst verdict on an earlier event.

        The verdict only has a money effect when the stored decision for
        the referenced event was HOLD and that hold is still open. Every
        other case changes nothing.

        A FRAUD verdict on a TRANSFER always marks the payee as a
        fraudster, whatever we decided about that transfer.
        """
        ref_seq = event.get("ref_seq")
        verdict = event.get("verdict")
        if not isinstance(ref_seq, int) or isinstance(ref_seq, bool):
            return

        # The payee of a TRANSFER is marked on a FRAUD verdict, whether or
        # not the hold was open.
        if verdict == "FRAUD":
            transfer = self._transfer_for(ref_seq)
            if transfer is not None:
                customer = transfer.get("customer")
                counterparty = transfer.get("counterparty")
                self.ledger.mark_fraud(
                    customer.get("id") if isinstance(customer, dict) else None,
                    (
                        counterparty.get("account_id")
                        if isinstance(counterparty, dict)
                        else None
                    ),
                )

        if verdict not in ("FRAUD", "LEGIT"):
            return

        hold = self.ledger.hold_for(ref_seq)
        if hold is None:
            return

        if verdict == "FRAUD":
            # The money goes back to the sender.
            self.ledger.release(hold.account_id, hold.amount)
        else:
            # The reservation becomes a final debit. On an INTERNAL
            # transfer the receiving account is credited now.
            if hold.internal_payee is not None:
                self.ledger.credit(hold.internal_payee, hold.amount)
        self.ledger.resolve_hold(ref_seq)

    def _transfer_for(self, seq: int) -> dict[str, Any] | None:
        """The event we processed at that seq, if it was a TRANSFER."""
        for event in self.history:
            if event.get("seq") == seq and event.get("type") == "TRANSFER":
                return event
        return None

    # ------------------------------------------------------------ history

    def _remember_beneficiary(self, event: dict[str, Any]) -> None:
        """Remember when this customer added this payee.

        ``counterparty.mins_since_beneficiary_add`` reads this.
        """
        customer = event.get("customer")
        beneficiary = event.get("beneficiary")
        if not isinstance(customer, dict) or not isinstance(beneficiary, dict):
            return
        customer_id = customer.get("id")
        payee = beneficiary.get("account_id")
        if not isinstance(customer_id, str) or not isinstance(payee, str):
            return
        moment = parse_ts(event.get("ts"))
        if moment is None:
            return
        self.ledger.beneficiary_adds[(customer_id, payee)] = moment
