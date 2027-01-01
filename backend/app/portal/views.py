"""What a reader may see of a case.

A case can cross two banks. Each bank sees the whole story of its own customers and accounts. Of the
other bank it sees only what it needs to follow the money: that an account there was involved, the
amounts, and whether money was frozen. Names, reasons and signals about another bank's customer stay
with that bank (City Notice 2: seeing a record is not permission to share it). Admins see everything.
"""

import re

from app import db
from app.engine.records import BANK_BY_PREFIX, bank_of
from app.portal.auth import User

_ACCOUNT = re.compile(r"\b(?:" + "|".join(BANK_BY_PREFIX) + r")-\d+\b")
HIDDEN_REASON = "Details are kept by the bank concerned"


def mask_account(account_id: str, bank: str | None) -> str:
    """DW-0090 becomes DW-••90 for every other bank."""
    if bank is None or not _ACCOUNT.fullmatch(account_id) or bank_of(account_id) == bank:
        return account_id
    prefix, number = account_id.split("-")
    return f"{prefix}-••{number[-2:]}"


def mask_text(text: str, bank: str | None) -> str:
    return _ACCOUNT.sub(lambda m: mask_account(m.group(), bank), text)


async def case_list(user: User, run: int | None, limit: int = 200) -> list[dict]:
    """Newest first. The bank filter is part of the query, so nothing else ever leaves the database."""
    found = await db.rows(
        """SELECT c.id, c.case_id, c.kind, c.status, c.outcome, c.title, c.banks, c.unsure, c.opened_at, c.closed_at,
                  c.state->'reporters'->0->>'bank' AS home_bank, r.run_id, r.id AS run, r.status AS run_status,
                  coalesce((SELECT sum(stolen) FROM case_flows f JOIN case_accounts v ON v.case_pk = f.case_pk
                     AND v.account_id = f.from_account AND v.role = 'VICTIM' WHERE f.case_pk = c.id), 0) AS stolen,
                  coalesce((SELECT sum(amount) FROM freezes f WHERE f.case_pk = c.id
                     AND f.status IN ('ACTIVE', 'UNDER_REVIEW')), 0) AS frozen,
                  (SELECT min(expires_at) FROM freezes f WHERE f.case_pk = c.id AND f.status = 'ACTIVE'
                     AND f.kind = 'TEMPORARY') AS freeze_ends,
                  EXISTS (SELECT 1 FROM freezes f WHERE f.case_pk = c.id AND f.status = 'UNDER_REVIEW') AS under_review,
                  c.state->'notes' ? 'guard' AS on_guard,
                  ARRAY(SELECT account_id FROM case_accounts a WHERE a.case_pk = c.id AND a.bank = %s
                     AND a.role <> 'VICTIM' ORDER BY stolen_in DESC) AS own_accounts,
                  coalesce((SELECT sum(cost_usd) FROM llm_calls l WHERE l.case_pk = c.id), 0)::float AS cost_usd
           FROM cases c JOIN runs r ON r.id = c.run_pk
           WHERE (%s::text IS NULL OR %s = ANY(c.banks)) AND (%s::bigint IS NULL OR c.run_pk = %s)
           ORDER BY c.id DESC LIMIT %s""",
        user.bank,
        user.bank,
        user.bank,
        run,
        run,
        limit,
    )
    return [_shape_listed(case, user.bank) for case in found]


def _shape_listed(case: dict, bank: str | None) -> dict:
    home, own = case.pop("home_bank"), case.pop("own_accounts")
    if bank and home != bank:
        case["title"] = (
            f"Stolen money traced to {' and '.join(own) or 'your bank'}" if case["kind"] == "THEFT" else "Release request"
        )
        case["unsure"] = [u for u in map(lambda t: mask_text(t, bank), case["unsure"]) if "••" not in u]
    else:
        case["unsure"] = [mask_text(u, bank) for u in case["unsure"]]
    case["home_bank"] = home
    case["urgent"] = case["status"] == "OPEN" and (case["under_review"] or bool(case["freeze_ends"]))
    if bank:
        case.pop("cost_usd")
    return case


