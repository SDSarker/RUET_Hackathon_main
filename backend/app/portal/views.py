"""What a reader may see of a case.

A case can cross two banks. Each bank sees the whole story of its own customers and accounts. Of the
other bank it sees only what it needs to follow the money: that an account there was involved, the
amounts, and whether money was frozen. Names, reasons and signals about another bank's customer stay
with that bank (City Notice 2: seeing a record is not permission to share it). Admins see everything.
"""

import re

from app import db
from app.engine.casefile import SAME_VICTIM
from app.engine.records import BANK_BY_PREFIX, bank_of
from app.engine.run import DHAKA
from app.portal.auth import User

_ACCOUNT = re.compile(r"\b(?:" + "|".join(BANK_BY_PREFIX) + r")-\d+\b")
# The bank of the victim who wrote, or else of the first reporter.
HOME_BANK = """coalesce((SELECT r->>'bank' FROM jsonb_array_elements(c.state->'reporters') WITH ORDINALITY AS x(r, n)
     WHERE (r->>'owner')::boolean ORDER BY n LIMIT 1), c.state->'reporters'->0->>'bank')"""
# What another bank's steps are called. Their own titles can carry a name or a suspicion.
SAFE_TITLES = {
    "MESSAGE": "A customer of {bank} wrote",
    "LOOKUP": "{bank} records were checked",
    "DECISION": "An account at {bank} was assessed",
    "ACTION": "A request was sent to {bank}",
    "RESULT": "{bank} answered, or its freeze changed",
    "ERROR": "A request to {bank} failed",
}
HIDDEN_REASON = "Details are kept by the bank concerned"


def mask_account(account_id: str, bank: str | None) -> str:
    """DW-0090 becomes DW-••90 for every other bank."""
    if bank is None or not _ACCOUNT.fullmatch(account_id) or bank_of(account_id) == bank:
        return account_id
    prefix, number = account_id.split("-")
    return f"{prefix}-••{number[-2:]}"


def mask_text(text: str, bank: str | None) -> str:
    return _ACCOUNT.sub(lambda m: mask_account(m.group(), bank), text)


async def case_list(user: User, run: int | None, limit: int = 200, case_pk: int | None = None) -> list[dict]:
    """Newest first. The bank filter is part of the query, so nothing else ever leaves the database."""
    found = await db.rows(
        f"""SELECT c.id, c.case_id, c.kind, c.status, c.outcome, c.title, c.banks, c.unsure, c.opened_at, c.closed_at,
                  {HOME_BANK} AS home_bank, r.run_id, r.id AS run, r.status AS run_status,
                  coalesce((SELECT sum(stolen) FROM case_flows f JOIN case_accounts v ON v.case_pk = f.case_pk
                     AND v.account_id = f.from_account AND v.role = 'VICTIM' WHERE f.case_pk = c.id), 0) AS stolen,
                  coalesce((SELECT sum(amount) FROM freezes f WHERE f.case_pk = c.id
                     AND f.status IN ('ACTIVE', 'UNDER_REVIEW')), 0) AS frozen,
                  (SELECT min(expires_at) FROM freezes f WHERE f.case_pk = c.id AND f.status = 'ACTIVE'
                     AND f.kind = 'TEMPORARY') AS freeze_ends,
                  EXISTS (SELECT 1 FROM freezes f WHERE f.case_pk = c.id AND f.status = 'UNDER_REVIEW') AS under_review,
                  ARRAY(SELECT account_id FROM case_accounts a WHERE a.case_pk = c.id AND a.bank = %s
                     AND a.role <> 'VICTIM' ORDER BY stolen_in DESC) AS own_accounts,
                  coalesce((SELECT sum(cost_usd) FROM llm_calls l WHERE l.case_pk = c.id), 0)::float AS cost_usd
           FROM cases c JOIN runs r ON r.id = c.run_pk
           WHERE (%s::text IS NULL OR %s = ANY(c.banks)) AND (%s::bigint IS NULL OR c.run_pk = %s)
             AND (%s::bigint IS NULL OR c.id = %s)
           ORDER BY c.id DESC LIMIT %s""",
        user.bank,
        user.bank,
        user.bank,
        run,
        run,
        case_pk,
        case_pk,
        limit,
    )
    return [_shape_listed(case, user.bank) for case in found]


