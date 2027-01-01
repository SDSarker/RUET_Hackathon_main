"""What must survive a crash, a lost answer or a late event. These use a real, separate database.

Run them with TEST_DATABASE_URL set to an empty PostgreSQL database; without it they are skipped.
"""

import asyncio
import hashlib
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import psycopg
import pytest
from fastapi import Response

from app import db, main
from app.city.client import CityError, CityUnreachable
from app.config import settings
from app.engine import casefile, intake, release, theft
from app.engine.casefile import CaseFile, CaseState, Reporter
from app.engine.intake import FrontDesk
from app.engine.run import Run
from app.engine.signals import Assessment, Signal
from app.engine.theft import _lift_own_freezes, _respect_releases
from app.engine.trace import Flow, Trace
from app.engine.worker import LAST_READS, RECONCILE_EVERY, Engine, RunWorker, TooEarly
from app.llm.gemini import LlmUnavailable
from app.llm.reading import AnswerReading, MessageReading
from app.portal import auth, routes, views
from app.portal.auth import User
from app.rules import library
from app.rules.model import DocumentRule
from tests.builders import NOW, payment

URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_DATABASE_URL is not set")


class FakeCity:
    """Answers like the city, and remembers what it was asked."""

    def __init__(self):
        self.sent, self.cases, self.lost, self.refuse, self.status = [], [], {}, None, "RUNNING"
        self.joining = None
        self.at = NOW
        self.freezes, self.transfers, self.replies, self.closed = {}, {}, [], []
        self.events, self.down, self.accounts = [], False, {}
        self.closing, self.bodies = [], []  # how the city answers each try to close a case, and what it got

    async def account(self, run_id, account_id):
        if account_id not in self.accounts:
            raise CityError(404, "ACCOUNT_NOT_FOUND", "no")
        return {"account_id": account_id, "bank": "BCB", "view": "FULL", "type": "PERSONAL", "opened": "2023-01-01", "monthly": []}

    async def account_transfers(self, run_id, account_id):
        return [
            {"ref": ref, "at": NOW.isoformat(), "dir": "OUT", "amount": amount, "other_bank": "NEON", "other": other}
            for ref, amount, other in self.accounts[account_id]
        ]

    async def run(self, run_id):
        return {"status": self.status, "at": self.at.isoformat(), "cases": self.cases}

    async def action(self, run_id, action_id):
        return self.lost[action_id]

    async def freeze(self, run_id, freeze_id):
        return {"freeze_id": freeze_id, "kind": "PERMANENT", "status": "ACTIVE", "basis": "DOC"} | self.freezes.get(freeze_id, {})

    async def transfer(self, run_id, ref):
        if ref not in self.transfers:
            raise CityError(404, "TRANSFER_NOT_FOUND", "no")
        return {"from_account": self.transfers[ref]}

    async def add_message(self, *_):
        if self.joining:
            raise self.joining

    async def inbox(self, run_id, after):
        if self.down:
            raise CityUnreachable("down")
        return [e for e in self.events if e["n"] > after]

    async def start_action(self, run_id, case_id, request, key):
        if self.refuse:
            raise self.refuse
        self.sent.append((request, key))
        return {"action_id": f"A-{len(self.sent)}", "ready_at": NOW.isoformat()}

    async def close_case(self, run_id, case_id, body):
        answer = self.closing.pop(0) if self.closing else CityError(409, "RUN_FINISHED", "over")
        self.bodies.append(body)
        if answer:
            raise answer

    async def reply(self, run_id, message_id, text):
        raise CityUnreachable("no answer")


