"""Small made-up records for the tests. None of them comes from a real or a test problem."""

from datetime import datetime, timedelta, timezone

from app.engine.records import Account, Payment

NOW = datetime(2027, 1, 1, 23, 0, tzinfo=timezone(timedelta(hours=6)))


def payment(ref, amount, other, minutes_ago=10, incoming=True, memo="", dealt_before=None):
    bank = "CASH" if other == "CASH" else "NEON"
    return Payment(ref, NOW - timedelta(minutes=minutes_ago), incoming, amount, bank, other, memo, dealt_before)


def account(account_id="NB-1000", payments=(), monthly_in=5_000, kind="PERSONAL", count=8, **changes):
    months = [{"month": f"2026-{m:02}", "in": monthly_in, "out": monthly_in, "count": count} for m in range(12, 6, -1)]
    values = {
        "id": account_id,
        "bank": "NEON",
        "full": True,
        "type": kind,
        "opened": datetime(2023, 1, 1),
        "monthly": months,
        "payments": sorted(payments, key=lambda p: p.at),
        "balance": 100_000,
    }
    return Account(**(values | changes))
