"""Follows stolen money from account to account, using only the transfer records."""

from dataclasses import dataclass, field
from datetime import datetime

from app.engine.records import CASH, Account, Payment, bank_of

# Below this share of the stolen money, an outgoing payment is treated as the owner's own spending.
CARRIES_SHARE = 0.2
SMALL_PARTS_SHARE = 0.5  # of what arrived, when it leaves in many small payments


@dataclass
class Flow:
    """A transfer and the part of it that is stolen money."""

    ref: str
    from_account: str
    to_account: str
    amount: int
    stolen: int
    at: datetime

    @property
    def to_bank(self) -> str:
        return CASH if self.to_account == CASH else bank_of(self.to_account)


@dataclass
class Holding:
    """Stolen money in one account."""

    arrived: int = 0
    left: int = 0
    refs: list[str] = field(default_factory=list)  # the transfers that brought it: the trace
    first_at: datetime | None = None


@dataclass
class Trace:
    thefts: set[str] = field(default_factory=set)  # the transfers that left the victim
    victims: set[str] = field(default_factory=set)  # money that comes back to them is not stolen any more
    flows: list[Flow] = field(default_factory=list)
    holdings: dict[str, Holding] = field(default_factory=dict)

    @property
    def total(self) -> int:
        """What was taken from the victim."""
        return sum(f.stolen for f in self.flows if f.ref in self.thefts)

    @property
    def returned(self) -> int:
        """What came back to the victim."""
        return sum(f.stolen for f in self.flows if f.to_account in self.victims and f.ref not in self.thefts)

    @property
    def cashed(self) -> int:
        return sum(f.stolen for f in self.flows if f.to_account == CASH)

    def receive(self, flow: Flow) -> None:
        """Add a transfer. They come in the order in which the money moved."""
        self.flows.append(flow)
        if flow.from_account in self.holdings:
            sender = self.holdings[flow.from_account]
            sender.left = max(0, sender.left - flow.stolen)
        if flow.to_account == CASH or flow.to_account in self.victims:
            return
        holding = self.holdings.setdefault(flow.to_account, Holding())
        holding.arrived += flow.stolen
        holding.left += flow.stolen
        holding.refs.append(flow.ref)
        holding.first_at = min(filter(None, (holding.first_at, flow.at)))


def origins(flows: list[tuple[str, str, str]], victims: set[str]) -> dict[str, set[str]]:
    """For each account, the stolen payments whose money reached it. Flows are (ref, from, to)."""
    found: dict[str, set[str]] = {}
    changed = True
    while changed:
        changed = False
        for ref, sender, receiver in flows:
            carried = {ref} if sender in victims else found.get(sender, set())
            if not carried <= found.setdefault(receiver, set()):
                found[receiver] |= carried
                changed = True
    return found


def outgoing_flows(account: Account, arrivals: list[Flow], frozen: int = 0) -> list[Flow]:
    """Which later payments of this account carried the stolen money on.

    A payment carries stolen money when it is large next to what arrived, or larger than what the
    account can have had of its own. Small everyday payments are the owner's own money. Without
    this, a grocer who sold a bag of rice to a criminal would be treated as part of the theft.
    Many small payments that together move much of the money count as well: that is how it is hidden.
    What we hold `frozen` in the account can't have left it.
    """
    stolen_refs = {flow.ref for flow in arrivals}
    amounts = {flow.ref: flow.stolen for flow in arrivals}
    can_leave = max(0, sum(amounts.values()) - frozen)
    split_up = _leaves_in_small_parts(account, stolen_refs, sum(amounts.values()))
    left, arrived, flows = 0, 0, []
    for payment in account.payments:
        if payment.ref in stolen_refs:
            left += amounts[payment.ref]
            arrived += amounts[payment.ref]
            continue
        if payment.incoming or min(left, can_leave) <= 0:
            continue
        if payment.amount < CARRIES_SHARE * arrived and not split_up:
            continue
        stolen = min(payment.amount, left, can_leave)
        left -= stolen
        can_leave -= stolen
        flows.append(
            Flow(
                ref=payment.ref,
                from_account=account.id,
                to_account=payment.other or f"{payment.other_bank}?",
                amount=payment.amount,
                stolen=stolen,
                at=payment.at,
            )
        )
    return flows


def _leaves_in_small_parts(account: Account, stolen_refs: set[str], total: int) -> bool:
    first = min((p.at for p in account.payments if p.ref in stolen_refs), default=None)
    if first is None:
        return False
    small = [p.amount for p in account.payments if not p.incoming and p.at >= first and p.amount < CARRIES_SHARE * total]
    return sum(small) >= SMALL_PARTS_SHARE * total


def theft_flow(victim: str, payment: Payment) -> Flow:
    return Flow(payment.ref, victim, payment.other or f"{payment.other_bank}?", payment.amount, payment.amount, payment.at)
