"""Situations that the 12 known cases (D1 to D12) don't cover, played against the real engine.

Each test says what should happen. All of them need TEST_DATABASE_URL, see conftest.py.
"""

import asyncio
from datetime import timedelta

import pytest

from app import db
from app.city.client import CityError, CityUnreachable
from app.engine.worker import Engine, RunWorker
from tests.conftest import add_document
from tests.simulator import bank_down, clock, report, says


def bug(where: str):
    """A known defect. Strict: when it is fixed the test complains, and this mark must go."""
    return pytest.mark.xfail(strict=True, raises=AssertionError, reason=where)


def simple_theft(city, amount=40_000, cash_out="23:50", memo=""):
    """Asha loses money to one fresh account."""
    city.account("BC-1", "Asha Roy", balance=90_000)
    city.account("NB-1", "Mule One")
    ref = city.pay("BC-1", "NB-1", amount, clock("22:58"), memo)
    city.pay("NB-1", "CASH", amount, clock(cash_out))
    return ref


async def asha_writes(night, ref=None, **facts):
    return await night.write("Asha Roy", "BCB", ["BC-1"], report(**facts), ref)


async def outcomes(night) -> list[str]:
    return [c["outcome"] or c["status"] for c in await night.cases()]


# The caller's story changes -----------------------------------------------------------------------------


async def test_a_quarrel_that_comes_out_while_the_freeze_is_on_its_way_leaves_nobody_frozen(night):
    ref = simple_theft(night.city)
    night.city.answers["HOW_IT_HAPPENED"] = says(how="QUARREL")
    await asha_writes(night, ref, amount=40_000)
    await night.wait(69)
    assert await outcomes(night) == ["REJECTED"]
    assert night.city.frozen_in("NB-1") == 0


@pytest.mark.parametrize("failure", [bank_down(), CityError(504, "BANK_TIMEOUT", "No answer")])
async def test_a_wrong_freeze_is_lifted_even_when_the_bank_is_down_at_first(night, failure):
    ref = simple_theft(night.city)
    night.city.later.add("HOW_IT_HAPPENED")  # the caller promised an answer, so the case stays open for it
    await asha_writes(night, ref, amount=40_000)
    await night.wait(6)
    assert night.city.frozen_in("NB-1") == 40_000 and await outcomes(night) == ["OPEN"]
    night.city.broken["RELEASE_FREEZE"] = failure
    for _ in range(2):  # the same answer twice
        await night.told_later("MSG-1", "HOW_IT_HAPPENED", says(how="QUARREL"))
    await night.wait(3)
    # The caller isn't told of a release before it is real.
    assert await outcomes(night) == ["OPEN"] and not night.city.cases["K-1"]["closed"]
    restarted = RunWorker(night.worker.pk, night.worker.city)
    await restarted.start()
    await restarted.stop()
    night.worker = restarted
    night.city.broken.clear()
    await night.wait(20)
    assert night.city.frozen_in("NB-1") == 0 and await outcomes(night) == ["REJECTED"]
    assert len(night.city.asked("RELEASE_FREEZE")) == 1


async def test_a_release_that_never_got_through_is_named_when_the_case_closes(night):
    ref = simple_theft(night.city)
    night.city.later.add("HOW_IT_HAPPENED")
    await asha_writes(night, ref, amount=40_000)
    await night.wait(6)
    night.city.broken["RELEASE_FREEZE"] = bank_down()
    await night.told_later("MSG-1", "HOW_IT_HAPPENED", says(how="QUARREL"))
    await night.wait(63)
    [case] = await night.cases()
    [held] = night.city.freezes
    assert case["status"] == "CLOSED" and held in case["report_to_bank"]
    assert "has not yet lifted" in str(night.city.cases["K-1"]["closed"])


