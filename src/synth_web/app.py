"""FastAPI application: the API plus the built React app. Run from the workspace root."""
from __future__ import annotations

import logging
import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

from synth.services import store

from synth_web.auth import LoginLimiter
from synth_web.db import Database
from synth_web.jobs import JobManager
from synth_web.routes import accounts, clients, config, files, generated, master, metadata, runs

DB_PATH = Path("synth_web.db")
# web/dist of the source checkout this package is installed from; SYNTH_WEB_DIST overrides it
DEFAULT_DIST = Path(__file__).resolve().parents[2] / "web" / "dist"
CSRF_HEADER = "x-synth"
PURGE_EVERY_S = 300


def _purge_copies(stop: threading.Event) -> None:
    """Remove temporary client copies nobody has used for SYNTH_CACHE_TTL_MIN minutes."""
    ttl = float(os.getenv("SYNTH_CACHE_TTL_MIN", "60")) * 60
    while not stop.wait(PURGE_EVERY_S):
        try:
            if store.enabled():
                store.purge_idle(ttl)
        except Exception:  # noqa: BLE001 - cleanup must not stop; try again next time
            logging.getLogger("synth.web").exception("Cleaning up temporary client copies failed")


def create_app(db_path: Path = DB_PATH, secure_cookies: bool = True, max_concurrent: int | None = None) -> FastAPI:
    db = Database(db_path)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        stop = threading.Event()
        threading.Thread(target=_purge_copies, args=(stop,), daemon=True).start()
        yield
        stop.set()
        app.state.jobs.shutdown()

    app = FastAPI(title="Synth", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.db = db
    app.state.jobs = JobManager(db, max_concurrent or int(os.getenv("SYNTH_MAX_RUNS", "2")))
    app.state.limiter = LoginLimiter()
    app.state.secure_cookies = secure_cookies

    @app.middleware("http")
    async def guard(request: Request, call_next):
        # a custom header cannot be sent cross-site without CORS, which is not enabled
        if request.method not in ("GET", "HEAD", "OPTIONS") and CSRF_HEADER not in request.headers:
            return JSONResponse({"detail": "Missing request header"}, status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        if request.url.path.startswith("/api"):
            response.headers["Cache-Control"] = "no-store"
        return response

    for module in (accounts, clients, config, runs, metadata, master, files, generated):
        app.include_router(module.router)

    dist = Path(os.getenv("SYNTH_WEB_DIST", DEFAULT_DIST)).resolve()

    @app.get("/{path:path}")
    def frontend(path: str):
        if path.startswith("api/"):
            raise HTTPException(404, "Not found")
        target = (dist / path).resolve()
        if target.is_file() and target.is_relative_to(dist):
            return FileResponse(target)
        index = dist / "index.html"
        if not index.is_file():
            raise HTTPException(503, "The web app is not built. Run 'npm run build' in the web folder.")
        return FileResponse(index)

    return app
