"""A small Byte City for tests: bank records, slow actions, and a clock that the test moves by hand.

The engine under test is the real one, with its real database. Only the city's API and the language
model are replaced. All people, accounts and payments are made up.
"""

from datetime import datetime, timedelta
from itertools import count

from app import db
from app.city.client import CityError
from app.engine.run import DHAKA, Run
from app.engine.worker import RunWorker
from app.llm.reading import AnswerReading, MessageReading

START = datetime(2027, 1, 1, 23, 0, tzinfo=DHAKA)
MINUTES_TAKEN = {"ASK_CALLER": 1, "SEND_CODE": 1, "LIST_REQUESTS": 1}  # every other action takes 3
BANKS = {"BC": "BCB", "DW": "DOEL", "NB": "NEON", "OH": "OHB", "SK": "SKY"}


def bank_down() -> CityError:
    return CityError(503, "BANK_UNAVAILABLE", "The bank is down")


def clock(text: str, day: int = 1) -> datetime:
    hour, minute = map(int, text.split(":"))
    return datetime(2027, 1, day, hour, minute, tzinfo=DHAKA)


class FakeCity:
    """Answers like the city's API, as far as the engine uses it."""

    def __init__(self) -> None:
        self.now = START
        self.accounts: dict[str, dict] = {}
        self.transfers: list[dict] = []
        self.freezes: dict[str, dict] = {}
        self.actions: dict[str, dict] = {}
        self.cases: dict[str, dict] = {}
        self.replies: dict[str, str] = {}
        self.answers: dict[str, AnswerReading] = {}  # what a caller can say, by the value we ask for
        self.later: set[str] = set()  # values that a caller promises to send later
        self.reject: dict[str, str] = {}  # type of action -> the bank's reason
        self.temporary: set[str] = set()  # documents that only allow a temporary freeze
        self.broken: dict[str, Exception] = {}  # name of a call, or type of an action -> its failure
        self.lost: set[str] = set()  # types of action that work once, but whose answer is lost
        self._numbers = count(1)

    # Setting the scene
    def account(self, account_id: str, owner: str, kind="PERSONAL", monthly=5_000, balance=0, **more) -> str:
        months = [{"month": f"2026-{m:02}", "in": monthly, "out": monthly, "count": 8} for m in range(7, 13)]
        self.accounts[account_id] = {
            "account_id": account_id, "bank": BANKS[account_id[:2]], "view": "FULL", "type": kind, "owner": owner,
            "opened": "2023-01-01", "monthly": months, "customer_id": f"C-{owner}", "balance": balance, **more,
        }  # fmt: skip
        return account_id

    def pay(self, source: str, target: str, amount: int, at: datetime, memo="") -> str:
        ref = f"TX-{next(self._numbers):07}"
        self.transfers.append({"ref": ref, "from": source, "to": target, "amount": amount, "at": at, "memo": memo, "done": False})
        self.move_money()
        return ref

    def move_money(self) -> None:
        """Planned payments happen at their time, unless a freeze holds the money."""
        for t in sorted(self.transfers, key=lambda t: t["at"]):
            if t["done"] or t["at"] > self.now or t.get("blocked"):
                continue
            source, target = self.accounts.get(t["from"]), self.accounts.get(t["to"])
            if source and self.frozen_in(t["from"]) and source["balance"] - self.frozen_in(t["from"]) < t["amount"]:
                t["blocked"] = True
                continue
            t["done"] = True
            if source:
                source["balance"] -= t["amount"]
            if target:
                target["balance"] += t["amount"]

    def frozen_in(self, account_id: str) -> int:
        held = self.freezes.values()
        return sum(f["amount"] for f in held if f["account_id"] == account_id and f["status"] in ("ACTIVE", "UNDER_REVIEW"))

    def _fail(self, name: str) -> None:
        if name in self.broken:
            raise self.broken[name]

    # Reading
    async def account_(self, account_id: str) -> dict:
        if account_id not in self.accounts:
            raise CityError(404, "ACCOUNT_NOT_FOUND", account_id)
        held = [f for f in self.freezes.values() if f["account_id"] == account_id]
        return self.accounts[account_id] | {"freezes": held}

    async def account_transfers(self, _run: str, account_id: str) -> list[dict]:
        seen = [t for t in self.transfers if t["done"] and account_id in (t["from"], t["to"])]
        return [self._line(t, account_id) for t in seen]

    def _line(self, t: dict, account_id: str) -> dict:
        other = t["from"] if t["to"] == account_id else t["to"]
        return {
            "ref": t["ref"], "at": t["at"].isoformat(), "dir": "IN" if t["to"] == account_id else "OUT",
            "amount": t["amount"], "other": other, "other_bank": BANKS.get(other[:2], "CASH"), "memo": t["memo"],
        }  # fmt: skip

    async def transfer(self, _run: str, ref: str) -> dict:
        found = next((t for t in self.transfers if t["ref"] == ref and t["done"]), None)
        if not found:
            raise CityError(404, "TRANSFER_NOT_FOUND", ref)
        return {"ref": ref, "from_account": found["from"], "to_account": found["to"]}

    async def run(self, _run: str) -> dict:
        return {"cases": [{"case_id": c, "action_ids": v["action_ids"]} for c, v in self.cases.items()]}

    async def action(self, _run: str, action_id: str) -> dict:
        return self.actions[action_id]

    async def freeze(self, _run: str, freeze_id: str) -> dict:
        return self.freezes[freeze_id]

    async def download(self, _run: str, _url: str) -> bytes:
        return b"%PDF"

    # Changing
    async def connect_bank(self, _run: str, _bank: str, _token: str) -> dict:
        return {}

    async def reply(self, _run: str, message_id: str, text: str) -> dict:
        self._fail("reply")
        self.replies[message_id] = text
        return {}

    async def open_case(self, _run: str, messages: list[str]) -> str:
        self._fail("open_case")
        for case_id, case in self.cases.items():
            if messages[0] in case["messages"]:
                raise CityError(409, "MESSAGE_IN_CASE", "", {"case_id": case_id})
        case_id = f"K-{len(self.cases) + 1}"
        self.cases[case_id] = {"messages": list(messages), "action_ids": [], "closed": None}
        return case_id

    async def add_message(self, _run: str, case_id: str, message_id: str) -> None:
        self.cases[case_id]["messages"].append(message_id)

    async def close_case(self, _run: str, case_id: str, body: dict) -> dict:
        self.cases[case_id]["closed"] = body
        return {}

    async def start_action(self, run: str, case_id: str, body: dict, key: str) -> dict:
        self._fail(body["type"])
        if self.cases[case_id]["closed"]:
            raise CityError(409, "CASE_CLOSED", case_id)
        known = next((a for a in self.actions.values() if a["key"] == key), None)
        if known:
            return known
        action_id = f"A-{next(self._numbers)}"
        ready = self.now + timedelta(minutes=body.get("minutes") or MINUTES_TAKEN.get(body["type"], 3))
        self.actions[action_id] = {
            "action_id": action_id, "key": key, "run": run, "type": body["type"], "request": body, "result": None,
            "ready_at": ready.isoformat(),
        }  # fmt: skip
        self.cases[case_id]["action_ids"].append(action_id)
        if body["type"] in self.lost:
            self.lost.remove(body["type"])
            raise CityError(504, "BANK_TIMEOUT", "No answer")
        return self.actions[action_id]

    def finish_actions(self) -> list[dict]:
        """Actions whose time has come, now with their results."""
        ready = [a for a in self.actions.values() if a["result"] is None and datetime.fromisoformat(a["ready_at"]) <= self.now]
        for action in ready:
            action["result"] = self._result(action["type"], action["request"])
        return ready

    def _result(self, kind: str, request: dict) -> dict:
        if kind in self.reject:
            return {"status": "REJECTED", "reason": self.reject[kind]}
        if kind == "ASK_CALLER":
            if request["info"] in self.later:
                return {"status": "LATER"}
            if request["info"] not in self.answers:
                return {"status": "NONE"}
            return {"status": "AVAILABLE", "evidence_id": f"ST-{next(self._numbers)}", "text": request["info"], "attachments": []}
        if kind == "REQUEST_FREEZE":
            freeze_id = f"FZ-{next(self._numbers)}"
            lasts = "TEMPORARY" if request["basis"] in self.temporary else "PERMANENT"
            self.freezes[freeze_id] = {
                "freeze_id": freeze_id, "account_id": request["account_id"], "amount": request["amount"],
                "basis": request["basis"], "kind": lasts, "status": "ACTIVE",
            }  # fmt: skip
            return {"status": "ACCEPTED", "freeze_id": freeze_id, "kind": lasts}
        if kind == "CONFIRM_FREEZE":
            self.freezes[request["freeze_id"]] |= {"status": "ACTIVE", "kind": "PERMANENT", "basis": request["basis"]}
            return {"status": "ACCEPTED", "freeze_id": request["freeze_id"], "kind": "PERMANENT"}
        if kind == "RELEASE_FREEZE":
            self.freezes[request["freeze_id"]]["status"] = "RELEASED"
            return {"status": "ACCEPTED"}
        if kind == "ESCALATE":
            return {"status": "APPROVED", "amount": request["amount"], "evidence_id": f"AP-{next(self._numbers)}"}
        if kind == "SEND_CODE":
            return {"status": "SENT", "code": "246810"}
        if kind == "WATCH_ACCOUNT":
            return {"status": "ENDED", "ends_at": self.now.isoformat()}
        return {"status": "DONE", "requests": []}

    def asked(self, kind: str) -> list[dict]:
        return [a["request"] for a in self.actions.values() if a["type"] == kind]