async def test_an_answer_after_closing_names_the_freeze_that_stays(night):
    """The city takes no new release in a closed case, so this is written down and nothing is promised."""
    ref = simple_theft(night.city)
    await asha_writes(night, ref, amount=40_000)
    await night.wait(6)
    assert await outcomes(night) == ["RECOVERED"]
    await night.told_later("MSG-1", "HOW_IT_HAPPENED", says(how="QUARREL"))
    [step] = await db.rows("SELECT reason FROM steps WHERE title LIKE '%%came too late'")
    [held] = night.city.freezes
    assert held in step["reason"] and not night.city.asked("RELEASE_FREEZE")


# Who is writing -----------------------------------------------------------------------------------------


async def test_a_victim_who_finds_the_transfer_id_later_is_helped(night):
    ref = simple_theft(night.city)
    night.city.account("DW-9", "Shop", balance=0)
    night.city.pay("BC-1", "DW-9", 41_000, clock("20:00"))  # so the amount alone fits two payments
    await asha_writes(night, amount=40_000)
    await night.wait(4)
    assert await outcomes(night) == ["REJECTED"]
    await asha_writes(night, ref, amount=40_000)
    await night.wait(5)
    assert night.city.frozen_in("NB-1") == 40_000


async def test_a_victim_is_helped_after_a_relative_was_turned_away(night):
    ref = simple_theft(night.city)
    son = report(amount=40_000, about_own_account=False, owner_name="Asha Roy")
    await night.write("Joy Roy", "DOEL", ["DW-5"], son)
    await night.wait(4)
    await asha_writes(night, ref, amount=40_000)
    await night.wait(5)
    assert night.city.frozen_in("NB-1") == 40_000


async def test_a_victim_joins_the_open_case_of_a_relative(night):
    ref = simple_theft(night.city)
    son = report(amount=40_000, about_own_account=False, owner_name="Asha Roy")
    await night.write("Joy Roy", "DOEL", ["DW-5"], son)
    await asha_writes(night, ref, amount=40_000)
    await night.wait(5)
    assert len(await night.cases()) == 1 and night.city.frozen_in("NB-1") == 40_000


async def test_a_stranger_who_names_the_wrong_owner_can_not_freeze_anybody(night):
    ref = simple_theft(night.city)
    liar = report(amount=40_000, about_own_account=False, owner_name="Somebody Else")
    await night.write("Liar", "DOEL", ["DW-6"], liar, ref)
    await night.wait(10)
    assert night.city.frozen_in("NB-1") == 0


async def test_the_receiver_who_poses_as_a_victim_is_not_tipped_off(night):
    ref = simple_theft(night.city)
    await asha_writes(night, ref, amount=40_000)
    await night.write("Mule One", "NEON", ["NB-1"], report(amount=40_000), ref)
    assert "case that we already opened" not in night.city.replies["MSG-2"]


async def test_one_loss_reported_twice_by_its_victim_is_one_case(night):
    ref = simple_theft(night.city)
    await asha_writes(night, ref, amount=40_000)
    await night.wait(5)
    await asha_writes(night, amount=40_000)
    await night.wait(5)
    assert await outcomes(night) == ["RECOVERED", "DUPLICATE"] and len(night.city.freezes) == 1


# Where the money goes -----------------------------------------------------------------------------------


async def test_a_thief_who_sends_a_part_back_does_not_make_the_victim_a_suspect(night):
    ref = simple_theft(night.city, 50_000)
    night.city.transfers[1]["amount"] = 38_000
    night.city.pay("NB-1", "BC-1", 12_000, clock("23:01"), "sorry, the rest tomorrow")
    await night.wait(2)
    await asha_writes(night, ref, amount=50_000)
    await night.wait(69 - 2)
    [case] = await night.cases()
    roles = await db.rows("SELECT account_id, role FROM case_accounts WHERE case_pk = %s", case["id"])
    assert {r["account_id"]: r["role"] for r in roles}["BC-1"] == "VICTIM"
    assert night.city.frozen_in("BC-1") == 0
    assert night.city.frozen_in("NB-1") == 38_000
    assert not case["report_to_bank"].split(". ")[1].startswith("0 Tk")


