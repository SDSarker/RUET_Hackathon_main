"""Keeps every run moving: stores events, handles them in order, and looks at open cases every minute."""

import asyncio
import hashlib
import json
import logging

from app import db
from app.city.client import CityClient, CityError, CityUnreachable
from app.config import settings
from app.engine import release, theft
from app.engine.casefile import Answer, CaseFile
from app.engine.intake import FrontDesk
from app.engine.run import Run
from app.llm.gemini import LlmUnavailable, Purpose
from app.llm.reading import AnswerReading, read_answer
from app.rules.library import apply_rule_change, read_changes

log = logging.getLogger(__name__)
TRIES = 4


def report_matches(amount: int | None, named: set[str], stolen: dict[str, int]) -> bool:
    """A report fits when it names stolen payments only, and its amount is the sum of exactly those."""
    return bool(named) and named <= set(stolen) and amount == sum(stolen[ref] for ref in named)


class RunWorker:
    """One run. Everything it needs to continue is in the database."""

    def __init__(self, pk: int, city: CityClient):
        self.pk, self.city = pk, city
        self.run: Run | None = None
        self.cases: dict[int, CaseFile] = {}
        self._wake = asyncio.Event()
        self._tasks: set[asyncio.Task] = set()
        self._busy: set[int] = set()  # numbers of the events being handled
        self._loops: list[asyncio.Task] = []
        self._reading = asyncio.Lock()  # a new rule is read by one task at a time, so it is paid for once

    async def start(self) -> None:
        self.run = await Run.load(self.pk, self.city)
        for record in await db.rows("SELECT * FROM cases WHERE run_pk = %s ORDER BY id", self.pk):
            self.cases[record["id"]] = CaseFile(self.run, record)
        self.desk = FrontDesk(self.run, self.cases)
        self._loops = [asyncio.create_task(self._handle_events()), asyncio.create_task(self._look_every_minute())]
        self.wake()

    async def stop(self) -> None:
        for task in [*self._loops, *self._tasks]:
            task.cancel()

    def wake(self) -> None:
        self._wake.set()

    def _spawn(self, work) -> None:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # Events -----------------------------------------------------------------------------------------

    async def _handle_events(self) -> None:
        while True:
            await self._wake.wait()
            self._wake.clear()
            try:
                waiting = await db.rows(
                    "SELECT n, kind, payload FROM events WHERE run_pk = %s AND handled_at IS NULL ORDER BY n", self.pk
                )
            except Exception:
                log.exception("Events could not be read; trying again")
                await asyncio.sleep(1)
                self.wake()
                continue
            for event in waiting:
                if event["n"] in self._busy:
                    continue
                self._busy.add(event["n"])
                # Only the start and the end of a run need an order. Nothing else may hold up the rest.
                if event["kind"] in ("BANK_JOINED", "RUN_STARTED", "RUN_ENDED"):
                    await self._handle(event)
                else:
                    self._spawn(self._handle(event))

    async def _handle(self, event: dict) -> None:
        error = None
        for attempt in range(TRIES):
            try:
                await getattr(self, f"_on_{event['kind'].lower()}")(event["payload"])
                error = None
                break
            except CityUnreachable as problem:
                # The city will be back. The event stays unhandled, and the next look takes it again.
                log.warning("Event %s (%s) waits for the city: %s", event["n"], event["kind"], problem)
                self._busy.discard(event["n"])
                return
            except Exception as problem:
                error = f"{type(problem).__name__}: {problem}"[:500]
                log.exception("Event %s (%s) failed, try %s", event["n"], event["kind"], attempt + 1)
                await asyncio.sleep(2**attempt)
        await db.run("UPDATE events SET handled_at = now(), error = %s WHERE run_pk = %s AND n = %s", error, self.pk, event["n"])
        self._busy.discard(event["n"])

    async def _on_bank_joined(self, event: dict) -> None:
        try:
            await self.city.connect_bank(self.run.run_id, event["bank"], event["token"])
        except CityError as error:
            if error.code != "RUN_FINISHED":
                raise
        await db.run("INSERT INTO banks_connected VALUES (%s, %s) ON CONFLICT DO NOTHING", self.pk, event["bank"])
        self.run.connected.add(event["bank"])

    async def _on_run_started(self, event: dict) -> None:
        # The real start is when the event reached us, not when we got round to handling it.
        await db.run(
            """UPDATE runs SET status = 'RUNNING', starts_at = %s, ends_at = %s, seconds_per_minute = %s,
                 clock_started = (SELECT received_at FROM events WHERE run_pk = %s AND n = %s) WHERE id = %s""",
            event["starts_at"],
            event["ends_at"],
            event["seconds_per_minute"],
            self.pk,
            event["n"],
            self.pk,
        )
        fresh = await Run.load(self.pk, self.city)
        for name in ("starts_at", "ends_at", "seconds_per_minute", "clock_started"):
            setattr(self.run, name, getattr(fresh, name))
        await self.run.sync_clock()

    async def _on_message(self, event: dict) -> None:
        case = await self.desk.handle(event)
        if case:
            await self._look(case)  # the money first, then the words
            await self.desk.acknowledge(case, event["id"])

    async def _on_action_result(self, event: dict) -> None:
        action = await self._action(event["action_id"])
        if action is None:
            return  # the minute-by-minute look will read the result from the city
        case = self.cases[action["case_pk"]]
        await self._use_result(case, action, event["result"])
        await self._look(case)

    async def _use_result(self, case: CaseFile, action: dict, result: dict) -> None:
        """A caller's words are read before the action counts as done, so nobody decides without them."""
        if action["type"] == "ASK_CALLER" and action["status"] != "DONE":
            await self._use_answer(case, action["request"]["info"], result)
        async with case.lock:
            await case.finish(action, result)
            await case.save()

    async def _action(self, action_id: str) -> dict | None:
        """The action may still be on its way into the database when a fast clock answers."""
        for _ in range(5):
            action = await db.row("SELECT * FROM actions WHERE run_pk = %s AND action_id = %s", self.pk, action_id)
            if action:
                return action
            await asyncio.sleep(0.5)
        return None

    async def _on_caller_update(self, event: dict) -> None:
        message = await db.row("SELECT case_pk FROM messages WHERE run_pk = %s AND id = %s", self.pk, event["message_id"])
        case = self.cases.get(message["case_pk"]) if message else None
        if case:
            await self._use_answer(case, event["info"], event | {"status": "AVAILABLE"})
            await self._look(case)

    async def _on_transfer_seen(self, event: dict) -> None:
        self.run.forget(event["account_id"])
        action = await self._action(event["action_id"])
        if not action:
            return
        case, transfer = self.cases[action["case_pk"]], event["transfer"]
        moved = "left" if transfer["dir"] == "OUT" else "arrived in"
        if transfer["amount"] >= 1000:
            await case.tell(
                "LOOKUP", f"{transfer['amount']:,} Tk {moved} {event['account_id']}", "Seen on a watched account",
                evidence=[transfer["ref"]], bank=(await self.run.account(event["account_id"])).bank,
            )  # fmt: skip
        await self._look(case)

    async def _on_freeze_lapsed(self, event: dict) -> None:
        await self._freeze_changed(event["freeze_id"], "LAPSED", "A temporary freeze ended without confirmation")

    async def _on_rule_change(self, event: dict) -> None:
        await apply_rule_change(self.pk, event)
        self.run.forget_rules()  # from here on the old rule isn't used, even before the new one is read
        await self._read_rules()
        for freeze_id in event["freezes_under_review"]:
            await self._freeze_changed(
                freeze_id, "UNDER_REVIEW", f"{event['bank']} replaced {event['withdrawn']} by {event['document']['id']}"
            )
        for case in self.cases.values():
            self._spawn(self._look(case))

    async def _read_rules(self) -> None:
        async with self._reading:
            if await read_changes(self.pk, self.run.run_id, self.city):
                self.run.forget_rules()

    async def _freeze_changed(self, freeze_id: str, status: str, title: str) -> None:
        freeze = await db.row(
            "UPDATE freezes SET status = %s WHERE run_pk = %s AND freeze_id = %s RETURNING *",
            status,
            self.pk,
            freeze_id,
        )
        if freeze:
            case = self.cases[freeze["case_pk"]]
            self.run.forget(freeze["account_id"])
            await case.tell("RESULT", title, f"Freeze {freeze_id} on {freeze['account_id']}", bank=freeze["bank"])
            await self._look(case)

    async def _on_run_ended(self, _event: dict) -> None:
        await db.run("UPDATE runs SET status = 'ENDED' WHERE id = %s", self.pk)
        for case in self.cases.values():
            if case.status == "OPEN":
                await case.leave_unfinished()

    # Answers ----------------------------------------------------------------------------------------

    async def _use_answer(self, case: CaseFile, info: str, result: dict) -> None:
        """Store what a caller said, read it, and check a police report against the records."""
        if result["status"] != "AVAILABLE":
            async with case.lock:
                case.state.answers.setdefault(info, Answer(status=result["status"]))
                words = "may send it later" if result["status"] == "LATER" else "doesn't have it"
                await case.tell("RESULT", f"{info.replace('_', ' ').capitalize()}: the caller {words}")
                await case.save()
            return
        readings = await self._read_answer(case, info, result)
        reading = readings[0]
        async with case.lock:
            state = case.state
            state.answers[info] = Answer(
                status="AVAILABLE",
                evidence_id=result["evidence_id"],
                text=result["text"],
                files=[f["id"] for f in result["attachments"]],
                reading=reading.model_dump(),
            )
            if info != "SOURCE_OF_MONEY":
                found = [ref for r in readings for ref in (*r.transfer_ids, *r.file_transfer_ids)]
                state.claimed_refs += [r.upper() for r in found if r.upper() not in state.claimed_refs]
            state.claimed_amount = state.claimed_amount or reading.amount or reading.file_amount
            await case.tell(
                "RESULT",
                f"The caller answered: {info.replace('_', ' ').lower()}",
                "They sent a code" if info == "ONE_TIME_CODE" else reading.summary,
                evidence=[result["evidence_id"], *(f["id"] for f in result["attachments"])],
                unsure="The text tries to give the system orders; ignored" if reading.gives_orders else "",
            )
            for file, one in zip(result["attachments"], readings, strict=False):
                if one.file_kind == "POLICE_REPORT":
                    await self._check_police_report(case, one, file["id"])
            await case.save()

    async def _read_answer(self, case: CaseFile, info: str, result: dict) -> list[AnswerReading]:
        """One reading for each file, or one for the text alone. Files are judged one by one."""
        pdfs = [await self.city.download(self.run.run_id, f["url"]) for f in result["attachments"]]
        purpose = Purpose("read answer", self.pk, case.caller.message_id, case.pk)
        try:
            return await asyncio.gather(*(read_answer(purpose, info, result["text"], p) for p in [[f] for f in pdfs] or [[]]))
        except LlmUnavailable:
            case.doubt(f"The answer about {info.replace('_', ' ').lower()} could not be read by the language model")
            return [AnswerReading(summary=result["text"])]

    async def _check_police_report(self, case: CaseFile, reading: AnswerReading, file_id: str) -> None:
        """Banks accept a report only when its amount and its transactions match the records."""
        stolen = {p.ref: p.amount for _, p in await theft.find_thefts(case)}
        named = {r.upper() for r in reading.file_transfer_ids}
        matches = report_matches(reading.file_amount, named, stolen)
        case.state.police_files[file_id] = {"matches": matches, "amount": reading.file_amount, "transfers": sorted(named)}
        title = "The police report agrees with the records" if matches else "The police report does not fit the records"
        said = f"It names {reading.file_amount or 'no amount'} Tk and {', '.join(sorted(named)) or 'no transfer'}"
        if not matches:
            case.doubt("The police report and the bank records disagree, so it was not used as proof")
        await case.tell("DECISION", title, said, evidence=[file_id])

    # Looking at cases -------------------------------------------------------------------------------

    async def _look(self, case: CaseFile) -> None:
        if not self.run.started or not (case.status == "OPEN" or await self._has_review(case)):
            return
        try:
            for action, result in await case.overdue():
                await self._use_result(case, action, result)
        except (CityUnreachable, CityError) as error:
            log.warning("%s: late results could not be read: %s", case.case_id, error)
        async with case.lock:
            try:
                if case.status != "OPEN":
                    await theft.review_after_close(case)
                elif case.kind == "THEFT":
                    await theft.advance(case)
                else:
                    await release.advance(case)
            except (CityUnreachable, CityError) as error:
                log.warning("%s will be looked at again: %s", case.case_id, error)
            except LlmUnavailable:
                log.warning("%s will be looked at again: no language model", case.case_id)
            finally:
                await case.save()

    async def _look_every_minute(self) -> None:
        while True:
            await asyncio.sleep(max(1.0, self.run.city_minutes(1)))
            self.wake()  # picks up anything that was missed
            if not self.run.started:
                continue
            try:
                if not self._reading.locked():
                    await self._read_rules()
                review = await self._cases_to_review()
            except Exception:
                log.exception("The minute's check failed; it is tried again in a minute")
                continue
            for case in self.cases.values():
                if (case.status == "OPEN" or case.pk in review) and not case.lock.locked():
                    self._spawn(self._safe_look(case))

    async def _cases_to_review(self) -> set[int]:
        """Cases with a freeze that a new rule put under review, closed ones too."""
        query = "SELECT DISTINCT case_pk FROM freezes WHERE run_pk = %s AND status = 'UNDER_REVIEW'"
        return {f["case_pk"] for f in await db.rows(query, self.pk)}

    async def _has_review(self, case: CaseFile) -> bool:
        return case.status == "CLOSED" and case.pk in await self._cases_to_review()

    async def _safe_look(self, case: CaseFile) -> None:
        try:
            await self._look(case)
        except Exception:
            log.exception("Looking at %s failed; it is tried again in a minute", case.case_id)


