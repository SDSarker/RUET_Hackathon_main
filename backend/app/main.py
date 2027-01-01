"""The web server: the event API for Byte City, and the API behind the two panels."""

import hmac
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app import db
from app.config import settings
from app.engine.worker import Engine
from app.portal import auth, routes
from app.privacy import setup_logging
from app.rules.library import prepare_library

log = logging.getLogger(__name__)
PANELS = Path(__file__).resolve().parents[2] / "frontend" / "dist"


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    await db.open_pool()
    await auth.ensure_admin()
    app.state.engine = Engine()
    try:
        await prepare_library(app.state.engine.city)
    except Exception:  # an unreachable city must not keep the panels offline
        log.exception("The library could not be checked; the documents prepared earlier are used")
    await app.state.engine.start()
    yield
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
    await db.row("SELECT 1 AS ok")
    return {"ok": True}


if PANELS.is_dir():
    app.mount("/assets", StaticFiles(directory=PANELS / "assets"))

    @app.get("/{page:path}")
    async def panels(page: str) -> FileResponse:
        """Every other address is a page of the panels, which the browser draws."""
        if page.startswith("api/"):
            raise HTTPException(404, "There is no such address")
        return FileResponse(PANELS / "index.html")