async def test_after_a_part_came_back_a_later_cash_out_is_stopped(night):
    """The rest must be frozen before the thief comes for it, and not only look safe in the report."""
    ref = simple_theft(night.city, 50_000, cash_out="23:20")
    night.city.transfers[1]["amount"] = 38_000
    night.city.pay("NB-1", "BC-1", 12_000, clock("23:01"))
    await night.wait(2)
    await asha_writes(night, ref, amount=50_000)
    await night.wait(67)
    [case] = await night.cases()
    assert night.city.transfers[1].get("blocked") and not night.city.transfers[1]["done"]
    assert night.city.frozen_in("NB-1") == 38_000 and night.city.frozen_in("BC-1") == 0
    assert "Returned to the victim: 12,000 Tk" in case["report_to_bank"]


async def test_the_victims_own_second_account_is_never_frozen(night):
    city = night.city
    city.account("BC-1", "Asha Roy", balance=90_000)
    city.account("DW-1", "Asha Roy")
    city.account("NB-1", "Mule One")
    ref = city.pay("BC-1", "DW-1", 40_000, clock("22:57"))
    city.pay("DW-1", "NB-1", 30_000, clock("22:59"))
    city.answers["HOW_IT_HAPPENED"] = says(how="UNAUTHORISED")
    await night.write("Asha Roy", "BCB", ["BC-1", "DW-1"], report(amount=40_000), ref)
    await night.wait(10)
    assert city.frozen_in("NB-1") == 30_000
    assert city.frozen_in("DW-1") == 0


async def test_an_unrelated_payment_does_not_join_the_theft_to_fill_a_small_gap(night):
    """The caller says 40 thousand and lost 37. The hospital bill of 25 thousand is not the missing 3."""
    ref = simple_theft(night.city, 37_000)
    night.city.account("DW-7", "Doctor", monthly=4_000)
    night.city.pay("BC-1", "DW-7", 25_000, clock("22:40"))
    night.city.answers["HOW_IT_HAPPENED"] = says(how="TRICKED")
    await asha_writes(night, ref, amount=40_000)
    await night.wait(10)
    assert night.city.frozen_in("NB-1") == 37_000
    assert night.city.frozen_in("DW-7") == 0


async def test_money_that_splits_and_meets_again_is_counted_once(night):
    ref, city = simple_theft(night.city), night.city
    city.transfers[1]["to"], city.transfers[1]["amount"], city.transfers[1]["at"] = "DW-2", 20_000, clock("23:00")
    city.account("DW-2", "Mule Two")
    city.account("SK-2", "Mule Three")
    city.account("OH-2", "Mule Four")
    city.pay("NB-1", "SK-2", 20_000, clock("23:00"))
    city.pay("DW-2", "OH-2", 20_000, clock("23:02"))
    city.pay("SK-2", "OH-2", 20_000, clock("23:03"))
    city.answers["HOW_IT_HAPPENED"] = says(how="UNAUTHORISED")
    await night.wait(4)
    await asha_writes(night, ref, amount=40_000)
    await night.wait(10)
    assert {a: city.frozen_in(a) for a in ("NB-1", "DW-2", "SK-2", "OH-2")} == {"NB-1": 0, "DW-2": 0, "SK-2": 0, "OH-2": 40_000}


async def test_a_grocer_who_sold_something_to_the_thief_is_left_alone(night):
    ref, city = simple_theft(night.city), night.city
    city.account("DW-3", "Grocer", "BUSINESS", 60_000)
    city.pay("NB-1", "DW-3", 1_500, clock("23:00"))
    await asha_writes(night, ref, amount=40_000)
    await night.wait(10)
    assert city.frozen_in("DW-3") == 0 and city.frozen_in("NB-1") > 0


async def test_cash_taken_straight_from_the_victim_is_honestly_lost(night):
    city = night.city
    city.account("BC-1", "Asha Roy", balance=90_000)
    ref = city.pay("BC-1", "CASH", 40_000, clock("22:58"))
    city.answers["HOW_IT_HAPPENED"] = says(how="UNAUTHORISED")
    await asha_writes(night, ref, amount=40_000)
    await night.wait(69)
    assert await outcomes(night) == ["LOST"]


