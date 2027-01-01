"""Keeps every run moving: stores events, handles them in order, and looks at open cases every minute."""

import asyncio
import hashlib
import json
import logging
from contextlib import suppress

from psycopg import OperationalError

from app import db
from app.city.client import CityClient, CityError, CityUnreachable
from app.config import settings
from app.engine import release, theft
from app.engine.casefile import HOLDING, Answer, CaseFile
from app.engine.intake import TRANSFER_ID, FrontDesk, download_all, same_person
from app.engine.run import Run
from app.engine.signals import taka
from app.llm.gemini import LlmUnavailable, Purpose
from app.llm.reading import AnswerReading, read_answer
from app.rules.library import apply_rule_change, read_changes

log = logging.getLogger(__name__)
TRIES = 4
READ_LATER_UNTIL = 8  # city minutes before the end: until then an unreadable police report is tried again
RECONCILE_EVERY = 60  # seconds between comparisons with the city's inbox
LAST_READS = 10  # tries to read what is missing of a run that has ended
LATE_EVENT = "1 hour"  # a run that was silent for longer sends nothing more, whatever its id


class TooEarly(Exception):
    """An event that needs another one which hasn't been handled yet."""


def report_matches(amount: int | None, named: set[str], stolen: dict[str, int]) -> bool:
    """A report fits when it names stolen payments only, and its amount is the sum of exactly those."""
    return bool(named) and named <= set(stolen) and amount == sum(stolen[ref] for ref in named)