class Night:
    """One run of the real engine in the small city."""

    def __init__(self, city: FakeCity, worker: RunWorker):
        self.city, self.worker = city, worker
        self.readings: dict[str, MessageReading] = {}
        self._numbers = count(1)

    @classmethod
    async def begin(cls, run_id="R-1") -> "Night":
        city = FakeCity()
        # The engine asks for `city.account(run, id)`. In a test that name sets the scene.
        api = _Api(city)
        ends = START + timedelta(minutes=70)
        record = await db.row(
            """INSERT INTO runs (city_url, run_id, fingerprint, status, starts_at, ends_at, seconds_per_minute, clock_started)
               VALUES ('test', %s, gen_random_uuid()::text, 'RUNNING', %s, %s, 9, now()) RETURNING id""",
            run_id, START, ends,
        )  # fmt: skip
        for bank in ("BCB", "DOEL", "NEON", "OHB"):
            await db.run("INSERT INTO banks_connected VALUES (%s, %s)", record["id"], bank)
        worker = RunWorker(record["id"], api)
        await worker.start()
        await worker.stop()  # the test moves the clock, so the worker's own loops must not
        return cls(city, worker)

    async def write(self, name: str, bank: str, accounts: list[str], reading: MessageReading, ref=None) -> str:
        """A customer writes, and the engine handles the message."""
        message_id = f"MSG-{next(self._numbers)}"
        self.readings[message_id] = reading
        event = {
            "id": message_id, "bank": bank, "at": self.city.now.isoformat(), "text": message_id, "transfer_ref": ref,
            "customer": {"id": f"C-{name}", "name": name, "accounts": accounts}, "attachments": [],
        }  # fmt: skip
        self.worker.run._accounts.clear()
        case = await self.worker._on_message(event)
        return case or message_id

    async def wait(self, minutes: int) -> None:
        for _ in range(minutes):
            self.city.now += timedelta(minutes=1)
            self.worker.run._accounts.clear()
            self.city.move_money()
            await db.run("UPDATE actions SET created_at = created_at - interval '1 minute'")
            for action in self.city.finish_actions():
                await self.worker._on_action_result({"action_id": action["action_id"], "result": action["result"]})
            for case in list(self.worker.cases.values()):
                await self.worker._look(case)

    async def told_later(self, message_id: str, info: str, reading: AnswerReading, files=()) -> None:
        """The caller sends something that they did not have before."""
        self.city.answers[info] = reading
        await self.worker._on_caller_update(
            {"message_id": message_id, "info": info, "evidence_id": f"ST-late-{info}", "text": info,
             "attachments": [{"id": f, "url": f} for f in files]}
        )  # fmt: skip

    async def cases(self) -> list[dict]:
        return await db.rows("SELECT * FROM cases WHERE run_pk = %s ORDER BY id", self.worker.pk)


