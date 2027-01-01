"""The API behind the admin panel and the bank portal."""

from datetime import date

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app import db
from app.engine.signals import Assessment, Signal
from app.portal import live, views
from app.portal.auth import Admin, Officer
from app.rules.resolve import BANKS, in_force

bank = APIRouter(prefix="/api/bank")
staff = APIRouter(prefix="/api/admin")


# Bank portal --------------------------------------------------------------------------------------------


@bank.get("/runs")
async def my_runs(user: Officer) -> list[dict]:
    return await db.rows(
        """SELECT DISTINCT r.id, r.run_id, r.status, r.created_at FROM runs r JOIN cases c ON c.run_pk = r.id
           WHERE %s = ANY(c.banks) ORDER BY r.id DESC LIMIT 50""",
        user.bank,
    )


@bank.get("/cases")
async def my_cases(user: Officer, run: int | None = None) -> list[dict]:
    return await views.case_list(user, run)


@bank.get("/cases/{case_pk}")
async def my_case(user: Officer, case_pk: int) -> dict:
    found = await live.case_detail(user, case_pk)
    if not found:
        raise HTTPException(404, "There is no such case at your bank")
    return found


@bank.get("/cases/{case_pk}/rules")
async def my_case_rules(user: Officer, case_pk: int) -> dict:
    found = await live.case_rules(user, case_pk)
    if not found:
        raise HTTPException(404, "There is no such case at your bank")
    return found


@bank.get("/live")
async def my_live_work(user: Officer) -> list[dict]:
    return await live.boards(user)


@bank.get("/alerts")
async def my_alerts(user: Officer) -> list[dict]:
    """Suspicious accounts at this bank that came up in cases of other banks."""
    return await live.alerts(user.bank)


@bank.get("/freezes")
async def my_freezes(user: Officer, run: int | None = None) -> list[dict]:
    """Freezes on this bank's own accounts."""
    return await db.rows(
        """SELECT f.*, c.case_id, c.id AS case_link, r.run_id FROM freezes f JOIN cases c ON c.id = f.case_pk
           JOIN runs r ON r.id = f.run_pk WHERE f.bank = %s AND (%s::bigint IS NULL OR f.run_pk = %s)
           ORDER BY f.run_pk DESC, f.at DESC LIMIT 200""",
        user.bank,
        run,
        run,
    )


class Weight(BaseModel):
    name: str
    was: int
    points: int = Field(ge=-10, le=10)


class Correction(BaseModel):
    account_id: str
    should_be: str = Field(pattern="^(SUSPECT|INNOCENT)$")
    reason: str = Field(min_length=5, max_length=500)
    points: list[Weight] = []


@bank.post("/cases/{case_pk}/corrections", status_code=201)
async def correct(user: Officer, case_pk: int, form: Correction) -> dict:
    """An officer may correct a decision about an account at their own bank."""
    account = await db.row(
        """SELECT a.* FROM case_accounts a JOIN cases c ON c.id = a.case_pk
           WHERE a.case_pk = %s AND a.account_id = %s AND a.bank = %s AND %s = ANY(c.banks)""",
        case_pk,
        form.account_id,
        user.bank,
        user.bank,
    )
    if not account or account["role"] == "VICTIM":
        raise HTTPException(404, "There is no decision about this account to correct")
    if not account["signals"]:
        raise HTTPException(409, "No signals were recorded for this account")
    if form.points and sorted((w.name, w.was) for w in form.points) != sorted((s["name"], s["points"]) for s in account["signals"]):
        raise HTTPException(409, "The signs of this account have changed. Look at them again before you challenge the decision")
    if form.points:  # without points, only the officer's verdict and reason are kept
        weighed = Assessment([Signal(w.name, w.points, "") for w in form.points]).role == "SUSPECT"
        if weighed == (account["role"] == "SUSPECT"):
            raise HTTPException(409, "With these points the decision stays the same, so there is nothing to challenge")
        if weighed != (form.should_be == "SUSPECT"):
            raise HTTPException(409, "The points do not lead to the verdict that was sent with them")
    await db.run(
        """INSERT INTO corrections (case_pk, account_id, bank, was_role, should_be, reason, signals, account_type, user_id, points)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (case_pk, account_id) DO UPDATE SET should_be = EXCLUDED.should_be, reason = EXCLUDED.reason,
             was_role = EXCLUDED.was_role, signals = EXCLUDED.signals, account_type = EXCLUDED.account_type,
             user_id = EXCLUDED.user_id, points = EXCLUDED.points, at = now()""",
        case_pk,
        form.account_id,
        user.bank,
        account["role"],
        form.should_be,
        form.reason,
        db.json([s["name"] for s in account["signals"]]),
        account["account_type"],
        user.id,
        db.json([w.model_dump() for w in form.points]) if form.points else None,
    )
    return {"ok": True}


