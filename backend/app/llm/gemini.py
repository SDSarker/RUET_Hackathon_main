"""One way to call Gemini: structured answers only, with retries, a fallback model and cost records."""

import asyncio
import logging
import time
from dataclasses import dataclass

from google import genai
from google.genai import types
from pydantic import BaseModel

from app import db
from app.config import settings

log = logging.getLogger(__name__)

# US dollars for a million input and output tokens (ai.google.dev/gemini-api/docs/pricing).
PRICES = {
    "gemini-helium": (1.50, 7.50),
    "gemini-4-hydrogen": (1.50, 7.50),
    "gemini-3.5-flash-lite": (0.30, 2.50),
}
DEAREST = (3.00, 15.00)  # an unknown model is estimated high, never as free
TIMEOUT_SECONDS = 25
MAX_PARALLEL = 6


class LlmUnavailable(Exception):
    """Every model failed. Callers continue with a safe default."""


@dataclass
class Purpose:
    """Why a call is made, so its cost lands on the right case."""

    name: str
    run_pk: int | None = None
    message_id: str | None = None
    case_pk: int | None = None


# Calls that are going on now, so that the panels can show what the model is doing. Kept in memory only.
working: dict[int, tuple[Purpose, float]] = {}

_client: genai.Client | None = None
_slots = asyncio.Semaphore(MAX_PARALLEL)


def _api() -> genai.Client:
    global _client
    if _client is None:
        _client = genai.Client(api_key=settings().gemini_api_key)
    return _client


def cost_of(model: str, input_tokens: int, output_tokens: int) -> float:
    price_in, price_out = PRICES.get(model, DEAREST)
    return (input_tokens * price_in + output_tokens * price_out) / 1_000_000


async def ask[Answer: BaseModel](
    purpose: Purpose,
    instructions: str,
    content: str,
    answer: type[Answer],
    pdfs: list[bytes] | None = None,
) -> Answer:
    """Ask for an `answer`. Tries the main model twice, then the fallback model."""
    parts = [types.Part.from_bytes(data=pdf, mime_type="application/pdf") for pdf in pdfs or []]
    parts.append(types.Part.from_text(text=content))
    config = types.GenerateContentConfig(
        system_instruction=instructions,
        response_mime_type="application/json",
        response_schema=answer,
        thinking_config=types.ThinkingConfig(thinking_level="low"),
    )
    main, fallback = settings().gemini_model, settings().gemini_fallback_model
    for model in (main, main, fallback):
        started = time.monotonic()
        response, error = None, None
        working[id(config)] = (purpose, started)
        try:
            async with _slots:
                response = await asyncio.wait_for(
                    _api().aio.models.generate_content(model=model, contents=parts, config=config),
                    TIMEOUT_SECONDS,
                )
            return answer.model_validate_json(response.text or "")
        except Exception as problem:  # any failure here means: try the next model
            error = f"{type(problem).__name__}: {problem}"[:300]
            log.warning("LLM %s failed on %s: %s", purpose.name, model, error)
        finally:
            working.pop(id(config), None)
            await _record(purpose, model, response, time.monotonic() - started, error)
    raise LlmUnavailable(purpose.name)


async def _record(purpose: Purpose, model: str, response, seconds: float, error: str | None) -> None:
    usage = getattr(response, "usage_metadata", None)
    tokens_in = getattr(usage, "prompt_token_count", 0) or 0
    tokens_out = (getattr(usage, "candidates_token_count", 0) or 0) + (getattr(usage, "thoughts_token_count", 0) or 0)
    await db.run(
        """INSERT INTO llm_calls (run_pk, message_id, case_pk, purpose, model, input_tokens,
                                  output_tokens, cost_usd, milliseconds, error)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
        purpose.run_pk,
        purpose.message_id,
        purpose.case_pk,
        purpose.name,
        model,
        tokens_in,
        tokens_out,
        cost_of(model, tokens_in, tokens_out),
        int(seconds * 1000),
        error,
    )