def _shape_listed(case: dict, bank: str | None) -> dict:
    home, own = case.pop("home_bank"), case.pop("own_accounts")
    if bank and home != bank:
        case["title"] = (
            f"Stolen money traced to {' and '.join(own) or 'your bank'}" if case["kind"] == "THEFT" else "Release request"
        )
        case["unsure"] = [u for u in case["unsure"] if set(_ACCOUNT.findall(u)) & set(own) and mask_text(u, bank) == u]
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
    listed = (await case_list(user, None, 1, case_pk))[0]
    home = bank is None or listed["home_bank"] == bank
    cost = await db.row(
        "SELECT coalesce(sum(cost_usd), 0)::float AS usd, count(*) AS calls FROM llm_calls WHERE case_pk = %s", case_pk
    )
    messages = await _messages(case_pk, bank) if home else []
    keys = await _account_keys(case_pk)
    return listed | {
        "viewer_is_home": home,
        "cost_usd": cost["usd"],
        "llm_calls": cost["calls"],
        "final_answers": final_answers(messages, case["state"]["reporters"]),
        "report_to_bank": mask_text(case["report_to_bank"] or "", bank) if home else None,
        "messages": messages,
        "steps": await _steps(case_pk, bank, home),
        "accounts": await _accounts(case_pk, bank, keys),
        "flows": await _flows(case_pk, bank, keys),
        "freezes": await _freezes(case_pk, bank, keys),
        "linked": await _linked(case_pk, case["run_pk"], bank),
    }


def final_answers(messages: list[dict], reporters: list[dict]) -> list[dict]:
    """Who heard how the case ended, and in which way. A relative and the owner get different words."""
    owners = {r["message_id"] for r in reporters if r["owner"]}
    found = []
    for message in messages:
        last = next((line for line in reversed(message["talk"]) if line["kind"] in ("CLOSED", "FINAL")), None)
        if last:
            found.append({
                "message_id": message["id"], "to": message["customer"], "owner": message["id"] in owners, "at": last["at"],
                "way": "CLOSED_CASE" if last["kind"] == "CLOSED" else "DIRECT_REPLY", "text": last["text"],
            })  # fmt: skip
    return found


async def _messages(case_pk: int, bank: str | None) -> list[dict]:
    messages = await db.rows(
        """SELECT id, bank, at, reply, payload->>'text' AS text, payload->'customer'->>'name' AS customer,
                  understanding->>'summary' AS summary, jsonb_array_length(payload->'attachments') AS files
           FROM messages WHERE case_pk = %s ORDER BY at""",
        case_pk,
    )
    talk = await _conversation(case_pk)
    return [shape_message(m | {"talk": talk.get(m["id"], [])}, bank) for m in messages]


async def _conversation(case_pk: int) -> dict[str, list[dict]]:
    """What was said after each message: our questions, the caller's answers and our replies, oldest first."""
    found = await db.rows(
        """SELECT s.detail->>'message_id' AS message, s.at, 'ASKED' AS kind, s.detail->>'info' AS info, '' AS text, 0 AS files
             FROM steps s WHERE s.case_pk = %(case)s AND s.kind = 'ACTION' AND s.detail ? 'info'
           UNION ALL
           SELECT a.request->>'message_id', a.ready_at, a.result->>'status', a.request->>'info', coalesce(a.result->>'text', ''),
                  coalesce(jsonb_array_length(a.result->'attachments'), 0)
             FROM actions a WHERE a.case_pk = %(case)s AND a.type = 'ASK_CALLER' AND a.status = 'DONE'
           UNION ALL
           SELECT m.id, e.at, 'AVAILABLE', e.payload->>'info', e.payload->>'text', jsonb_array_length(e.payload->'attachments')
             FROM events e JOIN messages m ON m.run_pk = e.run_pk AND m.id = e.payload->>'message_id'
             WHERE m.case_pk = %(case)s AND e.kind = 'CALLER_UPDATE'
           UNION ALL
           SELECT s.message_id, s.at, CASE WHEN s.detail ? 'final' THEN 'FINAL' ELSE 'REPLIED' END, NULL, s.reason, 0
             FROM steps s WHERE s.case_pk = %(case)s AND s.title = 'Replied to the caller'
           UNION ALL
           SELECT c.state->'reporters'->0->>'message_id', c.closed_at, 'CLOSED', NULL, c.message_to_caller, 0
             FROM cases c WHERE c.id = %(case)s AND c.status = 'CLOSED' AND c.message_to_caller IS NOT NULL
           ORDER BY at""",
        case=case_pk,
    )
    talk: dict[str, list[dict]] = {}
    for line in found:
        if line["info"] == "ONE_TIME_CODE" and line["text"]:
            line["text"] = "(a one-time code)"  # a code is a secret, also from an officer
        talk.setdefault(line.pop("message"), []).append(line)
    return talk


