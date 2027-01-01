from types import SimpleNamespace

from app.engine.freezing import choose_terms, police_file
from app.engine.signals import Assessment, Signal, assess
from app.engine.trace import Trace, origins, outgoing_flows, theft_flow
from app.rules.model import BankRule, FreezeTerms
from tests.builders import NOW, account, payment

RULE = BankRule(bank="NEON")


def judge(holder, *arrivals, sender_known=False):
    return assess(holder, list(arrivals), RULE, NOW, sender_known=sender_known, phones_in_case={})


def test_a_quiet_account_that_passes_a_large_sum_on_is_suspect():
    stolen = payment("TX-1", 40_000, "BC-1")
    cash = payment("TX-2", 39_000, "CASH", minutes_ago=5, incoming=False)
    assert judge(account(payments=[stolen, cash]), stolen).role == "SUSPECT"


def test_one_sign_alone_never_allows_a_freeze():
    stolen = payment("TX-1", 500, "BC-1")
    assert judge(account(payments=[stolen]), stolen).role != "SUSPECT"


def test_a_known_sender_counts_for_the_receiver():
    stolen = payment("TX-1", 40_000, "BC-1")
    holder = account(payments=[stolen])
    assert judge(holder, stolen, sender_known=True).score < judge(holder, stolen).score


def test_every_sign_explains_itself():
    stolen = payment("TX-1", 40_000, "BC-1")
    assert all(s.why and s.points for s in judge(account(payments=[stolen]), stolen).signals)


def test_money_is_followed_but_never_multiplied():
    stolen = payment("TX-1", 40_000, "BC-1")
    first = payment("TX-2", 30_000, "DW-1", minutes_ago=8, incoming=False)
    second = payment("TX-3", 30_000, "CASH", minutes_ago=6, incoming=False)
    holder = account(payments=[stolen, first, second])
    arrival = theft_flow("BC-1", payment("TX-1", 40_000, holder.id, incoming=False))
    flows = outgoing_flows(holder, [arrival])
    assert sum(f.stolen for f in flows) == 40_000
    trace = Trace(thefts={"TX-1"})
    for flow in [arrival, *flows]:
        trace.receive(flow)
    assert (trace.total, trace.cashed, trace.holdings[holder.id].left) == (40_000, 10_000, 0)


def test_payments_before_the_theft_are_not_stolen_money():
    earlier = payment("TX-0", 9_000, "CASH", minutes_ago=60, incoming=False)
    holder = account(payments=[earlier])
    assert outgoing_flows(holder, [theft_flow("BC-1", payment("TX-1", 40_000, holder.id, incoming=False))]) == []


def test_frozen_money_can_not_leave():
    spent = payment("TX-2", 30_000, "CASH", minutes_ago=5, incoming=False)
    holder = account(payments=[payment("TX-1", 40_000, "BC-1"), spent])
    arrival = theft_flow("BC-1", payment("TX-1", 40_000, holder.id, incoming=False))
    assert outgoing_flows(holder, [arrival], frozen=40_000) == []
    assert outgoing_flows(holder, [arrival], frozen=25_000)[0].stolen == 15_000


def test_what_a_caller_says_can_not_freeze_an_ordinary_account():
    """Few signs and a confident story: the account is watched, not frozen."""
    small = payment("TX-1", 3_000, "BC-1")
    judged = judge(account(payments=[small]), small)
    judged.signals.append(Signal("STATEMENT", 2, "says so"))
    assert judged.role != "SUSPECT"
    claims_only = [Signal("REPORTED", 2, "r"), Signal("STATEMENT", 9, "s"), Signal("OFFICER_CORRECTION", 3, "o")]
    assert Assessment([*claims_only, Signal("FIRST_CONTACT", 1, "f")]).role != "SUSPECT"


def test_money_that_comes_back_to_the_victim_is_still_counted_as_taken():
    there = theft_flow("BC-1", payment("TX-1", 9_000, "BC-2", incoming=False))
    back = theft_flow("BC-2", payment("TX-2", 9_000, "BC-1", minutes_ago=5, incoming=False))
    trace = Trace(thefts={"TX-1"}, victims={"BC-1"})
    for flow in (there, back):
        trace.receive(flow)
    assert (trace.total, trace.returned, trace.holdings["BC-2"].left, "BC-1" in trace.holdings) == (9_000, 9_000, 0, False)


def test_money_is_followed_when_it_leaves_in_many_small_parts():
    parts = [payment(f"TX-{i}", 1_000, f"DW-{i}", minutes_ago=9 - i / 2, incoming=False) for i in range(2, 12)]
    holder = account(payments=[payment("TX-1", 10_000, "BC-1"), *parts])
    arrival = theft_flow("BC-1", payment("TX-1", 10_000, holder.id, incoming=False))
    assert sum(f.stolen for f in outgoing_flows(holder, [arrival])) == 10_000


def test_one_small_payment_is_still_the_owners_own():
    holder = account(payments=[payment("TX-1", 10_000, "BC-1"), payment("TX-2", 1_000, "DW-1", 5, incoming=False)])
    arrival = theft_flow("BC-1", payment("TX-1", 10_000, holder.id, incoming=False))
    assert outgoing_flows(holder, [arrival]) == []


def police_case(report_for, origins_of, statement=None):
    files = {"F-1": {"matches": True, "amount": 1, "transfers": report_for}}
    return SimpleNamespace(state=SimpleNamespace(police_files=files, need_police=[], need_all_proof=[]), origins=origins_of,
                           statement=lambda: statement)  # fmt: skip


def test_a_police_report_supports_only_the_money_it_is_about():
    flows = [("TX-1", "BC-1", "NB-1"), ("TX-2", "BC-1", "NB-2"), ("TX-3", "NB-1", "NB-3")]
    case = police_case(["TX-1"], origins(flows, {"BC-1"}))
    assert [bool(police_file(case, a)) for a in ("NB-1", "NB-2", "NB-3")] == [True, False, True]


def test_a_rule_that_always_wants_a_police_report_is_still_followed():
    always = FreezeTerms(cite="DOC", proofs=["POLICE_REPORT"])
    case = police_case([], {})
    assert choose_terms(case, BankRule(bank="NEON", permanent=always), 5_000, "NB-1") is always


def test_a_temporary_freeze_now_is_better_than_waiting_for_a_statement():
    lasting, short = FreezeTerms(cite="A", proofs=["TRACE", "STATEMENT"]), FreezeTerms(cite="B", proofs=["TRACE"])
    rule = BankRule(bank="NEON", permanent=lasting, temporary=short)
    assert choose_terms(police_case([], {}), rule, 5_000, "NB-1") is short
    assert choose_terms(police_case([], {}, "ST-1"), rule, 5_000, "NB-1") is lasting
    assert choose_terms(police_case([], {}), rule, 5_000, "NB-1", now=False) is lasting
    both = BankRule(bank="NEON", permanent=lasting, temporary=FreezeTerms(cite="C", proofs=["STATEMENT"]))
    assert choose_terms(police_case([], {}), both, 5_000, "NB-1") is lasting  # neither can be had yet