async def test_two_victims_of_one_account_never_freeze_more_than_it_holds(night):
    ref, city = simple_theft(night.city), night.city
    city.account("DW-4", "Babul Sen", balance=50_000)
    second = city.pay("DW-4", "NB-1", 15_000, clock("22:59"))
    await asha_writes(night, ref, amount=40_000)
    await night.write("Babul Sen", "DOEL", ["DW-4"], report(amount=15_000), second)
    await night.wait(12)
    assert city.frozen_in("NB-1") == 55_000


# Wrong decisions ----------------------------------------------------------------------------------------


async def correct(case_pk: int, account: str, should_be: str) -> None:
    """What the portal stores when an officer corrects a decision."""
    user = await db.row(
        """INSERT INTO users (email, name, password_hash, role, bank, status)
           VALUES ('o@test', 'Officer', '', 'BANK', 'NEON', 'APPROVED') RETURNING id"""
    )
    await db.run(
        """INSERT INTO corrections (case_pk, account_id, bank, was_role, should_be, reason, signals, account_type, user_id)
           SELECT case_pk, account_id, bank, role, %s, 'I know this customer',
                  (SELECT jsonb_agg(s->'name') FROM jsonb_array_elements(signals) s), account_type, %s
           FROM case_accounts WHERE case_pk = %s AND account_id = %s""",
        should_be, user["id"], case_pk, account,
    )  # fmt: skip


async def test_a_correction_serves_later_cases_and_the_old_freeze_needs_its_own_release(night, monkeypatch):
    """The task asks that later similar cases use a correction. It gives an officer no power over an old freeze."""
    ref, city = simple_theft(night.city), night.city
    await asha_writes(night, ref, amount=40_000)
    await night.wait(6)
    [before] = await night.cases()
    await correct(before["id"], "NB-1", "INNOCENT")
    await night.wait(5)
    [after] = await night.cases()
    assert after == before and city.frozen_in("NB-1") == 40_000  # the closed case and its freeze stay as they were
    city.account("DW-8", "Chandan Das", balance=90_000)
    second = city.pay("DW-8", "NB-1", 70_000, city.now)
    later = await night.write("Chandan Das", "DOEL", ["DW-8"], report(amount=70_000), second)
    await night.wait(6)
    case = next(c for c in await night.cases() if c["case_id"] == later or c["id"] != before["id"])
    [judged] = await db.rows("SELECT signals FROM case_accounts WHERE case_pk = %s AND account_id = 'NB-1'", case["id"])
    assert "OFFICER_CORRECTION" in [s["name"] for s in judged["signals"]]
    frozen_salary(city)  # and the normal release flow still works beside it
    await dola_writes(night, monkeypatch)
    await night.wait(10)
    assert city.frozen_in("NB-2") == 0


async def test_one_correction_does_not_make_the_next_clear_theft_unstoppable(night):
    ref, city = simple_theft(night.city), night.city
    city.answers["HOW_IT_HAPPENED"] = says(how="TRICKED")
    await asha_writes(night, ref, amount=40_000)
    await night.wait(6)
    await correct((await night.cases())[0]["id"], "NB-1", "INNOCENT")
    city.account("DW-8", "Chandan Das", balance=60_000)
    city.account("NB-8", "Mule Eight")
    second = city.pay("DW-8", "NB-8", 50_000, city.now)
    await night.write("Chandan Das", "DOEL", ["DW-8"], report(amount=50_000), second)
    await night.wait(10)
    assert city.frozen_in("NB-8") == 50_000


# Releasing money ----------------------------------------------------------------------------------------


