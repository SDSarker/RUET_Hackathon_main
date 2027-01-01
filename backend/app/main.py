"""The web server: the event API for Byte City, and the API behind the two panels."""

import asyncio
import hmac
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app import db
from app.city.client import CityClient
from app.config import settings
from app.engine.worker import Engine
from app.portal import auth, routes
from app.privacy import setup_logging
from app.rules.library import prepare_library

log = logging.getLogger(__name__)
LIBRARY_RETRY = 60  # seconds
PANELS = Path(__file__).resolve().parents[2] / "frontend" / "dist"


async def _load_library(city: CityClient) -> bool:
    """True when every document is ready. An unreachable city must not keep the panels offline."""
    try:
        return await prepare_library(city) == 0
    except Exception as error:
        log.warning("The library could not be checked; the documents prepared earlier are used: %s", error)
        return False


async def _keep_loading(city: CityClient) -> None:
    while not await _load_library(city):
        await asyncio.sleep(LIBRARY_RETRY)


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    await db.open_pool()
    await auth.ensure_admin()
    app.state.engine = Engine()
    complete = await _load_library(app.state.engine.city)
    retries = None if complete else asyncio.create_task(_keep_loading(app.state.engine.city))
    await app.state.engine.start()
    yield
    if retries:
        retries.cancel()
    await app.state.engine.stop()
    await db.close_pool()


app = FastAPI(title="Golden Hour", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
for router in (auth.router, routes.bank, routes.staff):
    app.include_router(router)


@app.post("/events")
async def receive_event(request: Request) -> dict:
    """Store first, answer 200, and work afterwards."""
    sent = request.headers.get("authorization", "")
    if not hmac.compare_digest(sent.encode(), f"Bearer {settings().city_key}".encode()):
        raise HTTPException(401, "This is not a request from Byte City")
    await request.app.state.engine.receive(await request.json())
    return {"ok": True}


@app.get("/health")
async def health() -> dict:
    """Without the banks' documents no freeze has a basis, so the service isn't ready then."""
    documents = (await db.row("SELECT count(*) AS n FROM documents"))["n"]
    return {"ok": documents > 0, "documents": documents}


if PANELS.is_dir():
    app.mount("/assets", StaticFiles(directory=PANELS / "assets"))

    @app.get("/{page:path}")
    async def panels(page: str) -> FileResponse:
        """Every other address is a page of the panels, which the browser draws."""
        if page.startswith("api/"):
            raise HTTPException(404, "There is no such address")
        return FileResponse(PANELS / "index.html")
