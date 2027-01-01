"""What every part of the engine needs to know about one run: its ids, its clock and its records."""

import time
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone

from app import db
from app.city.client import CityClient, CityError
from app.engine.records import Account
from app.rules.library import rule_for
from app.rules.model import BankRule

DHAKA = timezone(timedelta(hours=6))


@dataclass
class Run:
    pk: int
    run_id: str
    city: CityClient
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    seconds_per_minute: int = 9
    clock_started: datetime | None = None
    ended: bool = False
    connected: set[str] = field(default_factory=set)
    _accounts: dict[str, tuple[float, Account]] = field(default_factory=dict)
    _rules: dict[tuple[str, date], BankRule] = field(default_factory=dict)
    _receivers: dict[str, str] = field(default_factory=dict)  # transfer -> who got it; this never changes

    @classmethod
    async def load(cls, pk: int, city: CityClient) -> "Run":
        record = await db.row("SELECT * FROM runs WHERE id = %s", pk)
        banks = await db.rows("SELECT bank FROM banks_connected WHERE run_pk = %s", pk)
        return cls(
            pk=pk,
            run_id=record["run_id"],
            city=city,
            starts_at=record["starts_at"],
            ends_at=record["ends_at"],
            seconds_per_minute=record["seconds_per_minute"] or 9,
            clock_started=record["clock_started"],
            ended=record["status"] == "ENDED",
            connected={b["bank"] for b in banks},
        )

    @property
    def started(self) -> bool:
        return self.clock_started is not None

    def now(self) -> datetime:
        """City time. Worked out from the start, so it is right again after a restart."""
        real = (datetime.now(UTC) - self.clock_started).total_seconds()
        return (self.starts_at + timedelta(minutes=real / self.seconds_per_minute)).astimezone(DHAKA)

    async def sync_clock(self) -> None:
        """Set the clock by the city's own time. Our time of hearing about the start can be late."""
        state = await self.city.run(self.run_id)
        if state["status"] != "RUNNING" or not self.starts_at:
            return
        gone = (datetime.fromisoformat(state["at"]) - self.starts_at).total_seconds() / 60
        self.clock_started = datetime.now(UTC) - timedelta(seconds=self.city_minutes(gone))
        await db.run("UPDATE runs SET clock_started = %s WHERE id = %s", self.clock_started, self.pk)

    def minutes_left(self) -> float:
        return (self.ends_at - self.now()).total_seconds() / 60

    def city_minutes(self, minutes: float) -> float:
        """City minutes as real seconds."""
        return minutes * self.seconds_per_minute

    async def account(self, account_id: str, max_age: float = 1) -> Account | None:
        """An account with its transfers. `max_age` is how old the records may be, in city minutes."""
        cached = self._accounts.get(account_id)
        if cached and time.monotonic() - cached[0] <= self.city_minutes(max_age):
            return cached[1]
        asked_at = time.monotonic()
        try:
            record = await self.city.account(self.run_id, account_id)
        except CityError as error:
            if error.code == "ACCOUNT_NOT_FOUND":
                return None
            raise
        transfers = await self.city.account_transfers(self.run_id, account_id)
        account = Account.from_city(record, transfers)
        self._accounts[account_id] = (asked_at, account)
        return account

    async def receiver(self, ref: str) -> str | None:
        """Who got a transfer. A bank that isn't connected hides this in its account records, but not in the transfer."""
        if ref not in self._receivers:
            try:
                transfer = await self.city.transfer(self.run_id, ref)
            except CityError:
                return None  # the trail ends here for now, and the next look asks again
            self._receivers[ref] = transfer["to_account"]
        return self._receivers[ref]

    def forget(self, account_id: str) -> None:
        self._accounts.pop(account_id, None)

    async def rule(self, bank: str) -> BankRule:
        """The bank's rule as of now. At midnight another document can come into force."""
        while True:
            today, rules = self.now().date(), self._rules
            if (bank, today) in rules:
                return rules[bank, today]
            rule = await rule_for(self.pk, bank, today)
            if rules is self._rules:  # otherwise a rule changed while we read, and this could be the old one
                if not rule.unread:
                    rules[bank, today] = rule
                return rule

    def forget_rules(self) -> None:
        self._rules = {}
