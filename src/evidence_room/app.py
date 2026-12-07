"""FastAPI application: the health endpoint and the review UI."""

from __future__ import annotations

import logging
import secrets
from collections.abc import Awaitable, Callable
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from evidence_room import SCOPE_LINE, __version__, ui
from evidence_room.config import Settings, get_settings
from evidence_room.db import get_engine
from evidence_room.store import ArtifactStore

log = logging.getLogger("evidence_room.app")

# Our own pages: same-origin assets only, never framed.
PAGE_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self'; style-src 'self'; script-src 'self'; "
        "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}


def create_app(
    engine_provider: Callable[[], Engine] = get_engine,
    settings: Settings | None = None,
    store: ArtifactStore | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    app = FastAPI(
        title="ai-act-evidence-room",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.session_factory = sessionmaker(bind=engine_provider(), expire_on_commit=False)
    app.state.store = store or ArtifactStore(settings.artifact_store)

    secret_key = settings.secret_key
    if not secret_key:
        log.warning("SECRET_KEY is not set: using a random key; sessions end on restart")
        secret_key = secrets.token_urlsafe(48)
    app.add_middleware(
        SessionMiddleware,
        secret_key=secret_key,
        session_cookie="evidence_room_session",
        max_age=8 * 3600,
        same_site="lax",
        https_only=settings.session_cookie_secure,
    )

    @app.middleware("http")
    async def security_headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await call_next(request)
        for key, value in PAGE_HEADERS.items():
            response.headers.setdefault(key, value)  # artifact responses set stricter ones
        return response

    @app.exception_handler(ui.LoginRequired)
    async def login_required(request: Request, exc: ui.LoginRequired) -> Response:
        return RedirectResponse(f"/login?next={exc.next_path}", status_code=303)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
        if request.url.path.startswith("/healthz"):
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
        return ui.TEMPLATES.TemplateResponse(
            request,
            "error.html",
            {
                "status": exc.status_code,
                "detail": exc.detail,
                "user": getattr(request.state, "user", None),
                "csrf": request.session.get(ui.SESSION_CSRF, "")
                if "session" in request.scope
                else "",
                "flashes": [],
            },
            status_code=exc.status_code,
        )

    @app.get("/healthz")
    def healthz() -> JSONResponse:
        """Liveness + readiness: the database answers and migrations have run."""
        try:
            with engine_provider().connect() as conn:
                conn.execute(text("SELECT 1"))
                revision = conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one_or_none()
        except SQLAlchemyError as exc:
            return JSONResponse(
                {"status": "error", "db": "unreachable", "error": type(exc).__name__},
                status_code=503,
            )
        return JSONResponse(
            {"status": "ok", "db": "ok", "schema": revision, "version": __version__}
        )

    @app.get("/about", response_class=HTMLResponse)
    def about(request: Request) -> HTMLResponse:
        return ui.render(request, "about.html", scope=SCOPE_LINE)

    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
    app.include_router(ui.router)
    return app


app = create_app()
