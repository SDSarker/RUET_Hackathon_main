from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.engine import release
from app.engine.casefile import CaseState, Reporter
from app.engine.release import _frozen_payment, _identity
from app.engine.worker import report_matches
from app.llm.gemini import LlmUnavailable
from app.llm.reading import StatementCheck
from app.rules.model import BankRule
from tests.builders import NOW, account, payment


class FakeCase:
    """A release case without a database: it only collects what was done."""

    def __init__(self, holder, proofs=(), owner=True, minutes_left=30, unread=()):
        accounts = [holder.id] if owner else []
        reporter = Reporter(message_id="M", customer_id="C", name="N", bank="NEON", accounts=accounts, owner=True,
                            language="English", summary="")  # fmt: skip
        self.state = CaseState(reporters=[reporter], claimed_accounts=[holder.id])
        self.done, self.unsure, self.outcome, self.banks, self.pk = [], [], None, set(), 1
        self.caller = reporter
        self.statement_given, self.message, self.asked = True, None, []

        async def find(account_id, max_age=1):
            return holder if account_id == holder.id else None

        async def rule(_):
            return BankRule(bank="NEON", release_proofs=list(proofs), release_cite="DOC", unread=list(unread))

        self.run = SimpleNamespace(pk=1, connected={"NEON"}, now=lambda: NOW, minutes_left=lambda: minutes_left,
                                   account=find, rule=rule)  # fmt: skip

    def answer(self, info):
        return SimpleNamespace(status="AVAILABLE", text="salary", evidence_id="ST-1", reading={}) if self.statement_given else None

    def doubt(self, text):
        self.unsure.append(text)

    def statement(self):
        return "ST-1"

    async def actions(self, *_):
        return []

    async def act(self, request, *_, **__):
        self.done.append(request)

    async def close(self, outcome, message, *_):
        self.outcome, self.message = outcome, message

    async def ask(self, info, *_):
        self.asked.append(info)

    async def _nothing(self, *_, **__):
        pass

    settle_unclear = tell = tell_once = _nothing


FREEZE = {"freeze_id": "FZ-1", "amount": 8_000, "status": "ACTIVE", "basis": "DOC", "account_id": "NB-1000"}


def salaried(**changes):
    pays = [payment(f"TX-{i}", 8_000, "NB-7", minutes_ago=i * 43_200 + 10) for i in range(4)]
    return account(payments=pays, freezes=[FREEZE], **changes)


@pytest.fixture
def no_requests(monkeypatch):
    """The freeze is from an earlier shift: no request of ours made it."""

    async def none(*_):
        return None

    monkeypatch.setattr(release.db, "row", none)


@pytest.fixture
def checked(monkeypatch, no_requests):
    """The language model finds that the statement fits."""

    async def fits(*_):
        return StatementCheck(payer_matches="YES", story_fits="YES", why="It fits")

    async def write(_purpose, _language, _facts, fallback):
        return fallback

    monkeypatch.setattr(release, "check_statement", fits)
    monkeypatch.setattr(release, "write_to_caller", write)


async def test_a_release_with_every_proof_is_asked_for_with_that_proof(checked):
    case = FakeCase(salaried(), ["ACCOUNT_CHECK", "STATEMENT"])
    await release.advance(case)
    assert case.done[0]["type"] == "RELEASE_FREEZE"
    assert set(case.done[0]["evidence"]) == {"NB-1000", "TX-0", "ST-1"}


async def test_money_stays_frozen_when_the_bank_wants_a_proof_we_lack(checked):
    case = FakeCase(salaried(), ["POLICE_REPORT"])
    await release.advance(case)
    assert (case.done, case.outcome) == ([], "RELEASE_REFUSED")


async def test_no_language_model_means_no_release(checked, monkeypatch):
    async def down(*_):
        raise LlmUnavailable("down")

    monkeypatch.setattr(release, "check_statement", down)
    case = FakeCase(salaried())
    with pytest.raises(LlmUnavailable):  # the worker looks again in a minute
        await release.advance(case)
    assert (case.done, case.outcome) == ([], None)
    late = FakeCase(salaried(), minutes_left=1)
    await release.advance(late)
    assert (late.done, late.outcome) == ([], "RELEASE_REFUSED")