def frozen_salary(city, freeze_id="FZ-old", amount=9_000, at="21:00"):
    """Dola's salary, which has come from one employer every month, was frozen by mistake."""
    if "NB-2" not in city.accounts:
        city.account("NB-2", "Dola Saha")
        city.account("BC-2", "Employer", "BUSINESS", 200_000, balance=900_000)
        for day in (40, 70, 100):
            city.pay("BC-2", "NB-2", amount, clock("10:00") - timedelta(days=day), "salary")
    ref = city.pay("BC-2", "NB-2", amount, clock(at), "salary")
    city.freezes[freeze_id] = {
        "freeze_id": freeze_id, "account_id": "NB-2", "amount": amount, "basis": "NEON-RULE", "kind": "PERMANENT",
        "status": "ACTIVE",
    }  # fmt: skip
    return ref


async def dola_writes(night, monkeypatch, accounts=("NB-2",), name="Dola Saha", fits="YES", **facts):
    from app.llm.reading import StatementCheck

    async def check(*_):
        return StatementCheck(payer_matches=fits, story_fits=fits, why="Compared")

    monkeypatch.setattr("app.engine.release.check_statement", check)
    night.city.answers["SOURCE_OF_MONEY"] = says()
    return await night.write(name, "NEON", list(accounts), report(kind="RELEASE_REQUEST", **facts))


@bug("release._find_freeze handles one freeze for each request, so a customer with two has to write twice")
async def test_both_of_two_mistaken_freezes_are_lifted(night, monkeypatch):
    frozen_salary(night.city)
    frozen_salary(night.city, "FZ-second", 9_500, "21:30")
    await dola_writes(night, monkeypatch)
    await night.wait(15)
    assert night.city.frozen_in("NB-2") == 0


async def test_a_request_that_could_mean_two_freezes_asks_and_releases_neither(night, monkeypatch):
    frozen_salary(night.city)
    frozen_salary(night.city, "FZ-second", 9_500, "21:30")
    await dola_writes(night, monkeypatch)
    await night.wait(15)
    assert "TRANSACTION_ID" in [a["info"] for a in night.city.asked("ASK_CALLER")]
    assert not night.city.asked("RELEASE_FREEZE") and night.city.frozen_in("NB-2") == 18_500


async def test_only_the_freeze_that_the_customer_named_is_released(night, monkeypatch):
    ref = frozen_salary(night.city)
    frozen_salary(night.city, "FZ-second", 9_500, "21:30")
    await dola_writes(night, monkeypatch, amount=9_000, transfer_ids=[ref])
    await night.wait(15)
    assert [a["freeze_id"] for a in night.city.asked("RELEASE_FREEZE")] == ["FZ-old"]
    assert night.city.frozen_in("NB-2") == 9_500


async def test_an_account_that_was_cleared_once_can_still_be_frozen_for_a_new_theft(night):
    ref, city = simple_theft(night.city), night.city
    city.later.add("HOW_IT_HAPPENED")
    await asha_writes(night, ref, amount=40_000)
    await night.wait(5)
    await night.told_later("MSG-1", "HOW_IT_HAPPENED", says(how="QUARREL"))
    await night.wait(5)
    assert city.frozen_in("NB-1") == 0
    city.later.clear()
    city.account("DW-8", "Chandan Das", balance=90_000)
    second = city.pay("DW-8", "NB-1", 70_000, city.now)
    city.answers["HOW_IT_HAPPENED"] = says(how="TRICKED")
    await night.write("Chandan Das", "DOEL", ["DW-8"], report(amount=70_000), second)
    await night.wait(10)
    assert city.frozen_in("NB-1") == 70_000


async def test_a_correct_code_from_a_fresh_sim_does_not_prove_the_owner(night, monkeypatch):
    """City Notice 2, section 4: after a SIM change, a code proves nothing for 72 hours."""
    frozen_salary(night.city)
    night.city.accounts["NB-2"]["sim_changed"] = clock("20:00").isoformat()
    night.city.answers |= {"ONE_TIME_CODE": says(code="246810"), "RECENT_ACTIVITY": says()}
    await dola_writes(night, monkeypatch, ("NB-66",), "Thief", account_ids=["NB-2"], claims_to_be_owner=True)
    await night.wait(15)
    assert night.city.frozen_in("NB-2") == 9_000