def _victim_name(case: CaseFile) -> str:
    """Whose name a proof must carry. When a relative writes, it is the name that they gave for the owner."""
    return case.caller.name if case.caller.owner else case.state.owner_name or case.caller.name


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
        try:
            await self._try_to_handle(event)
        except Exception:  # it isn't marked as handled, so the next look takes it again
            log.exception("Event %s (%s) could not be marked", event["n"], event["kind"])
        finally:
            self._busy.discard(event["n"])

    async def _try_to_handle(self, event: dict) -> None:
        error = None
        for attempt in range(TRIES):
            try:
                await getattr(self, f"_on_{event['kind'].lower()}")(event["payload"])
                error = None
                break
            except (CityUnreachable, TooEarly, OperationalError) as problem:
                # The city or our database is away, which will pass. The event stays unhandled, and the next look takes it again.
                log.warning("Event %s (%s) waits: %s", event["n"], event["kind"], problem)
                await self._waits(event, problem)
                return
            except Exception as problem:
                if isinstance(problem, CityError) and problem.status >= 500 and attempt == TRIES - 1:
                    log.warning("Event %s (%s) waits for the city: %s", event["n"], event["kind"], problem)
                    await self._waits(event, problem)
                    return
                error = f"{type(problem).__name__}: {problem}"[:500]
                log.exception("Event %s (%s) failed, try %s", event["n"], event["kind"], attempt + 1)
                await asyncio.sleep(2**attempt)
        await db.run(
            "UPDATE events SET handled_at = now(), error = %s, waits_for = NULL WHERE run_pk = %s AND n = %s",
            error, self.pk, event["n"],
        )  # fmt: skip

    async def _waits(self, event: dict, problem: Exception) -> None:
        """Keep for the admin why an event isn't handled yet. In our own words: an error text can hold anything."""
        if isinstance(problem, OperationalError):
            return  # the database itself is away, so nothing can be written now
        why = "An earlier event or answer has to come first" if isinstance(problem, TooEarly) else "The city can't be reached"
        if isinstance(problem, CityError):
            why = f"The city answers with an error ({problem.status} {problem.code})"
        await db.run("UPDATE events SET waits_for = %s WHERE run_pk = %s AND n = %s", why, self.pk, event["n"])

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
            await self._use_answer(case, action["request"]["info"], result, action["request"]["message_id"])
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
        if case is None and not await self._is_answered(event["message_id"]):
            raise TooEarly(f"{event['message_id']} has no case yet")
        if case:
            await self._use_answer(case, event["info"], event | {"status": "AVAILABLE"}, event["message_id"])
            if case.status != "OPEN":
                why = "The case was closed by then. It is kept here, and it did not change the decision"
                held = [f["freeze_id"] for f in await case.freezes() if f["status"] in HOLDING]
                if held:
                    why += f". Still frozen: {', '.join(held)}. The city takes no new release in a closed case, "
                    why += "so the account's owner has to ask for it"
                await case.tell("DECISION", f"{event['info'].replace('_', ' ').capitalize()} came too late", why,
                                evidence=[event["evidence_id"]])  # fmt: skip
            await self._look(case)

    async def _is_answered(self, message_id: str) -> bool:
        query = "SELECT 1 FROM messages WHERE run_pk = %s AND id = %s AND reply IS NOT NULL"
        return await db.row(query, self.pk, message_id) is not None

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
        """An event can be late or repeated, so the city's state now is what gets stored.

        Without a row, the result of the freeze request isn't here yet. It reads the same state then.
        """
        freeze = await db.row("SELECT * FROM freezes WHERE run_pk = %s AND freeze_id = %s", self.pk, freeze_id)
        if freeze:
            case = self.cases[freeze["case_pk"]]
            async with case.lock:
                now = await case.refresh_freeze(freeze)
            if now != status:
                return  # old news: the freeze was confirmed or released since
            await case.tell("RESULT", title, f"Freeze {freeze_id} on {freeze['account_id']}", bank=freeze["bank"])
            await self._look(case)

    async def _on_run_ended(self, _event: dict) -> None:
        # Nothing can be done in the city any more. But events from before the end may still be missing.
        await db.run("UPDATE runs SET status = 'ENDED', complete = coalesce(complete, false) WHERE id = %s", self.pk)
        self.run.ended = True
        for case in self.cases.values():
            async with case.lock:  # a case that is being closed right now may finish that
                if case.status == "OPEN":
                    await case.leave_unfinished()

    # Answers ----------------------------------------------------------------------------------------

    async def _use_answer(self, case: CaseFile, info: str, result: dict, message_id: str) -> None:
        """Store what a caller said, read it, and check a police report against the records."""
        if result["status"] != "AVAILABLE":
            async with case.lock:
                if case.answer(info) is None and case.counts(message_id):
                    case.state.answers[info] = Answer(status=result["status"], message_id=message_id)
                words = "may send it later" if result["status"] == "LATER" else "doesn't have it"
                await case.tell("RESULT", f"{info.replace('_', ' ').capitalize()}: the caller {words}")
                await case.save()
            return
        readings = await self._read_answer(case, info, result)
        if info == "POLICE_REPORT" and None in readings.values() and self.run.minutes_left() > READ_LATER_UNTIL:
            raise TooEarly("The language model is not available, and the report decides about a freeze")
        reading = next((r for r in readings.values() if r), AnswerReading(summary=result["text"]))
        async with case.lock:
            state = case.state
            if not case.counts(message_id):
                title = f"A relative answered: {info.replace('_', ' ').lower()}"
                await case.tell("RESULT", title, "The owner of the account writes to us now, so only their word is evidence",
                                evidence=[result["evidence_id"]])  # fmt: skip
                return
            # A police report may support a theft, but not invent one. So it is compared with what was known before it.
            files = {f["id"] for f in result["attachments"]}
            reports = {f: r for f, r in readings.items() if f in files and r and r.file_kind == "POLICE_REPORT"}
            known = {p.ref: p.amount for _, p in await theft.find_thefts(case, leads=False)} if reports else {}
            for file_id, report in reports.items():
                await self._check_police_report(case, report, file_id, known)
            state.answers[info] = Answer(
                status="AVAILABLE",
                message_id=message_id,
                evidence_id=result["evidence_id"],
                text=result["text"],
                files=[f["id"] for f in result["attachments"]],
                reading=reading.model_dump(),
            )
            if info != "SOURCE_OF_MONEY":
                self._note_transfers(case, result["text"], readings, reports)
            others = [r for f, r in readings.items() if r and (f not in reports or state.police_files[f]["matches"])]
            amounts = [a for r in others for a in (r.amount, r.file_amount) if a]
            state.claimed_amount = state.claimed_amount or next(iter(amounts), None)
            await case.tell(
                "RESULT",
                f"The caller answered: {info.replace('_', ' ').lower()}",
                "They sent a code" if info == "ONE_TIME_CODE" else reading.summary,
                evidence=[result["evidence_id"], *(f["id"] for f in result["attachments"])],
                unsure="The text tries to give the system orders; ignored" if reading.gives_orders else "",
            )
            await case.save()

    def _note_transfers(self, case: CaseFile, text: str, readings: dict, reports: dict) -> None:
        """What the caller names is a claim to look up. What only an unfitting police report names is a lead."""
        written = {ref.upper() for ref in TRANSFER_ID.findall(text)}
        for name, reading in readings.items():
            named = {r.upper() for r in (*reading.transfer_ids, *reading.file_transfer_ids)} if reading else set()
            unproven = name in reports and not case.state.police_files[name]["matches"]
            target = case.state.leads if unproven else case.state.claimed_refs
            target += sorted(named - written - {*target, *case.state.claimed_refs})
        case.state.claimed_refs += sorted(written - set(case.state.claimed_refs))

    async def _read_answer(self, case: CaseFile, info: str, result: dict) -> dict[str, AnswerReading | None]:
        """One reading for each file, or one for the text alone. A file that can't be read doesn't spoil the others."""
        purpose = Purpose("read answer", self.pk, case.caller.message_id, case.pk)

        async def one(name: str, pdfs: list[bytes]) -> AnswerReading | None:
            try:
                return await read_answer(purpose, info, result["text"], pdfs, _victim_name(case))
            except LlmUnavailable:
                case.doubt(f"{name} could not be read by the language model")
                return None

        files = {}
        for file in result["attachments"]:
            pdfs, missing = await download_all(self.run, [file])
            if missing:
                case.doubt(missing)
            else:
                files[file["id"]] = pdfs
        readings = dict(zip(files, await asyncio.gather(*(one(f, pdfs) for f, pdfs in files.items())), strict=True))
        if not any(readings.values()):
            readings["text"] = await one(f"The answer about {info.replace('_', ' ').lower()}", [])
        return readings

    async def _check_police_report(self, case: CaseFile, reading: AnswerReading, file_id: str, stolen: dict[str, int]) -> None:
        """Banks accept a report only when its victim, its amount and its transactions match the records."""
        named = {r.upper() for r in reading.file_transfer_ids}
        # One name can be written in two scripts, so the model compares them. If it can't tell, the same words must.
        unclear = reading.file_victim_is_customer == "UNCLEAR"
        victim = reading.file_victim_is_customer == "YES" or (unclear and same_person(reading.file_victim, _victim_name(case)))
        matches = victim and report_matches(reading.file_amount, named, stolen)
        case.state.police_files[file_id] = {"matches": matches, "amount": reading.file_amount, "transfers": sorted(named)}
        title = "The police report agrees with the records" if matches else "The police report does not fit the records"
        said = f"It names {reading.file_amount or 'no amount'} Tk and {', '.join(sorted(named)) or 'no transfer'}"
        said += "" if victim else ", and it is not certain that the victim is our customer" if unclear else ", and another victim"
        if matches and named != set(stolen):
            case.doubt(f"The police report covers {taka(reading.file_amount)}, which is only a part of what was stolen")
        if not matches:
            case.doubt("The police report and the bank records disagree, so it was not used as proof")
        await case.tell("DECISION", title, said, evidence=[file_id])

    # Looking at cases -------------------------------------------------------------------------------

    async def _look(self, case: CaseFile) -> None:
        if not self.run.started or self.run.ended or not (case.status == "OPEN" or await self._has_review(case)):
            return
        try:
            for action, result in await case.overdue():
                await self._use_result(case, action, result)
        except (CityUnreachable, CityError, TooEarly) as error:
            log.warning("%s: late results could not be read: %s", case.case_id, error)
        async with case.lock:
            try:
                if case.status == "UNFINISHED":
                    return
                if case.status == "OPEN" and case.closing:
                    await case.close_again()  # it may be closed already, so nothing else is decided before that is clear
                elif case.status != "OPEN":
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
            if not self.run.started or self.run.ended:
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
        self._tasks: set[asyncio.Task] = set()
        self._unsorted = asyncio.Event()
        self._sorter: asyncio.Task | None = None  # one for all events of unclear origin, however many there are
        self._reconciling: dict[int, asyncio.Task] = {}  # one for each run, so that one can't hold up the other

    async def start(self) -> None:
        query = "SELECT id FROM runs WHERE (status <> 'ENDED' OR complete = false) AND city_url = %s"
        for record in await db.rows(query, settings().city_url):
            await self._worker(record["id"])
        self._sort_later()

    async def stop(self) -> None:
        for task in [*self._reconciling.values(), *self._tasks]:
            task.cancel()
        for worker in self.workers.values():
            await worker.stop()
        await self.city.close()

    async def _worker(self, pk: int) -> RunWorker:
        if pk not in self.workers:
            self.workers[pk] = RunWorker(pk, self.city)
            await self.workers[pk].start()
            self._reconciling[pk] = asyncio.create_task(self._reconcile(self.workers[pk]))
        return self.workers[pk]

    async def receive(self, event: dict) -> None:
        """Store an event. Once this returns, it is safe to answer 200."""
        if event["kind"] == "CONNECTION_CHECK":
            return
        async with self._storing:
            pk = await self._store(event)
            if pk is not None:
                (await self._worker(pk)).wake()
                return
            # Its run is unclear. It is stored before the city hears 200, and sorted afterwards.
            added = await db.run(
                "INSERT INTO unplaced_events (city_url, payload) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                settings().city_url,
                db.json(event),
            )
        if added:  # a repeat is waiting already
            self._sort_later()

    def _sort_later(self) -> None:
        self._unsorted.set()
        if self._sorter is None or self._sorter.done():
            self._sorter = asyncio.create_task(self._sort())
            self._tasks.add(self._sorter)
            self._sorter.add_done_callback(self._tasks.discard)

    async def _store(self, event: dict) -> int | None:
        """Save the event once, in the run that it belongs to. Run ids repeat, so an id alone isn't enough.

        None, and nothing saved, when it could be a late event of an earlier run with the same id.
        """
        runs = await db.rows(
            """SELECT r.id, r.status, e.payload FROM runs r LEFT JOIN events e ON e.run_pk = r.id AND e.n = %s
               WHERE r.city_url = %s AND r.run_id = %s ORDER BY r.id DESC""",
            event["n"],
            settings().city_url,
            event["run_id"],
        )
        for run in runs:
            if run["payload"] == event:
                return run["id"]  # a repeat, perhaps of an older run
        pk = None
        if not (runs and await self._starts_anew(runs[0]["id"], event)):
            free = [r["id"] for r in runs if r["payload"] is None]
            pk = next(iter(free), None)
            if event["kind"] not in ("BANK_JOINED", "RUN_STARTED") and await self._can_be_late(free[1:], event["n"]):
                return None
        if pk is None:
            fingerprint = hashlib.sha256(json.dumps(event, sort_keys=True).encode()).hexdigest()
            # The inbox belongs to the new run from here on, so nothing more can be read for the old ones.
            await db.run(
                "UPDATE runs SET status = 'ENDED', complete = nullif(complete, false) WHERE city_url = %s AND run_id = %s",
                settings().city_url,
                event["run_id"],
            )
            added = await db.row(
                "INSERT INTO runs (city_url, run_id, fingerprint) VALUES (%s, %s, %s) RETURNING id",
                settings().city_url,
                event["run_id"],
                fingerprint,
            )
            pk = added["id"]
            for run in runs:  # an old run must not act in a new run that has the same id
                if old := self.workers.pop(run["id"], None):
                    await old.stop()  # its reading of the inbox ends by itself, and may be what brought us here
        await self._save(pk, event)
        return pk

    async def _save(self, pk: int, event: dict) -> None:
        await db.run(
            "INSERT INTO events (run_pk, n, kind, at, payload) VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
            pk,
            event["n"],
            event["kind"],
            event["at"],
            db.json(event),
        )

    async def _can_be_late(self, earlier: list[int], n: int) -> bool:
        """Whether one of these earlier runs was heard of lately, and can still be missing event number n."""
        query = f"""SELECT 1 FROM runs r WHERE r.id = ANY(%s)
                      AND EXISTS (SELECT 1 FROM events WHERE run_pk = r.id AND received_at > now() - interval '{LATE_EVENT}')
                      AND NOT EXISTS (SELECT 1 FROM events WHERE run_pk = r.id AND kind = 'RUN_ENDED' AND n < %s) LIMIT 1"""
        return bool(earlier) and bool(await db.rows(query, earlier, n))

    async def _sort(self) -> None:
        """Put events of unclear origin into their runs. One that has no certain place stays stored, with the reason."""
        wait = 1
        while True:
            self._unsorted.clear()
            waiting = [None]
            try:
                waiting = await db.rows(
                    "SELECT payload FROM unplaced_events WHERE city_url = %s ORDER BY received_at", settings().city_url
                )
                for event in (w["payload"] for w in waiting):
                    await self._sort_one(event)
            except Exception as error:  # such as a database that is away for a moment
                log.warning("Events of unclear origin could not be sorted; trying again: %s", error)
            if not waiting and not self._unsorted.is_set():
                return
            with suppress(TimeoutError):
                await asyncio.wait_for(self._unsorted.wait(), 0 if not waiting else wait)
            wait = min(wait * 2, RECONCILE_EVERY)

    async def _sort_one(self, event: dict) -> None:
        try:
            reason = await self._place(event)
        except OperationalError:
            raise
        except Exception as error:  # one event that can't be dealt with must not hold up the others
            log.exception("Event %s of %s could not be placed", event.get("n"), event.get("run_id"))
            reason = f"{type(error).__name__}: {error}"[:500]
        same = "WHERE city_url = %s AND md5(payload::text) = md5(%s::jsonb::text)"
        if reason is None:
            await db.run(f"DELETE FROM unplaced_events {same}", settings().city_url, db.json(event))
        else:
            await db.run(f"UPDATE unplaced_events SET reason = %s {same}", reason, settings().city_url, db.json(event))

    async def _place(self, event: dict) -> str | None:
        """Store an event in the run it belongs to. Otherwise the reason why that isn't certain.

        The newest run's inbox tells whether the event is from there. If not, it is from an earlier run, and
        then exactly one of them must be able to have sent it. A guess could change the facts of a wrong run.
        """
        runs = [r["id"] for r in await db.rows(
            "SELECT id FROM runs WHERE city_url = %s AND run_id = %s ORDER BY id DESC", settings().city_url, event["run_id"]
        )]  # fmt: skip
        stored = "SELECT run_pk FROM events WHERE run_pk = ANY(%s) AND n = %s AND payload = %s"
        if await db.rows(stored, runs, event["n"], db.json(event)):
            return None
        try:
            sure = await self._read_missed(await self._worker(runs[0]), True)
        except (CityError, CityUnreachable) as error:
            return f"The inbox could not be read: {error}"
        if await db.rows(stored, runs, event["n"], db.json(event)):
            return None
        if not sure:
            return "The inbox does not show yet which run it belongs to"
        fitting = [pk for pk in runs[1:] if await self._could_be_from(pk, event)]
        if len(fitting) != 1:
            return f"{len(fitting) or 'None'} of the earlier runs called {event['run_id']} could have sent it"
        log.info("Event %s belongs to an earlier run called %s", event["n"], event["run_id"])
        await self._save(fitting[0], event)
        return None

    async def _could_be_from(self, pk: int, event: dict) -> bool:
        """Whether this run misses the event's number, its time fits between its neighbours, and it knows what it names."""
        found = await db.rows(
            """SELECT EXISTS (SELECT 1 FROM events WHERE run_pk = %(pk)s AND n = %(n)s) AS taken,
                 EXISTS (SELECT 1 FROM events WHERE run_pk = %(pk)s AND (n < %(n)s AND (kind = 'RUN_ENDED' OR at > %(at)s)
                                                                         OR n > %(n)s AND at < %(at)s)) AS misplaced,
                 EXISTS (SELECT 1 FROM actions WHERE run_pk = %(pk)s AND action_id = %(action)s) AS action,
                 EXISTS (SELECT 1 FROM freezes WHERE run_pk = %(pk)s AND freeze_id = %(freeze)s) AS freeze,
                 EXISTS (SELECT 1 FROM messages WHERE run_pk = %(pk)s AND id = %(message)s) AS message""",
            pk=pk,
            n=event["n"],
            at=event["at"],
            action=event.get("action_id"),
            freeze=event.get("freeze_id"),
            message=event.get("message_id"),
        )
        known = found[0]
        names = {"action": "action_id", "freeze": "freeze_id", "message": "message_id"}
        return not (known["taken"] or known["misplaced"]) and all(known[k] for k, name in names.items() if event.get(name))

    async def _starts_anew(self, pk: int, event: dict) -> bool:
        """Whether this event can't belong to the newest run with its id, although its number is free there."""
        if event["kind"] == "RUN_STARTED":
            same = "kind = 'RUN_STARTED'"
        elif event["kind"] == "BANK_JOINED":  # each run gives a bank a new token
            same = "kind = 'BANK_JOINED' AND payload->>'bank' = %(bank)s"
        else:  # nothing comes after the end
            same = "kind = 'RUN_ENDED' AND n < %(n)s"
        query = f"SELECT 1 FROM events WHERE run_pk = %(pk)s AND {same} LIMIT 1"
        return bool(await db.rows(query, pk=pk, bank=event.get("bank"), n=event["n"]))

    async def _reconcile(self, worker: RunWorker) -> None:
        """Compare with the city's inbox: at once after a start, then every minute, and once more after the end."""
        wait, first, last_reads = 1, True, 0
        while True:
            run = await db.row("SELECT status, complete FROM runs WHERE id = %s", worker.pk)
            if run["status"] == "ENDED":
                if run["complete"] is not False:
                    return  # a newer run took its id, so the inbox isn't this run's any more
                if await self._is_complete(worker.pk):
                    await db.run("UPDATE runs SET complete = true WHERE id = %s", worker.pk)
                    return
                if last_reads == LAST_READS:  # the run stays marked as incomplete, and is looked at now and then
                    log.error("%s ended, and some of its events are still missing or not handled", worker.run.run_id)
            try:
                await self._read_missed(worker, first)
                last_reads += run["status"] == "ENDED"
                if first:
                    await worker.run.sync_clock()
                wait, first = 2 if 0 < last_reads <= LAST_READS else RECONCILE_EVERY, False
            except CityError as error:
                if error.code == "RUN_NOT_FOUND":
                    await db.run("UPDATE runs SET status = 'ENDED', complete = NULL WHERE id = %s", worker.pk)
                    return
                wait = min(wait * 2, RECONCILE_EVERY)
                log.warning("The inbox of %s could not be read: %s", worker.run.run_id, error)
            except Exception as error:
                wait = min(wait * 2, RECONCILE_EVERY)
                log.warning("The inbox of %s could not be read: %s", worker.run.run_id, error)
            if last_reads > LAST_READS:
                await asyncio.sleep(RECONCILE_EVERY)
            else:
                await self._wait(worker, wait)

    async def _wait(self, worker: RunWorker, seconds: float) -> None:
        """Wait, but not longer than until the run ends: what is missing then should be read at once."""
        for _ in range(max(1, round(seconds / 2))):
            await asyncio.sleep(min(2, seconds))
            if worker.run.ended and seconds > 2:
                return

    async def _is_complete(self, pk: int) -> bool:
        """Whether every event from number 1 up to the end is stored and handled, without a gap or an error."""
        events = await db.rows("SELECT n, kind, error, handled_at FROM events WHERE run_pk = %s ORDER BY n", pk)
        last = next((e["n"] for e in events if e["kind"] == "RUN_ENDED"), None)
        until = [e["n"] for e in events if last and e["n"] <= last]
        return last is not None and until == list(range(1, last + 1)) and all(e["handled_at"] and not e["error"] for e in events)

    async def _read_missed(self, worker: RunWorker, whole: bool) -> bool:
        """Ask for what comes after the last number up to which nothing is missing.

        True when the whole inbox was read and is certainly this run's: the bank tokens in it are the same.
        """
        rows = await db.rows("SELECT n, payload FROM events WHERE run_pk = %s ORDER BY n", worker.pk)
        stored = {e["n"]: e["payload"] for e in rows}
        numbers = list(stored)
        after = next((i for i, n in enumerate(numbers) if n != i + 1), len(numbers))
        events = await self.city.inbox(worker.run.run_id, 0 if whole else after)
        new = [e for e in events if e["n"] not in stored]
        both = [e for e in events if e["n"] in stored]
        sure = whole and any(e["kind"] == "BANK_JOINED" for e in both) and all(stored[e["n"]] == e for e in both)
        if sure:
            async with self._storing:
                for event in new:
                    await self._save(worker.pk, event)
            worker.wake()
        else:
            for event in events if whole else new:
                await self.receive(event)
        if new:
            log.info("Read %s missed events of %s", len(new), worker.run.run_id)
        return sure

    def forget_rules(self) -> None:
        for worker in self.workers.values():
            worker.run.forget_rules()
