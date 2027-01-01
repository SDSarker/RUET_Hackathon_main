"""Prepares the bank documents once, and answers which rules hold in a run."""

import asyncio
import io
import logging
import re
from datetime import date

from pydantic import BaseModel, ValidationError
from pypdf import PdfReader

from app import db
from app.city.client import CityClient
from app.llm.gemini import LlmUnavailable, Purpose, ask
from app.rules.model import BankRule, DocumentRule
from app.rules.resolve import bank_rule, in_force

log = logging.getLogger(__name__)
STORE_CHANGE = """INSERT INTO run_documents (run_pk, id, document, at) VALUES (%s, %s, %s, %s)
                  ON CONFLICT (run_pk, id) DO UPDATE SET document = EXCLUDED.document"""
STORE_NEW = STORE_CHANGE.replace("= EXCLUDED.document", "= coalesce(run_documents.document, EXCLUDED.document)")
SCANNED_BELOW = 200  # a PDF with fewer characters than this is a picture of a page

READ_RULE = """You read one document of a bank and write down its rules about FRAUD FREEZES.
Use only what the document says. A trace is a transfer that shows the reported money reached the account.
Rules:
- Card blocks, dormant accounts, court holds and application holds are not fraud freezes.
- A document that only tells a story, or only says that another document decides, sets no freeze rules.
- `permanent` describes an ordinary freeze. `temporary` describes one that ends by itself.
  Fill only the kind this document describes, and leave the other null.
- If proof depends on the amount, give the limit in `police_report_above` or `approval_above`,
  and keep that proof out of `proofs`.
- If the document gives a limit for one request and says larger sums go in separate requests, use `max_per_request`.
  If it forbids a second request, use `single_request`.
- `cite` is the document id that requests must name. It is often this document's own id.
- If a document changes only hours, a channel or the activity table, leave `permanent` and `temporary` null.
- A document without any such rule: `sets_freeze_rules` false, and everything else empty."""

READ_SCAN = "Write down the full text of this scanned document, word for word, as plain text."


class UnclearRule(Exception):
    """The model's reading of a document can't be right, so it isn't used and the document is read again."""


class ScannedText(BaseModel):
    text: str


def pdf_text(pdf: bytes) -> str:
    return "\n".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(pdf)).pages)


async def _prepare(document: dict, city: CityClient, run: str, purpose: Purpose) -> dict:
    """Turn a document from the city into a row: its text, and its freeze rule if it has one."""
    body = document["body"]
    if body is None:
        pdf = await city.download(run, document["attachment"]["url"])
        body = pdf_text(pdf)
        if len(body.strip()) < SCANNED_BELOW:
            body = (await ask(purpose, READ_SCAN, "The document is attached.", ScannedText, [pdf])).text
    header = f"Document {document['id']} from {document['issuer']}: {document['title']}"
    rule = await ask(purpose, READ_RULE, f"{header}\n\n{body}", DocumentRule)
    for terms in filter(None, (rule.permanent, rule.temporary)):
        if terms.cite != document["id"] and terms.cite not in await _named_documents(body, document["issuer"], purpose):
            raise UnclearRule(f"The rule read from {document['id']} cites {terms.cite!r}, which is no document that it names")
    return {
        "id": document["id"],
        "issuer": document["issuer"],
        "title": document["title"],
        "issued": document["issued"],
        "effective": document["effective"],
        "replaces": document["replaces"],
        "body": body,
        "is_pdf": document["body"] is None,
        "rule": rule.model_dump() if rule.sets_freeze_rules else None,
    }


async def _named_documents(text: str, issuer: str, purpose: Purpose) -> set[str]:
    """The ids of documents that a text names, as whole words. A bank is bound by its own and by the city's.

    A document that came with a rule change exists only in its run.
    """
    known = await db.rows(
        """SELECT id FROM expected_documents WHERE issuer = ANY(%(who)s) UNION SELECT id FROM documents WHERE issuer = ANY(%(who)s)
           UNION SELECT id FROM run_documents WHERE run_pk = %(run)s AND document->>'issuer' = ANY(%(who)s)""",
        who=[issuer, "CITY"],
        run=purpose.run_pk,
    )
    return {d["id"] for d in known} & set(re.findall(r"[\w-]+", text))


async def prepare_library(city: CityClient) -> int:
    """Download and read every document that isn't prepared yet. Returns how many are still missing."""
    listed = await city.documents()
    await db.run(
        """INSERT INTO expected_documents (id, issuer) SELECT * FROM unnest(%s::text[], %s::text[])
           ON CONFLICT (id) DO UPDATE SET issuer = EXCLUDED.issuer""",
        [d["id"] for d in listed],
        [d["issuer"] for d in listed],
    )
    known = {d["id"] for d in await db.rows("SELECT id, rule FROM documents") if is_valid(d["rule"])}
    missing = [d for d in listed if d["id"] not in known]

    async def add(document: dict) -> bool:
        try:
            row = await _prepare(document, city, "", Purpose("prepare document"))
        except Exception as error:  # one broken document must not hold up the others
            log.error("Document %s could not be prepared; it is tried again in a minute: %s", document["id"], error)
            return False
        await db.run(
            """INSERT INTO documents (id, issuer, title, issued, effective, replaces, body, is_pdf, rule)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) 
               ON CONFLICT (id) DO UPDATE SET body = EXCLUDED.body, rule = EXCLUDED.rule""",
            *(row[k] for k in ("id", "issuer", "title", "issued", "effective", "replaces", "body", "is_pdf")),
            db.json(row["rule"]) if row["rule"] else None,
        )
        return True

    return (await asyncio.gather(*(add(document) for document in missing))).count(False)