async def test_a_thief_can_not_talk_the_money_free(night, monkeypatch):
    ref = simple_theft(night.city)
    await asha_writes(night, ref, amount=40_000)
    await night.wait(5)
    await dola_writes(night, monkeypatch, ("NB-1",), "Mule One", amount=40_000, gives_orders=True)
    await night.wait(10)
    assert night.city.frozen_in("NB-1") == 40_000


# Bank rules ---------------------------------------------------------------------------------------------


async def test_a_rule_that_starts_at_midnight_counts_from_midnight(night):
    """A run lasts from about 11 PM until after midnight, so the date changes while it goes on."""
    new = {"sets_freeze_rules": True, "permanent": {"cite": "NEON-NEW", "proofs": ["TRACE", "ACCOUNT_CHECK"]}}
    await add_document("NEON-NEW", "NEON", new, effective="2027-01-02", replaces="NEON-RULE")
    city = night.city
    await night.worker.run.rule("NEON")  # an earlier case has already looked up tonight's rule
    await night.wait(61)
    city.account("BC-1", "Asha Roy", balance=90_000)
    city.account("NB-1", "Mule One")
    ref = city.pay("BC-1", "NB-1", 40_000, clock("23:58"))
    await asha_writes(night, ref, amount=40_000)
    assert [r["basis"] for r in city.asked("REQUEST_FREEZE")] == ["NEON-NEW"]


async def test_a_temporary_freeze_is_renewed_and_then_confirmed_with_the_police_report(night):
    rule = {"cite": "NEON-T", "proofs": ["TRACE"], "minutes": 20, "renewable": True, "confirm_proofs": ["TRACE", "POLICE_REPORT"]}
    await add_document("NEON-T", "NEON", {"sets_freeze_rules": True, "temporary": rule}, replaces="NEON-RULE")
    ref, city = simple_theft(night.city), night.city
    city.temporary.add("NEON-T")
    await asha_writes(night, ref, amount=40_000)
    await night.wait(30)
    assert len(city.asked("REQUEST_FREEZE")) >= 2
    police = says(file_victim_is_customer="YES", file_kind="POLICE_REPORT", file_amount=40_000, file_transfer_ids=[ref])
    await night.told_later("MSG-1", "POLICE_REPORT", police, ["F-1"])
    await night.wait(35)
    assert await outcomes(night) == ["RECOVERED"]


async def test_large_sums_are_split_and_never_exceed_the_limit_of_one_request(night):
    rule = {"cite": "NEON-S", "proofs": ["TRACE"], "max_per_request": 15_000}
    await add_document("NEON-S", "NEON", {"sets_freeze_rules": True, "permanent": rule}, replaces="NEON-RULE")
    ref = simple_theft(night.city)
    await asha_writes(night, ref, amount=40_000)
    await night.wait(5)
    assert sorted(r["amount"] for r in night.city.asked("REQUEST_FREEZE")) == [10_000, 15_000, 15_000]


# When things go wrong -----------------------------------------------------------------------------------


async def test_a_bank_that_is_down_for_minutes_gets_one_freeze_in_the_end(night):
    ref = simple_theft(night.city)
    night.city.broken["REQUEST_FREEZE"] = bank_down()
    await asha_writes(night, ref, amount=40_000)
    await night.wait(6)
    night.city.broken.clear()
    await night.wait(6)
    assert [f["amount"] for f in night.city.freezes.values()] == [40_000]


async def test_a_freeze_whose_answer_was_lost_is_not_made_twice(night):
    ref = simple_theft(night.city)
    night.city.lost.add("REQUEST_FREEZE")
    await asha_writes(night, ref, amount=40_000)
    await night.wait(12)
    assert [f["amount"] for f in night.city.freezes.values()] == [40_000]