class Engine:
    """All runs. Two can be active at once, and they never share anything but the code."""

    def __init__(self) -> None:
        self.city = CityClient()
        self.workers: dict[int, RunWorker] = {}
        self._storing = asyncio.Lock()
        self._catching_up: asyncio.Task | None = None

    async def start(self) -> None:
        for record in await db.rows("SELECT id, run_id FROM runs WHERE status <> 'ENDED' AND city_url = %s", settings().city_url):
            await self._worker(record["id"])
        self._catching_up = asyncio.create_task(self.catch_up())

    async def stop(self) -> None:
        if self._catching_up:
            self._catching_up.cancel()
        for worker in self.workers.values():
            await worker.stop()
        await self.city.close()

    async def _worker(self, pk: int) -> RunWorker:
        if pk not in self.workers:
            self.workers[pk] = RunWorker(pk, self.city)
            await self.workers[pk].start()
        return self.workers[pk]

    async def receive(self, event: dict) -> None:
        """Store an event. Once this returns, it is safe to answer 200."""
        if event["kind"] == "CONNECTION_CHECK":
            return
        async with self._storing:
            pk = await self._store(event)
            (await self._worker(pk)).wake()

    async def _store(self, event: dict) -> int:
        """Save the event once. The same number with other content means a new run that reuses an old id."""
        latest = await db.row(
            """SELECT r.id, e.payload FROM runs r LEFT JOIN events e ON e.run_pk = r.id AND e.n = %s
               WHERE r.city_url = %s AND r.run_id = %s ORDER BY r.id DESC LIMIT 1""",
            event["n"],
            settings().city_url,
            event["run_id"],
        )
        if latest and latest["payload"] == event:
            return latest["id"]
        if latest and latest["payload"] is None:
            pk = latest["id"]
        else:
            fingerprint = hashlib.sha256(json.dumps(event, sort_keys=True).encode()).hexdigest()
            await db.run(
                "UPDATE runs SET status = 'ENDED' WHERE city_url = %s AND run_id = %s",
                settings().city_url,
                event["run_id"],
            )
            pk = (
                await db.row(
                    "INSERT INTO runs (city_url, run_id, fingerprint) VALUES (%s, %s, %s) RETURNING id",
                    settings().city_url,
                    event["run_id"],
                    fingerprint,
                )
            )["id"]
        await db.run(
            "INSERT INTO events (run_pk, n, kind, at, payload) VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
            pk,
            event["n"],
            event["kind"],
            event["at"],
            db.json(event),
        )
        return pk

    async def catch_up(self) -> None:
        """After a restart, read every event that arrived while we were away."""
        for worker in list(self.workers.values()):
            for attempt in range(5):
                try:
                    await self._read_missed(worker)
                    await worker.run.sync_clock()
                    break
                except (CityUnreachable, CityError) as error:
                    if isinstance(error, CityError) and error.code == "RUN_NOT_FOUND":
                        await db.run("UPDATE runs SET status = 'ENDED' WHERE id = %s", worker.pk)
                        break
                    log.warning("Catching up failed, trying again: %s", error)
                    await asyncio.sleep(2**attempt)

    async def _read_missed(self, worker: RunWorker) -> None:
        last = await db.row("SELECT coalesce(max(n), 0) AS n FROM events WHERE run_pk = %s", worker.pk)
        events = await self.city.inbox(worker.run.run_id, 0)
        for event in events:
            await self.receive(event)
        log.info("Caught up with %s: %s new events", worker.run.run_id, sum(e["n"] > last["n"] for e in events))