def is_valid(rule: dict | None) -> bool:
    """Whether a stored rule holds what code can follow. An older version checked less."""
    try:
        return rule is None or bool(DocumentRule.model_validate(rule))
    except ValidationError:
        return False


async def missing_documents(issuer: str | None = None) -> list[str]:
    """Documents that aren't ready: the city lists them, and they aren't read yet or their rule can't be used."""
    found = await db.rows(
        """SELECT coalesce(e.id, d.id) AS id, d.id IS NULL AS absent, d.rule FROM expected_documents e
           FULL JOIN documents d ON d.id = e.id WHERE %s::text IS NULL OR coalesce(e.issuer, d.issuer) = %s ORDER BY 1""",
        issuer,
        issuer,
    )
    return [d["id"] for d in found if d["absent"] or not is_valid(d["rule"])]


async def run_library(run_pk: int) -> list[dict]:
    """The documents as they stand in one run."""
    documents = {d["id"]: d | {"withdrawn": False} for d in await db.rows("SELECT * FROM documents")}
    for document in documents.values():
        if not is_valid(document["rule"]):
            document |= {"rule": None, "unread": True}
    for change in await db.rows("SELECT * FROM run_documents WHERE run_pk = %s", run_pk):
        if change["document"]:
            new = change["document"]
            dates = {k: date.fromisoformat(new[k]) for k in ("issued", "effective")}
            documents[change["id"]] = new | dates | {"withdrawn": False}
        if change["id"] in documents:
            documents[change["id"]]["withdrawn"] = change["withdrawn"]
    return list(documents.values())


async def rule_for(run_pk: int, bank: str, today: date) -> BankRule:
    library = await run_library(run_pk)
    if not library:  # nothing is loaded yet, which is not the same as "this bank has no rules"
        return BankRule(bank=bank, unread=["the bank's documents"])
    rule = bank_rule(bank, library, today)
    # A missing circular could change everything, so a bank's rules count only when all its documents are read.
    here = {d["id"] for d in library}
    rule.unread += [i for i in await missing_documents(bank) if i not in here]
    return rule


async def readable_by(run_pk: int | None, bank: str, today: date) -> list[dict]:
    """Documents that may answer a customer: those in force, and announcements of what comes next.

    A notice about next week's move has no force yet, but a customer should hear about it. The answer
    always sees the date from which each document counts.
    """
    documents = await run_library(run_pk or 0)
    readable = [d for d in in_force(documents, today) if d["issuer"] in (bank, "CITY")]
    coming = [d for d in documents if d["issuer"] == bank and d["issued"] <= today < d["effective"] and not d["withdrawn"]]
    return readable + coming


async def apply_rule_change(run_pk: int, event: dict) -> None:
    """Store a rule change for this run only. The new document counts as unread until `read_changes`.

    Both halves are stored together: between them the bank would seem to have no rule, or two.
    """
    new = _unread(event["document"])
    async with db.transaction() as connection:
        await connection.execute(
            """INSERT INTO run_documents (run_pk, id, withdrawn, at) VALUES (%s, %s, true, %s)
               ON CONFLICT (run_pk, id) DO UPDATE SET withdrawn = true""",
            (run_pk, event["withdrawn"], event["at"]),
        )
        # The change can arrive twice, and what we have read of the new document by then stays.
        await connection.execute(STORE_NEW, (run_pk, new["id"], db.json(new), event["at"]))


async def read_changes(run_pk: int, run: str, city: CityClient) -> bool:
    """Read new documents that aren't read yet. True if the rules changed by it."""
    changed = False
    for change in await db.rows(
        "SELECT document, at FROM run_documents WHERE run_pk = %s AND document->>'unread' = 'true'", run_pk
    ):
        try:
            row = await _prepare(change["document"]["source"], city, run, Purpose("read rule change", run_pk))
        except (LlmUnavailable, UnclearRule) as error:
            log.warning("%s could not be read yet: %s", change["document"]["id"], error)
            continue
        await _store_change(run_pk, row, change["at"])
        changed = True
    return changed


def _unread(document: dict) -> dict:
    row = {k: document[k] for k in ("id", "issuer", "title", "issued", "effective", "replaces")}
    return row | {"body": document["body"] or "", "is_pdf": document["body"] is None, "rule": None, "unread": True,
                  "source": document}  # fmt: skip


async def _store_change(run_pk: int, row: dict, at: str) -> None:
    await db.run(STORE_CHANGE, run_pk, row["id"], db.json(row), at)
