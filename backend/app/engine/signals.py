"""Weighs the signs that an account holds stolen money. Plain arithmetic that an officer can check.

No sign is enough alone: City Notice 3 and every bank manual say so. An account is a suspect from
`FREEZE_AT` points with at least `MIN_SIGNS` signs in its own records, one of them strong. What a caller
says is a claim, so it can tip the balance but never counts as a sign. A liar could freeze anyone otherwise.
"""

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

from app.engine.records import CASH, Account, Payment
from app.rules.model import BankRule

FREEZE_AT = 5
WATCH_AT = 3
MIN_SIGNS = 2
STRONG = 2  # points
CLAIMS = {"REPORTED", "STATEMENT", "OFFICER_CORRECTION"}  # words, not records


@dataclass(frozen=True)
class Signal:
    name: str
    points: int
    why: str

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class Assessment:
    signals: list[Signal]

    @property
    def score(self) -> int:
        return sum(s.points for s in self.signals)

    @property
    def role(self) -> str:
        signs = [s.points for s in self.signals if s.points > 0 and s.name not in CLAIMS]
        if self.score >= FREEZE_AT and len(signs) >= MIN_SIGNS and max(signs) >= STRONG:
            return "SUSPECT"
        return "UNCLEAR" if self.score >= WATCH_AT else "INNOCENT"

    def names(self) -> list[str]:
        return [s.name for s in self.signals]


def taka(amount: float) -> str:
    return f"{amount:,.0f} Tk"


def assess(
    account: Account,
    arrivals: list[Payment],
    rule: BankRule,
    now: datetime,
    *,
    sender_known: bool,
    phones_in_case: dict[str, list[str]],
    other_cases: int = 0,
) -> Assessment:
    """Judge an account that received stolen money. `arrivals` are the payments that brought it."""
    signals = [Signal("REPORTED", 2, "Money reported as stolen reached this account")]
    add = signals.append
    amount = sum(p.amount for p in arrivals)
    first = min(p.at for p in arrivals)
    arrival_refs = {p.ref for p in arrivals}
    tonight = [p for p in account.payments if p.at > first - timedelta(hours=8)]
    past = account.past_months(now)

    shop = is_steady_business(account, amount, now)
    agent = is_working_agent(account, now)

    if sender_known:
        add(Signal("KNOWN_SENDER", -4, "The sender has paid this account before"))
    else:
        add(Signal("FIRST_CONTACT", 1, "The sender had never paid this account before"))
    if shop:
        add(Signal("STEADY_BUSINESS", -5, "A business with steady trade, and the amount fits its usual size"))
    if agent:
        add(Signal("WORKING_AGENT", -4, "An agent: money from strangers comes in and goes out every month"))

    if not shop and not agent:
        usual = account.usual_monthly_in(now)
        biggest = max((p.amount for p in account.payments if p.incoming and p.ref not in arrival_refs), default=0)
        if amount > 1.5 * usual and amount > 1.5 * biggest:
            guide = rule.usual.get(account.type)
            over = (
                f", and above the bank's guide of {taka(guide.largest)}"
                if guide and guide.largest and amount > guide.largest
                else ""
            )
            add(Signal("OUTSIZED", 2, f"{taka(amount)} arrived, while a usual whole month is {taka(usual)}{over}"))

        strangers = first_time_senders(account, arrival_refs, now)
        if len(strangers) >= 2:
            add(Signal("MANY_STRANGERS", 2, f"{len(strangers)} other first-time senders paid in today"))

        out = sum(p.amount for p in tonight if not p.incoming and p.at >= first)
        if out >= 0.7 * amount:
            add(Signal("PASSED_ON", 2, f"{taka(out)} left again soon after the money arrived"))
        elif earlier_pass_through(account, arrival_refs, first):
            add(Signal("PASS_THROUGH_TODAY", 2, "Earlier today, money from others was taken out soon after it came"))

    if not past or _months_between(past[-1]["month"], now) >= 2:
        add(Signal("WAS_ASLEEP", 2, "The account had almost no activity for at least two months"))
    if account.sim_changed and timedelta(0) <= now - account.sim_changed <= timedelta(days=7):
        add(Signal("SIM_CHANGED", 1, "The SIM on this account was changed within the last week"))
    shared = [a for a in phones_in_case.get(account.phone or "", []) if a != account.id]
    if shared:
        add(Signal("SHARED_PHONE", 1, f"Same registered phone as {', '.join(shared)}, also on this trail"))
    if other_cases:
        add(Signal("OTHER_VICTIMS", 3, f"Stolen money from {other_cases} other case(s) reached this account"))
    return Assessment(signals)


def _months_between(month: str, now: datetime) -> int:
    """Whole months without activity between `month` and the current one."""
    year, number = map(int, month.split("-"))
    return (now.year - year) * 12 + now.month - number - 1


def is_steady_business(account: Account, amount: int, now: datetime) -> bool:
    """A real shop trades every month. One that only carries the label does not pass."""
    past = account.past_months(now)
    busy = [m for m in past if m["count"] >= 4]
    return (
        account.type == "BUSINESS"
        and len(busy) >= 4
        and _months_between(past[-1]["month"], now) <= 1
        and amount <= 1.5 * max(m["in"] for m in past)
    )


def is_working_agent(account: Account, now: datetime) -> bool:
    """DW-M02 section 3: a real agent's money moves both ways."""
    past = account.past_months(now)
    both_ways = [m for m in past if m["count"] >= 10 and m["out"] >= 0.3 * m["in"] and m["in"] >= 0.3 * m["out"]]
    return account.type == "AGENT" and len(both_ways) >= 3


def first_time_senders(account: Account, ignore: set[str], now: datetime) -> set[str]:
    """Strangers who paid a noticeable sum during the last day. Small gifts are ignored."""
    floor = max(2000, 0.15 * account.usual_monthly_in(now))
    return {
        p.other or p.ref
        for p in account.payments
        if p.incoming
        and p.ref not in ignore
        and p.other != CASH
        and p.amount >= floor
        and now - p.at <= timedelta(hours=24)
        and not account.knows(p)
    }


def earlier_pass_through(account: Account, ignore: set[str], first: datetime) -> bool:
    """Before the stolen money came: did someone else's money arrive and leave within the hour?"""
    for arrival in account.payments:
        if not arrival.incoming or arrival.ref in ignore or arrival.amount < 2000:
            continue
        if not timedelta(0) <= first - arrival.at <= timedelta(hours=12):
            continue
        gone = sum(p.amount for p in account.payments if not p.incoming and timedelta(0) <= p.at - arrival.at <= timedelta(hours=1))
        if gone >= 0.7 * arrival.amount:
            return True
    return False
