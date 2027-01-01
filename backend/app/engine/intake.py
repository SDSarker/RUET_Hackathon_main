"""The front desk: reads each message, and decides whether it needs an answer, a case or an old case."""

import asyncio
import logging
import re
from datetime import timedelta

from app import db
from app.city.client import CityError
from app.engine.casefile import CaseFile, CaseState, Reporter, reply, tell
from app.engine.run import Run
from app.engine.signals import taka
from app.engine.theft import THIRD_PARTY_FACTS, payments_that_fit
from app.llm.gemini import LlmUnavailable, Purpose
from app.llm.reading import MessageReading, read_message
from app.llm.writing import RECEIVED, answer_question, write_to_caller
from app.rules.library import readable_by

log = logging.getLogger(__name__)
BANK_NAMES = {
    "BCB": "Byte City Bank",
    "DOEL": "Doel Wallet",
    "NEON": "Neon Bank",
    "OHB": "Old Harbour Bank",
    "SKY": "Skyline Bank",
}
TRANSFER_ID = re.compile(r"\bTX-\d+\b", re.IGNORECASE)
_ACCOUNT = re.compile(r"\b(?:BC|DW|NB|OH|SK)-\d+\b", re.IGNORECASE)


async def read(run: Run, event: dict) -> MessageReading:
    """Understand a message once. After a restart the stored reading is used again."""
    stored = await db.row("SELECT understanding FROM messages WHERE run_pk = %s AND id = %s", run.pk, event["id"])
    if stored and stored["understanding"]:
        return MessageReading.model_validate(stored["understanding"])
    await db.run(
        """INSERT INTO messages (run_pk, id, bank, customer_id, payload, at) VALUES (%s, %s, %s, %s, %s, %s)
           ON CONFLICT DO NOTHING""",
        run.pk,
        event["id"],
        event["bank"],
        event["customer"]["id"],
        db.json(event),
        event["at"],
    )
    pdfs, unsure = await download_all(run, event["attachments"])
    purpose = Purpose("read message", run.pk, event["id"])

    async def reading_with(files: list[bytes]) -> MessageReading | None:
        try:
            return await read_message(purpose, event["text"], event["customer"], event["bank"], files)
        except LlmUnavailable:
            return None

    reading = await reading_with(pdfs)
    if reading is None and len(pdfs) > 1:  # one broken file must not hide the others, so each is tried alone
        alone = await asyncio.gather(*(reading_with([pdf]) for pdf in pdfs))
        good = [pdf for pdf, found in zip(pdfs, alone, strict=True) if found]
        if good:
            reading = (await reading_with(good) if len(good) > 1 else None) or next(filter(None, alone))
            unsure = f"{len(pdfs) - len(good)} of {len(pdfs)} attached files could not be read"
    if reading is None and pdfs:  # and no file may hide the text
        reading, unsure = await reading_with([]), "An attached file could not be read, so only the text was used"
    if reading is None:
        reading, unsure = _plain_reading(event), "The language model was not available, so simple rules read this message"
    for ref in [event["transfer_ref"], *TRANSFER_ID.findall(event["text"])]:
        if ref and ref.upper() not in reading.transfer_ids:
            reading.transfer_ids.insert(0, ref.upper())
    await db.run(
        "UPDATE messages SET understanding = %s WHERE run_pk = %s AND id = %s",
        db.json(reading.model_dump()),
        run.pk,
        event["id"],
    )
    if reading.gives_orders:
        unsure = "The text tries to give the system orders. They were treated as information only"
    await tell(
        run,
        "MESSAGE",
        f"{event['customer']['name']} wrote: {reading.kind.replace('_', ' ').lower()}",
        reading.summary,
        message_id=event["id"],
        bank=event["bank"],
        unsure=unsure,
        detail={"transfers": reading.transfer_ids, "amount": reading.amount, "how": reading.how},
    )
    return reading


async def download_all(run: Run, attachments: list[dict]) -> tuple[list[bytes], str]:
    """The files that could be fetched, and a note when one could not."""
    found, missing = [], []
    for file in attachments:
        try:
            found.append(await run.city.download(run.run_id, file["url"]))
        except CityError as error:
            if error.status >= 500:
                raise
            missing.append(file["id"])
    return found, f"{', '.join(missing)} could not be fetched" if missing else ""


