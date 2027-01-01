"""What must survive a crash, a lost answer or a late event. These use a real, separate database.

Run them with TEST_DATABASE_URL set to an empty PostgreSQL database; without it they are skipped.
"""

import os
from datetime import UTC, datetime, timedelta

import pytest

from app import db
from app.city.client import CityError, CityUnreachable
from app.config import settings
from app.engine import casefile, theft
from app.engine.casefile import CaseFile, CaseState, Reporter
from app.engine.intake import FrontDesk
from app.engine.run import Run
from app.engine.theft import _lift_own_freezes, _respect_releases
from app.engine.trace import Flow, Trace
from app.engine.worker import RunWorker
from app.llm.gemini import LlmUnavailable
from app.portal import views
from app.portal.auth import User
from app.rules import library
from tests.builders import NOW

URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL is not set")


class FakeCity:
    """Answers like the city, and remembers what it was asked."""

    def __init__(self):
        self.sent, self.cases, self.lost, self.refuse, self.status = [], [], {}, None, "RUNNING"
        self.at = NOW

    async def run(self, run_id):
        return {"status": self.status, "at": self.at.isoformat(), "cases": self.cases}

    async def action(self, run_id, action_id):
        return self.lost[action_id]

    async def start_action(self, run_id, case_id, request, key):
        if self.refuse:
            raise self.refuse
        self.sent.append((request, key))
        return {"action_id": f"A-{len(self.sent)}", "ready_at": NOW.isoformat()}

    async def close_case(self, run_id, case_id, body):
        raise CityError(409, "RUN_FINISHED", "over")

    async def reply(self, run_id, message_id, text):
        raise CityUnreachable("no answer")


@pytest.fixture
async def case(monkeypatch):
    monkeypatch.setattr(settings(), "database_url", URL)
    await db.open_pool()
    tables = (
        "llm_calls, steps, freezes, actions, case_flows, case_accounts, messages, cases, run_documents, documents, events, runs"
    )
    await db.run(f"TRUNCATE {tables} CASCADE")
    run = await db.row(
        """INSERT INTO runs (city_url, run_id, fingerprint, status, starts_at, ends_at, seconds_per_minute, clock_started)
           VALUES ('x', 'R-1', 'f', 'RUNNING', %s, %s, 9, now()) RETURNING id""",
        NOW,
        NOW + timedelta(minutes=70),
    )
    reporter = Reporter(message_id="MSG-1", customer_id="C-1", name="A Person", bank="BCB", accounts=["BC-1"], owner=True,
                        language="English", summary="")  # fmt: skip
    record = await db.row(
        """INSERT INTO cases (run_pk, case_id, kind, state, banks, opened_at) VALUES (%s, 'K-1', 'THEFT', %s, '{BCB}', %s)
           RETURNING *""",
        run["id"],
        db.json(CaseState(reporters=[reporter]).model_dump(mode="json")),
        NOW,
    )
    yield CaseFile(await Run.load(run["id"], FakeCity()), record)
    await db.close_pool()


async def add_action(case, kind, status="STARTED", key="k1", **request):
    return await db.row(
        """INSERT INTO actions (key, run_pk, case_pk, type, request, status, action_id, ready_at, created_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now() - interval '1 minute') RETURNING *""",
        key, case.run.pk, case.pk, kind, db.json({"type": kind, **request}), status,
        None if status in ("SENDING", "UNKNOWN") else f"A-{key}", NOW,
    )  # fmt: skip


async def add_freeze(case, freeze_id="FZ-1", status="ACTIVE", kind="PERMANENT"):
    await db.run(
        """INSERT INTO freezes (run_pk, freeze_id, case_pk, account_id, bank, amount, kind, status, basis, at)
           VALUES (%s, %s, %s, 'BC-2', 'BCB', 5000, %s, %s, 'OLD-DOC', %s)""",
        case.run.pk, freeze_id, case.pk, kind, status, NOW,
    )  # fmt: skip


