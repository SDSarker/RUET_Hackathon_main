"""Who may see what, asked over HTTP like a browser does. Needs TEST_DATABASE_URL, see conftest.py."""

import httpx
import pytest
from fastapi import FastAPI

from app import db
from app.portal import auth, routes
from tests.simulator import clock, report, says

PASSWORD = "only-for-tests"


@pytest.fixture
async def browser(database):
    """Opens a new browser each time it is called, so that two people can be signed in."""
    app = FastAPI()
    for router in (auth.router, routes.bank, routes.staff):
        app.include_router(router)
    opened = []

    def open_one() -> httpx.AsyncClient:
        opened.append(httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test"))
        return opened[-1]

    yield open_one
    for client in opened:
        await client.aclose()


async def signed_up(browser, bank: str, status="APPROVED") -> httpx.AsyncClient:
    client, email = browser(), f"{bank}@test".lower()
    form = {"email": email, "password": PASSWORD, "name": f"{bank} officer", "bank": bank}
    assert (await client.post("/api/auth/sign-up", json=form)).status_code == 201
    await db.run("UPDATE users SET status = %s WHERE email = %s", status, email)
    assert (await client.post("/api/auth/sign-in", json=form)).status_code == 200
    return client


async def theft_from_bcb_to_neon(night) -> None:
    city = night.city
    city.account("BC-1", "Asha Roy", balance=90_000)
    city.account("NB-1", "Mule One")
    ref = city.pay("BC-1", "NB-1", 40_000, clock("22:58"))
    city.answers["HOW_IT_HAPPENED"] = says(how="TRICKED")
    await night.write("Asha Roy", "BCB", ["BC-1"], report(amount=40_000), ref)
    await night.wait(6)


@pytest.mark.parametrize("path", ["cases", "cases/1", "freezes", "notices", "documents", "runs", "live", "alerts", "cases/1/rules"])
@pytest.mark.parametrize("status", ["PENDING", "SUSPENDED"])
async def test_nothing_is_shown_before_approval_or_while_suspended(browser, path, status):
    client = await signed_up(browser, "NEON", status)
    assert (await client.get(f"/api/bank/{path}")).status_code == 403


async def test_a_suspension_works_on_an_open_session(browser):
    client = await signed_up(browser, "NEON")
    assert (await client.get("/api/bank/cases")).status_code == 200
    await db.run("UPDATE users SET status = 'SUSPENDED'")
    assert (await client.get("/api/bank/cases")).status_code == 403


async def test_a_bank_without_a_part_in_a_case_can_not_open_it(night, browser):
    await theft_from_bcb_to_neon(night)
    client = await signed_up(browser, "OHB")
    assert (await client.get("/api/bank/cases")).json() == []
    assert (await client.get("/api/bank/cases/1")).status_code == 404


async def test_the_other_bank_sees_the_money_but_not_the_customer(night, browser):
    await theft_from_bcb_to_neon(night)
    client = await signed_up(browser, "NEON")
    answer = await client.get("/api/bank/cases/1")
    assert answer.status_code == 200 and answer.json()["frozen"] == 40_000
    assert "Asha" not in answer.text and "BC-1" not in answer.text


async def test_an_officer_can_not_use_the_admin_panel(browser):
    client = await signed_up(browser, "NEON")
    for path in ("overview", "cases", "messages", "failures", "officers", "live", "cases/1/rules"):
        assert (await client.get(f"/api/admin/{path}")).status_code == 403
    assert (await client.put("/api/admin/officers/1", json={"status": "APPROVED"})).status_code == 403


async def test_a_notice_belongs_to_one_bank(browser):
    neon, doel = await signed_up(browser, "NEON"), await signed_up(browser, "DOEL")
    form = {"title": "Hours", "body": "On Thursday our branches close at 2 PM."}
    notice = (await neon.post("/api/bank/notices", json=form)).json()["id"]
    assert (await doel.get("/api/bank/notices")).json() == []
    assert (await doel.put(f"/api/bank/notices/{notice}", json=form)).status_code == 404
    assert (await doel.delete(f"/api/bank/notices/{notice}")).status_code == 404
    assert (await neon.delete(f"/api/bank/notices/{notice}")).status_code == 200
    assert (await neon.get("/api/bank/notices")).json() == []


async def test_an_officer_can_not_correct_another_banks_account(night, browser):
    await theft_from_bcb_to_neon(night)
    form = {"account_id": "NB-1", "should_be": "INNOCENT", "reason": "I know this customer"}
    bcb, neon = await signed_up(browser, "BCB"), await signed_up(browser, "NEON")
    assert (await bcb.post("/api/bank/cases/1/corrections", json=form)).status_code == 404
    assert (await neon.post("/api/bank/cases/1/corrections", json=form)).status_code == 201


async def test_nobody_can_sign_up_as_an_admin(browser):
    form = {"email": "me@test", "password": PASSWORD, "name": "Me Myself", "bank": "NEON", "role": "ADMIN", "status": "APPROVED"}
    await browser().post("/api/auth/sign-up", json=form)
    user = await db.row("SELECT role, status FROM users WHERE email = 'me@test'")
    assert user == {"role": "BANK", "status": "PENDING"}


async def test_the_payer_of_a_frozen_payment_stays_a_secret_of_the_payers_bank(night, browser, monkeypatch):
    from app.llm.reading import StatementCheck

    async def check(*_):
        return StatementCheck(payer_matches="YES", story_fits="YES", why="It fits")

    monkeypatch.setattr("app.engine.release.check_statement", check)
    city = night.city
    city.account("BC-2", "Secret Payer", balance=90_000)
    city.account("NB-2", "Dola Saha")
    city.pay("BC-2", "NB-2", 9_000, clock("21:00"))
    freeze = {"freeze_id": "FZ-old", "account_id": "NB-2", "amount": 9_000, "basis": "NEON-RULE", "status": "ACTIVE"}
    city.freezes["FZ-old"] = freeze
    city.answers["SOURCE_OF_MONEY"] = says()
    await night.write("Dola Saha", "NEON", ["NB-2"], report(kind="RELEASE_REQUEST", amount=9_000))
    await night.wait(6)
    client = await signed_up(browser, "NEON")
    assert "Secret Payer" not in (await client.get("/api/bank/cases/1")).text


# The live board, the rules and the alerts ------------------------------------------------------------------


async def test_the_live_board_shows_a_question_only_to_the_customers_bank(night, browser):
    await theft_from_bcb_to_neon(night)
    await db.run("UPDATE cases SET status = 'OPEN'")
    await db.run("UPDATE runs SET status = 'RUNNING', clock_started = now()")
    await db.run("UPDATE actions SET status = 'STARTED' WHERE type = 'ASK_CALLER'")
    seen = {}
    for bank in ("BCB", "NEON", "OHB"):
        answer = await (await signed_up(browser, bank)).get("/api/bank/live")
        assert answer.status_code == 200
        seen[bank] = answer
    [home], [other] = seen["BCB"].json()[0]["cases"], seen["NEON"].json()[0]["cases"]
    assert home["activity"]["stage"] == other["activity"]["stage"] == "FROZEN"
    assert "HOW_IT_HAPPENED" in [w["info"] for w in home["activity"]["waiting"]]
    assert "HOW_IT_HAPPENED" not in seen["NEON"].text and "Asha" not in seen["NEON"].text and "BC-1" not in seen["NEON"].text
    [nothing] = seen["OHB"].json()
    assert nothing["cases"] == [] and nothing["arriving"] == []


async def test_work_of_an_older_run_shows_while_a_newer_run_has_none(night, browser):
    await theft_from_bcb_to_neon(night)
    await db.run("UPDATE cases SET status = 'OPEN'")
    await db.run("UPDATE runs SET status = 'RUNNING', clock_started = now()")
    await db.run(
        """INSERT INTO runs (city_url, run_id, fingerprint, status, starts_at, ends_at, seconds_per_minute, clock_started)
           SELECT city_url, 'R-2', 'another', status, starts_at, ends_at, seconds_per_minute, clock_started FROM runs"""
    )
    found = (await (await signed_up(browser, "NEON")).get("/api/bank/live")).json()
    assert [(b["run"]["run_id"], len(b["cases"])) for b in found] == [("R-2", 0), ("R-1", 1)]


@pytest.mark.parametrize("status", ["RELEASED", "LAPSED"])
async def test_a_case_whose_freeze_ended_does_not_look_frozen(night, browser, status):
    await theft_from_bcb_to_neon(night)
    await db.run("UPDATE cases SET status = 'OPEN'")
    await db.run("UPDATE runs SET status = 'RUNNING', clock_started = now()")
    await db.run("UPDATE freezes SET status = %s", status)
    [board] = (await (await signed_up(browser, "NEON")).get("/api/bank/live")).json()
    assert board["cases"][0]["frozen"] == 0 and board["cases"][0]["activity"]["stage"] == "JUDGED"


async def test_a_challenge_keeps_the_points_and_refuses_ones_that_do_not_fit(night, browser):
    await theft_from_bcb_to_neon(night)
    client = await signed_up(browser, "NEON")
    signs = next(a for a in (await client.get("/api/bank/cases/1")).json()["accounts"] if a["account_id"] == "NB-1")["signals"]
    points = [{"name": s["name"], "was": s["points"], "points": 0} for s in signs]
    form = {"account_id": "NB-1", "should_be": "INNOCENT", "reason": "I know this customer"}

    async def send(changed: list[dict]) -> int:
        return (await client.post("/api/bank/cases/1/corrections", json=form | {"points": changed})).status_code

    assert await send([points[0] | {"was": 9}, *points[1:]]) == 409  # the officer looked at older signs
    assert await send([points[0] | {"name": "INVENTED"}, *points[1:]]) == 409
    assert await send([points[0] | {"points": 99}, *points[1:]]) == 422
    unchanged = [w | {"points": w["was"]} for w in points]
    assert await send(unchanged) == 409  # the same points can't give the opposite verdict
    form["should_be"] = "SUSPECT"
    assert await send(points) == 409 and await send(unchanged) == 409
    assert not await db.rows("SELECT 1 FROM corrections")
    form["should_be"] = "INNOCENT"
    assert await send([*points, points[0]]) == 409 and await send(points[1:]) == 409  # one twice, or one left out
    assert await send(points) == 201
    kept = await db.row("SELECT reason, points FROM corrections")
    assert kept == {"reason": "I know this customer", "points": points}
    assert night.city.frozen_in("NB-1") == 40_000 and not night.city.asked("RELEASE_FREEZE")
    await db.run("UPDATE case_accounts SET role = 'UNCLEAR' WHERE account_id = 'NB-1'")  # and a challenge the other way
    form["should_be"] = "SUSPECT"
    assert await send(unchanged) == 201


async def test_every_bank_on_a_case_sees_the_rules_but_only_its_own_documents_in_full(night, browser):
    await theft_from_bcb_to_neon(night)
    found = (await (await signed_up(browser, "BCB")).get("/api/bank/cases/1/rules")).json()
    assert [r["bank"] for r in found["rules"]] == ["BCB", "NEON"]
    neon = next(d for d in found["documents"] if d["id"] == "NEON-RULE")
    assert neon["rule"]["permanent"]["proofs"] == ["TRACE", "ACCOUNT_CHECK"] and neon["body"] is None
    assert next(d for d in found["documents"] if d["id"] == "BCB-RULE")["body"] == "text"
    assert (await (await signed_up(browser, "OHB")).get("/api/bank/cases/1/rules")).status_code == 404


async def test_the_bank_that_holds_a_suspicious_account_is_alerted(night, browser):
    await theft_from_bcb_to_neon(night)
    answer = await (await signed_up(browser, "NEON")).get("/api/bank/alerts")
    [alert] = answer.json()
    assert (alert["account_id"], alert["home_bank"], alert["frozen"]) == ("NB-1", "BCB", 40_000)
    assert "Asha" not in answer.text and "BC-1" not in answer.text
    assert (await (await signed_up(browser, "BCB")).get("/api/bank/alerts")).json() == []