class NoticeForm(BaseModel):
    title: str = Field(min_length=2, max_length=150)
    body: str = Field(min_length=2, max_length=3000)


@bank.get("/notices")
async def notices(user: Officer) -> list[dict]:
    return await db.rows(
        "SELECT id, title, body, updated_at FROM notices WHERE bank = %s AND removed_at IS NULL ORDER BY id DESC",
        user.bank,
    )


@bank.post("/notices", status_code=201)
async def add_notice(user: Officer, form: NoticeForm) -> dict:
    return await db.row(
        "INSERT INTO notices (bank, title, body) VALUES (%s, %s, %s) RETURNING id, title, body, updated_at",
        user.bank,
        form.title,
        form.body,
    )


@bank.put("/notices/{notice}")
async def replace_notice(user: Officer, notice: int, form: NoticeForm) -> dict:
    changed = await db.row(
        """UPDATE notices SET title = %s, body = %s, updated_at = now()
           WHERE id = %s AND bank = %s AND removed_at IS NULL RETURNING id, title, body, updated_at""",
        form.title,
        form.body,
        notice,
        user.bank,
    )
    if not changed:
        raise HTTPException(404, "There is no such notice at your bank")
    return changed


@bank.delete("/notices/{notice}")
async def remove_notice(user: Officer, notice: int) -> dict:
    query = "UPDATE notices SET removed_at = now() WHERE id = %s AND bank = %s AND removed_at IS NULL"
    if not await db.run(query, notice, user.bank):
        raise HTTPException(404, "There is no such notice at your bank")
    return {"ok": True}


@bank.get("/documents")
async def my_documents(user: Officer) -> list[dict]:
    """The bank's own documents and the City Banking Office's. Read only."""
    documents = await db.rows(
        """SELECT id, issuer, title, issued, effective, replaces, body, is_pdf, rule IS NOT NULL AS has_rule
           FROM documents WHERE issuer IN (%s, 'CITY') ORDER BY effective DESC""",
        user.bank,
    )
    current = {d["id"] for d in in_force(documents, date.today())}
    return [d | {"in_force": d["id"] in current} for d in documents]


# Admin panel --------------------------------------------------------------------------------------------


@staff.get("/overview")
async def overview(user: Admin) -> dict:
    return {
        "documents": (await db.row("SELECT count(*) AS n FROM documents"))["n"],
        "runs": await db.rows(
            """SELECT r.id, r.run_id, r.status, r.created_at, r.seconds_per_minute,
                 (SELECT count(*) FROM messages m WHERE m.run_pk = r.id) AS messages,
                 (SELECT count(*) FROM events e WHERE e.run_pk = r.id) AS events,
                 (SELECT count(*) FROM events e WHERE e.run_pk = r.id AND e.error IS NOT NULL) AS events_failed,
                 (SELECT count(*) FROM events e WHERE e.run_pk = r.id AND e.handled_at IS NULL) AS events_waiting,
                 (SELECT count(*) FROM unplaced_events u WHERE u.city_url = r.city_url AND u.payload->>'run_id' = r.run_id)
                    AS events_unclear, r.status = 'ENDED' AND r.complete IS FALSE AS incomplete,
                 (SELECT count(*) FROM cases c WHERE c.run_pk = r.id) AS cases,
                 (SELECT count(*) FROM cases c WHERE c.run_pk = r.id AND c.status = 'OPEN') AS open_cases,
                 (SELECT coalesce(sum(amount), 0) FROM freezes f WHERE f.run_pk = r.id
                    AND f.status IN ('ACTIVE', 'UNDER_REVIEW')) AS frozen,
                 (SELECT coalesce(sum(cost_usd), 0)::float FROM llm_calls l WHERE l.run_pk = r.id) AS cost_usd
               FROM runs r ORDER BY r.id DESC LIMIT 50"""
        ),
        "banks": await db.rows(
            """SELECT b.bank, (SELECT count(*) FROM cases c WHERE b.bank = ANY(c.banks)) AS cases,
                 (SELECT count(*) FROM freezes f WHERE f.bank = b.bank AND f.status IN ('ACTIVE', 'UNDER_REVIEW')) AS freezes,
                 (SELECT coalesce(sum(amount), 0) FROM freezes f WHERE f.bank = b.bank
                    AND f.status IN ('ACTIVE', 'UNDER_REVIEW')) AS frozen,
                 (SELECT count(*) FROM steps s WHERE s.bank = b.bank AND s.kind = 'ERROR') AS failures
               FROM unnest(%s::text[]) AS b(bank)""",
            list(BANKS),
        ),
        "cost": await db.row(
            """SELECT coalesce(sum(cost_usd), 0)::float AS total_usd, count(*) AS calls,
                 count(*) FILTER (WHERE error IS NOT NULL) AS failed,
                 coalesce(sum(cost_usd) FILTER (WHERE run_pk IS NULL), 0)::float AS preparation_usd FROM llm_calls"""
        ),
        "cost_by_purpose": await db.rows(
            """SELECT purpose, model, count(*) AS calls, sum(cost_usd)::float AS cost_usd,
                 avg(milliseconds)::int AS milliseconds FROM llm_calls GROUP BY 1, 2 ORDER BY 4 DESC"""
        ),
    }


