from app.engine.signals import assess
from app.engine.trace import Trace, outgoing_flows, theft_flow
from app.rules.model import BankRule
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
    trace = Trace()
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