class _Api:
    """The fake city with the method names of `CityClient`."""

    def __init__(self, city: FakeCity):
        self._city = city

    def __getattr__(self, name: str):
        return getattr(self._city, name)

    async def account(self, _run: str, account_id: str) -> dict:
        return await self._city.account_(account_id)


def report(**facts) -> MessageReading:
    values = {"kind": "THEFT_REPORT", "language": "BANGLISH", "about_own_account": True, "summary": "A report"}
    return MessageReading(**(values | facts))


def says(**facts) -> AnswerReading:
    return AnswerReading(**({"summary": "An answer"} | facts))


def install(monkeypatch, city_of, readings_of) -> None:
    """Replace the language model and the clock."""

    async def read_message(_purpose, text, *_rest):
        return readings_of()[text].model_copy(deep=True)

    async def read_answer(_purpose, asked, *_rest):
        return city_of().answers[asked].model_copy(deep=True)

    async def write_to_caller(_purpose, _language, _facts, fallback):
        return fallback

    monkeypatch.setattr("app.engine.intake.read_message", read_message)
    monkeypatch.setattr("app.engine.worker.read_answer", read_answer)
    for module in ("intake", "theft", "release"):
        monkeypatch.setattr(f"app.engine.{module}.write_to_caller", write_to_caller)
    monkeypatch.setattr(Run, "now", lambda _self: city_of().now)