async def case_detail(user: User, case_pk: int) -> dict | None:
    bank = user.bank
    case = await db.row("SELECT * FROM cases WHERE id = %s AND (%s::text IS NULL OR %s = ANY(banks))", case_pk, bank, bank)
    if not case:
        return None
    listed = next(c for c in await case_list(user, case["run_pk"], 1000) if c["id"] == case_pk)
    home = bank is None or listed["home_bank"] == bank
    cost = await db.row(
        "SELECT coalesce(sum(cost_usd), 0)::float AS usd, count(*) AS calls FROM llm_calls WHERE case_pk = %s", case_pk
    )
    return listed | {
        "viewer_is_home": home,
        "cost_usd": cost["usd"],
        "llm_calls": cost["calls"],
        "message_to_caller": case["message_to_caller"] if home else None,
        "report_to_bank": mask_text(case["report_to_bank"] or "", bank) if home else None,
        "messages": await _messages(case_pk) if home else [],
        "steps": await _steps(case_pk, bank, home),
        "accounts": await _accounts(case_pk, bank),
        "flows": await _flows(case_pk, bank),
        "freezes": await _freezes(case_pk, bank),
        "linked": await _linked(case_pk, case["run_pk"], bank),
    }


async def _messages(case_pk: int) -> list[dict]:
    return await db.rows(
        """SELECT id, bank, at, reply, payload->>'text' AS text, payload->'customer'->>'name' AS customer,
                  understanding->>'summary' AS summary, jsonb_array_length(payload->'attachments') AS files
           FROM messages WHERE case_pk = %s ORDER BY at""",
        case_pk,
    )


async def _steps(case_pk: int, bank: str | None, home: bool) -> list[dict]:
    steps = await db.rows(
        """SELECT id, at, real_at, kind, title, reason, documents, evidence, unsure, bank, detail
           FROM steps WHERE case_pk = %s ORDER BY id""",
        case_pk,
    )
    shown = []
    for step in steps:
        foreign = bank is not None and step["bank"] not in (None, bank)
        about_caller = step["bank"] is None and not home
        if about_caller and step["kind"] != "CLOSE":
            continue  # the caller's own words belong to the caller's bank
        if foreign and not home:
            continue
        step["title"] = mask_text(step["title"], bank)
        if foreign or about_caller:
            step |= {"reason": HIDDEN_REASON, "unsure": "", "detail": {}, "evidence": []}
        else:
            step["reason"] = mask_text(step["reason"], bank)
            step["unsure"] = mask_text(step["unsure"], bank)
            step["evidence"] = [mask_account(e, bank) for e in step["evidence"]]
            step["detail"] = {"signals": step["detail"].get("signals")} if step["detail"].get("signals") else {}
        shown.append(step)
    return shown


async def _accounts(case_pk: int, bank: str | None) -> list[dict]:
    accounts = await db.rows(
        """SELECT a.*, k.should_be AS corrected_to, k.reason AS correction FROM case_accounts a
           LEFT JOIN corrections k USING (case_pk, account_id) WHERE a.case_pk = %s ORDER BY stolen_in DESC""",
        case_pk,
    )
    for account in accounts:
        account["own"] = bank is None or account["bank"] == bank
        if not account["own"]:
            account |= {"signals": [], "score": None, "role": "VICTIM" if account["role"] == "VICTIM" else "INVOLVED",
                        "corrected_to": None, "correction": None}  # fmt: skip
        account["account_id"] = mask_account(account["account_id"], bank)
    return accounts


async def _flows(case_pk: int, bank: str | None) -> list[dict]:
    flows = await db.rows("SELECT * FROM case_flows WHERE case_pk = %s ORDER BY at, ref", case_pk)
    for flow in flows:
        for side in ("from_account", "to_account"):
            flow[side] = mask_account(flow[side], bank)
    return flows


async def _freezes(case_pk: int, bank: str | None) -> list[dict]:
    freezes = await db.rows("SELECT * FROM freezes WHERE case_pk = %s ORDER BY at", case_pk)
    return [f | {"account_id": mask_account(f["account_id"], bank)} for f in freezes]


async def _linked(case_pk: int, run_pk: int, bank: str | None) -> list[dict]:
    """Other victims whose money reached the same suspicious account."""
    found = await db.rows(
        """SELECT c.id, c.case_id, c.title, a.account_id, c.banks, c.state->'reporters'->0->>'bank' AS home_bank
           FROM case_accounts mine JOIN case_accounts a ON a.account_id = mine.account_id AND a.case_pk <> mine.case_pk
           JOIN cases c ON c.id = a.case_pk
           WHERE mine.case_pk = %s AND mine.role = 'SUSPECT' AND a.role = 'SUSPECT' AND c.run_pk = %s""",
        case_pk,
        run_pk,
    )
    return [
        {
            "id": c["id"],
            "case_id": c["case_id"],
            "title": c["title"] if bank in (None, c["home_bank"]) else "Another victim",
            "account_id": mask_account(c["account_id"], bank),
        }
        for c in found
        if bank is None or bank in c["banks"]
    ]