async def test_a_result_is_used_again_when_we_stopped_while_storing_it(case, monkeypatch):
    action = await add_action(case, "REQUEST_FREEZE", account_id="BC-2", amount=5000, basis="DOC")
    result = {"status": "ACCEPTED", "freeze_id": "FZ-9", "kind": "PERMANENT"}
    store = CaseFile._use_result

    async def stop(*_):
        raise RuntimeError("stopped")

    monkeypatch.setattr(CaseFile, "_use_result", stop)
    with pytest.raises(RuntimeError):
        await case.finish(action, result)
    monkeypatch.setattr(CaseFile, "_use_result", store)
    assert await case.finish(action, result)
    assert [f["freeze_id"] for f in await case.freezes()] == ["FZ-9"]
    assert not await case.finish(action, result)


async def test_two_lost_requests_of_one_kind_are_never_swapped(case):
    for key, account in (("k1", "BC-2"), ("k2", "BC-3")):
        await add_action(case, "REQUEST_FREEZE", "UNKNOWN", key, account_id=account, amount=5000, basis="DOC")
    case.run.city.cases = [{"case_id": "K-1", "action_ids": ["A-77"]}]
    case.run.city.lost = {"A-77": {"type": "REQUEST_FREEZE", "action_id": "A-77", "ready_at": NOW.isoformat()}}
    await case.settle_unclear()
    assert all(a["action_id"] is None for a in await case.actions("REQUEST_FREEZE"))  # the banks are asked instead
    assert [r["type"] for r, _ in case.run.city.sent] == ["LIST_REQUESTS"]


async def test_our_freeze_is_lifted_before_a_report_is_refused(case):
    await add_freeze(case)
    case.run.city.refuse = CityError(503, "BANK_UNAVAILABLE", "down")
    assert await _lift_own_freezes(case, Trace(), "not a theft")  # the bank is down: still waiting
    assert await _lift_own_freezes(case, Trace(), "not a theft")
    action = (await case.actions("RELEASE_FREEZE"))[0]
    await case.finish(action, {"status": "ACCEPTED", "freeze_id": "FZ-1"})
    assert not await _lift_own_freezes(case, Trace(), "not a theft")
    assert len(await case.actions("RELEASE_FREEZE")) == 1


async def test_a_release_clears_the_account_only_in_its_own_case(case):
    await add_freeze(case, status="RELEASED")
    other = await db.row(
        """INSERT INTO cases (run_pk, case_id, kind, state, opened_at) SELECT run_pk, 'K-2', kind, state, opened_at
           FROM cases WHERE id = %s RETURNING *""",
        case.pk,
    )
    second = CaseFile(case.run, other)
    await _respect_releases(case)
    await _respect_releases(second)
    assert (case.state.cleared, second.state.cleared) == (["BC-2"], [])


async def test_a_case_is_not_closed_when_the_run_was_over(case):
    await case.close("LOST", "text", "text", "why", [])
    assert (await db.row("SELECT status, outcome FROM cases WHERE id = %s", case.pk)) == {"status": "UNFINISHED", "outcome": None}


async def test_a_reply_that_did_not_get_through_is_not_recorded_as_sent(case, monkeypatch):
    async def no_wait(_):
        pass

    monkeypatch.setattr(casefile.asyncio, "sleep", no_wait)
    with pytest.raises(CityUnreachable):
        await casefile.reply(case.run, "MSG-1", "hello", case.pk)
    assert await db.rows("SELECT 1 FROM steps WHERE title = 'Replied to the caller'") == []


async def test_the_clock_follows_the_city_when_the_start_was_heard_late(case):
    case.run.city.at = NOW + timedelta(minutes=12)
    await case.run.sync_clock()
    assert abs((case.run.now() - case.run.city.at).total_seconds()) < 60
    saved = (await db.row("SELECT clock_started FROM runs"))["clock_started"]
    assert abs((datetime.now(UTC) - saved).total_seconds() - 12 * 9) < 5