@staff.get("/cases")
async def all_cases(user: Admin, run: int | None = None) -> list[dict]:
    return await views.case_list(user, run)


@staff.get("/cases/{case_pk}")
async def any_case(user: Admin, case_pk: int) -> dict:
    found = await live.case_detail(user, case_pk)
    if not found:
        raise HTTPException(404, "There is no such case")
    return found


@staff.get("/cases/{case_pk}/rules")
async def any_case_rules(user: Admin, case_pk: int) -> dict:
    found = await live.case_rules(user, case_pk)
    if not found:
        raise HTTPException(404, "There is no such case")
    return found


@staff.get("/live")
async def live_work(user: Admin) -> list[dict]:
    return await live.boards(user)


@staff.get("/messages")
async def answered_messages(user: Admin, run: int | None = None) -> list[dict]:
    """Messages that needed no case, with the answer they got."""
    return await db.rows(
        """SELECT m.id, m.bank, m.at, m.reply, m.payload->>'text' AS text, m.payload->'customer'->>'name' AS customer,
                  m.understanding->>'kind' AS kind, r.run_id, r.id AS run,
                  coalesce((SELECT sum(cost_usd) FROM llm_calls l WHERE l.run_pk = m.run_pk AND l.message_id = m.id), 0)::float
                    AS cost_usd
           FROM messages m JOIN runs r ON r.id = m.run_pk
           WHERE m.case_pk IS NULL AND (%s::bigint IS NULL OR m.run_pk = %s) ORDER BY m.run_pk DESC, m.at DESC LIMIT 200""",
        run,
        run,
    )


@staff.get("/failures")
async def failures(user: Admin) -> list[dict]:
    """Everything that went wrong, and what is still waiting because of it."""
    return await db.rows(
        """SELECT * FROM (
             SELECT s.real_at AS at, 'Bank or case' AS source, s.title, s.reason, s.bank, c.case_id, c.id AS case_link, r.run_id
               FROM steps s LEFT JOIN cases c ON c.id = s.case_pk JOIN runs r ON r.id = s.run_pk WHERE s.kind = 'ERROR'
             UNION ALL
             SELECT e.received_at, 'Event', 'Event ' || e.n || ' (' || e.kind || ') failed', e.error, NULL, NULL,
                    NULL, r.run_id FROM events e JOIN runs r ON r.id = e.run_pk WHERE e.error IS NOT NULL
             UNION ALL
             SELECT e.received_at, 'Event', 'Event ' || e.n || ' (' || e.kind || ') is waiting', e.waits_for, NULL, NULL,
                    NULL, r.run_id FROM events e JOIN runs r ON r.id = e.run_pk
               WHERE e.handled_at IS NULL AND e.waits_for IS NOT NULL
             UNION ALL
             SELECT u.received_at, 'Event', 'Event ' || (u.payload->>'n') || ' (' || (u.payload->>'kind') || ') has no certain run',
                    coalesce(u.reason, 'It was not looked at yet'), NULL, NULL, NULL, u.payload->>'run_id' FROM unplaced_events u
             UNION ALL
             SELECT l.at, 'Language model', l.purpose || ' failed on ' || l.model, l.error, NULL, c.case_id, c.id, r.run_id
               FROM llm_calls l LEFT JOIN cases c ON c.id = l.case_pk LEFT JOIN runs r ON r.id = l.run_pk
               WHERE l.error IS NOT NULL
           ) AS all_failures ORDER BY at DESC LIMIT 200"""
    )


@staff.get("/officers")
async def officers(user: Admin) -> list[dict]:
    return await db.rows(
        "SELECT id, email, name, bank, status, created_at FROM users WHERE role = 'BANK' ORDER BY status = 'PENDING' DESC, id DESC"
    )


class StatusForm(BaseModel):
    status: str = Field(pattern="^(APPROVED|SUSPENDED)$")


@staff.put("/officers/{officer_id}")
async def set_status(user: Admin, officer_id: int, form: StatusForm) -> dict:
    """Approve or suspend portal access. The engine keeps handling that bank's cases either way."""
    changed = await db.row(
        "UPDATE users SET status = %s WHERE id = %s AND role = 'BANK' RETURNING id, status", form.status, officer_id
    )
    if not changed:
        raise HTTPException(404, "There is no such officer")
    return changed