def shape_message(message: dict, bank: str | None) -> dict:
    """A relative may write from another bank. That bank's customer stays that bank's secret."""
    if bank in (None, message["bank"]):
        for line in message["talk"]:
            line["text"] = mask_text(line["text"], bank)
        return message
    # That they got a final answer may be known here, but not its words.
    talk = [line | {"text": HIDDEN_REASON} for line in message["talk"] if line["kind"] in ("CLOSED", "FINAL")]
    hidden = {"customer": f"A customer of {message['bank']}", "text": HIDDEN_REASON, "summary": "", "reply": None, "files": 0,
              "talk": talk}  # fmt: skip
    return message | hidden


async def _account_keys(case_pk: int) -> dict[str, str]:
    """A key for each account in a case. Two shortened numbers can look the same, and the keys still tell them apart."""
    found = await db.rows(
        """SELECT account_id FROM (SELECT account_id FROM case_accounts WHERE case_pk = %(case)s
             UNION SELECT from_account FROM case_flows
             WHERE case_pk = %(case)s UNION SELECT to_account FROM case_flows WHERE case_pk = %(case)s
           UNION SELECT account_id FROM freezes WHERE case_pk = %(case)s) AS a ORDER BY md5(account_id)""",
        case=case_pk,
    )
    return {a["account_id"]: f"account-{number}" for number, a in enumerate(found, 1)}


def shape_flow(flow: dict, bank: str | None) -> dict:
    """A transfer between two other banks is known by its amount only, not by an id that could be looked up."""
    if bank not in (None, flow["from_bank"], flow["to_bank"]):
        flow["ref"] = f"{flow['from_bank']} to {flow['to_bank']}, {flow['at'].astimezone(DHAKA):%H:%M:%S}"
    for side in ("from_account", "to_account"):
        flow[side] = mask_account(flow[side], bank)
    return flow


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
        step["title"] = SAFE_TITLES[step["kind"]].format(bank=step["bank"]) if foreign else mask_text(step["title"], bank)
        if foreign or about_caller:
            step |= {"reason": HIDDEN_REASON, "unsure": "", "detail": {}, "evidence": []}
        else:
            step["reason"] = mask_text(step["reason"], bank)
            step["unsure"] = mask_text(step["unsure"], bank)
            step["evidence"] = [mask_account(e, bank) for e in step["evidence"]]
            step["detail"] = {"signals": step["detail"].get("signals")} if step["detail"].get("signals") else {}
        shown.append(step)
    return shown


async def _accounts(case_pk: int, bank: str | None, keys: dict[str, str]) -> list[dict]:
    accounts = await db.rows(
        """SELECT a.*, k.should_be AS corrected_to, k.reason AS correction FROM case_accounts a
           LEFT JOIN corrections k USING (case_pk, account_id) WHERE a.case_pk = %s ORDER BY stolen_in DESC""",
        case_pk,
    )
    for account in accounts:
        account["key"] = keys[account["account_id"]]
        account["own"] = bank is None or account["bank"] == bank
        if not account["own"]:
            account |= {"signals": [], "score": None, "role": "VICTIM" if account["role"] == "VICTIM" else "INVOLVED",
                        "corrected_to": None, "correction": None}  # fmt: skip
        account["account_id"] = mask_account(account["account_id"], bank)
    return accounts


async def _flows(case_pk: int, bank: str | None, keys: dict[str, str]) -> list[dict]:
    flows = await db.rows("SELECT * FROM case_flows WHERE case_pk = %s ORDER BY at, ref", case_pk)
    ends = [{"from_key": keys[flow["from_account"]], "to_key": keys[flow["to_account"]]} for flow in flows]
    return [shape_flow(flow, bank) | ids for flow, ids in zip(flows, ends, strict=True)]


async def _freezes(case_pk: int, bank: str | None, keys: dict[str, str]) -> list[dict]:
    freezes = await db.rows("SELECT * FROM freezes WHERE case_pk = %s ORDER BY at", case_pk)
    return [f | {"account_id": mask_account(f["account_id"], bank), "key": keys[f["account_id"]]} for f in freezes]


async def _linked(case_pk: int, run_pk: int, bank: str | None) -> list[dict]:
    """Other victims whose money reached the same account, when at least one of the two cases suspects it.

    A second case of the same victim is not another victim, so it is left out.
    """
    found = await db.rows(
        f"""SELECT c.id, c.case_id, c.title, a.account_id, c.banks, {HOME_BANK} AS home_bank
           FROM case_accounts mine JOIN case_accounts a ON a.account_id = mine.account_id AND a.case_pk <> mine.case_pk
           JOIN cases c ON c.id = a.case_pk JOIN cases me ON me.id = mine.case_pk
           WHERE mine.case_pk = %s AND 'SUSPECT' IN (mine.role, a.role) AND 'VICTIM' NOT IN (mine.role, a.role)
             AND c.run_pk = %s AND NOT {SAME_VICTIM}""",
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
