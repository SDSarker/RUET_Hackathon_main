"""The web server: the event API for Byte City, and the API behind the two panels."""

import asyncio
import hmac
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app import db
from app.config import settings
from app.engine.worker import Engine
from app.portal import auth, routes
from app.privacy import setup_logging
from app.rules.library import missing_documents, prepare_library

log = logging.getLogger(__name__)
LIBRARY_RETRY = 60  # seconds
PANELS = Path(__file__).resolve().parents[2] / "frontend" / "dist"


async def _load_library(engine: Engine) -> None:
    """Prepare the documents beside the work. Until the first are there, no freeze is decided."""
    while True:
        try:
            if await prepare_library(engine.city) == 0:
                engine.forget_rules()
                return
            log.warning("Some documents could not be prepared")
        except Exception as error:
            log.warning("The library could not be checked; the documents prepared earlier are used: %s", error)
        engine.forget_rules()
        await asyncio.sleep(LIBRARY_RETRY)


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    await db.open_pool()
    await auth.ensure_admin()
    engine = app.state.engine = Engine()
    await engine.start()  # the city's events come first, whatever else is slow
    library = asyncio.create_task(_load_library(engine))
    yield
    library.cancel()
    await engine.stop()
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
async def health(response: Response) -> dict:
    """Ready means: the database answers, and every document in the city's list is read. Freezes need them."""
    documents = (await db.row("SELECT count(*) AS n FROM documents"))["n"]
    missing = await missing_documents()
    ready = documents > 0 and not missing
    response.status_code = 200 if ready else 503
    return {"ok": ready, "documents": documents, "missing": len(missing)}


@app.get("/live")
async def live() -> dict:
    """Only that the process answers, and can take events."""
    return {"ok": True}


if PANELS.is_dir():
    app.mount("/assets", StaticFiles(directory=PANELS / "assets"))

    @app.get("/{page:path}")
    async def panels(page: str) -> FileResponse:
        """Every other address is a page of the panels, which the browser draws."""
        if page.startswith("api/"):
            raise HTTPException(404, "There is no such address")
        return FileResponse(PANELS / "index.html")