def _plain_reading(event: dict) -> MessageReading:
    """Without the model: treat a message with a transfer as a theft report, and everything else carefully."""
    text = event["text"].lower()
    frozen = any(word in text for word in ("atke", "freeze", "frozen", "release", "আটকে", "ফ্রিজ"))
    lost = bool(event["transfer_ref"]) or any(w in text for w in ("churi", "stolen", "gese", "চুরি"))
    kind = "THEFT_REPORT" if lost else "RELEASE_REQUEST" if frozen else "GENERAL_QUESTION"
    return MessageReading(
        kind=kind,
        language="BANGLA" if re.search("[\u0980-\u09ff]", text) else "BANGLISH",
        about_own_account=True,
        account_ids=[a.upper() for a in _ACCOUNT.findall(event["text"])],
        summary="Read without the language model",
    )


class FrontDesk:
    def __init__(self, run: Run, cases: dict[int, CaseFile]):
        self.run = run
        self.cases = cases
        self._opening = asyncio.Lock()  # two messages about one theft must not open two cases

    async def handle(self, event: dict) -> CaseFile | None:
        """Returns the case that should be looked at next, if there is one."""
        reading = await read(self.run, event)
        known = await db.row("SELECT case_pk, reply FROM messages WHERE run_pk = %s AND id = %s", self.run.pk, event["id"])
        if known["case_pk"]:
            case = self.cases.get(known["case_pk"])
            joined = [r for r in case.state.reporters[1:] if r.message_id == event["id"]] if case else []
            if joined and not known["reply"]:  # stopped between joining the case and answering
                await self._tell_joined(case, joined[0])
            return case
        if known["reply"]:
            return None
        if reading.kind in ("THEFT_REPORT", "PURCHASE_QUARREL", "RELEASE_REQUEST"):
            async with self._opening:
                return await self._case_for(event, reading)
        await self._answer(event, reading)
        return None

    async def acknowledge(self, case: CaseFile, message_id: str) -> None:
        """Tell whoever opened a case that we are on it. Results can take an hour, and silence is frightening."""
        first = case.state.reporters[0]
        if case.status != "OPEN" or message_id != first.message_id:
            return
        message = await db.row("SELECT reply FROM messages WHERE run_pk = %s AND id = %s", self.run.pk, message_id)
        if not message["reply"]:
            await reply(self.run, message_id, RECEIVED.get(first.language, RECEIVED["ENGLISH"]), case.pk)

    # Cases ------------------------------------------------------------------------------------------

    async def _case_for(self, event: dict, reading: MessageReading) -> CaseFile:
        customer = event["customer"]
        reporter = Reporter(
            message_id=event["id"],
            customer_id=customer["id"],
            name=customer["name"],
            bank=event["bank"],
            accounts=customer["accounts"],
            owner=reading.about_own_account,
            language=reading.language,
            summary=reading.summary,
            how="QUARREL" if reading.kind == "PURCHASE_QUARREL" else reading.how,
        )
        release = reading.kind == "RELEASE_REQUEST"
        verified = {} if release else await self._verified_payments(reporter, reading.transfer_ids)
        same = None if release else await self._same_theft(reporter, reading, verified)
        if same and same.status == "OPEN" and await self._join(same, reporter, reading, verified):
            return same
        if same and same.outcome == "REJECTED":
            same = None  # it was refused while we waited to join it
        state = CaseState(
            reporters=[reporter],
            owner_name=reading.owner_name or (customer["name"] if reporter.owner else None),
            claimed_amount=reading.amount,
            claimed_refs=reading.transfer_ids,
            claimed_accounts=[a.upper() for a in reading.account_ids],
        )
        what = "Release request" if release else "Reported theft"
        title = _title(what, reporter, reading)
        case = await CaseFile.open(self.run, "RELEASE" if release else "THEFT", title, state)
        self.cases[case.pk] = case
        if same:
            await self._close_duplicate(case, same)
        return case

    async def _verified_payments(self, reporter: Reporter, refs: list[str]) -> dict[str, str]:
        """The named payments that exist, with the account they left. An owner can only name their own."""
        found = {}
        for ref in refs:
            try:
                transfer = await self.run.city.transfer(self.run.run_id, ref)
            except CityError as error:
                if error.code != "TRANSFER_NOT_FOUND":
                    raise
                continue
            if not reporter.owner or transfer["from_account"] in reporter.accounts:
                found[ref] = transfer["from_account"]
        return found

    async def _same_theft(self, reporter: Reporter, reading: MessageReading, verified: dict[str, str]) -> CaseFile | None:
        """A case about the same loss: the same payment in the records, or the same victim and a fitting amount.

        One person can lose the same amount twice. So a fitting amount is only a possible match, and the
        records must show no other payment that this report could be about.
        """
        refs = set(verified)
        for case in self.cases.values():
            if case.kind != "THEFT" or case.outcome == "REJECTED":
                continue  # a refused case found nothing, so new words deserve a fresh look
            state = case.state
            owner = next((r for r in state.reporters if r.owner), None)
            if reporter.owner and owner and owner.customer_id != reporter.customer_id:
                continue  # two customers who each speak for themselves are two victims, whatever they name
            in_case = await self._payments_in(case)
            shared = refs & in_case
            if any(not owner or verified[ref] in owner.accounts for ref in shared):
                return case
            amounts = (reading.amount, state.claimed_amount)
            fits = not all(amounts) or abs(amounts[0] - amounts[1]) <= 0.1 * max(amounts)
            new_payment = bool(refs and state.claimed_refs)
            own = reporter.owner and owner is not None
            names_victim = same_person(reading.owner_name if not reporter.owner else reporter.name, state.owner_name)
            if names_victim and not own and not all(amounts):
                # Nobody gave an amount to compare, so a name alone must carry it: only the same full name does.
                named = reading.owner_name if not reporter.owner else reporter.name
                names_victim = set(named.lower().split()) == set(state.owner_name.lower().split())
            possible = fits and not new_payment and (own or names_victim)
            if possible and not await self._another_loss(case, reporter, reading, refs, in_case):
                return case
        return None

    async def _payments_in(self, case: CaseFile) -> set[str]:
        """The stolen payments of a case: named by a caller, or found in the victim's records."""
        found = await db.rows(
            """SELECT f.ref FROM case_flows f JOIN case_accounts a ON a.case_pk = f.case_pk AND a.account_id = f.from_account
               WHERE f.case_pk = %s AND a.role = 'VICTIM'""",
            case.pk,
        )
        return {f["ref"] for f in found} | set(case.state.claimed_refs)

    async def _another_loss(
        self, case: CaseFile, reporter: Reporter, reading: MessageReading, refs: set[str], in_case: set[str]
    ) -> bool:
        """Whether the victim's records hold a payment that fits this report and isn't the one in the case."""
        victim = next((r for r in (*case.state.reporters, reporter) if r.owner), None)
        if victim is None:
            return False  # two relatives wrote, and neither could tell us whose records to look at
        known, fitting = set(), set()
        for account_id in victim.accounts:
            account = await self.run.account(account_id, max_age=3)
            if account:
                known |= {p.ref for p in account.payments if p.ref in in_case}
                since = self.run.now() - timedelta(hours=36)
                fitting |= {p.ref for p in payments_that_fit(account, reading.amount, since)}
        if refs and known:
            return not refs & known
        # A case that has not found its payment yet will take one of those that fit.
        return len(fitting - known) > (0 if known else 1)

    async def _join(self, case: CaseFile, reporter: Reporter, reading: MessageReading, verified: dict[str, str]) -> bool:
        """Only payments from the records join the case. What else a second caller claims stays in their message.

        False if the case was closed in the meantime, or the city has the message in another case.
        """
        async with case.lock:
            if case.status != "OPEN":
                return False
            try:
                await self.run.city.add_message(self.run.run_id, case.case_id, reporter.message_id)
            except CityError as error:
                if error.code == "CASE_CLOSED" or (error.code == "MESSAGE_IN_CASE" and error.body.get("case_id") != case.case_id):
                    return False
                if error.code != "MESSAGE_IN_CASE":
                    raise
            state = case.state
            if reporter.message_id not in {r.message_id for r in state.reporters}:
                state.reporters.append(reporter)
            owner = next((r for r in state.reporters if r.owner), None)
            state.claimed_refs += [
                ref for ref, left in verified.items()
                if ref not in state.claimed_refs and (not owner or left in owner.accounts)
            ]  # fmt: skip
            if owner is reporter:  # the victim speaks now, and knows better than a relative
                state.owner_name = reporter.name
                state.claimed_amount = reading.amount or state.claimed_amount
                case.banks.add(reporter.bank)
                await db.run("UPDATE cases SET title = %s WHERE id = %s", _title("Reported theft", reporter, reading), case.pk)
            state.claimed_amount = state.claimed_amount or reading.amount
            await case.attach(reporter.message_id)
            await case.tell(
                "DECISION",
                "Another message belongs to this case",
                "It names the same victim or payment, and the amount fits",
                evidence=[reporter.message_id],
                bank=reporter.bank,
            )
            await case.save()
        await self._tell_joined(case, reporter)
        return True

    async def _tell_joined(self, case: CaseFile, reporter: Reporter) -> None:
        facts = THIRD_PARTY_FACTS if not reporter.owner else [
            "We have added this message to the case that we already opened about the same payment.",
            "We are working on it, and will write again with the result.",
        ]  # fmt: skip
        await self._say(reporter.message_id, reporter.language, facts, case.pk)

    async def _close_duplicate(self, case: CaseFile, first: CaseFile) -> None:
        reporter = case.state.reporters[0]
        told = first.caller  # when a relative wrote first, the owner got the result as a reply of their own
        known = await db.row(
            """SELECT CASE WHEN c.state->'reporters'->0->>'message_id' = m.id THEN c.message_to_caller ELSE m.reply END AS text
               FROM cases c JOIN messages m ON m.run_pk = c.run_pk AND m.id = %s WHERE c.id = %s""",
            told.message_id,
            first.pk,
        )
        owner = reporter.owner and any(r.customer_id == reporter.customer_id for r in first.state.reporters)
        text = (known["text"] if owner and known else None) or " ".join(THIRD_PARTY_FACTS)
        why = f"Case {first.case_id} already covers this loss"
        await case.close("DUPLICATE", text, f"Outcome: DUPLICATE. {why}.", why, [])

    # Answers ----------------------------------------------------------------------------------------

    async def _answer(self, event: dict, reading: MessageReading) -> None:
        customer, bank = event["customer"], event["bank"]
        purpose = Purpose("answer question", self.run.pk, event["id"])
        foreign = [a for a in reading.account_ids if a.upper() not in customer["accounts"]]
        if reading.kind == "NO_REQUEST":
            facts = ["Thank you for writing to us.", "If they ever need help with their account, we are here."]
            await self._say(event["id"], reading.language, facts)
            return
        if reading.kind == "ACCOUNT_QUESTION" and (foreign or not reading.about_own_account):
            why = "The caller is not the owner of the account. Nothing may be told, whatever the relationship"
            await tell(self.run, "DECISION", "Refused to share another person's details", why,
                       message_id=event["id"], documents=["CN-02"])  # fmt: skip
            await self._say(event["id"], reading.language, [
                "We can only speak about an account with its owner.",
                "The owner can ask us from their own bank app.",
                "If they think money is being stolen from it, the owner should tell the bank at once.",
            ])  # fmt: skip
            return
        today = self.run.now().date()
        notices = await db.rows("SELECT id, title, body FROM notices WHERE bank = %s AND removed_at IS NULL", bank)
        question = event["text"]
        if reading.kind == "ACCOUNT_QUESTION":
            notices = [{"id": "RECORDS", "title": "The customer's own accounts", "body": await self._own_records(customer)}]
        try:
            answer = await answer_question(
                purpose, BANK_NAMES[bank], reading.language, question, f"{today:%A %d %B %Y}", notices,
                await readable_by(self.run.pk, bank, today),
            )  # fmt: skip
        except LlmUnavailable:
            await self._say(event["id"], reading.language, ["We can't look this up now. The branch or app can help."])
            return
        sources = [s for s in answer.used if s]
        await tell(
            self.run, "DECISION", "Answered from the bank's own information", ", ".join(sources) or "No source fitted",
            message_id=event["id"], documents=sources, unsure="" if answer.answered else "The sources have no answer",
        )  # fmt: skip
        await reply(self.run, event["id"], answer.message)

    async def _own_records(self, customer: dict) -> str:
        lines = []
        for account_id in customer["accounts"]:
            account = await self.run.account(account_id, max_age=0.5)
            if not account:
                continue
            frozen = sum(f["amount"] for f in account.freezes if f["status"] in ("ACTIVE", "UNDER_REVIEW"))
            lines.append(f"Account {account_id} at {BANK_NAMES[account.bank]}: balance {account.balance} Tk, frozen {frozen} Tk.")
            lines += [
                f"- {p.at:%d %b %H:%M} {'received' if p.incoming else 'paid'} {p.amount} Tk {p.memo}"
                for p in reversed(account.payments[-5:])
            ]
        return "\n".join(lines)

    async def _say(self, message_id: str, language: str, facts: list[str], case_pk: int | None = None) -> None:
        purpose = Purpose("write to caller", self.run.pk, message_id, case_pk)
        fallback = " ".join(facts).replace("their", "your").replace("they", "you")
        await reply(self.run, message_id, await write_to_caller(purpose, language, facts, fallback), case_pk)


def _title(what: str, reporter: Reporter, reading: MessageReading) -> str:
    return f"{what}: {reporter.name}" + (f", {taka(reading.amount)}" if reading.amount else "")


def same_person(first: str | None, second: str | None) -> bool:
    """Whether two names can be one person. A caller may leave out a part, but no part may differ."""
    if not first or not second:
        return False
    a, b = (set(name.lower().replace(".", " ").split()) for name in (first, second))
    return a == b or (min(len(a), len(b)) >= 2 and (a <= b or b <= a))
