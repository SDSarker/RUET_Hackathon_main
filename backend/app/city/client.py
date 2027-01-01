"""The Byte City API. Knows about rate limits and retries, and nothing about fraud."""

import asyncio
import logging
import time
from collections import defaultdict, deque

import httpx

from app.config import settings

log = logging.getLogger(__name__)

REQUESTS_PER_SECOND = 9  # the city allows 10; one is kept spare for clock differences


PATIENCE = 20  # seconds of SLOW_DOWN before the caller should do something else


class CityError(Exception):
    """The city answered with an error. `code` is its fixed error code."""

    def __init__(self, status: int, code: str, message: str, body: dict | None = None):
        super().__init__(f"{code}: {message}")
        self.status, self.code, self.body = status, code, body or {}


class CityUnreachable(Exception):
    """No answer at all: the request may or may not have worked."""


class RateLimiter:
    """At most `REQUESTS_PER_SECOND` in any one second, for one run. Urgent requests go first."""

    def __init__(self) -> None:
        self._sent: deque[float] = deque()
        self._urgent_waiting = 0

    async def wait(self, urgent: bool) -> None:
        self._urgent_waiting += urgent
        try:
            while not self._has_room() or (self._urgent_waiting and not urgent):
                await asyncio.sleep(0.02)
            self._sent.append(time.monotonic())
        finally:
            self._urgent_waiting -= urgent

    def _has_room(self) -> bool:
        now = time.monotonic()
        while self._sent and now - self._sent[0] >= 1:
            self._sent.popleft()
        return len(self._sent) < REQUESTS_PER_SECOND


class CityClient:
    def __init__(self) -> None:
        self._http = httpx.AsyncClient(
            base_url=settings().city_url.rstrip("/"),
            headers={"Authorization": f"Bearer {settings().city_key}"},
            timeout=httpx.Timeout(15, connect=5),
        )
        self._limits: dict[str, RateLimiter] = defaultdict(RateLimiter)

    async def close(self) -> None:
        await self._http.aclose()

    async def _send(self, run: str, method: str, path: str, **options) -> httpx.Response:
        """One request. Waits for its turn, and repeats only when the city says SLOW_DOWN."""
        # Actions stop money, and files prove a theft. Looking around can wait for them.
        urgent = method != "GET" or "/files/" in path
        give_up = asyncio.get_running_loop().time() + PATIENCE
        while True:
            await self._limits[run].wait(urgent)
            try:
                response = await self._http.request(method, path, **options)
            except httpx.TransportError as error:
                raise CityUnreachable(str(error) or type(error).__name__) from error
            if response.status_code == 429:
                if asyncio.get_running_loop().time() > give_up:
                    raise CityUnreachable("The city kept saying SLOW_DOWN")
                await asyncio.sleep(0.3)
                continue
            if response.is_success:
                return response
            try:
                body = response.json()
            except ValueError:
                body = {}
            raise CityError(response.status_code, body.get("error", "UNKNOWN"), body.get("message", ""), body)

    async def _read(self, run: str, path: str, **options) -> httpx.Response:
        """Reading changes nothing, so it is always safe to try again."""
        for attempt in range(5):
            try:
                return await self._send(run, "GET", path, **options)
            except (CityUnreachable, CityError) as error:
                if (isinstance(error, CityError) and error.status < 500) or attempt == 4:
                    raise
                await asyncio.sleep(0.4 * 2**attempt)
        raise AssertionError("unreachable")

    # Documents
    async def documents(self) -> list[dict]:
        found, path = [], "/v1/documents?limit=50"
        while path:
            page = (await self._read("", path)).json()
            found += page["documents"]
            path = page["next"]
        return found

    async def download(self, run: str, url: str) -> bytes:
        return (await self._read(run, url)).content

    # Reading a run
    async def run(self, run: str) -> dict:
        return (await self._read(run, f"/v1/runs/{run}")).json()

    async def inbox(self, run: str, after: int) -> list[dict]:
        path = f"/v1/runs/{run}/inbox"
        return (await self._read(run, path, params={"after": after})).json()["events"]

    async def transfer(self, run: str, ref: str) -> dict:
        return (await self._read(run, f"/v1/runs/{run}/transfers/{ref}")).json()

    async def account(self, run: str, account: str) -> dict:
        return (await self._read(run, f"/v1/runs/{run}/accounts/{account}")).json()

    async def account_transfers(self, run: str, account: str) -> list[dict]:
        path = f"/v1/runs/{run}/accounts/{account}/transfers"
        return (await self._read(run, path)).json()["transfers"]

    async def action(self, run: str, action: str) -> dict:
        return (await self._read(run, f"/v1/runs/{run}/actions/{action}")).json()

    async def freeze(self, run: str, freeze: str) -> dict:
        return (await self._read(run, f"/v1/runs/{run}/freezes/{freeze}")).json()

    # Changing a run. Callers decide what an uncertain answer means.
    async def _post(self, run: str, path: str, body: dict, **options) -> dict:
        return (await self._send(run, "POST", f"/v1/runs/{run}{path}", json=body, **options)).json()

    async def connect_bank(self, run: str, bank: str, token: str) -> dict:
        return await self._post(run, f"/banks/{bank}/connect", {"token": token})

    async def reply(self, run: str, message: str, text: str) -> dict:
        return await self._post(run, f"/messages/{message}/reply", {"message": text})

    async def open_case(self, run: str, messages: list[str]) -> str:
        return (await self._post(run, "/cases", {"message_ids": messages}))["case_id"]

    async def add_message(self, run: str, case: str, message: str) -> None:
        await self._post(run, f"/cases/{case}/messages", {"message_id": message})

    async def start_action(self, run: str, case: str, body: dict, key: str) -> dict:
        headers = {"Idempotency-Key": key}
        return await self._post(run, f"/cases/{case}/actions", body, headers=headers)

    async def close_case(self, run: str, case: str, body: dict) -> dict:
        return await self._post(run, f"/cases/{case}/close", body)
