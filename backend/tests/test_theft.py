"""Who may be frozen when a story is strange. All people, accounts and payments are made up."""

from types import SimpleNamespace

import pytest

from app.engine import theft
from app.engine.casefile import Answer, CaseState, Reporter
from app.engine.trace import Trace, outgoing_flows, theft_flow
from app.rules.model import BankRule
from tests.builders import NOW, account, payment


class Case:
    """As much of a case as the decisions need, without a database."""

    def __init__(self, accounts, owner=True, **state):
        reporter = Reporter(message_id="MSG-1", customer_id="C-1", name="Asha Roy", bank="BCB", accounts=["BC-1", "DW-1"],
                            owner=owner, language="English", summary="")  # fmt: skip
        self.pk, self.banks, self.unsure, self.told, self.asked = 1, set(), [], [], []
        self.state = CaseState(reporters=[reporter], **state)
        self.caller, self.accounts = reporter, accounts
        self.run = SimpleNamespace(pk=1, run_id="R-1", now=lambda: NOW, account=self._account, rule=self._rule,
                                   city=SimpleNamespace(transfer=self._transfer))  # fmt: skip

    async def _account(self, account_id, max_age=0):
        return self.accounts.get(account_id)

    async def _rule(self, bank):
        return BankRule(bank=bank)

    async def _transfer(self, _run, ref):
        return {"from_account": "BC-1"}

    async def tell_once(self, _note, _kind, title, reason="", **_):
        self.told.append(f"{title}. {reason}")

    async def ask(self, info, _why):
        self.asked.append(info)

    def doubt(self, text):
        self.unsure.append(text)

    def answer(self, info):
        return self.state.answers.get(info)


@pytest.fixture
def judge(monkeypatch):
    """Judge every account on a trail. `correction` is what an officer said before."""

    async def run(case, trace, accounts, correction=None):
        async def none(*_):
            return 0

        async def corrected(*_):
            return correction

        monkeypatch.setattr(theft, "_other_cases", none)
        monkeypatch.setattr(theft, "_tell_judgement", none)
        monkeypatch.setattr(theft, "_correction_for", corrected)
        return await theft.judge(case, trace, accounts)

    return run


def stolen(target, amount=40_000):
    """Asha's payment to `target`, and the trace that starts with it."""
    out = payment("TX-1", amount, target, minutes_ago=10, incoming=False)
    trace = Trace(thefts={"TX-1"}, victims={"BC-1"})
    trace.receive(theft_flow("BC-1", out))
    return trace


def mule(account_id, amount=40_000):
    return account(account_id, [payment("TX-1", amount, "BC-1")])


async def test_the_victims_own_account_is_never_a_suspect(judge):
    own = mule("DW-1")
    judged = await judge(Case({}), stolen("DW-1"), {"DW-1": own})
    assert judged["DW-1"].role == "INNOCENT"
    assert (await judge(Case({}), stolen("NB-1"), {"NB-1": mule("NB-1")}))["NB-1"].role == "SUSPECT"


async def test_a_theft_through_the_victims_own_account_is_not_refused(judge):
    case = Case({})
    judged = await judge(case, stolen("DW-1"), {"DW-1": mule("DW-1")})
    first = payment("TX-1", 40_000, "DW-1", incoming=False)
    assert theft.not_a_theft(case, [("BC-1", first)], judged) is None


@pytest.mark.parametrize(("about", "role"), [("NB-1", "INNOCENT"), ("NB-7", "UNCLEAR")])
async def test_a_correction_counts_fully_only_for_its_own_account(judge, about, role):
    correction = {"id": 1, "account_id": about, "should_be": "INNOCENT", "reason": "I know them",
                  "case_pk": 7, "case_id": "K-7", "run_id": "R-7", "at": NOW}  # fmt: skip
    assert (await judge(Case({}), stolen("NB-1"), {"NB-1": mule("NB-1")}, correction))["NB-1"].role == role


async def test_a_clear_theft_is_still_frozen_after_a_correction_of_another_account(judge):
    correction = {"id": 1, "account_id": "NB-7", "should_be": "INNOCENT", "reason": "I know them",
                  "case_pk": 7, "case_id": "K-7", "run_id": "R-7", "at": NOW}  # fmt: skip
    case = Case({}, answers={"HOW_IT_HAPPENED": Answer(status="AVAILABLE", reading={"how": "TRICKED"})})
    assert (await judge(case, stolen("NB-1"), {"NB-1": mule("NB-1")}, correction))["NB-1"].role == "SUSPECT"
    used = next(t for t in case.told if "officer's correction" in t)  # also when the decision stays the same
    assert "Correction 1 from K-7 in R-7: I know them. Score 6 became 5, and the decision stays the same" in used


@pytest.mark.parametrize(("parts", "role"), [(2, "UNCLEAR"), (4, "SUSPECT")])
async def test_money_that_is_cut_into_parts_makes_their_receivers_suspect(judge, parts, role):
    each = 5_000
    trace = stolen("NB-1", each * parts)
    cuts = [payment(f"TX-2{i}", each, f"DW-2{i}", minutes_ago=8 - i, incoming=False) for i in range(parts)]
    thief = account("NB-1", [payment("TX-1", each * parts, "BC-1"), *cuts])
    for flow in outgoing_flows(thief, list(trace.flows)):
        trace.receive(flow)
    receivers = {f"DW-2{i}": account(f"DW-2{i}", [payment(f"TX-2{i}", each, "NB-1", 8 - i)]) for i in range(parts)}
    judged = await judge(Case({}), trace, {"NB-1": thief, **receivers})
    assert {judged[r].role for r in receivers} == {role}


