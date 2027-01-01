"""One case: its saved state, its story for the officer, and the actions it has sent."""

import asyncio
import logging
import uuid
from datetime import datetime, timedelta

from pydantic import BaseModel, Field

from app import db
from app.city.client import CityError, CityUnreachable
from app.engine.records import bank_of
from app.engine.run import DHAKA, Run
from app.rules.model import BankRule

log = logging.getLogger(__name__)
OPEN_ACTIONS = ("SENDING", "UNKNOWN", "STARTED")
HOLDING = ("STARTING", "ACTIVE", "UNDER_REVIEW")

LIST_IS_OLD = 2.5  # city minutes
MAX_LISTS = 12

# SQL: whether the cases `me` and `c` have the same victim, by an account that lost money or by the owner who wrote.
SAME_VICTIM = """(EXISTS (SELECT 1 FROM case_accounts x JOIN case_accounts y USING (account_id)
      WHERE x.case_pk = me.id AND y.case_pk = c.id AND x.role = 'VICTIM' AND y.role = 'VICTIM')
   OR EXISTS (SELECT 1 FROM jsonb_array_elements(me.state->'reporters') p, jsonb_array_elements(c.state->'reporters') q
      WHERE p->>'customer_id' = q->>'customer_id' AND (p->>'owner')::boolean AND (q->>'owner')::boolean))"""


class Reporter(BaseModel):
    """Somebody who wrote about this case."""

    message_id: str
    customer_id: str
    name: str
    bank: str
    accounts: list[str]
    owner: bool  # whether the matter is about their own account
    language: str
    summary: str
    how: str = "UNKNOWN"


class Answer(BaseModel):
    """What came back after we asked a caller for something."""

    status: str
    message_id: str | None = None  # the message we asked about: it tells who gave this answer
    evidence_id: str | None = None
    text: str = ""
    files: list[str] = Field(default_factory=list)
    reading: dict | None = None


class CaseState(BaseModel):
    reporters: list[Reporter]
    owner_name: str | None = None
    claimed_amount: int | None = None
    claimed_refs: list[str] = Field(default_factory=list)
    claimed_accounts: list[str] = Field(default_factory=list)
    leads: list[str] = Field(default_factory=list)  # transfers named only by a police report that did not fit
    answers: dict[str, Answer] = Field(default_factory=dict)
    police_files: dict[str, dict] = Field(default_factory=dict)  # file id -> what the report says
    roles: dict[str, str] = Field(default_factory=dict)  # account -> last role, to log only changes
    unclear_since: dict[str, datetime] = Field(default_factory=dict)
    cleared: list[str] = Field(default_factory=list)  # accounts released as innocent: never freeze again
    need_all_proof: list[str] = Field(default_factory=list)  # banks that refused for missing evidence
    need_police: list[str] = Field(default_factory=list)  # banks that refused without a police report
    flip_channel: list[str] = Field(default_factory=list)  # banks whose channel answer was not as documented
    notes: list[str] = Field(default_factory=list)  # one-time decisions already written to the story
    freeze_id: str | None = None  # release cases: the freeze in question, chosen once
    release_account: str | None = None  # release cases: the account that the caller must prove to own
    code: str | None = None


