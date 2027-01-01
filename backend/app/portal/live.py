"""What is going on right now, for the panels: which step each open case is at, and what it waits for.

It only reads. The same rules as in `views` hold: another bank's customer and the reasons about them stay hidden.
"""

import time
from datetime import UTC, date, datetime, timedelta

from app import db
from app.engine.records import bank_of
from app.engine.run import DHAKA
from app.llm.gemini import working
from app.portal import views
from app.portal.auth import User
from app.portal.views import HOME_BANK, case_list, mask_text
from app.rules.library import is_valid, run_library
from app.rules.model import DocumentRule
from app.rules.resolve import bank_rule, in_force

RUN_FIELDS = "id, run_id, status, starts_at, ends_at, seconds_per_minute, clock_started"


def city_now(run: dict) -> datetime | None:
    """The run's city time, which stops when the run ends."""
    if not run["clock_started"] or not run["starts_at"]:
        return None
    real = (datetime.now(UTC) - run["clock_started"]).total_seconds()
    now = run["starts_at"] + timedelta(minutes=real / (run["seconds_per_minute"] or 9))
    return (min(now, run["ends_at"]) if run["ends_at"] else now).astimezone(DHAKA)


async def boards(user: User) -> list[dict]:
    """Every running run, the newest first. Up to two run at once. A bank sees in each only its own part."""
    return [
        await _board(user, r) for r in await db.rows(f"SELECT {RUN_FIELDS} FROM runs WHERE status = 'RUNNING' ORDER BY id DESC")
    ]


async def _board(user: User, run: dict) -> dict:
    """Messages without a case yet, and every open case with its present step."""
    now = city_now(run)
    arriving = await db.rows(
        """SELECT id, bank, at, payload->>'text' AS text, payload->'customer'->>'name' AS customer,
                  understanding->>'kind' AS kind FROM messages
           WHERE run_pk = %s AND case_pk IS NULL AND reply IS NULL AND (%s::text IS NULL OR bank = %s) ORDER BY at DESC LIMIT 20""",
        run["id"],
        user.bank,
        user.bank,
    )
    for message in arriving:
        message["thinking"] = _thinking(run["id"], message_id=message["id"])
        message["text"] = mask_text(message["text"], user.bank)
    cases = [c for c in await case_list(user, run["id"]) if c["status"] == "OPEN"]
    at_work = await activity([c["id"] for c in cases], user.bank, {c["id"] for c in cases if _home(c, user.bank)})
    return {
        "run": {k: run[k] for k in ("id", "run_id", "status", "starts_at", "ends_at", "seconds_per_minute")} | {"now": now},
        "arriving": arriving,
        "cases": [c | {"activity": at_work[c["id"]]} for c in cases],
    }


async def case_detail(user: User, case_pk: int) -> dict | None:
    """A case as `views` shows it, and what is happening to it at this moment."""
    case = await views.case_detail(user, case_pk)
    if case:
        now = await activity([case_pk], user.bank, {case_pk} if case["viewer_is_home"] else set())
        case["activity"] = now[case_pk]
    return case


def _home(case: dict, bank: str | None) -> bool:
    return bank is None or case["home_bank"] == bank


def _thinking(run_pk: int, case_pk: int | None = None, message_id: str | None = None) -> dict | None:
    """The model call that is going on for this case or message."""
    for purpose, since in list(working.values()):
        if purpose.run_pk == run_pk and (
            (case_pk and purpose.case_pk == case_pk) or (message_id and purpose.message_id == message_id)
        ):
            return {"purpose": purpose.name, "seconds": round(time.monotonic() - since, 1)}
    return None