@pytest.mark.parametrize(("claimed", "found"), [(40_000, []), (62_000, ["TX-2"])])
async def test_another_payment_joins_only_when_it_fits_the_missing_amount(claimed, found):
    lost = payment("TX-1", 37_000, "NB-1", incoming=False)
    doctor = payment("TX-2", 25_000, "DW-7", minutes_ago=20, incoming=False)
    case = Case({"BC-1": account("BC-1", [lost, doctor])}, claimed_amount=claimed)
    assert [p.ref for _, p in await theft._siblings(case, [("BC-1", lost)])] == found


@pytest.mark.parametrize(
    ("amounts", "found"),
    [
        ([4_000], ["TX-2"]),
        ([4_300], None),  # near the missing amount is a reason to ask, and no proof
        ([3_900], None),
        ([5_000], None),  # 11,000 would be more than was lost
        ([2_500, 2_500], None),
        ([4_000, 4_000], None),  # either could be the missing one, and both together are more than was lost
        ([4_000, 2_500], ["TX-2"]),
        ([2_000, 2_000], ["TX-2", "TX-3"]),
        ([2_000, 2_000, 4_000], None),
    ],
)
async def test_payments_are_never_counted_together_beyond_the_loss(amounts, found):
    lost = payment("TX-1", 6_000, "NB-1", incoming=False)
    others = [payment(f"TX-{n}", a, f"DW-{n}", minutes_ago=20 + n, incoming=False) for n, a in enumerate(amounts, 2)]
    case = Case({"BC-1": account("BC-1", [lost, *others])}, claimed_amount=10_000)
    assert sorted(p.ref for _, p in await theft._siblings(case, [("BC-1", lost)])) == (found or [])
    assert (case.asked == ["TRANSACTION_ID"]) is (found is None) and bool(case.unsure) is (found is None)


@pytest.mark.parametrize(
    ("usual", "onward", "counted"),
    [(3_000, "OH-5", True), (3_000, "OH-6", False), (3_000, None, False), (400_000, None, False)],
)
async def test_without_a_total_a_payment_counts_only_when_it_went_to_the_same_hands(usual, onward, counted):
    lost, other = payment("TX-1", 40_000, "NB-1", incoming=False), payment("TX-2", 30_000, "DW-7", minutes_ago=20, incoming=False)
    thief = account("NB-1", [payment("TX-1", 40_000, "BC-1"), payment("TX-3", 40_000, "OH-5", minutes_ago=8, incoming=False)])
    moved = [payment("TX-4", 30_000, onward, minutes_ago=15, incoming=False)] if onward else []
    got = account("DW-7", [payment("TX-2", 30_000, "BC-1", minutes_ago=20), *moved], monthly_in=usual)
    case = Case({"BC-1": account("BC-1", [lost, other]), "NB-1": thief, "DW-7": got})
    assert bool(await theft._siblings(case, [("BC-1", lost)])) is counted
    assert (case.asked == ["AMOUNT_AND_TIME"]) is not counted


async def test_a_second_payment_to_the_same_thief_counts_without_a_total():
    lost, more = payment("TX-1", 6_000, "NB-1", incoming=False), payment("TX-2", 4_300, "NB-1", minutes_ago=20, incoming=False)
    case = Case({"BC-1": account("BC-1", [lost, more])})
    assert [p.ref for _, p in await theft._siblings(case, [("BC-1", lost)])] == ["TX-2"]
    case = Case({"BC-1": account("BC-1", [lost, more])}, claimed_amount=10_000)  # but never beyond what was lost
    assert (await theft._siblings(case, [("BC-1", lost)]), case.asked) == ([], ["TRANSACTION_ID"])


async def test_a_larger_loss_that_the_records_prove_is_kept_and_explained():
    both = [payment("TX-1", 6_000, "NB-1", incoming=False), payment("TX-2", 9_000, "DW-7", minutes_ago=20, incoming=False)]
    case = Case({"BC-1": account("BC-1", both)}, claimed_amount=10_000, claimed_refs=["TX-1", "TX-2"])
    assert sum(p.amount for _, p in await theft.find_thefts(case)) == 15_000
    assert any("larger than the caller said" in told for told in case.told)


async def test_two_losses_of_the_same_amount_stay_apart():
    both = [payment(f"TX-{n}", 10_000, f"NB-{n}", minutes_ago=10 * n, incoming=False) for n in (1, 2)]
    case = Case({"BC-1": account("BC-1", both)}, claimed_amount=10_000, claimed_refs=["TX-2"])
    assert [p.ref for _, p in await theft.find_thefts(case)] == ["TX-2"]


async def test_of_two_possible_payments_the_one_to_the_same_thief_counts():
    lost = payment("TX-1", 6_000, "NB-1", incoming=False)
    others = [payment(f"TX-{n}", 4_000, to, minutes_ago=20 + n, incoming=False) for n, to in ((2, "NB-1"), (3, "DW-3"))]
    case = Case({"BC-1": account("BC-1", [lost, *others])}, claimed_amount=10_000)
    assert [p.ref for _, p in await theft._siblings(case, [("BC-1", lost)])] == ["TX-2"]


@pytest.mark.parametrize(("named", "believed"), [("Somebody Else", False), ("Asha", True), (None, True)])
async def test_a_stranger_who_names_the_wrong_owner_is_not_believed(named, believed):
    lost = payment("TX-1", 40_000, "NB-1", incoming=False)
    case = Case({"BC-1": account("BC-1", [lost], owner="Asha Roy")}, owner=False, owner_name=named)
    assert (await theft._claimed_payment(case, "TX-1") is not None) is believed