class CaseFile:
    def __init__(self, run: Run, record: dict):
        self.run = run
        self.pk: int = record["id"]
        self.case_id: str = record["case_id"]
        self.kind: str = record["kind"]
        self.status: str = record["status"]
        self.outcome: str | None = record["outcome"]
        self.closing: dict | None = record["closing"]  # what we sent to close the case, until the city confirms it
        self.opened_at: datetime = record["opened_at"]
        self.state = CaseState.model_validate(record["state"])
        self.banks: set[str] = set(record["banks"])
        self.unsure: list[str] = list(record["unsure"])
        self.lock = asyncio.Lock()
        self.origins: dict[str, set[str]] = {}  # account -> the stolen payments whose money reached it

    # Saving -----------------------------------------------------------------------------------------

    @classmethod
    async def open(cls, run: Run, kind: str, title: str, state: CaseState) -> "CaseFile":
        """Open a case in the city and store it. Repeating this after a crash finds the same case."""
        message_id = state.reporters[0].message_id
        try:
            case_id = await run.city.open_case(run.run_id, [message_id])
        except CityError as error:
            if error.code != "MESSAGE_IN_CASE":
                raise
            case_id = error.body["case_id"]
        banks = sorted({state.reporters[0].bank})
        record = await db.row(
            """INSERT INTO cases (run_pk, case_id, kind, title, state, banks, opened_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (run_pk, case_id) DO UPDATE SET title = EXCLUDED.title RETURNING *""",
            run.pk,
            case_id,
            kind,
            title,
            db.json(state.model_dump(mode="json")),
            banks,
            run.now(),
        )
        case = cls(run, record)
        await case.attach(state.reporters[0].message_id)
        return case

    async def attach(self, message_id: str) -> None:
        """Link a message, and what was recorded for it before the case existed. Saved in one piece with the state."""
        links = (("messages", "id"), ("steps", "message_id"), ("llm_calls", "message_id"))
        query = "UPDATE {} SET case_pk = %s WHERE run_pk = %s AND {} = %s"
        await self.save(*((query.format(t, c), self.pk, self.run.pk, message_id) for t, c in links))

    async def save(self, *also: tuple) -> None:
        """Save the state, together with other statements (query, values...) or not at all."""
        state = db.json(self.state.model_dump(mode="json"))
        mine = "UPDATE cases SET state = %s, banks = %s, unsure = %s WHERE id = %s"
        async with db.transaction() as connection:
            await connection.execute(mine, (state, sorted(self.banks), self.unsure, self.pk))
            for query, *values in also:
                await connection.execute(query, values)

    # The story --------------------------------------------------------------------------------------

    async def tell(self, kind: str, title: str, reason: str = "", **more) -> None:
        await tell(self.run, kind, title, reason, case_pk=self.pk, **more)

    async def tell_once(self, note: str, kind: str, title: str, reason: str = "", **more) -> None:
        """Write a decision the first time it is reached, not on every look at the case."""
        if note not in self.state.notes:
            self.state.notes.append(note)
            await self.tell(kind, title, reason, **more)

    def doubt(self, text: str) -> None:
        if text not in self.unsure:
            self.unsure.append(text)

    # People -----------------------------------------------------------------------------------------

    @property
    def caller(self) -> Reporter:
        """Whom to ask: the owner when they have written, otherwise the first reporter."""
        return next((r for r in self.state.reporters if r.owner), self.state.reporters[0])

    def counts(self, message_id: str | None) -> bool:
        """Whether what the writer of this message says is evidence. Once the owner writes, only the owner's word is."""
        writer = next((r for r in self.state.reporters if r.message_id == message_id), None)
        return writer is None or writer.owner or not self.caller.owner

    def answer(self, info: str) -> Answer | None:
        given = self.state.answers.get(info)
        return given if given and self.counts(given.message_id) else None

    def statement(self) -> str | None:
        """The best caller's statement to send as evidence."""
        for info in ("HOW_IT_HAPPENED", "SOURCE_OF_MONEY", "AMOUNT_AND_TIME", "RECIPIENT", "TRANSACTION_ID"):
            answer = self.answer(info)
            if answer and answer.evidence_id:
                return answer.evidence_id
        return None

    # Actions ----------------------------------------------------------------------------------------

    async def actions(self, *types: str) -> list[dict]:
        return await db.rows(
            "SELECT * FROM actions WHERE case_pk = %s AND type = ANY(%s) ORDER BY created_at", self.pk, list(types)
        )

    async def freezes(self) -> list[dict]:
        return await db.rows("SELECT * FROM freezes WHERE case_pk = %s ORDER BY at", self.pk)

    async def ask(self, info: str, why: str) -> None:
        """Ask the caller once. Asking again would only repeat the answer."""
        for action in await self.actions("ASK_CALLER"):
            # An answer from a relative doesn't count any more once the owner writes.
            asked = action["request"]["info"] == info and action["request"]["message_id"] == self.caller.message_id
            if asked and action["status"] != "FAILED":
                return
        request = {"type": "ASK_CALLER", "info": info, "message_id": self.caller.message_id}
        await self.act(request, f"Ask the caller for {info.replace('_', ' ').lower()}", why)

    async def act(
        self, request: dict, title: str, why: str, documents: list[str] | None = None, unsure: str = "",
        rule: BankRule | None = None,
    ) -> bool:  # fmt: skip
        """Write the action down, then send it. The order matters: see `deliver`.

        `rule` is what the request was built on. If the bank changed it in the meantime, nothing is sent and the
        answer is False: the next look decides by the new rule.
        """
        if rule and await self.run.rule(rule.bank) != rule:
            await self.tell("DECISION", f"{rule.bank} changed its rule just now", "The request is built anew", bank=rule.bank)
            return False
        account = request.get("account_id")
        action = await db.row(
            "INSERT INTO actions (key, run_pk, case_pk, type, request) VALUES (%s, %s, %s, %s, %s) RETURNING *",
            str(uuid.uuid4()),
            self.run.pk,
            self.pk,
            request["type"],
            db.json(request),
        )
        await self.tell(
            "ACTION",
            title,
            why,
            documents=documents or [],
            evidence=request.get("evidence", []),
            unsure=unsure,
            bank=bank_of(account) if account else None,
            detail={k: v for k, v in request.items() if k not in ("type", "evidence")},
        )
        await self.deliver(action)
        return True

    async def deliver(self, action: dict) -> None:
        """Send an action, or send it again after an unclear answer, always with the same key."""
        key, request = action["key"], action["request"]
        try:
            started = await self.run.city.start_action(self.run.run_id, self.case_id, request, key)
        except CityError as error:
            if error.code == "BANK_UNAVAILABLE":  # it did not happen; the next look sends it again
                await self._note_failure(action, "SENDING", "The bank is down; the request did not happen")
            elif error.code == "BANK_TIMEOUT" or error.status >= 500:
                await self._note_failure(action, "UNKNOWN", "No answer; the request may or may not have worked")
            else:
                await self._note_failure(action, "FAILED", f"The request was refused: {error}")
            return
        except CityUnreachable:
            await self._note_failure(action, "UNKNOWN", "The connection failed; the request may have worked")
            return
        await self._started(key, started["action_id"], started["ready_at"])

    async def _started(self, key: str, action_id: str, ready_at: str) -> None:
        await db.run(
            "UPDATE actions SET action_id = %s, ready_at = %s, status = 'STARTED' WHERE key = %s AND status <> 'DONE'",
            action_id,
            ready_at,
            key,
        )

    async def _note_failure(self, action: dict, status: str, title: str) -> None:
        if action["status"] != status or status != "SENDING":
            account = action["request"].get("account_id")
            await self.tell(
                "ERROR",
                title,
                f"{action['type'].replace('_', ' ').capitalize()}",
                bank=bank_of(account) if account else None,
            )
        await db.run("UPDATE actions SET status = %s WHERE key = %s", status, action["key"])

    async def settle_unclear(self) -> None:
        """Deal with requests that had no clear answer, without ever freezing twice.

        First look for an action the city has and we don't know: that is the lost one. Only when there
        is none, and the bank has no such freeze request either, is the same request sent again.
        """
        unclear = await self._unsettled()
        if not unclear:
            return
        known = {a["action_id"] for a in await db.rows("SELECT action_id FROM actions WHERE case_pk = %s", self.pk)}
        city_case = next((c for c in (await self.run.city.run(self.run.run_id))["cases"] if c["case_id"] == self.case_id), None)
        lost = [await self.run.city.action(self.run.run_id, i) for i in (city_case or {}).get("action_ids", []) if i not in known]
        for action in unclear:
            # The city's actions don't say which account they were for. Two of a kind can't be told apart.
            same_kind = [a for a in lost if a["type"] == action["type"]]
            alone = sum(a["type"] == action["type"] for a in unclear) == 1
            if len(same_kind) == 1 and alone:
                match = same_kind[0]
                lost.remove(match)
                await self._started(action["key"], match["action_id"], match["ready_at"])
                await self.tell("RESULT", "The unanswered request had worked", "Found it in the city's case file")
            elif action["status"] == "UNKNOWN" and action["type"] == "REQUEST_FREEZE":
                await self._check_with_banks(action)
            else:
                await self.deliver(action)

    async def _unsettled(self) -> list[dict]:
        return await db.rows(
            """SELECT * FROM actions WHERE case_pk = %s AND status IN ('SENDING', 'UNKNOWN')
               AND created_at < now() - interval '2 seconds' ORDER BY created_at""",
            self.pk,
        )

    async def _check_with_banks(self, action: dict) -> None:
        """Ask the banks which freeze requests they received before sending one again."""
        request = action["request"]
        checks = [c for c in await self.actions("LIST_REQUESTS") if c["created_at"] > action["created_at"]]
        done = [c for c in checks if c["status"] == "DONE"]
        if any(c["status"] in OPEN_ACTIONS for c in checks):
            return
        # "Pending" is the state at that moment, so an old list is no answer.
        old = done and (self.run.now() - done[-1]["ready_at"]).total_seconds() / 60 > LIST_IS_OLD
        if not done or old:
            if len(checks) < MAX_LISTS:
                why = "A freeze request had no answer. Sending it blindly again could freeze the money twice"
                await self.act({"type": "LIST_REQUESTS"}, "Ask the banks which requests they received", why)
            return
        for received in done[-1]["result"]["requests"]:
            same = received["account_id"] == request["account_id"] and received["amount"] == request["amount"]
            if same and not await self._is_known(received):
                if received["status"] == "PENDING":
                    return  # it worked; its result will arrive
                result = {k: received[k] for k in ("status", "freeze_id", "kind", "reason") if received.get(k)}
                if "freeze_id" in result:
                    result["kind"] = (await self.run.city.freeze(self.run.run_id, result["freeze_id"]))["kind"]
                await self.tell("RESULT", "The unanswered request had worked", "The bank lists it")
                await self.finish(action, result)
                return
        await self.deliver(action)

    async def _is_known(self, received: dict) -> bool:
        """Whether a request in the bank's list is one that we already have an answer for."""
        if "freeze_id" not in received:
            return False
        query = "SELECT 1 FROM freezes WHERE run_pk = %s AND freeze_id = %s"
        return await db.row(query, self.run.pk, received["freeze_id"]) is not None

    async def overdue(self) -> list[tuple[dict, dict]]:
        """Actions that are finished, with their results, whose event never reached us."""
        late = self.run.now() - timedelta(minutes=0.5)
        found = []
        for action in await db.rows(
            "SELECT * FROM actions WHERE case_pk = %s AND status = 'STARTED' AND ready_at < %s", self.pk, late
        ):
            result = (await self.run.city.action(self.run.run_id, action["action_id"]))["result"]
            if result is not None:
                found.append((action, result))
        return found

    async def finish(self, action: dict, result: dict) -> bool:
        """Use a result once. False if that happened before. The caller holds the case's lock.

        The action counts as done only after its effect is stored, in one piece with what we learned from
        it. If we stop before that, the result is read from the city again and used again.
        """
        known = await db.row("SELECT status FROM actions WHERE key = %s", action["key"])
        if known["status"] == "DONE":
            return False
        await self._use_result(action["request"], result, action["ready_at"] or self.run.now())
        done = "UPDATE actions SET status = 'DONE', result = %s WHERE key = %s"
        await self.save((done, db.json(result), action["key"]))
        return True

    async def _use_result(self, request: dict, result: dict, since: datetime) -> None:
        kind = request["type"]
        account = request.get("account_id")
        bank = bank_of(account) if account else None
        if kind in ("REQUEST_FREEZE", "CONFIRM_FREEZE", "RELEASE_FREEZE"):
            await self._use_freeze_result(request, result, since)
        elif kind == "ESCALATE":
            approved = result["status"] == "APPROVED"
            title = "The bank approved the large freeze" if approved else "The bank refused the approval"
            evidence = [result["evidence_id"]] if result.get("evidence_id") else []
            await self.tell("RESULT", title, result.get("reason", ""), evidence=evidence, bank=bank)
        elif kind == "SEND_CODE":
            self.state.code = result["code"]
            await self.tell("RESULT", "A one-time code was sent to the registered phone", bank=bank)

    async def _use_freeze_result(self, request: dict, result: dict, since: datetime) -> None:
        """`since` is when the bank acted. We may hear of it later, and a freeze ends by the bank's clock."""
        kind = request["type"]
        known = await db.row(
            "SELECT * FROM freezes WHERE run_pk = %s AND freeze_id = %s",
            self.run.pk,
            request.get("freeze_id") or result.get("freeze_id"),
        )
        account = request.get("account_id") or (known or {}).get("account_id")
        bank = bank_of(account) if account else None
        if result["status"] == "REJECTED":
            reason = result.get("reason", "")
            self._learn_from(bank, reason)
            await self.tell("RESULT", f"The bank refused: {reason.replace('_', ' ').lower()}", bank=bank)
            return
        if kind == "RELEASE_FREEZE":
            state = await self.freeze_state(request["freeze_id"])
            title = "The freeze was lifted" if state == "RELEASED" else "The bank accepted the release, but has not lifted it yet"
            await self.tell("RESULT", title, evidence=[request["freeze_id"]], bank=bank)
            return
        # "Accepted" is not "active", and the freeze may have ended or come under review since. The bank knows.
        now = await self.run.city.freeze(self.run.run_id, result["freeze_id"])
        expires = None
        if now["kind"] == "TEMPORARY":
            terms = (await self.run.rule(bank)).temporary
            expires = since + timedelta(minutes=terms.minutes if terms and terms.minutes else 30)
        await db.run(
            """INSERT INTO freezes (run_pk, freeze_id, case_pk, account_id, bank, amount, kind, status, basis, at, expires_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (run_pk, freeze_id) DO UPDATE SET
                 kind = EXCLUDED.kind, status = EXCLUDED.status, basis = EXCLUDED.basis, expires_at = EXCLUDED.expires_at""",
            self.run.pk,
            result["freeze_id"],
            self.pk,
            account,
            bank,
            request.get("amount") or known["amount"],
            now["kind"],
            now["status"],
            now["basis"],
            since,
            expires,
        )
        amount = request.get("amount") or known["amount"]
        ends = f", until {expires.astimezone(DHAKA):%H:%M} unless confirmed" if expires else ""
        state = "" if now["status"] == "ACTIVE" else f", {now['status'].replace('_', ' ').lower()}"
        title = f"Frozen: {amount:,} Tk in {account} ({now['kind'].lower()}{ends}{state})"
        await self.tell("RESULT", title, evidence=[result["freeze_id"]], bank=bank)

    async def refresh_freezes(self) -> None:
        """Compare the freezes that count with the city's own state. Events can come late or out of order."""
        for held in await self.freezes():
            if held["status"] in HOLDING:
                await self.refresh_freeze(held)

    async def freeze_state(self, freeze_id: str) -> str:
        """The state in the city's records. It is stored too if this service made the freeze, in whichever case."""
        ours = await db.row("SELECT * FROM freezes WHERE run_pk = %s AND freeze_id = %s", self.run.pk, freeze_id)
        if ours:
            return await self.refresh_freeze(ours)
        return (await self.run.city.freeze(self.run.run_id, freeze_id))["status"]

    async def refresh_freeze(self, held: dict) -> str:
        now = await self.run.city.freeze(self.run.run_id, held["freeze_id"])
        if (now["status"], now["kind"], now["basis"]) != (held["status"], held["kind"], held["basis"]):
            await db.run(
                "UPDATE freezes SET status = %s, kind = %s, basis = %s WHERE run_pk = %s AND freeze_id = %s",
                now["status"], now["kind"], now["basis"], self.run.pk, held["freeze_id"],
            )  # fmt: skip
            self.run.forget(held["account_id"])
        return now["status"]

    def _learn_from(self, bank: str | None, reason: str) -> None:
        """The API's answer wins over what we read in a document."""
        lists = {
            "EVIDENCE_MISSING": self.state.need_all_proof,
            "POLICE_REPORT_REQUIRED": self.state.need_police,
            "WRONG_CHANNEL": self.state.flip_channel,
        }
        target = lists.get(reason)
        if target is not None and bank:
            if reason == "WRONG_CHANNEL" and bank in target:
                target.remove(bank)
            elif bank not in target:
                target.append(bank)

    async def leave_unfinished(self) -> None:
        """The run ended first. The record must not claim that the city has our answer, unless it has."""
        if self.closing and (outcome := await self._outcome_in_city()):
            await self._closed(outcome)
            return
        unsure = list(self.unsure)
        if self.closing:
            unsure.append("We sent an answer, and the city's record does not show that it closed the case")
        await self._end("UNFINISHED", None, None, None, unsure, "ERROR", "The run ended before this case was closed")

    async def close(self, outcome: str, to_caller: str, to_bank: str, reason: str, evidence: list[str], reply_to=None) -> None:
        """Close the case. What we send is stored first, so that our record and the city's can't differ.

        When the answer gets lost, the case may be closed already. Then exactly the same is sent again.
        `reply_to` is a message and its text, for an owner who wrote after a relative had opened the case.
        """
        first_try = not self.closing
        if first_try:
            body = {"outcome": outcome, "message_to_caller": to_caller, "report_to_bank": to_bank, "evidence": evidence}
            await self._plan_closing({"body": body, "reason": reason, "reply_to": reply_to})
        await self.close_again(first_try)

    async def close_again(self, first_try: bool = False) -> None:
        plan = self.closing
        if plan.get("reply_to"):
            await self._reply_once(*plan["reply_to"])
        try:
            await self.run.city.close_case(self.run.run_id, self.case_id, plan["body"])
        except CityError as error:
            if error.code == "RUN_FINISHED":
                await self.leave_unfinished()
            elif error.code == "CASE_CLOSED":
                if outcome := await self._outcome_in_city():
                    await self._closed(outcome)
                else:  # how it was closed can't be seen yet, so nothing is claimed: the next look asks again
                    log.warning("%s is closed, but the city does not show how", self.case_id)
            else:
                # Only a clear no lets the next try say something new. Otherwise an earlier try may have worked.
                clear = error.code == "BANK_UNAVAILABLE" or (error.status < 500 and error.status != 429)
                if clear and (first_try or await self._outcome_in_city() is None):
                    await self._plan_closing(None)
                raise
            return
        await self._closed(plan["body"]["outcome"])

    async def _reply_once(self, message_id: str, text: str) -> None:
        query = "SELECT 1 FROM messages WHERE run_pk = %s AND id = %s AND reply = %s"
        if not await db.row(query, self.run.pk, message_id, text):
            await reply(self.run, message_id, text, self.pk, final=True)

    async def _plan_closing(self, plan: dict | None) -> None:
        await db.run("UPDATE cases SET closing = %s WHERE id = %s", db.json(plan) if plan else None, self.pk)
        self.closing = plan

    async def _outcome_in_city(self) -> str | None:
        """How the city's record says that this case was closed, or None if it is open there."""
        cases = (await self.run.city.run(self.run.run_id))["cases"]
        return next((c["outcome"] for c in cases if c["case_id"] == self.case_id and c["closed_at"]), None)

    async def _closed(self, outcome: str) -> None:
        body, reason, unsure = self.closing["body"], self.closing["reason"], list(self.unsure)
        to_caller, to_bank = body["message_to_caller"], body["report_to_bank"]
        if outcome != body["outcome"]:  # then our words belong to another ending, and nobody may think they were sent
            unsure.append(
                f"The city closed this case as {outcome}. We had sent {body['outcome']}, so what the caller read isn't known"
            )
            to_caller, to_bank = None, None
        title = f"Closed: {outcome.replace('_', ' ').lower()}"
        await self._end("CLOSED", outcome, to_caller, to_bank, unsure, "CLOSE", title, reason, body["evidence"])

    async def _end(
        self, status: str, outcome: str | None, to_caller: str | None, to_bank: str | None, unsure: list[str],
        kind: str, title: str, reason: str = "", evidence: list[str] | None = None,
    ) -> None:  # fmt: skip
        """Store the last state, its step in the story and the end of the plan in one piece, and only then believe it.

        If this fails, the plan is still there, and the next look finds out again how the case ended.
        """
        async with db.transaction() as connection:
            ended = await connection.execute(
                """UPDATE cases SET status = %s, outcome = %s, message_to_caller = %s, report_to_bank = %s, unsure = %s,
                     closed_at = CASE WHEN %s = 'CLOSED' THEN %s::timestamptz END, closing = NULL
                   WHERE id = %s AND status = 'OPEN'""",
                (status, outcome, to_caller, to_bank, unsure, status, self.run.now(), self.pk),
            )
            if ended.rowcount:
                step = _step(self.run, kind, title, reason, case_pk=self.pk, evidence=evidence, unsure="; ".join(unsure))
                await connection.execute(*step)
        self.status, self.outcome, self.unsure, self.closing = status, outcome, unsure, None


