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

    def __init__(self, holder, proofs=(), owner=True, minutes_left=30):
        accounts = [holder.id] if owner else []
        reporter = Reporter(message_id="M", customer_id="C", name="N", bank="NEON", accounts=accounts, owner=True,
                            language="English", summary="")  # fmt: skip
        self.state = CaseState(reporters=[reporter], claimed_accounts=[holder.id])
        self.done, self.unsure, self.outcome, self.banks, self.pk = [], [], None, set(), 1
        self.caller = reporter
        self.statement_given = True

        async def find(account_id, max_age=1):
            return holder if account_id == holder.id else None

        async def rule(_):
            return BankRule(bank="NEON", release_proofs=list(proofs), release_cite="DOC")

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

    async def close(self, outcome, *_):
        self.outcome = outcome

    async def _nothing(self, *_, **__):
        pass

    settle_unclear = tell = tell_once = ask = _nothing


FREEZE = {"freeze_id": "FZ-1", "amount": 8_000, "status": "ACTIVE", "basis": "DOC", "account_id": "NB-1000"}


def salaried(**changes):
    pays = [payment(f"TX-{i}", 8_000, "NB-7", minutes_ago=i * 43_200 + 10) for i in range(4)]
    return account(payments=pays, freezes=[FREEZE], **changes)


@pytest.fixture
def checked(monkeypatch):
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


def test_a_statement_about_another_payment_proves_nothing():
    two = account(payments=[payment("TX-1", 8_000, "NB-7"), payment("TX-2", 8_000, "NB-8", minutes_ago=5)])
    case = FakeCase(two)
    assert _frozen_payment(case, two, FREEZE) is None
    case.state.claimed_refs = ["TX-1"]
    assert _frozen_payment(case, two, FREEZE).ref == "TX-1"
    small = account(payments=[payment("TX-3", 500, "NB-7")])
    case.state.claimed_refs = ["TX-3"]
    assert _frozen_payment(case, small, FREEZE) is None


def test_a_police_report_must_name_the_payments_that_add_up_to_its_amount():
    stolen = {"TX-1": 30_000, "TX-2": 30_000}
    assert report_matches(60_000, {"TX-1", "TX-2"}, stolen)
    assert report_matches(30_000, {"TX-2"}, stolen)
    assert not report_matches(30_000, {"TX-1", "TX-2"}, stolen)
    assert not report_matches(60_000, {"TX-1"}, stolen)
    assert not report_matches(60_000, set(), stolen)
    assert not report_matches(30_000, {"TX-1", "TX-9"}, stolen)