RULE = {"sets_freeze_rules": True, "permanent": {"cite": "OLD-DOC", "proofs": ["TRACE"]}}


async def rule_change(case, monkeypatch, *readings):
    """The bank replaces OLD-DOC by NEW-DOC, and reading the new one gives `readings`, one by one."""
    await db.run(
        """INSERT INTO documents (id, issuer, title, issued, effective, body, is_pdf, rule)
           VALUES ('OLD-DOC', 'BCB', 'Manual', '2026-01-01', '2026-01-01', '', false, %s)""",
        db.json(RULE),
    )
    answers = iter(readings)

    async def prepare(document, *_):
        answer = next(answers)
        if answer is None:
            raise LlmUnavailable("down")
        keys = ("id", "issuer", "title", "issued", "effective", "replaces")
        return {k: document[k] for k in keys} | {"body": "", "is_pdf": False, "rule": answer}

    monkeypatch.setattr(library, "_prepare", prepare)
    worker = RunWorker(case.run.pk, case.run.city)
    worker.run, worker.cases = case.run, {case.pk: case}
    document = {"id": "NEW-DOC", "issuer": "BCB", "title": "Manual", "issued": "2027-01-01", "effective": "2027-01-01",
                "replaces": "OLD-DOC", "body": "text", "attachment": None}  # fmt: skip
    await worker._on_rule_change(
        {"bank": "BCB", "withdrawn": "OLD-DOC", "at": NOW.isoformat(), "document": document, "freezes_under_review": ["FZ-1"]}
    )
    return worker


async def test_an_unread_rule_is_never_cited_and_is_read_again(case, monkeypatch):
    await add_freeze(case)
    new = {"sets_freeze_rules": True, "permanent": {"cite": "NEW-DOC", "proofs": ["TRACE"]}}
    case.status = "CLOSED"
    worker = await rule_change(case, monkeypatch, None, new)
    rule = await case.run.rule("BCB")
    assert (rule.unread, rule.permanent) == (["NEW-DOC"], None)
    assert case.run.city.sent == []
    assert await library.read_changes(case.run.pk, "R-1", case.run.city)
    case.run.forget_rules()
    await worker._look(case)
    assert [(r["type"], r["basis"]) for r, _ in case.run.city.sent] == [("CONFIRM_FREEZE", "NEW-DOC")]


async def test_a_trail_that_changed_replaces_the_old_one(case):
    old = Trace(thefts={"TX-1"}, victims={"BC-1"})
    old.receive(Flow("TX-1", "BC-1", "BC-2", 100, 100, NOW))
    old.receive(Flow("TX-2", "BC-2", "BC-3", 100, 100, NOW))
    await theft._store_trail(case, old, {}, {})
    new = Trace(thefts={"TX-1"}, victims={"BC-1"}, flows=old.flows[:1])
    new.holdings = {"BC-2": old.holdings["BC-2"]}
    await theft._store_trail(case, new, {}, {})
    assert [f["ref"] for f in await db.rows("SELECT ref FROM case_flows")] == ["TX-1"]
    assert {a["account_id"] for a in await db.rows("SELECT account_id FROM case_accounts")} == {"BC-1", "BC-2"}