async def tell(run: Run, kind: str, title: str, reason: str = "", **more) -> None:
    """Add one step to the story."""
    query, values = _step(run, kind, title, reason, **more)
    await db.run(query, *values)


def _step(
    run: Run,
    kind: str,
    title: str,
    reason: str = "",
    *,
    case_pk: int | None = None,
    message_id: str | None = None,
    documents: list[str] | None = None,
    evidence: list[str] | None = None,
    unsure: str = "",
    bank: str | None = None,
    detail: dict | None = None,
) -> tuple[str, tuple]:
    query = """INSERT INTO steps (run_pk, case_pk, message_id, at, kind, title, reason, documents, evidence, unsure, bank, detail)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"""
    return query, (
        run.pk,
        case_pk,
        message_id,
        run.now(),
        kind,
        title,
        reason,
        documents or [],
        evidence or [],
        unsure,
        bank,
        db.json(detail or {}),
    )


async def reply(run: Run, message_id: str, text: str, case_pk: int | None = None, final: bool = False) -> None:
    """Answer a caller. It counts as sent only when the city took it; otherwise the event is tried again."""
    for wait in (1, 2, 3):
        try:
            await run.city.reply(run.run_id, message_id, text)
            break
        except CityUnreachable:
            await asyncio.sleep(wait)
        except CityError as error:
            if error.status < 500:
                await tell(run, "ERROR", "The reply was refused", str(error), message_id=message_id, case_pk=case_pk)
                return
            await asyncio.sleep(wait)
    else:
        raise CityUnreachable(f"The reply to {message_id} did not get through")
    await db.run("UPDATE messages SET reply = %s WHERE run_pk = %s AND id = %s", text, run.pk, message_id)
    detail = {"final": True} if final else None
    await tell(run, "ACTION", "Replied to the caller", text, message_id=message_id, case_pk=case_pk, detail=detail)
