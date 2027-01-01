"""Tests marked with the `night` fixture need a PostgreSQL that may be emptied: set TEST_DATABASE_URL."""

import asyncio
import os
import sys

import pytest

from app import db
from app.config import settings
from tests import simulator

DATABASE = os.environ.get("TEST_DATABASE_URL", "")
RULES = {  # one plain rule for each bank; the tests add others
    bank: {"sets_freeze_rules": True, "permanent": {"cite": f"{bank}-RULE", "proofs": ["TRACE", "ACCOUNT_CHECK"]}}
    for bank in ("BCB", "DOEL", "NEON", "OHB", "SKY")
}


@pytest.fixture(scope="session")
def event_loop_policy():
    """The PostgreSQL driver can't use the default event loop of Windows."""
    return asyncio.WindowsSelectorEventLoopPolicy() if sys.platform == "win32" else asyncio.DefaultEventLoopPolicy()


async def add_document(doc_id: str, issuer: str, rule: dict | None, effective="2026-01-01", title="Manual", replaces=None) -> None:
    await db.run(
        """INSERT INTO documents (id, issuer, title, issued, effective, replaces, body, is_pdf, rule)
           VALUES (%s, %s, %s, '2026-01-01', %s, %s, 'text', false, %s)""",
        doc_id, issuer, title, effective, replaces, db.json(rule) if rule else None,
    )  # fmt: skip


@pytest.fixture
async def database(monkeypatch):
    if not DATABASE:
        pytest.skip("TEST_DATABASE_URL is not set")
    monkeypatch.setattr(settings(), "database_url", DATABASE)
    await db.open_pool()
    tables = [t["tablename"] for t in await db.rows("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")]
    await db.run(f"TRUNCATE {', '.join(tables)} RESTART IDENTITY CASCADE")
    for bank, rule in RULES.items():
        await add_document(f"{bank}-RULE", bank, rule)
    yield
    await db.close_pool()


@pytest.fixture
async def night(database, monkeypatch) -> simulator.Night:
    started = await simulator.Night.begin()
    simulator.install(monkeypatch, lambda: started.city, lambda: started.readings)
    return started

