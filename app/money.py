"""The bank's money: balances, holds, freezes and the ledger.

Problem Statement 10.1 and 10.3-10.5.

The available balance of an account is what is left after every approved
debit, every reserved hold and every credit so far. A HOLD reserves the
amount, which lowers the available balance until an analyst decides; a
DECLINE changes nothing.

Freezes last for the rest of the night and cannot be undone. Money coming
in is credited even into a frozen account.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from .timeutil import dhaka_hour


@dataclass
class Hold:
    """A reserved amount awaiting an analyst's verdict.

    ``seq`` is the seq of the held event, ``ref_seq`` in the analyst's
    language. The hold is open until a verdict resolves it.
    """

    seq: int
    account_id: str
    amount: int
    hour: int
    #: True when this hold was the final decision (a HOLD that survived the
    #: hold-capacity check). Only final holds use analyst capacity.
    final: bool = True
    resolved: bool = False
    #: For an INTERNAL transfer, the account that gets credited when the
    #: analyst says LEGIT.
    internal_payee: str | None = None


@dataclass
class Ledger:
    """The money state of one night."""

    #: account_id -> available balance.
    balances: dict[str, int] = field(default_factory=dict)
    #: account_id -> True when the account is frozen.
    frozen: set[str] = field(default_factory=set)
    #: seq -> the hold of that seq, if any.
    holds: dict[int, Hold] = field(default_factory=dict)
    #: Dhaka hour -> number of final holds taken in that hour.
    capacity_used: dict[int, int] = field(default_factory=dict)
    #: customer_id -> payee account ids confirmed as fraudsters.
    confirmed_fraud: dict[str, set[str]] = field(default_factory=dict)
    #: (customer_id, payee_account_id) -> ts of the beneficiary add.
    beneficiary_adds: dict[tuple[str, str], datetime] = field(default_factory=dict)

    # ------------------------------------------------------------- balances

    def balance(self, account_id: str) -> int:
        return self.balances.get(account_id, 0)

    def credit(self, account_id: str, amount: int) -> None:
        """Money coming in. Always credited, even into a frozen account."""
        self.balances[account_id] = self.balance(account_id) + amount

    def debit(self, account_id: str, amount: int) -> None:
        """An approved money-out. The amount leaves the account."""
        self.balances[account_id] = self.balance(account_id) - amount

    def reserve(self, account_id: str, amount: int) -> None:
        """A hold. The amount stops being available but is not yet gone."""
        self.balances[account_id] = self.balance(account_id) - amount

    def release(self, account_id: str, amount: int) -> None:
        """A hold that turned out to be fraud: the money goes back."""
        self.balances[account_id] = self.balance(account_id) + amount

    # -------------------------------------------------------------- freezes

    def is_frozen(self, account_id: str | None) -> bool:
        if account_id is None:
            return False
        return account_id in self.frozen

    def freeze(self, account_id: str) -> None:
        self.frozen.add(account_id)

    # -------------------------------------------------------- hold capacity

    def capacity_left(self, hour: int, capacity_per_hour: int) -> int:
        """How many more final holds this hour can take."""
        return capacity_per_hour - self.capacity_used.get(hour, 0)

    def take_capacity(self, hour: int) -> None:
        """Use one hold of this hour's capacity.

        Capacity never comes back during the hour, not even when an analyst
        resolves the hold (Problem Statement 10.3).
        """
        self.capacity_used[hour] = self.capacity_used.get(hour, 0) + 1

    # ---------------------------------------------------------------- fraud

    def mark_fraud(self, customer_id: str | None, payee: str | None) -> None:
        """Remember that this payee is a confirmed fraudster."""
        if not customer_id or not payee:
            return
        self.confirmed_fraud.setdefault(customer_id, set()).add(payee)

    def is_confirmed_fraud(self, customer_id: str | None, payee: str | None) -> bool:
        if not customer_id or not payee:
            return False
        return payee in self.confirmed_fraud.get(customer_id, set())

    # --------------------------------------------------------------- holds

    def open_hold(self, hold: Hold) -> None:
        self.holds[hold.seq] = hold

    def hold_for(self, seq: int) -> Hold | None:
        """The open hold of that seq, or None."""
        hold = self.holds.get(seq)
        if hold is None or hold.resolved:
            return None
        return hold

    def resolve_hold(self, seq: int) -> Hold | None:
        """Close a hold and report it."""
        hold = self.holds.get(seq)
        if hold is None or hold.resolved:
            return None
        hold.resolved = True
        return hold


def hold_hour(moment: datetime | None) -> int:
    """The Dhaka hour a held event happened in.

    Capacity is counted by the hour the *held event* happened, not by the
    hour the verdict came in (Problem Statement 10.3).
    """
    if moment is None:
        return -1
    return dhaka_hour(moment)