async def activity(cases: list[int], bank: str | None, home: set[int]) -> dict[int, dict]:
    """For each case: the stage it reached, the requests without an answer yet, and the model's work."""
    if not cases:
        return {}
    facts = await db.rows(
        """SELECT c.id, c.run_pk, c.status,
                  EXISTS (SELECT 1 FROM case_flows f WHERE f.case_pk = c.id) AS traced,
                  EXISTS (SELECT 1 FROM case_accounts a WHERE a.case_pk = c.id AND a.role <> 'VICTIM') AS judged,
                  EXISTS (SELECT 1 FROM freezes f WHERE f.case_pk = c.id AND f.status IN ('ACTIVE', 'UNDER_REVIEW')) AS frozen,
                  EXISTS (SELECT 1 FROM steps s WHERE s.case_pk = c.id AND s.kind = 'DECISION') AS decided
           FROM cases c WHERE c.id = ANY(%s)""",
        cases,
    )
    pending = await db.rows(
        """SELECT a.case_pk, a.type, a.status, a.ready_at, a.request->>'info' AS info, a.request->>'account_id' AS account,
                  (a.request->>'amount')::int AS amount
           FROM actions a WHERE a.case_pk = ANY(%s) AND a.status IN ('SENDING', 'UNKNOWN', 'STARTED') ORDER BY a.created_at""",
        cases,
    )
    found = {}
    for case in facts:
        waiting = []
        for action in (a for a in pending if a["case_pk"] == case["id"]):
            at_bank = bank_of(action["account"]) if action["account"] else None
            if case["id"] not in home and at_bank != bank:
                continue  # what is asked of another bank or its customer is not this bank's business
            waiting.append({
                "type": action["type"], "info": action["info"], "bank": at_bank, "amount": action["amount"],
                "account": mask_text(action["account"], bank) if action["account"] else None,
                "ready_at": action["ready_at"], "unclear": action["status"] != "STARTED",
            })  # fmt: skip
        stage = "CLOSED" if case["status"] == "CLOSED" else "FROZEN" if case["frozen"] else "JUDGED" if case["judged"] else (
            "TRACED" if case["traced"] or case["decided"] else "REPORTED")  # fmt: skip
        found[case["id"]] = {
            "stage": stage, "waiting": waiting,
            "thinking": _thinking(case["run_pk"], case_pk=case["id"]) if case["id"] in home else None,
        }  # fmt: skip
    return found


async def case_rules(user: User, case_pk: int) -> dict | None:
    """The freeze rules of every bank on the case as they stand in its run, and the documents that were cited.

    How a bank wants to be asked for a freeze concerns everybody on the case, and says nothing about a customer.
    The full text of a document stays with its own bank; the City's documents are for all.
    """
    case = await db.row(
        f"""SELECT c.id, c.banks, c.opened_at, r.id AS run_pk, {", ".join("r." + f for f in RUN_FIELDS.split(", ")[1:])}
            FROM cases c JOIN runs r ON r.id = c.run_pk WHERE c.id = %s AND (%s::text IS NULL OR %s = ANY(c.banks))""",
        case_pk,
        user.bank,
        user.bank,
    )
    if not case:
        return None
    today: date = (city_now(case) or case["opened_at"].astimezone(DHAKA)).date()
    library = await run_library(case["run_pk"])
    rules = [bank_rule(bank, library, today).model_dump() for bank in case["banks"]]
    cited = await db.rows(
        """SELECT DISTINCT unnest(documents) AS id FROM steps WHERE case_pk = %(case)s
           UNION SELECT basis FROM freezes WHERE case_pk = %(case)s""",
        case=case_pk,
    )
    wanted = {c["id"] for c in cited} | {source for rule in rules for source in rule["sources"]}
    current = {d["id"] for d in in_force(library, today)}
    return {
        "today": today,
        "rules": rules,
        "documents": [
            {
                "id": d["id"], "issuer": d["issuer"], "title": d["title"], "effective": d["effective"], "replaces": d["replaces"],
                "in_force": d["id"] in current, "rule": _whole(d["rule"]),
                "body": d["body"] if user.bank is None or d["issuer"] in (user.bank, "CITY") else None,
            }
            for d in library if d["id"] in wanted
        ],
    }  # fmt: skip


def _whole(rule: dict | None) -> dict | None:
    """A stored rule with every field. One that was saved without the optional fields lacks them."""
    return DocumentRule.model_validate(rule).model_dump() if rule and is_valid(rule) else None


async def alerts(bank: str) -> list[dict]:
    """Accounts at this bank that a case which began at another bank suspects. Each is told to the bank that holds it."""
    return await db.rows(
        f"""SELECT * FROM (
              SELECT c.id AS case_link, c.case_id, c.status AS case_status, r.run_id, a.account_id, a.stolen_in, a.score,
                     {HOME_BANK} AS home_bank, k.should_be AS corrected_to,
                     coalesce((SELECT sum(amount) FROM freezes f WHERE f.case_pk = c.id AND f.account_id = a.account_id
                        AND f.status IN ('ACTIVE', 'UNDER_REVIEW')), 0)::int AS frozen,
                     coalesce((SELECT min(s.at) FROM steps s WHERE s.case_pk = c.id AND s.kind = 'DECISION'
                        AND a.account_id = ANY(s.evidence)), c.opened_at) AS at
              FROM case_accounts a JOIN cases c ON c.id = a.case_pk JOIN runs r ON r.id = c.run_pk
              LEFT JOIN corrections k ON k.case_pk = a.case_pk AND k.account_id = a.account_id
              WHERE a.bank = %s AND a.role = 'SUSPECT' AND %s = ANY(c.banks)
            ) AS found WHERE home_bank <> %s ORDER BY case_link DESC LIMIT 100""",
        bank,
        bank,
        bank,
    )
