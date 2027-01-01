"""Bank records in one shape, whether the bank is connected (full view) or not (limited view)."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from statistics import median

CASH = "CASH"
BANK_BY_PREFIX = {"BC": "BCB", "DW": "DOEL", "NB": "NEON", "OH": "OHB", "SK": "SKY"}


def bank_of(account_id: str) -> str:
    return BANK_BY_PREFIX.get(account_id.split("-")[0].upper(), account_id)


@dataclass(frozen=True)
class Payment:
    """One transfer, seen from one account. `other` is None when the bank hides it."""

    ref: str
    at: datetime
    incoming: bool
    amount: int
    other_bank: str
    other: str | None
    memo: str
    dealt_before: bool | None


@dataclass
class Account:
    id: str
    bank: str
    full: bool
    type: str
    opened: datetime
    monthly: list[dict]
    payments: list[Payment]  # oldest first
    customer_id: str | None = None
    owner: str | None = None
    phone: str | None = None
    sim_changed: datetime | None = None
    balance: int | None = None
    freezes: list[dict] = field(default_factory=list)

    @classmethod
    def from_city(cls, record: dict, transfers: list[dict]) -> "Account":
        sim = record.get("sim_changed")
        return cls(
            id=record["account_id"],
            bank=record["bank"],
            full=record["view"] == "FULL",
            type=record["type"].upper(),
            opened=datetime.fromisoformat(record["opened"]),
            monthly=record["monthly"],
            payments=[
                Payment(
                    ref=t["ref"],
                    at=datetime.fromisoformat(t["at"]),
                    incoming=t["dir"] == "IN",
                    amount=t["amount"],
                    other_bank=t["other_bank"],
                    other=t.get("other") or (CASH if t["other_bank"] == CASH else None),
                    memo=t.get("memo", ""),
                    dealt_before=t.get("dealt_before"),
                )
                for t in sorted(transfers, key=lambda t: t["at"])
            ],
            customer_id=record.get("customer_id"),
            owner=record.get("owner"),
            phone=record.get("phone"),
            sim_changed=datetime.fromisoformat(sim) if sim else None,
            balance=record.get("balance"),
            freezes=record.get("freezes", record.get("own_freezes", [])),
        )

    def payment(self, ref: str) -> Payment | None:
        return next((p for p in self.payments if p.ref == ref), None)

    def earlier_with(self, payment: Payment) -> list[Payment]:
        """Payments with the same other account on earlier days."""
        before = payment.at - timedelta(hours=12)
        return [p for p in self.payments if p.other and p.other == payment.other and p.at < before]

    def knows(self, payment: Payment) -> bool:
        """Whether the two accounts had dealt with each other before this payment."""
        if payment.dealt_before is not None:
            return payment.dealt_before
        return bool(self.earlier_with(payment))

    def past_months(self, now: datetime) -> list[dict]:
        """Finished months, oldest first. Months without activity are missing from the records."""
        return sorted((m for m in self.monthly if m["month"] < f"{now:%Y-%m}"), key=lambda m: m["month"])

    def usual_monthly_in(self, now: datetime) -> float:
        past = self.past_months(now)
        return median(m["in"] for m in past) if past else 0

    def free_balance(self) -> int | None:
        """Money that is not already frozen."""
        if self.balance is None:
            return None
        frozen = sum(f["amount"] for f in self.freezes if f["status"] in ("STARTING", "ACTIVE", "UNDER_REVIEW"))
        return max(0, self.balance - frozen)