async def test_a_code_proves_nothing_after_a_new_sim(checked):
    case = FakeCase(salaried(sim_changed=NOW - timedelta(hours=5)), owner=False)
    assert not await _identity(case, await case.run.account("NB-1000"))
    assert case.done == []  # no code is sent either


async def frozen_payment(case, holder, amount=8_000):
    found = await _frozen_payment(case, holder, FREEZE | {"amount": amount})
    return found and found.ref


async def test_a_freeze_is_tied_to_one_payment_or_to_none(no_requests):
    two = account(payments=[payment("TX-1", 8_000, "NB-7"), payment("TX-2", 8_000, "NB-8", minutes_ago=5)])
    case = FakeCase(two)
    case.state.claimed_refs = ["TX-1"]  # the caller's word can't choose between two that fit equally well
    assert await frozen_payment(case, two) is None
    assert await frozen_payment(case, account(payments=[payment("TX-3", 500, "NB-7")])) is None


async def test_two_equal_payments_of_one_sender_are_two_payments(no_requests):
    holder = account(payments=[payment("TX-1", 8_000, "NB-7", minutes_ago=60), payment("TX-2", 8_000, "NB-7")])
    case = FakeCase(holder)
    case.state.claimed_refs = ["TX-1"]
    assert await frozen_payment(case, holder) is None


async def test_our_own_freeze_of_several_payments_is_tied_to_none(monkeypatch):
    async def ours(*_):
        return {"evidence": ["TX-1", "TX-2", "NB-1000"]}

    monkeypatch.setattr(release.db, "row", ours)
    holder = account(payments=[payment("TX-1", 3_000, "NB-7"), payment("TX-2", 5_000, "NB-8")])
    case = FakeCase(holder)
    case.state.claimed_refs = ["TX-1"]
    assert await frozen_payment(case, holder) is None


async def test_an_old_payment_of_the_same_size_is_not_taken_for_a_partly_frozen_one(no_requests):
    old = payment("TX-1", 8_000, "NB-7", minutes_ago=60 * 24 * 30)
    holder = account(payments=[old, payment("TX-2", 20_000, "NB-8")])
    case = FakeCase(holder)
    case.state.claimed_refs = ["TX-1"]
    assert await frozen_payment(case, holder) == "TX-2"


async def test_our_own_freeze_knows_its_payment(monkeypatch):
    async def ours(*_):
        return {"evidence": ["TX-2", "NB-1000"]}

    monkeypatch.setattr(release.db, "row", ours)
    holder = account(payments=[payment("TX-1", 8_000, "NB-7"), payment("TX-2", 20_000, "NB-8")])
    case = FakeCase(holder)
    case.state.claimed_refs = ["TX-1"]
    assert await frozen_payment(case, holder) == "TX-2"


async def test_two_freezes_need_an_answer_that_fits_one(checked):
    holder = salaried()
    holder.freezes = [FREEZE, FREEZE | {"freeze_id": "FZ-2"}]
    case = FakeCase(holder)
    await release.advance(case)
    assert (case.done, case.outcome) == ([], "RELEASE_REFUSED")


async def test_a_stranger_hears_the_same_whether_the_account_is_frozen_or_not(checked):
    heard = []
    for freezes in ([FREEZE], []):
        holder = salaried(sim_changed=NOW)
        holder.freezes = freezes
        case = FakeCase(holder, owner=False)
        await release.advance(case)
        heard.append((case.outcome, case.message, case.asked))
    assert heard[0] == heard[1]
    assert "frozen" not in heard[0][1]


async def test_an_unread_rule_holds_back_a_release(checked):
    case = FakeCase(salaried(), unread=["NEW-DOC"])
    await release.advance(case)
    assert (case.done, case.outcome) == ([], None)


def test_a_police_report_must_name_the_payments_that_add_up_to_its_amount():
    stolen = {"TX-1": 30_000, "TX-2": 30_000}
    assert report_matches(60_000, {"TX-1", "TX-2"}, stolen)
    assert report_matches(30_000, {"TX-2"}, stolen)
    assert not report_matches(30_000, {"TX-1", "TX-2"}, stolen)
    assert not report_matches(60_000, {"TX-1"}, stolen)
    assert not report_matches(60_000, set(), stolen)
    assert not report_matches(30_000, {"TX-1", "TX-9"}, stolen)