async def test_another_bank_gets_no_name_message_score_or_foreign_account(case):
    await db.run("UPDATE cases SET title = 'Reported theft: A Person', banks = '{BCB,NEON}', unsure = %s WHERE id = %s",
                 ["BC-2 was too weak (score 4)", "The officer should call A Person"], case.pk)  # fmt: skip
    await db.run(
        """INSERT INTO messages (run_pk, id, bank, customer_id, payload, case_pk, at)
           VALUES (%s, 'MSG-1', 'BCB', 'C-1', %s, %s, %s)""",
        case.run.pk, db.json({"text": "secret words", "customer": {"name": "A Person"}, "attachments": []}), case.pk, NOW,
    )  # fmt: skip
    await db.run("INSERT INTO case_flows VALUES (%s, 'TX-1234567', 'BC-1', 'BC-2', 'BCB', 'BCB', 9, 9, %s)", case.pk, NOW)
    officer = User(id=1, email="o@example.test", name="O", role="BANK", bank="NEON", status="APPROVED")
    seen = str(await views.case_detail(officer, case.pk))
    for secret in ("A Person", "secret words", "score 4", "BC-1'", "BC-2", "TX-1234567"):
        assert secret not in seen
    assert await views.case_detail(User(**(vars(officer) | {"bank": "DOEL"})), case.pk) is None


async def test_the_case_shows_the_whole_conversation_in_order(case):
    await db.run(
        """INSERT INTO messages (run_pk, id, bank, customer_id, payload, case_pk, at)
           VALUES (%s, 'MSG-1', 'BCB', 'C-1', %s, %s, %s)""",
        case.run.pk, db.json({"text": "help", "customer": {"name": "A Person"}, "attachments": []}), case.pk, NOW,
    )  # fmt: skip
    for info, text in (("SOURCE_OF_MONEY", "from my brother"), ("ONE_TIME_CODE", "482913")):
        await case.ask(info, "why")
        action = (await case.actions("ASK_CALLER"))[-1]
        await db.run("UPDATE actions SET ready_at = %s WHERE key = %s", NOW + timedelta(minutes=9), action["key"])
        await case.finish(action, {"status": "AVAILABLE", "text": text, "evidence_id": "ST-1", "attachments": []})
    await db.run(
        "UPDATE cases SET status = 'CLOSED', message_to_caller = 'It stays frozen', closed_at = %s", NOW + timedelta(minutes=10)
    )
    officer = User(id=1, email="o@example.test", name="O", role="BANK", bank="BCB", status="APPROVED")
    talk = (await views.case_detail(officer, case.pk))["messages"][0]["talk"]
    assert [line["kind"] for line in talk] == ["ASKED", "ASKED", "AVAILABLE", "AVAILABLE", "CLOSED"]
    assert {"from my brother", "(a one-time code)", "It stays frozen"} <= {line["text"] for line in talk}
    assert "482913" not in str(talk)


async def test_a_temporary_freeze_shows_its_end_in_city_time(case):
    action = await add_action(case, "REQUEST_FREEZE", account_id="BC-2", amount=5000, basis="DOC")
    await db.run("UPDATE actions SET ready_at = '2027-01-01T17:21:00+00:00'")  # 23:21 in the city
    action = (await case.actions("REQUEST_FREEZE"))[0]
    await case.finish(action, {"status": "ACCEPTED", "freeze_id": "FZ-9", "kind": "TEMPORARY"})
    told = await db.row("SELECT title FROM steps WHERE title LIKE 'Frozen%%'")
    assert "until 23:51" in told["title"]


async def test_whoever_opens_a_case_hears_from_us_once(case, monkeypatch):
    await db.run(
        """INSERT INTO messages (run_pk, id, bank, customer_id, payload, case_pk, at)
           VALUES (%s, 'MSG-1', 'BCB', 'C-1', '{}', %s, %s)""",
        case.run.pk, case.pk, NOW,
    )  # fmt: skip
    sent = []

    async def take(_run, message_id, text):
        sent.append((message_id, text))

    monkeypatch.setattr(case.run.city, "reply", take)
    desk = FrontDesk(case.run, {case.pk: case})
    for message_id in ("MSG-1", "MSG-1", "MSG-2"):  # a repeated event, and a message that only joined
        await desk.acknowledge(case, message_id)
    assert [message_id for message_id, _ in sent] == ["MSG-1"]
    case.status = "CLOSED"
    await db.run("UPDATE messages SET reply = NULL")
    await desk.acknowledge(case, "MSG-1")
    assert len(sent) == 1