async def test_a_restart_in_the_middle_continues_the_case(night):
    ref = simple_theft(night.city)
    await asha_writes(night, ref, amount=40_000)
    await night.wait(1)
    fresh = RunWorker(night.worker.pk, night.worker.city)
    await fresh.start()
    await fresh.stop()
    night.worker = fresh
    await night.wait(68)
    assert await outcomes(night) == ["RECOVERED"] and len(night.city.freezes) == 1


async def _handle_stored(night, monkeypatch, ref) -> None:
    """Handle a message the way a real event is handled, with its retries but without the waiting."""
    night.readings["MSG-1"] = report(amount=40_000)
    event = {
        "id": "MSG-1", "bank": "BCB", "at": night.city.now.isoformat(), "text": "MSG-1", "transfer_ref": ref,
        "customer": {"id": "C-Asha Roy", "name": "Asha Roy", "accounts": ["BC-1"]}, "attachments": [],
    }  # fmt: skip
    await db.run("INSERT INTO events VALUES (%s, 9, 'MESSAGE', now(), %s)", night.worker.pk, db.json(event))

    async def no_wait(_seconds):
        pass

    with monkeypatch.context() as patch:
        patch.setattr("app.engine.worker.asyncio.sleep", no_wait)
        await night.worker._handle({"n": 9, "kind": "MESSAGE", "payload": event})


async def test_a_message_is_not_lost_when_no_case_can_be_opened_for_a_while(night, monkeypatch):
    ref = simple_theft(night.city)
    night.city.broken["open_case"] = bank_down()
    await _handle_stored(night, monkeypatch, ref)
    event = await db.row("SELECT handled_at FROM events WHERE n = 9")
    assert event["handled_at"] is None


async def test_the_admin_sees_that_a_message_waits_for_the_city(night, monkeypatch):
    from app.portal.auth import User
    from app.portal.routes import failures

    ref = simple_theft(night.city)
    night.city.broken["open_case"] = CityUnreachable("no route")
    await _handle_stored(night, monkeypatch, ref)
    admin = User(id=1, email="a@test", name="Admin", role="ADMIN", bank=None, status="APPROVED")
    [waiting] = await failures(admin)
    assert "waiting" in waiting["title"] and "no route" not in waiting["reason"]
    night.city.broken.clear()
    event = await db.row("SELECT n, kind, payload FROM events WHERE n = 9")
    await night.worker._handle(event)
    assert not await failures(admin)


async def test_a_reply_that_never_arrived_is_not_recorded_as_sent(night, monkeypatch):
    async def no_wait(_seconds):
        pass

    monkeypatch.setattr("app.engine.casefile.asyncio.sleep", no_wait)
    night.city.broken["reply"] = bank_down()
    with pytest.raises(CityUnreachable):  # the worker tries the message again
        await asha_writes(night, kind="NO_REQUEST")
    assert (await db.row("SELECT reply FROM messages"))["reply"] is None


def joined(run_id: str, token: str) -> dict:
    return {"n": 1, "kind": "BANK_JOINED", "run_id": run_id, "at": "2027-01-01T23:00:00+06:00", "bank": "BCB", "token": token}


async def test_the_same_event_twice_is_stored_once(night):
    engine = Engine()
    engine.city = night.worker.city
    await asyncio.gather(*(engine.receive(joined("R-7", "a")) for _ in range(3)))
    for worker in engine.workers.values():
        await worker.stop()
    assert (await db.row("SELECT count(*) AS n FROM events"))["n"] == 1


async def test_an_old_run_stops_acting_when_its_id_is_used_again(night):
    """A new Test Runner starts at R-1 again. Old open cases must not send actions into the new R-1."""
    engine = Engine()
    engine.city = night.worker.city
    await engine.receive(joined("R-7", "old token"))
    [old] = engine.workers.values()
    await engine.receive(joined("R-7", "new token"))
    await asyncio.sleep(0.1)
    stopped = all(loop.done() for loop in old._loops)
    for worker in engine.workers.values():
        await worker.stop()
    assert stopped
