import asyncio
import time

from app.city.client import REQUESTS_PER_SECOND, RateLimiter


async def test_never_more_than_the_limit_in_one_second():
    limiter, sent = RateLimiter(), []

    async def send():
        await limiter.wait(urgent=False)
        sent.append(time.monotonic())

    await asyncio.gather(*(send() for _ in range(2 * REQUESTS_PER_SECOND)))
    sent.sort()
    assert all(b - a >= 0.99 for a, b in zip(sent, sent[REQUESTS_PER_SECOND:], strict=False))


async def test_urgent_requests_overtake_waiting_ones():
    limiter, order = RateLimiter(), []

    async def send(name, urgent):
        await limiter.wait(urgent)
        order.append(name)

    reads = [asyncio.create_task(send("read", False)) for _ in range(REQUESTS_PER_SECOND + 5)]
    await asyncio.sleep(0.1)
    await asyncio.gather(send("freeze", True), *reads)
    assert order.index("freeze") == REQUESTS_PER_SECOND