@pytest.fixture
async def case(monkeypatch):
    monkeypatch.setattr(settings(), "database_url", URL)
    await db.open_pool()
    tables = (
        "llm_calls, steps, freezes, actions, case_flows, case_accounts, messages, cases, run_documents, documents, events, runs, "
        "expected_documents, unplaced_events, corrections, users"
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
    assert [f["status"] for f in await case.freezes()] == ["ACTIVE"]  # accepted, but the bank's records don't show it
    assert await _lift_own_freezes(case, Trace(), "not a theft")
    case.run.city.freezes = {"FZ-1": {"status": "RELEASED"}}
    await case.refresh_freezes()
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
    case.status, case.run.city.freezes = "CLOSED", {"FZ-1": {"status": "UNDER_REVIEW"}}
    worker = await rule_change(case, monkeypatch, None, new)
    rule = await case.run.rule("BCB")
    assert (rule.unread, rule.permanent) == (["NEW-DOC"], None)
    assert case.run.city.sent == []
    assert await library.read_changes(case.run.pk, "R-1", case.run.city)
    case.run.forget_rules()
    await worker._look(case)
    assert [(r["type"], r["basis"]) for r, _ in case.run.city.sent] == [("CONFIRM_FREEZE", "NEW-DOC")]


async def test_a_closed_case_repeats_a_confirmation_that_the_bank_missed(case, monkeypatch):
    """503 first: the request waits as SENDING, and the next look at the closed case sends it again."""
    await add_freeze(case)
    new = {"sets_freeze_rules": True, "permanent": {"cite": "NEW-DOC", "proofs": ["TRACE"]}}
    case.status, case.run.city.freezes = "CLOSED", {"FZ-1": {"status": "UNDER_REVIEW"}}
    case.run.city.refuse = CityError(503, "BANK_UNAVAILABLE", "down")
    worker = await rule_change(case, monkeypatch, new)
    await worker._look(case)
    action = (await case.actions("CONFIRM_FREEZE"))[0]
    assert action["status"] == "SENDING"
    case.run.city.refuse = None
    await db.run("UPDATE actions SET created_at = now() - interval '1 minute'")
    await worker._look(case)
    assert [key for _, key in case.run.city.sent] == [action["key"]]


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


# What the second review asked for ------------------------------------------------------------------------


def reporter(customer="C-1", owner=True, accounts=("BC-1",), message="MSG-9", bank="BCB"):
    return Reporter(message_id=message, customer_id=customer, name=f"Person {customer}", bank=bank, accounts=list(accounts),
                    owner=owner, language="ENGLISH", summary="")  # fmt: skip


def reading(*refs, amount=None, owner_name=None):
    return MessageReading(kind="THEFT_REPORT", language="ENGLISH", about_own_account=True, transfer_ids=list(refs),
                          amount=amount, owner_name=owner_name, summary="")  # fmt: skip


async def find_same(case, who, said):
    desk = FrontDesk(case.run, {case.pk: case})
    verified = await desk._verified_payments(who, said.transfer_ids)
    return desk, verified, await desk._same_theft(who, said, verified)


async def test_a_stranger_who_names_my_payment_does_not_join_my_case(case):
    case.state.claimed_refs, case.run.city.transfers = ["TX-1"], {"TX-1": "BC-1"}
    _, verified, same = await find_same(case, reporter("C-2", accounts=["BC-7"]), reading("TX-1", "TX-404"))
    assert (verified, same) == ({}, None)
    _, _, same = await find_same(case, reporter("C-3", owner=False, accounts=["NB-7"]), reading("TX-1"))
    assert same is case  # a relative may point at it, and learns nothing


async def test_when_the_owner_writes_after_a_relative_everything_goes_to_the_owner(case, monkeypatch):
    async def write(_purpose, _language, _facts, fallback):
        return fallback

    async def sent(run_id, message_id, text):
        case.run.city.replies.append((message_id, text))

    async def closed(run_id, case_id, body):
        case.run.city.closed.append(body["message_to_caller"])

    monkeypatch.setattr(theft, "write_to_caller", write)
    monkeypatch.setattr("app.engine.intake.write_to_caller", write)
    monkeypatch.setattr(case.run.city, "reply", sent)
    monkeypatch.setattr(case.run.city, "close_case", closed)
    case.state.reporters = [reporter("C-5", owner=False, accounts=["NB-5"], message="MSG-1", bank="NEON")]
    case.state.claimed_refs, case.run.city.transfers = ["TX-1"], {"TX-1": "BC-1", "TX-2": "BC-99"}
    await case.ask("HOW_IT_HAPPENED", "why")
    who, said = reporter(), reading("TX-1", "TX-2", amount=700)
    desk, verified, same = await find_same(case, who, said)
    await desk._join(same, who, said, verified)
    assert (case.caller.customer_id, case.state.claimed_refs, case.state.claimed_amount) == ("C-1", ["TX-1"], 700)
    await case.ask("HOW_IT_HAPPENED", "why")
    assert [r["message_id"] for r, _ in case.run.city.sent] == ["MSG-1", "MSG-9"]
    await theft._close(case, "RECOVERED", ["secret result"], "secret result", "why", [])
    assert ("MSG-9", "secret result") in case.run.city.replies
    assert "secret" not in case.run.city.closed[0]


async def test_joining_is_saved_in_one_piece(case, monkeypatch):
    await db.run(
        "INSERT INTO messages (run_pk, id, bank, customer_id, payload, at) VALUES (%s, 'MSG-9', 'BCB', 'C-1', '{}', %s)",
        case.run.pk, NOW,
    )  # fmt: skip
    case.state.reporters.append(reporter(owner=False))
    case.unsure = [object()]  # can't be saved
    with pytest.raises(Exception, match="adapt"):
        await case.attach("MSG-9")
    assert (await db.row("SELECT case_pk FROM messages WHERE id = 'MSG-9'"))["case_pk"] is None


async def test_what_a_result_taught_us_is_saved_with_it(case):
    action = await add_action(case, "REQUEST_FREEZE", account_id="BC-2", amount=5000, basis="DOC")
    await case.finish(action, {"status": "REJECTED", "reason": "POLICE_REPORT_REQUIRED"})
    code = await add_action(case, "SEND_CODE", key="k2", account_id="BC-2")
    await case.finish(code, {"phone": "x", "code": "1234"})
    saved = (await db.row("SELECT state FROM cases WHERE id = %s", case.pk))["state"]
    assert (saved["need_police"], saved["code"]) == (["BCB"], "1234")


async def test_a_late_acceptance_does_not_bring_back_a_freeze_that_ended(case):
    """FREEZE_LAPSED came first, when there was no row to change yet."""
    worker = RunWorker(case.run.pk, case.run.city)
    worker.run, worker.cases = case.run, {case.pk: case}
    case.run.city.freezes = {"FZ-1": {"status": "LAPSED", "kind": "TEMPORARY"}}
    await worker._on_freeze_lapsed({"freeze_id": "FZ-1"})
    action = await add_action(case, "REQUEST_FREEZE", account_id="BC-2", amount=5000, basis="DOC")
    await db.run("INSERT INTO documents VALUES ('D', 'BCB', 'M', '2026-01-01', '2026-01-01', null, '', false, null)")
    await case.finish(action, {"status": "ACCEPTED", "freeze_id": "FZ-1", "kind": "TEMPORARY"})
    assert [f["status"] for f in await case.freezes()] == ["LAPSED"]


async def test_an_old_event_does_not_undo_a_confirmed_freeze(case):
    await add_freeze(case)
    worker = RunWorker(case.run.pk, case.run.city)
    worker.run, worker.cases = case.run, {case.pk: case}
    await worker._freeze_changed("FZ-1", "UNDER_REVIEW", "late news")
    assert [f["status"] for f in await case.freezes()] == ["ACTIVE"]


async def test_an_old_event_goes_to_its_own_run_and_a_new_token_starts_another(case, monkeypatch):
    engine = Engine()
    monkeypatch.setattr(settings(), "city_url", "x")

    def event(n, kind, **more):
        return {"run_id": "R-1", "n": n, "kind": kind, "at": NOW.isoformat(), **more}

    first = await engine._store(event(1, "BANK_JOINED", bank="BCB", token="one"))
    old = event(3, "MESSAGE", id="MSG-1")
    assert first == case.run.pk == await engine._store(old)
    stopped = []

    class OldWorker:
        async def stop(self):
            stopped.append(first)

    engine.workers[first] = OldWorker()
    # Number 2 is still free in the old run, but a bank gets a new token only in a new run.
    second = await engine._store(event(2, "BANK_JOINED", bank="BCB", token="two"))
    assert second != first and stopped == [first]  # it must not act in the new run
    assert await engine._store(event(3, "MESSAGE", id="MSG-7")) == second
    assert await engine._store(old) == first
    await engine.city.close()


async def test_missed_events_are_read_again_after_a_long_outage(case, monkeypatch):
    engine = Engine()
    await engine.city.close()
    engine.city = case.run.city
    monkeypatch.setattr(settings(), "city_url", "x")
    worker = RunWorker(case.run.pk, case.run.city)
    worker.run = case.run
    engine.workers[case.run.pk] = worker
    tries = 0

    async def pass_time(_):
        nonlocal tries
        tries += 1
        case.run.city.down = tries < 60
        if tries == 120:
            raise asyncio.CancelledError

    case.run.city.events = [{"run_id": "R-1", "n": 1, "kind": "MESSAGE", "at": NOW.isoformat()}]
    case.run.city.down = True
    monkeypatch.setattr("app.engine.worker.asyncio.sleep", pass_time)
    with pytest.raises(asyncio.CancelledError):
        await engine._reconcile(worker)
    assert [e["n"] for e in await db.rows("SELECT n FROM events")] == [1]


async def test_an_old_case_opens_when_there_are_many(case):
    admin = User(id=1, email="a@example.test", name="A", role="ADMIN", bank=None, status="APPROVED")
    await db.run(
        """INSERT INTO cases (run_pk, case_id, kind, state, opened_at)
           SELECT run_pk, 'K-' || n, kind, state, opened_at FROM cases, generate_series(2, 1100) n WHERE id = %s""",
        case.pk,
    )
    assert (await views.case_detail(admin, case.pk))["id"] == case.pk


async def test_steps_of_another_bank_carry_no_name(case):
    await case.tell("MESSAGE", "Secret Name wrote: theft report", "Secret words", bank="NEON")
    officer = User(id=1, email="o@example.test", name="O", role="BANK", bank="BCB", status="APPROVED")
    steps = (await views.case_detail(officer, case.pk))["steps"]
    assert steps[-1]["title"] == "A customer of NEON wrote"
    assert "Secret" not in str(steps)


async def test_no_documents_means_wait_and_not_no_rules(case):
    assert (await case.run.rule("BCB")).unread


async def test_a_police_report_is_read_again_when_the_model_was_down(case, monkeypatch):
    async def down(*_):
        raise LlmUnavailable("no credit")

    async def download(*_):
        return b"pdf"

    monkeypatch.setattr("app.engine.worker.read_answer", down)
    case.run.city.download = download
    worker = RunWorker(case.run.pk, case.run.city)
    worker.run, worker.cases = case.run, {case.pk: case}
    answer = {"status": "AVAILABLE", "text": "here", "evidence_id": "ST-1", "attachments": [{"id": "F-1", "url": "/f"}]}
    with pytest.raises(TooEarly):
        await worker._use_answer(case, "POLICE_REPORT", answer, "MSG-1")
    case.run.ends_at = case.run.now() + timedelta(minutes=5)  # no time left to wait
    await worker._use_answer(case, "POLICE_REPORT", answer, "MSG-1")
    assert case.state.answers["POLICE_REPORT"].evidence_id == "ST-1"
    assert case.state.police_files == {}


async def test_a_temporary_freeze_shows_its_end_in_city_time(case):
    action = await add_action(case, "REQUEST_FREEZE", account_id="BC-2", amount=5000, basis="DOC")
    await db.run("UPDATE actions SET ready_at = '2027-01-01T17:21:00+00:00'")  # 23:21 in the city
    action = (await case.actions("REQUEST_FREEZE"))[0]
    case.run.city.freezes = {"FZ-9": {"status": "ACTIVE", "kind": "TEMPORARY"}}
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


@pytest.mark.parametrize(("outcome", "covered"), [("REJECTED", False), ("RECOVERED", True)])
async def test_only_a_case_that_found_something_covers_a_later_report(case, monkeypatch, outcome, covered):
    await db.run("UPDATE cases SET status = 'CLOSED', outcome = %s WHERE id = %s", outcome, case.pk)
    case.status, case.outcome, duplicates = "CLOSED", outcome, []
    desk = FrontDesk(case.run, {case.pk: case})

    async def opened(run, kind, title, state):
        return case

    async def duplicate(_self, _case, first):
        duplicates.append(first)

    monkeypatch.setattr(CaseFile, "open", opened)
    monkeypatch.setattr(FrontDesk, "_close_duplicate", duplicate)
    customer = {"id": "C-1", "name": "A Person", "accounts": ["BC-1"]}
    said = MessageReading(kind="THEFT_REPORT", language="ENGLISH", about_own_account=True, summary="")
    await desk._case_for({"id": "MSG-2", "bank": "BCB", "customer": customer}, said)
    assert bool(duplicates) is covered


@pytest.mark.parametrize(("status", "minutes_left", "closed"), [("LATER", 40, False), ("LATER", 1, True), ("NONE", 40, True)])
async def test_a_case_stays_open_while_the_caller_still_owes_their_story(case, monkeypatch, status, minutes_left, closed):
    """The city refuses a release in a closed case, so a quarrel that comes out later could not be undone."""
    case.state.answers["HOW_IT_HAPPENED"] = casefile.Answer(status=status)
    finished = []

    async def nothing(*_, **__):
        return None

    async def thefts(_case):
        return [("BC-1", payment("TX-1", 5_000, "BC-2", incoming=False))]

    async def follow(*_):
        return Trace(thefts=set(), victims={"BC-1"}), {}

    async def judge(*_):
        return {}

    async def finish(*_):
        finished.append(1)

    for name, stub in {"find_thefts": thefts, "follow": follow, "judge": judge, "_store_trail": nothing, "_finish": finish}.items():
        monkeypatch.setattr(theft, name, stub)
    monkeypatch.setattr(CaseFile, "ask", nothing)
    monkeypatch.setattr(Run, "minutes_left", lambda _self: minutes_left)
    await theft.advance(case)
    assert bool(finished) is closed


# What the third review asked for -------------------------------------------------------------------------


async def test_an_accepted_release_is_not_yet_a_lifted_freeze(case, monkeypatch):
    async def write(_purpose, _language, _facts, fallback):
        return fallback

    closed = []

    async def close(outcome, message, *_):
        closed.append((outcome, message))

    monkeypatch.setattr(release, "write_to_caller", write)
    monkeypatch.setattr(case, "close", close)
    await add_freeze(case)
    action = await add_action(case, "RELEASE_FREEZE", freeze_id="FZ-1", reason="why", evidence=["BC-2"])
    await case.finish(action, {"status": "ACCEPTED", "freeze_id": "FZ-1"})
    assert await release._after_release(case, ending=False)  # wait
    assert closed == []
    assert await release._after_release(case, ending=True)
    assert closed[0][0] == "RELEASE_REFUSED"
    assert "has not confirmed" in closed[0][1]
    assert [f["status"] for f in await case.freezes()] == ["ACTIVE"]
    case.run.city.freezes = {"FZ-1": {"status": "RELEASED"}}
    assert await release._after_release(case, ending=False)
    assert closed[1][0] == "RELEASED"
    assert [f["status"] for f in await case.freezes()] == ["RELEASED"]


async def test_the_same_amount_lost_twice_makes_two_cases(case):
    case.state.claimed_amount = 5_000
    city = case.run.city
    city.accounts = {"BC-1": [("TX-1", 5_000, "NB-7")]}
    _, _, same = await find_same(case, reporter(), reading(amount=5_000))
    assert same is case  # the records hold one such payment, so both messages are about it
    city.accounts["BC-1"].append(("TX-2", 5_000, "NB-8"))
    case.run.forget("BC-1")
    _, _, same = await find_same(case, reporter(), reading(amount=5_000))
    assert same is None
    case.state.claimed_refs, city.transfers = ["TX-1"], {"TX-1": "BC-1", "TX-2": "BC-1"}
    _, _, same = await find_same(case, reporter(), reading("TX-1", amount=5_000))
    assert same is case
    _, _, same = await find_same(case, reporter(), reading("TX-2", amount=5_000))
    assert same is None


async def test_a_new_report_joins_the_second_look_and_not_the_refused_case(case):
    second = CaseFile(case.run, await db.row(
        """INSERT INTO cases (run_pk, case_id, kind, state, opened_at)
           SELECT run_pk, 'K-2', kind, state, opened_at FROM cases WHERE id = %s RETURNING *""", case.pk))  # fmt: skip
    second.state = case.state.model_copy(deep=True)
    case.status, case.outcome = "CLOSED", "REJECTED"
    desk = FrontDesk(case.run, {case.pk: case, second.pk: second})
    assert await desk._same_theft(reporter(), reading(amount=5_000), {}) is second


async def test_the_inbox_of_a_reused_id_is_stored_by_the_reader_of_the_old_run(case, engine):
    await engine.receive(event(1, "BANK_JOINED", bank="BCB", token="one"))
    old = engine.workers[case.run.pk]
    case.run.city.events = [event(1, "BANK_JOINED", bank="BCB", token="two"), event(2, "RUN_STARTED")]
    reader = asyncio.create_task(engine.real_reconcile(old))
    engine._reconciling[case.run.pk] = reader
    await asyncio.sleep(0.3)
    new = (await db.row("SELECT max(id) AS id FROM runs"))["id"]
    reader.cancel()
    assert new != case.run.pk and await numbers(new) == [1, 2]
    assert case.run.pk not in engine.workers and new in engine.workers


async def test_the_search_leaves_out_payments_of_another_case(case):
    case.state.claimed_amount = 5_000
    case.run.city.accounts = {"BC-1": [("TX-1", 5_000, "NB-7"), ("TX-2", 5_000, "NB-8")]}
    assert await theft._search_by_amount(case, ["BC-1"]) is None  # two fit, so neither is certain
    await db.run(
        """WITH other AS (INSERT INTO cases (run_pk, case_id, kind, state, opened_at)
             SELECT run_pk, 'K-2', kind, state, opened_at FROM cases WHERE id = %s RETURNING id)
           INSERT INTO case_flows SELECT id, 'TX-1', 'BC-1', 'NB-7', 'BCB', 'NEON', 5000, 5000, now() FROM other""",
        case.pk,
    )
    assert (await theft._search_by_amount(case, ["BC-1"]))[1].ref == "TX-2"
    await db.run("UPDATE cases SET outcome = 'REJECTED' WHERE case_id = 'K-2'")
    assert await theft._search_by_amount(case, ["BC-1"]) is None  # a refused case holds on to nothing


def answered(text="words", files=()):
    return {"status": "AVAILABLE", "text": text, "evidence_id": "ST-1", "attachments": [{"id": f, "url": f} for f in files]}


def working(case, monkeypatch, **read):
    """A worker whose language model reads every answer as `read`."""

    async def model(*_):
        return AnswerReading(**({"summary": ""} | read))

    async def download(*_):
        return b"pdf"

    monkeypatch.setattr("app.engine.worker.read_answer", model)
    case.run.city.download = download
    worker = RunWorker(case.run.pk, case.run.city)
    worker.run, worker.cases = case.run, {case.pk: case}
    return worker


async def test_only_the_owners_word_is_evidence_once_the_owner_writes(case, monkeypatch):
    worker = working(case, monkeypatch)
    relative = reporter("C-5", owner=False, message="MSG-1", bank="NEON")
    case.state.reporters = [relative]
    await worker._use_answer(case, "HOW_IT_HAPPENED", answered(), "MSG-1")
    assert case.statement() == "ST-1"
    case.state.reporters = [relative, reporter()]
    assert (case.statement(), case.answer("HOW_IT_HAPPENED")) == (None, None)
    await worker._use_answer(case, "RECIPIENT", answered(), "MSG-1")  # the relative's late answer
    assert "RECIPIENT" not in case.state.answers
    await worker._use_answer(case, "HOW_IT_HAPPENED", {"status": "LATER"}, "MSG-9")
    assert case.answer("HOW_IT_HAPPENED").status == "LATER"  # the owner's answer replaces the relative's
    await worker._use_answer(case, "HOW_IT_HAPPENED", answered(), "MSG-9")
    assert case.statement() == "ST-1"


REPORT = {"file_kind": "POLICE_REPORT", "file_amount": 5_000, "file_transfer_ids": ["TX-1"]}


@pytest.mark.parametrize(
    ("victim", "fits"),
    [
        ({"file_victim_is_customer": "YES"}, True),
        ({"file_victim_is_customer": "UNCLEAR", "file_victim": "a person"}, True),
        ({"file_victim_is_customer": "UNCLEAR", "file_victim": "B Person"}, False),
        ({"file_victim_is_customer": "UNCLEAR"}, False),
        ({"file_victim_is_customer": "NO"}, False),
    ],
)
async def test_a_police_report_needs_a_certain_victim(case, monkeypatch, victim, fits):
    case.state.claimed_refs, case.run.city.transfers = ["TX-1"], {"TX-1": "BC-1"}
    case.run.city.accounts = {"BC-1": [("TX-1", 5_000, "NB-7")]}
    worker = working(case, monkeypatch, **REPORT, **victim)
    await worker._use_answer(case, "POLICE_REPORT", answered(files=["F-1"]), "MSG-1")
    assert case.state.police_files["F-1"]["matches"] is fits


async def test_a_report_that_does_not_fit_leaves_only_a_lead(case, monkeypatch):
    case.state.claimed_refs, case.run.city.transfers = ["TX-1"], {"TX-1": "BC-1", "TX-9": "BC-1"}
    case.run.city.accounts = {"BC-1": [("TX-1", 5_000, "NB-7"), ("TX-9", 900, "NB-8")]}
    worker = working(case, monkeypatch, **(REPORT | {"file_transfer_ids": ["TX-9"]}), file_victim_is_customer="YES")
    await worker._use_answer(case, "POLICE_REPORT", answered(files=["F-1"]), "MSG-1")
    assert (case.state.claimed_refs, case.state.leads) == (["TX-1"], ["TX-9"])
    assert [p.ref for _, p in await theft.find_thefts(case)] == ["TX-1"]


async def test_words_alone_are_never_a_police_report(case, monkeypatch):
    worker = working(case, monkeypatch, **REPORT, file_victim_is_customer="YES")
    await worker._use_answer(case, "POLICE_REPORT", answered("I filed it, for tx-1"), "MSG-1")
    assert (case.state.police_files, case.state.claimed_refs) == ({}, ["TX-1"])


def event(n, kind="MESSAGE", **more):
    return {"run_id": "R-1", "n": n, "kind": kind, "at": NOW.isoformat(), **more}


@pytest.fixture
async def engine(case, monkeypatch):
    """An engine that stores events and handles none."""

    async def start(worker):
        worker.run = await Run.load(worker.pk, case.run.city)

    async def reconcile(*_):
        pass

    monkeypatch.setattr(settings(), "city_url", "x")
    monkeypatch.setattr(RunWorker, "start", start)
    engine = Engine()
    await engine.city.close()
    engine.city = case.run.city
    engine.real_reconcile = engine._reconcile
    monkeypatch.setattr(engine, "_reconcile", reconcile)
    yield engine


async def numbers(pk):
    return [e["n"] for e in await db.rows("SELECT n FROM events WHERE run_pk = %s ORDER BY n", pk)]


async def test_events_from_before_the_end_are_read_after_it(case, engine, monkeypatch):
    for one in (event(1), event(3, "RUN_ENDED")):
        await engine._save(case.run.pk, one)
    await db.run("UPDATE events SET handled_at = now()")
    worker = await engine._worker(case.run.pk)
    await worker._on_run_ended({})
    case.run.city.events = [event(1), event(2, "CALLER_UPDATE"), event(3, "RUN_ENDED")]

    async def handle(_):
        await db.run("UPDATE events SET handled_at = now()")

    monkeypatch.setattr("app.engine.worker.asyncio.sleep", handle)
    await engine.real_reconcile(worker)
    assert await numbers(case.run.pk) == [1, 2, 3]
    assert (await db.row("SELECT complete FROM runs"))["complete"]


async def test_an_ended_run_with_missing_events_is_continued_after_a_restart(case, engine):
    await db.run("UPDATE runs SET status = 'ENDED', complete = false")
    await engine.start()
    assert list(engine.workers) == [case.run.pk]
    assert engine.workers[case.run.pk].run.ended


async def test_a_late_event_of_an_earlier_run_does_not_enter_the_new_one(case, engine):
    old = case.run.pk
    await engine.receive(event(1, "BANK_JOINED", bank="BCB", token="one"))
    joined = event(1, "BANK_JOINED", bank="BCB", token="two")
    await engine.receive(joined)
    new = (await db.row("SELECT max(id) AS id FROM runs"))["id"]
    ours = event(3, id="MSG-3")
    case.run.city.events = [joined, ours]  # the inbox of the new run
    await engine.receive(event(2, id="MSG-2"))  # never seen before, and number 2 is free in both runs
    await engine.receive(ours)
    await asyncio.gather(*engine._tasks)
    assert (await numbers(old), await numbers(new)) == ([1, 2], [1, 3])


async def test_an_ended_run_whose_id_is_used_again_reads_nothing_more(case, engine):
    await engine.receive(event(1, "BANK_JOINED", bank="BCB", token="one"))
    await db.run("UPDATE runs SET status = 'ENDED', complete = false")
    await engine.receive(event(1, "BANK_JOINED", bank="BCB", token="two"))
    assert (await db.row("SELECT complete FROM runs WHERE id = %s", case.run.pk))["complete"] is None


# What the fourth review asked for ------------------------------------------------------------------------

CLOSED = CityError(409, "CASE_CLOSED", "closed")
DOWN = CityError(503, "BANK_UNAVAILABLE", "down")


async def stored(case):
    return await db.row("SELECT status, outcome, message_to_caller AS text, closing FROM cases WHERE id = %s", case.pk)


async def close_twice(case, first, second):
    """Our first try gets `first`. By the second one we know more, and want to say something else."""
    case.run.city.closing = [first, second]
    with pytest.raises(type(first)):
        await case.close("PARTIAL", "first words", "report", "why", ["TX-1"])
    await case.close("RECOVERED", "second words", "report", "why", ["TX-1"])
    return await stored(case)


@pytest.mark.parametrize("lost", [CityUnreachable("no answer"), CityError(504, "TIMEOUT", "late")])
async def test_a_lost_answer_to_closing_never_changes_what_we_said(case, lost):
    case.run.city.cases = [{"case_id": "K-1", "closed_at": NOW.isoformat(), "outcome": "PARTIAL"}]
    assert await close_twice(case, lost, CLOSED) == {
        "status": "CLOSED",
        "outcome": "PARTIAL",
        "text": "first words",
        "closing": None,
    }
    assert case.run.city.bodies[0] == case.run.city.bodies[1]


async def test_a_refused_try_to_close_may_be_said_anew(case):
    assert (await close_twice(case, DOWN, None))["text"] == "second words"


async def test_the_plan_to_close_survives_a_restart(case):
    case.run.city.closing = [CityUnreachable("no answer"), None]
    with pytest.raises(CityUnreachable):
        await case.close("PARTIAL", "first words", "report", "why", [])
    again = CaseFile(case.run, await db.row("SELECT * FROM cases WHERE id = %s", case.pk))
    await again.close("LOST", "other words", "report", "why", [])
    assert ((await stored(case))["outcome"], (await stored(case))["text"]) == ("PARTIAL", "first words")


async def test_a_case_that_the_city_closed_is_not_called_unfinished(case):
    case.run.city.closing = [CityUnreachable("no answer")]
    with pytest.raises(CityUnreachable):
        await case.close("PARTIAL", "first words", "report", "why", [])
    case.run.city.cases = [{"case_id": "K-1", "closed_at": NOW.isoformat(), "outcome": "PARTIAL"}]
    await case.leave_unfinished()
    assert ((await stored(case))["status"], (await stored(case))["outcome"]) == ("CLOSED", "PARTIAL")


@pytest.mark.parametrize(
    ("how", "minutes_left", "refused"),
    [("UNKNOWN", 40, False), ("UNKNOWN", 11, False), ("UNKNOWN", 1, True), ("QUARREL", 40, True)],
)
@pytest.mark.parametrize("info", ["HOW_IT_HAPPENED", "TRANSACTION_ID", "PAYMENT_PROOF", "POLICE_REPORT"])
async def test_a_report_is_not_refused_while_something_is_promised(case, monkeypatch, info, how, minutes_left, refused):
    case.state.reporters[0].how = how
    case.state.answers["HOW_IT_HAPPENED"] = casefile.Answer(status="AVAILABLE")
    case.state.answers[info] = casefile.Answer(status="LATER")
    done = []

    async def thefts(_case):
        return [("BC-1", payment("TX-1", 5_000, "BC-2", incoming=False))]

    async def nothing(*_, **__):
        return None

    async def follow(*_):
        return Trace(thefts=set(), victims={"BC-1"}), {}

    async def judge(*_):
        return {"BC-2": Assessment([])}

    async def reject(*_):
        done.append(1)

    stubs = {"find_thefts": thefts, "follow": follow, "judge": judge, "_store_trail": nothing, "_reject": reject}
    for name, stub in stubs.items():
        monkeypatch.setattr(theft, name, stub)
    monkeypatch.setattr(CaseFile, "ask", nothing)
    monkeypatch.setattr(Run, "minutes_left", lambda _self: minutes_left)
    await theft.advance(case)
    assert bool(done) is refused


async def test_a_police_report_never_proves_itself(case, monkeypatch):
    """It named a payment that we did not know. Sent again, it must not fit only because it was sent before."""
    case.run.city.transfers, case.run.city.accounts = {"TX-9": "BC-1"}, {"BC-1": [("TX-9", 900, "NB-8")]}
    case.state.claimed_amount = 70_000
    read = REPORT | {"file_transfer_ids": ["TX-9"], "file_amount": 900}
    worker = working(case, monkeypatch, **read, file_victim_is_customer="YES")
    for _ in range(2):
        await worker._use_answer(case, "POLICE_REPORT", answered(files=["F-1"]), "MSG-1")
        assert case.state.police_files["F-1"]["matches"] is False
        assert (case.state.claimed_refs, case.state.leads) == ([], ["TX-9"])
    await worker._use_answer(case, "TRANSACTION_ID", answered("It was TX-9"), "MSG-1")  # the caller's own word
    await worker._use_answer(case, "POLICE_REPORT", answered(files=["F-1"]), "MSG-1")
    assert case.state.police_files["F-1"]["matches"]


@pytest.mark.parametrize("error", [CLOSED, CityError(409, "MESSAGE_IN_CASE", "other", {"case_id": "K-7"}), None])
async def test_a_report_never_joins_a_case_that_just_closed(case, error):
    if error is None:
        case.status = "CLOSED"
    case.run.city.joining = error
    desk = FrontDesk(case.run, {case.pk: case})
    assert await desk._join(case, reporter("C-5", owner=False), reading(amount=5_000), {}) is False
    assert len(case.state.reporters) == 1


async def test_an_incomplete_run_is_never_called_complete(case, engine, monkeypatch):
    waits = []

    async def quick(seconds):
        waits.append(seconds)
        if len(waits) > LAST_READS + 3:
            raise asyncio.CancelledError

    for one in (event(1), event(3, "RUN_ENDED"), event(4)):  # as many events as the last number before the end, but 2 is missing
        await engine._save(case.run.pk, one)
    case.run.city.events = [event(1), event(3, "RUN_ENDED")]
    await db.run("UPDATE events SET handled_at = now()")
    await db.run("UPDATE runs SET status = 'ENDED', complete = false")
    assert not await engine._is_complete(case.run.pk)
    monkeypatch.setattr("app.engine.worker.asyncio.sleep", quick)
    worker = RunWorker(case.run.pk, case.run.city)
    worker.run = case.run
    with pytest.raises(asyncio.CancelledError):
        await engine.real_reconcile(worker)
    assert (await db.row("SELECT complete FROM runs"))["complete"] is False
    assert waits[-1] == RECONCILE_EVERY  # it goes on, but seldom


async def test_a_failed_event_keeps_a_run_from_being_complete(case, engine):
    for one in (event(1), event(2, "RUN_ENDED")):
        await engine._save(case.run.pk, one)
    await db.run("UPDATE events SET handled_at = now()")
    assert await engine._is_complete(case.run.pk)
    await db.run("UPDATE events SET error = 'KeyError' WHERE n = 1")
    assert not await engine._is_complete(case.run.pk)


async def test_a_pending_close_comes_before_any_new_decision(case, monkeypatch):
    async def investigate(_case):
        raise AssertionError("it may be closed already")

    monkeypatch.setattr(theft, "advance", investigate)
    case.run.city.closing = [CityUnreachable("no answer"), None]
    with pytest.raises(CityUnreachable):
        await case.close("PARTIAL", "first words", "report", "why", [])
    worker = RunWorker(case.run.pk, case.run.city)
    worker.run, worker.cases = case.run, {case.pk: case}
    await worker._look(case)
    assert ((await stored(case))["status"], (await stored(case))["text"]) == ("CLOSED", "first words")


async def test_words_of_another_ending_are_not_shown_as_sent(case):
    case.run.city.cases = [{"case_id": "K-1", "closed_at": NOW.isoformat(), "outcome": "LOST"}]
    assert await close_twice(case, CityUnreachable("no answer"), CLOSED) == {
        "status": "CLOSED", "outcome": "LOST", "text": None, "closing": None}  # fmt: skip
    assert "isn't known" in case.unsure[0]


async def test_a_big_event_of_unclear_origin_is_stored_once(case, engine):
    await engine.receive(event(1, "BANK_JOINED", bank="BCB", token="one"))
    await engine.receive(event(1, "BANK_JOINED", bank="BCB", token="two"))
    case.run.city.down = True
    big = event(2, id="MSG-2", text="".join(hashlib.sha256(bytes([n])).hexdigest() for n in range(200)))
    await engine.receive(big)
    await engine.receive(big)
    for task in engine._tasks:
        task.cancel()
    assert [e["payload"] for e in await db.rows("SELECT payload FROM unplaced_events")] == [big]


async def test_an_event_of_unclear_origin_survives_a_restart(case, engine):
    old = case.run.pk
    await engine.receive(event(1, "BANK_JOINED", bank="BCB", token="one"))
    joined = event(1, "BANK_JOINED", bank="BCB", token="two")
    await engine.receive(joined)
    case.run.city.down, late = True, event(2, id="MSG-2")
    await engine.receive(late)
    await asyncio.sleep(0.1)
    for task in engine._tasks:  # we stop before it has a place
        task.cancel()
    assert [e["payload"] for e in await db.rows("SELECT payload FROM unplaced_events")] == [late]
    case.run.city.down, case.run.city.events = False, [joined]
    engine._tasks = set()
    await engine.start()
    await asyncio.gather(*engine._tasks)
    assert await numbers(old) == [1, 2]
    assert await db.rows("SELECT 1 FROM unplaced_events") == []


@pytest.mark.parametrize("wrong", [{"max_per_request": -5}, {"max_per_request": 0}, {"minutes": 0}, {"approval_above": -1}])
async def test_a_rule_with_impossible_numbers_is_read_again(case, wrong):
    bad = {"sets_freeze_rules": True, "permanent": {"cite": "D", "proofs": ["TRACE"]} | wrong}
    await db.run("INSERT INTO documents VALUES ('D', 'BCB', 'M', '2026-01-01', '2026-01-01', null, '', false, %s)", db.json(bad))
    rule = await library.rule_for(case.run.pk, "BCB", NOW.date())
    assert (rule.unread, rule.permanent) == (["D"], None)


@pytest.mark.parametrize(("starts", "valid"), [("23:30", True), ("25:00", False), ("night", False)])
def test_a_night_desk_needs_a_real_time(starts, valid):
    assert library.is_valid({"sets_freeze_rules": True, "night_desk": {"starts": starts, "ends": "06:00"}}) is valid


@pytest.mark.parametrize(("cite", "used"), [("D-11", True), ("D-12", True), ("D-1", False), ("D", False), ("XX-9", False)])
async def test_a_rule_must_cite_a_document_that_it_names(case, monkeypatch, cite, used):
    async def ask(*_):
        return DocumentRule.model_validate({"sets_freeze_rules": True, "permanent": {"cite": cite, "proofs": ["TRACE"]}})

    monkeypatch.setattr(library, "ask", ask)
    await db.run("INSERT INTO expected_documents VALUES ('D-1', 'BCB'), ('D-12', 'BCB')")
    document = {"id": "D-11", "issuer": "BCB", "title": "Manual", "body": "A freeze names D-12, or XX-9.", "issued": "2026-01-01",
                "effective": "2026-01-01", "replaces": None}  # fmt: skip
    if used:
        assert (await library._prepare(document, None, "", library.Purpose("test")))["rule"]["permanent"]["cite"] == cite
    else:
        with pytest.raises(library.UnclearRule):
            await library._prepare(document, None, "", library.Purpose("test"))


async def test_health_is_not_ready_while_a_rule_cannot_be_used(case):
    bad = {"sets_freeze_rules": True, "permanent": {"cite": "", "proofs": ["TRACE"]}}
    await db.run("INSERT INTO documents VALUES ('D', 'BCB', 'M', '2026-01-01', '2026-01-01', null, '', false, %s)", db.json(bad))
    response = Response()
    assert await main.health(response) == {"ok": False, "documents": 1, "missing": 1}
    assert response.status_code == 503


async def test_rule_changes_in_a_row_leave_one_rule_at_a_time(case, monkeypatch):
    await db.run("INSERT INTO documents VALUES ('D-1', 'BCB', 'M', '2026-01-01', '2026-01-01', null, '', false, %s)", db.json(RULE))
    for old, new in (("D-1", "D-2"), ("D-2", "D-3")):
        document = {"id": new, "issuer": "BCB", "title": "M", "issued": "2027-01-01", "effective": "2027-01-01", "replaces": old,
                    "body": "text", "attachment": None}  # fmt: skip
        await library.apply_rule_change(case.run.pk, {"withdrawn": old, "document": document, "at": NOW.isoformat()})
        rule = await library.rule_for(case.run.pk, "BCB", NOW.date())
        assert (rule.unread, rule.permanent) == ([new], None)

    monkeypatch.setattr(library, "STORE_NEW", "not sql")
    with pytest.raises(Exception):  # noqa: B017
        await library.apply_rule_change(
            case.run.pk, {"withdrawn": "D-3", "document": document | {"id": "D-4"}, "at": NOW.isoformat()}
        )
    assert (await library.rule_for(case.run.pk, "BCB", NOW.date())).unread == ["D-3"]  # both halves or none


async def test_one_broken_file_does_not_hide_the_others(case, monkeypatch):
    async def files(*_):
        return [b"good", b"broken"], ""

    async def model(_purpose, _text, _customer, _bank, pdfs):
        if b"broken" in pdfs:
            raise LlmUnavailable("broken")
        return reading(*(["TX-5"] if pdfs else []))

    monkeypatch.setattr(intake, "download_all", files)
    monkeypatch.setattr(intake, "read_message", model)
    message = {"id": "MSG-5", "bank": "BCB", "customer": {"id": "C-1", "name": "A"}, "attachments": [{}, {}], "text": "help",
               "transfer_ref": None, "at": NOW.isoformat()}  # fmt: skip
    assert (await intake.read(case.run, message)).transfer_ids == ["TX-5"]
    assert "1 of 2 attached files" in (await db.row("SELECT unsure FROM steps WHERE message_id = 'MSG-5'"))["unsure"]


async def second_case(case, customer, victim_account):
    """Another case whose money reached BC-7 too."""
    state = CaseState(reporters=[reporter(customer, accounts=[victim_account])])
    record = await db.row(
        """INSERT INTO cases (run_pk, case_id, kind, state, banks, opened_at) VALUES (%s, 'K-2', 'THEFT', %s, '{BCB}', %s)
           RETURNING *""",
        case.run.pk, db.json(state.model_dump(mode="json")), NOW,
    )  # fmt: skip
    for pk, victim, role in ((case.pk, "BC-1", "UNCLEAR"), (record["id"], victim_account, "SUSPECT")):
        await db.run("INSERT INTO case_accounts (case_pk, account_id, bank, role) VALUES (%s, %s, 'BCB', 'VICTIM')", pk, victim)
        await db.run("INSERT INTO case_accounts (case_pk, account_id, bank, role) VALUES (%s, 'BC-7', 'BCB', %s)", pk, role)
    return record["id"]


@pytest.mark.parametrize(("customer", "account", "linked"), [("C-2", "BC-3", 1), ("C-1", "BC-4", 0), ("C-3", "BC-1", 0)])
async def test_only_another_victim_links_two_cases(case, customer, account, linked):
    other = await second_case(case, customer, account)
    assert [c["id"] for c in await views._linked(case.pk, case.run.pk, None)] == [other] * linked
    assert await views._linked(case.pk, case.run.pk, "NEON") == []
    await db.run(
        """WITH again AS (INSERT INTO cases (run_pk, case_id, kind, state, opened_at)
             SELECT run_pk, 'K-3', kind, state, opened_at FROM cases WHERE id = %s RETURNING id)
           INSERT INTO case_accounts (case_pk, account_id, bank, role)
             SELECT again.id, a.account_id, 'BCB', a.role FROM again, case_accounts a WHERE a.case_pk = %s""",
        other,
        other,
    )
    assert await theft._other_cases(case, "BC-7") == linked  # a sign against the account, once for each other victim


async def test_shortened_accounts_stay_apart_on_the_map(case):
    await db.run("UPDATE cases SET banks = '{BCB,NEON}'")
    for ref, sender, receiver in (("TX-1", "BC-1", "DW-1177"), ("TX-2", "DW-1177", "DW-2277"), ("TX-3", "DW-2277", "NB-5")):
        await db.run("INSERT INTO case_flows VALUES (%s, %s, %s, %s, 'BCB', 'DOEL', 9, 9, %s)", case.pk, ref, sender, receiver, NOW)
    officer = User(id=1, email="o@example.test", name="O", role="BANK", bank="NEON", status="APPROVED")
    flows = (await views.case_detail(officer, case.pk))["flows"]
    assert flows[1]["from_account"] == flows[1]["to_account"]  # they look the same
    assert len({key for f in flows for key in (f["from_key"], f["to_key"])}) == 4
    assert "DW-1177" not in str(flows) and flows[0]["to_key"] == flows[1]["from_key"]


async def test_a_case_opens_while_the_engine_adds_an_account(case, monkeypatch):
    await db.run("INSERT INTO case_flows VALUES (%s, 'TX-1', 'BC-1', 'BC-2', 'BCB', 'BCB', 9, 9, %s)", case.pk, NOW)
    take = db.snapshot

    @asynccontextmanager
    async def busy():
        async with take() as connection:
            await connection.execute("SELECT count(*) FROM case_flows")
            await add_freeze(case)  # written after our first look
            yield connection

    monkeypatch.setattr(db, "snapshot", busy)
    admin = User(id=1, email="a@example.test", name="A", role="ADMIN", bank=None, status="APPROVED")
    seen = await views.case_detail(admin, case.pk)
    assert (len(seen["flows"]), seen["freezes"]) == (1, [])


async def test_a_correction_about_the_same_account_comes_first(case):
    await db.run("INSERT INTO users (email, name, password_hash, role, status) VALUES ('o', 'O', '', 'ADMIN', 'APPROVED')")
    other = await second_case(case, "C-2", "BC-3")
    for pk, about in ((other, "BC-7"), (case.pk, "BC-8")):  # the one about another account is newer
        await db.run(
            """INSERT INTO corrections (case_pk, account_id, bank, was_role, should_be, reason, signals, account_type, user_id, at)
               SELECT %s, %s, 'BCB', 'SUSPECT', 'INNOCENT', 'known', '["FIRST_CONTACT"]', 'PERSONAL', id, clock_timestamp()
               FROM users""",
            pk, about,
        )  # fmt: skip
    judged = Assessment([Signal("FIRST_CONTACT", 1, "")])
    account = SimpleNamespace(bank="BCB", type="PERSONAL", id="BC-7")
    later = SimpleNamespace(pk=0)
    found = await theft._correction_for(later, account, judged)
    assert (found["account_id"], found["case_id"], found["run_id"]) == ("BC-7", "K-2", "R-1")
    found = await theft._correction_for(SimpleNamespace(pk=other), account, judged)
    assert found["account_id"] == "BC-8"  # never the one that was written in this very case


async def test_rules_wait_until_every_document_of_the_bank_is_read(case):
    await db.run("INSERT INTO documents VALUES ('D', 'BCB', 'M', '2026-01-01', '2026-01-01', null, '', false, %s)", db.json(RULE))
    await db.run("INSERT INTO expected_documents VALUES ('D', 'BCB'), ('D-2', 'BCB'), ('D-3', 'NEON')")
    assert (await library.rule_for(case.run.pk, "BCB", NOW.date())).unread == ["D-2"]
    response = Response()
    assert await main.health(response) == {"ok": False, "documents": 1, "missing": 2}
    assert response.status_code == 503
    await db.run("DELETE FROM expected_documents WHERE id <> 'D'")
    assert (await library.rule_for(case.run.pk, "BCB", NOW.date())).unread == []
    assert (await main.health(response))["ok"]


async def test_everyone_who_got_a_final_answer_is_shown_with_it(case):
    case.state.reporters = [reporter("C-5", owner=False, message="MSG-1", bank="NEON"), reporter()]
    for number, bank in (("MSG-1", "NEON"), ("MSG-9", "BCB")):
        await db.run(
            """INSERT INTO messages (run_pk, id, bank, customer_id, payload, case_pk, at)
               VALUES (%s, %s, %s, 'C', '{"text": "", "customer": {"name": "N"}, "attachments": []}', %s, %s)""",
            case.run.pk, number, bank, case.pk, NOW,
        )  # fmt: skip
    await case.save()
    await casefile.tell(case.run, "ACTION", "Replied to the caller", "the result", case_pk=case.pk, message_id="MSG-9",
                        detail={"final": True})  # fmt: skip
    await db.run("UPDATE cases SET status = 'CLOSED', closed_at = %s, message_to_caller = 'neutral'", NOW)
    admin = User(id=1, email="a@example.test", name="A", role="ADMIN", bank=None, status="APPROVED")
    answers = (await views.case_detail(admin, case.pk))["final_answers"]
    assert {(a["message_id"], a["owner"], a["way"], a["text"]) for a in answers} == {
        ("MSG-1", False, "CLOSED_CASE", "neutral"), ("MSG-9", True, "DIRECT_REPLY", "the result")}  # fmt: skip


# What the fifth review asked for --------------------------------------------------------------------------


@pytest.fixture
def broken_steps(monkeypatch):
    """The database refuses the last write of a case, as often as `left` says."""
    fault, make = SimpleNamespace(left=1), casefile._step

    def step(run, kind, *args, **more):
        query, values = make(run, kind, *args, **more)
        if kind in ("CLOSE", "ERROR") and fault.left:
            fault.left -= 1
            return "INSERT INTO nowhere VALUES (1)", ()
        return query, values

    monkeypatch.setattr(casefile, "_step", step)
    return fault


async def steps(kind):
    return [s["title"] for s in await db.rows("SELECT title FROM steps WHERE kind = %s ORDER BY id", kind)]


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("outcome", ["PARTIAL", "LOST"])
async def test_a_close_that_we_failed_to_store_is_stored_later_and_once(case, broken_steps, restart, outcome):
    case.run.city.closing = [None, CLOSED, CLOSED]
    with pytest.raises(psycopg.Error):
        await case.close("PARTIAL", "first words", "report", "why", ["TX-1"])
    assert (case.status, (await stored(case))["status"]) == ("OPEN", "OPEN")  # neither memory nor record claims it
    assert case.closing and (await stored(case))["closing"]
    if restart:
        case = CaseFile(case.run, await db.row("SELECT * FROM cases WHERE id = %s", case.pk))
    await case.close("RECOVERED", "other words", "report", "why", [])  # the city doesn't show yet how it was closed
    assert (case.status, (await stored(case))["status"]) == ("OPEN", "OPEN")
    case.run.city.cases = [{"case_id": "K-1", "closed_at": NOW.isoformat(), "outcome": outcome}]
    await case.close_again()
    bodies = case.run.city.bodies
    assert len(bodies) == 3 and bodies[0] == bodies[1] == bodies[2]
    text = "first words" if outcome == "PARTIAL" else None
    assert await stored(case) == {"status": "CLOSED", "outcome": outcome, "text": text, "closing": None}
    assert await steps("CLOSE") == [f"Closed: {outcome.lower()}"]


async def test_a_case_is_called_unfinished_only_when_that_is_stored(case, broken_steps):
    with pytest.raises(psycopg.Error):
        await case.leave_unfinished()
    assert (case.status, (await stored(case))["status"]) == ("OPEN", "OPEN")
    await case.leave_unfinished()
    assert (case.status, (await stored(case))["status"], len(await steps("ERROR"))) == ("UNFINISHED", "UNFINISHED", 1)


@pytest.mark.parametrize("second", [DOWN, CityError(500, "INTERNAL", "oops"), CityError(429, "TOO_FAST", "slow down")])
async def test_a_plan_that_may_have_worked_is_never_dropped(case, second):
    case.run.city.closing = [CityError(500, "INTERNAL", "oops"), second]
    case.run.city.cases = [{"case_id": "K-1", "closed_at": NOW.isoformat(), "outcome": "PARTIAL"}]
    for _ in range(2):
        with pytest.raises(CityError):
            await case.close("PARTIAL", "first words", "report", "why", [])
    assert (await stored(case))["closing"]["body"]["message_to_caller"] == "first words"


async def test_the_owners_last_reply_is_sent_once(case, monkeypatch):
    sent = []

    async def reply(_run, message_id, text):
        sent.append((message_id, text))

    case.run.city.reply = reply
    await db.run(
        "INSERT INTO messages (run_pk, id, bank, customer_id, at, payload) VALUES (%s, 'MSG-2', 'BCB', 'C-1', %s, '{}')",
        case.run.pk,
        NOW,
    )
    case.run.city.closing = [CityUnreachable("no answer"), None]
    with pytest.raises(CityUnreachable):
        await case.close("PARTIAL", "neutral", "report", "why", [], ["MSG-2", "last words"])
    await case.close_again()
    assert sent == [("MSG-2", "last words")]


async def unclear(engine, case, generations=2):
    """Some runs called R-1, the newest with a known inbox. Returns them from old to new, and that inbox."""
    for n in range(generations):
        joined = event(1, "BANK_JOINED", bank="BCB", token=f"token {n}")
        await engine.receive(joined)
    case.run.city.events = [joined]
    return [r["id"] for r in await db.rows("SELECT id FROM runs ORDER BY id")], case.run.city.events


async def reasons():
    return [u["reason"] for u in await db.rows("SELECT reason FROM unplaced_events ORDER BY received_at")]


async def test_many_copies_of_an_unclear_event_are_one_row_and_one_task(case, engine):
    await unclear(engine, case)
    case.run.city.down = True
    for _ in range(20):
        await engine.receive(event(2, id="MSG-2"))
    await asyncio.sleep(0.2)
    assert (len(engine._tasks), len(await reasons())) == (1, 1)
    assert "could not be read" in (await reasons())[0]  # the admin sees why it waits
    await engine.receive(event(3, id="MSG-3"))
    assert len(engine._tasks) == 1
    engine._sorter.cancel()


async def test_a_moment_without_a_database_does_not_strand_an_event(case, engine, monkeypatch):
    runs, _ = await unclear(engine, case)
    place, calls = engine._place, []

    async def flaky(one):
        calls.append(one)
        if len(calls) == 1:
            raise psycopg.OperationalError("the connection is gone")
        return await place(one)

    monkeypatch.setattr(engine, "_place", flaky)
    await engine.receive(event(2, id="MSG-2"))
    await asyncio.wait_for(engine._sorter, 5)
    assert (await numbers(runs[0]), await reasons()) == ([1, 2], [])


async def test_an_event_that_cannot_be_dealt_with_holds_up_no_other(case, engine):
    runs, _ = await unclear(engine, case)
    query = "INSERT INTO unplaced_events (city_url, payload, received_at) VALUES ('x', %s, '2020-01-01')"
    await db.run(query, db.json({"n": 1, "run_id": "R-404"}))
    await engine.receive(event(2, id="MSG-2"))
    await asyncio.sleep(0.3)
    engine._sorter.cancel()
    assert (await numbers(runs[0]), len(await reasons())) == ([1, 2], 1)


async def test_with_three_runs_of_one_name_nothing_is_guessed(case, engine):
    runs, _ = await unclear(engine, case, 3)
    await engine._save(runs[1], event(2, id="MSG-X"))
    await db.run(
        """INSERT INTO actions (key, run_pk, case_pk, type, request, action_id) VALUES ('k', %s, %s, 'SEND_CODE', '{}', 'A-5')""",
        runs[0], case.pk,
    )  # fmt: skip
    both, known = event(3, id="MSG-3"), event(4, "ACTION_RESULT", action_id="A-5")
    await engine.receive(both)  # the first two runs could have sent it
    await engine.receive(known)  # only the first one knows this action
    await asyncio.sleep(0.3)
    assert [await numbers(pk) for pk in runs] == [[1, 4], [1, 2], [1]]
    assert await reasons() == ["2 of the earlier runs called R-1 could have sent it"]
    engine._sorter.cancel()


async def test_an_event_must_fit_in_time_between_its_neighbours(case, engine):
    runs, _ = await unclear(engine, case, 3)
    late = {"at": (NOW + timedelta(minutes=9)).isoformat()}
    await engine._save(runs[0], event(4, id="MSG-4") | late)
    await engine._save(runs[1], event(4, id="MSG-5"))  # at the start of the night, so its number 3 was not later
    await engine.receive(event(3, id="MSG-3") | {"at": (NOW + timedelta(minutes=5)).isoformat()})
    await asyncio.wait_for(engine._sorter, 5)
    assert [await numbers(pk) for pk in runs] == [[1, 3, 4], [1, 4], [1]]


async def test_an_event_waits_when_our_database_is_away_and_is_then_used_once(case, monkeypatch):
    worker, used = RunWorker(case.run.pk, case.run.city), []
    worker.run = case.run
    await db.run("INSERT INTO events (run_pk, n, kind, at, payload) VALUES (%s, 1, 'MESSAGE', %s, '{}')", case.run.pk, NOW)

    async def on_message(_):
        if not used:
            used.append("failed")
            raise psycopg.OperationalError("the connection is gone")
        used.append("worked")

    monkeypatch.setattr(worker, "_on_message", on_message)
    for waiting in (True, False):
        worker._busy.add(1)
        await worker._handle({"n": 1, "kind": "MESSAGE", "payload": {}})
        row = await db.row("SELECT handled_at, error FROM events")
        assert ((row["handled_at"] is None), row["error"], worker._busy) == (waiting, None, set())
    assert used == ["failed", "worked"]


async def test_what_comes_after_the_end_is_kept_with_the_reason(case, monkeypatch):
    worker = working(case, monkeypatch)
    worker.cases = {case.pk: case}
    await db.run(
        """INSERT INTO messages (run_pk, id, bank, customer_id, at, payload, case_pk)
           VALUES (%s, 'MSG-1', 'BCB', 'C-1', %s, '{}', %s)""",
        case.run.pk, NOW, case.pk,
    )  # fmt: skip
    case.status = "CLOSED"
    await worker._on_caller_update({"message_id": "MSG-1", "info": "PAYMENT_PROOF", **answered("here")})
    assert "Payment proof came too late" in await steps("DECISION")
    assert case.state.answers["PAYMENT_PROOF"].status == "AVAILABLE"


async def rules_change_now(case, new="D-2"):
    document = {"id": new, "issuer": "BCB", "title": "M", "issued": "2027-01-01", "effective": "2027-01-01", "replaces": "D-1",
                "body": "text", "attachment": None}  # fmt: skip
    await library.apply_rule_change(case.run.pk, {"withdrawn": "D-1", "document": document, "at": NOW.isoformat()})
    case.run.forget_rules()
    return document


async def old_rule(case):
    rule = {"sets_freeze_rules": True, "permanent": {"cite": "D-1", "proofs": ["TRACE"]}}
    await db.run("INSERT INTO documents VALUES ('D-1', 'BCB', 'M', '2026-01-01', '2026-01-01', null, '', false, %s)", db.json(rule))
    return await case.run.rule("BCB")


async def test_nothing_is_sent_by_a_rule_that_changed_since(case):
    rule = await old_rule(case)
    request = {"type": "REQUEST_FREEZE", "account_id": "BC-2", "amount": 5_000, "basis": "D-1", "evidence": ["BC-2"]}
    assert await case.act(request, "Freeze", "why", rule=rule)
    await rules_change_now(case)
    assert await case.act(request, "Freeze", "why", rule=rule) is False
    assert len(case.run.city.sent) == len(await case.actions("REQUEST_FREEZE")) == 1


async def test_a_rule_read_while_it_changes_is_not_remembered(case, monkeypatch):
    await old_rule(case)
    case.run.forget_rules()
    read = library.rule_for

    async def slow(*args):
        found = await read(*args)
        if not changed:
            changed.append(1)
            await rules_change_now(case)
        return found

    changed = []
    monkeypatch.setattr("app.engine.run.rule_for", slow)
    assert (await case.run.rule("BCB")).unread == ["D-2"]


async def test_a_rule_change_during_the_release_check_is_waited_for(case, monkeypatch):
    await old_rule(case)
    held = {"freeze_id": "FZ-1", "status": "ACTIVE", "amount": 5_000, "basis": "D-1"}
    account = SimpleNamespace(id="BC-2", bank="BCB", freezes=[held])
    case.state.answers["SOURCE_OF_MONEY"] = casefile.Answer(status="AVAILABLE", evidence_id="E-1", text="my salary")

    async def nothing(*_, **__):
        return None

    async def found(*_, **__):
        return account

    async def yes(*_):
        return True

    async def which(*_):
        return held, payment("TX-1", 5_000, "NB-1")

    async def weigh(*_):
        await rules_change_now(case)
        return True, "a habit"

    stubs = {"_account_in_question": found, "_identity": yes, "_find_freeze": which, "_weigh": weigh}
    for name, stub in stubs.items():
        monkeypatch.setattr(release, name, stub)
    monkeypatch.setattr(CaseFile, "ask", nothing)
    monkeypatch.setattr(Run, "account", found)
    await release.advance(case)
    assert case.run.city.sent == [] and case.status == "OPEN"


async def test_a_repeated_rule_change_keeps_what_was_read(case):
    await old_rule(case)
    document = await rules_change_now(case)
    read = {"sets_freeze_rules": True, "permanent": {"cite": "D-2", "proofs": ["TRACE"]}}
    await library._store_change(case.run.pk, library._unread(document) | {"rule": read, "unread": False}, NOW.isoformat())
    await rules_change_now(case)  # the same event again
    rule = await case.run.rule("BCB")
    assert (rule.permanent.cite, rule.unread) == ("D-2", [])


async def test_rule_changes_out_of_order_end_with_the_last_one(case):
    await old_rule(case)
    for old, new in (("D-2", "D-3"), ("D-1", "D-2")):
        document = {"id": new, "issuer": "BCB", "title": "M", "issued": "2027-01-01", "effective": "2027-01-01", "replaces": old,
                    "body": "text", "attachment": None}  # fmt: skip
        await library.apply_rule_change(case.run.pk, {"withdrawn": old, "document": document, "at": NOW.isoformat()})
    assert (await library.rule_for(case.run.pk, "BCB", NOW.date())).unread == ["D-3"]


async def test_a_rule_cites_only_its_own_bank_the_city_and_its_own_run(case):
    await db.run("INSERT INTO expected_documents VALUES ('D-5', 'NEON'), ('D-6', 'CITY'), ('D-7', 'BCB')")
    await rules_change_now(case, "D-8")
    other = await db.row("INSERT INTO runs (city_url, run_id, fingerprint) VALUES ('x', 'R-2', 'g') RETURNING id")
    text = "See D-5, D-6, D-7 and D-8."
    for run, known in ((case.run.pk, {"D-6", "D-7", "D-8"}), (other["id"], {"D-6", "D-7"}), (None, {"D-6", "D-7"})):
        assert await library._named_documents(text, "BCB", library.Purpose("test", run)) == known


def trail(*ways):
    found = Trace(thefts={"TX-0"}, victims={"BC-1"})
    for n, (source, target) in enumerate(ways):
        found.receive(Flow(f"TX-{target}", source, target, 5_000, 5_000, NOW + timedelta(minutes=n)))
    return found


async def test_a_reader_sees_a_whole_old_trail_or_a_whole_new_one(case):
    old, new = trail(("BC-1", "BC-2"), ("BC-2", "BC-3")), trail(("BC-1", "BC-4"), ("BC-4", "BC-5"), ("BC-5", "BC-6"))
    whole = [{"BC-1", "BC-2", "BC-3"}, {"BC-1", "BC-4", "BC-5", "BC-6"}]
    await theft._store_trail(case, old, {}, {})
    seen, writing = [], True

    async def read():
        while writing:
            found = await views._trail(case.pk, None)
            ends = {f[end] for f in found["flows"] for end in ("from_account", "to_account")}
            seen.append({a["account_id"] for a in found["accounts"]})
            assert ends == seen[-1]

    reader = asyncio.create_task(read())
    for n in range(40):
        await theft._store_trail(case, new if n % 2 == 0 else old, {}, {})
    writing = False
    await reader
    assert all(s in whole for s in seen) and len(seen) > 5


# The optional tasks, through the same addresses that the panels use ----------------------------------------


async def sign_in(name, bank="BCB", status="APPROVED"):
    user = await db.row(
        "INSERT INTO users (email, name, role, bank, password_hash, status) VALUES (%s, %s, 'BANK', %s, 'x', %s) RETURNING id",
        f"{name}@example.test", name, bank, status,
    )  # fmt: skip
    await db.run(
        "INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (%s, %s, now() + interval '1 hour')",
        auth._hash_token(name),
        user["id"],
    )
    return httpx.AsyncClient(transport=httpx.ASGITransport(main.app), base_url="http://test", cookies={"golden_hour_session": name})


async def test_linked_cases_are_shown_to_the_banks_that_take_part_only(case):
    other = await second_case(case, "C-2", "BC-9")
    ours, foreign, suspended = await sign_in("ours"), await sign_in("foreign", "SKY"), await sign_in("out", status="SUSPENDED")
    seen = (await ours.get(f"/api/bank/cases/{case.pk}")).json()
    assert [link["id"] for link in seen["linked"]] == [other]
    assert (await foreign.get(f"/api/bank/cases/{case.pk}")).status_code == 404
    assert (await suspended.get(f"/api/bank/cases/{case.pk}")).status_code == 403


async def test_an_officers_correction_changes_later_cases_and_says_so(case):
    signals = [{"name": n, "points": 2, "why": n} for n in ("FIRST_CONTACT", "UNUSUAL_AMOUNT")]
    later = await second_case(case, "C-2", "BC-9")
    await db.run(
        """UPDATE case_accounts SET account_type = 'PERSONAL', role = 'SUSPECT', score = 6, signals = %s
           WHERE case_pk = %s AND account_id = 'BC-7'""",
        db.json(signals), case.pk,
    )  # fmt: skip
    form, address = (
        {"account_id": "BC-7", "should_be": "INNOCENT", "reason": "A family shop"},
        f"/api/bank/cases/{case.pk}/corrections",
    )
    assert (await (await sign_in("foreign", "SKY")).post(address, json=form)).status_code == 404
    assert (await (await sign_in("out", status="SUSPENDED")).post(address, json=form)).status_code == 403
    ours = await sign_in("ours")
    assert (await ours.post(address, json=form)).status_code == 201
    source = next(a for a in (await ours.get(f"/api/bank/cases/{case.pk}")).json()["accounts"] if a["account_id"] == "BC-7")
    assert (source["role"], source["score"], source["corrected_to"]) == ("SUSPECT", 6, "INNOCENT")  # the result stays

    later = CaseFile(case.run, await db.row("SELECT * FROM cases WHERE id = %s", later))
    judged = Assessment([Signal(s["name"], 3, s["why"]) for s in signals])
    account = SimpleNamespace(bank="BCB", type="PERSONAL", id="BC-7")
    correction = await theft._correction_for(later, account, judged)
    before = judged.score, judged.role
    judged.signals.append(Signal("OFFICER_CORRECTION", -5, "corrected"))
    await theft._tell_correction(later, account, correction, before, judged)
    told = (await db.row("SELECT reason FROM steps WHERE title = %s", "Used an officer's correction for BC-7"))["reason"]
    assert "from K-1 in R-1" in told and "Score 6 became 1" in told and "suspect became innocent" in told


async def test_an_event_without_a_run_is_shown_to_the_admin(case, engine):
    await unclear(engine, case)
    case.run.city.down = True
    await engine.receive(event(2, id="MSG-2"))
    await asyncio.sleep(0.1)
    engine._sorter.cancel()
    found = await routes.failures(None)
    assert [(f["title"], f["run_id"]) for f in found] == [("Event 2 (MESSAGE) has no certain run", "R-1")]
    assert "could not be read" in found[0]["reason"]


async def test_the_schema_upgrades_a_reviewed_database_with_rows(case):
    await db.run("INSERT INTO unplaced_events (city_url, payload) VALUES ('x', %s)", db.json(event(9)))
    await db.run("ALTER TABLE unplaced_events DROP COLUMN reason")  # as it was in the reviewed version
    await case._plan_closing({"body": {"outcome": "LOST"}, "reason": "", "sent": True})
    await db.close_pool()
    await db.open_pool()
    assert await reasons() == [None]
    assert (await stored(case))["closing"]["body"] == {"outcome": "LOST"}
