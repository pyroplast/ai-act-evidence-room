"""The review UI: server-rendered Jinja pages with plain HTML forms (D-023).

Every page works without JavaScript. Every POST carries a per-session CSRF token. The
review form appends a row and never edits one: there are no edit or delete routes for
reviews, findings or artifacts, and the database would refuse them anyway.
"""

from __future__ import annotations

import hmac
import secrets
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import text
from sqlalchemy.orm import Session

from evidence_room import SCOPE_LINE, __version__, audit, auth, queries
from evidence_room.models import REVIEW_DECISIONS, Artifact, Review, Touchpoint, User
from evidence_room.store import ArtifactStore

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
router = APIRouter()

SESSION_USER = "uid"
SESSION_CSRF = "csrf"
SESSION_FLASH = "flash"

# Served artifacts are evidence, never part of our page: no scripts, no frames, no sniffing.
ARTIFACT_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; sandbox",
    "Cache-Control": "private, no-store",
}
IMAGE_MAGIC = {
    b"\x89PNG\r\n\x1a\n": "image/png",
    b"\xff\xd8\xff": "image/jpeg",
    b"GIF87a": "image/gif",
    b"GIF89a": "image/gif",
}


class LoginRequired(Exception):
    def __init__(self, next_path: str) -> None:
        self.next_path = next_path


# --- template helpers -----------------------------------------------------------------


def _utc(value: datetime | None) -> str:
    if value is None:
        return "—"
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def _status_label(value: str | None) -> str:
    return queries.STATUS_LABELS.get(value or "", value or "—")


TEMPLATES.env.filters["utc"] = _utc
TEMPLATES.env.filters["status_label"] = _status_label
TEMPLATES.env.globals.update(
    scope_line=SCOPE_LINE,
    version=__version__,
    decision_labels=queries.DECISION_LABELS,
    decisions=REVIEW_DECISIONS,
)


def render(request: Request, name: str, status_code: int = 200, **context: Any) -> HTMLResponse:
    flashes = request.session.pop(SESSION_FLASH, [])
    return TEMPLATES.TemplateResponse(
        request,
        name,
        {
            "user": getattr(request.state, "user", None),
            "csrf": csrf_token(request),
            "flashes": flashes,
            **context,
        },
        status_code=status_code,
    )


def flash(request: Request, message: str, kind: str = "info") -> None:
    request.session.setdefault(SESSION_FLASH, []).append({"kind": kind, "message": message})


def redirect(path: str) -> RedirectResponse:
    return RedirectResponse(path, status_code=303)


# --- dependencies ----------------------------------------------------------------------


def db(request: Request) -> Iterator[Session]:
    with request.app.state.session_factory() as session:
        yield session


DB = Annotated[Session, Depends(db)]


def csrf_token(request: Request) -> str:
    token = request.session.get(SESSION_CSRF)
    if not token:
        token = secrets.token_urlsafe(32)
        request.session[SESSION_CSRF] = token
    return token


def check_csrf(request: Request, csrf: Annotated[str, Form()] = "") -> None:
    expected = request.session.get(SESSION_CSRF, "")
    if not expected or not hmac.compare_digest(expected, csrf):
        raise HTTPException(403, "The form expired or did not come from this site. Reload it.")


CSRF = Depends(check_csrf)


def current_user(request: Request, session: DB) -> User:
    uid = request.session.get(SESSION_USER)
    user = session.get(User, uid) if uid else None
    if user is None:
        request.session.pop(SESSION_USER, None)
        raise LoginRequired(request.url.path)
    request.state.user = user
    return user


CurrentUser = Annotated[User, Depends(current_user)]


def _safe_next(path: str | None) -> str:
    if path and path.startswith("/") and not path.startswith("//") and "\\" not in path:
        return path
    return "/clients"


def _not_found(what: str) -> HTTPException:
    return HTTPException(404, f"No such {what}.")


# --- auth -------------------------------------------------------------------------------


@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request, next: str = "/clients") -> HTMLResponse:
    return render(request, "login.html", next=_safe_next(next), error=None, email="")


@router.post("/login", dependencies=[CSRF])
def login(
    request: Request,
    session: DB,
    email: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
    next: Annotated[str, Form()] = "/clients",
) -> Response:
    user = auth.authenticate(session, email, password)
    if user is None:
        return render(
            request,
            "login.html",
            status_code=401,
            next=_safe_next(next),
            error="Email or password is not right.",
            email=email,
        )
    request.session.clear()  # new session on login: no fixation
    request.session[SESSION_USER] = user.id
    audit.append(session, user.email, "user.login", "user", user.id, {})
    session.commit()
    return redirect(_safe_next(next))


@router.post("/logout", dependencies=[CSRF])
def logout(request: Request) -> Response:
    request.session.clear()
    return redirect("/login")


# --- pages ------------------------------------------------------------------------------


@router.get("/")
def home(user: CurrentUser) -> Response:
    return redirect("/clients")


@router.get("/clients", response_class=HTMLResponse)
def clients_page(request: Request, session: DB, user: CurrentUser) -> HTMLResponse:
    return render(request, "clients.html", clients=queries.clients(session))


@router.get("/clients/{client_id}", response_class=HTMLResponse)
def client_page(request: Request, client_id: int, session: DB, user: CurrentUser) -> HTMLResponse:
    client = queries.client(session, client_id)
    if client is None:
        raise _not_found("client")
    return render(
        request,
        "client.html",
        client=client,
        matters=queries.matters_for_client(session, client_id),
    )


@router.get("/matters/{matter_id}", response_class=HTMLResponse)
def matter_page(request: Request, matter_id: int, session: DB, user: CurrentUser) -> HTMLResponse:
    matter = queries.matter(session, matter_id)
    if matter is None:
        raise _not_found("matter")
    return render(
        request,
        "matter.html",
        matter=matter,
        summary=queries.matter_summary(session, matter_id),
        touchpoints=queries.touchpoints_for_matter(session, matter_id),
        scans=queries.scans_for_matter(session, matter_id),
        findings=queries.latest_findings_for_matter(session, matter_id),
    )


@router.get("/scans/{scan_id}", response_class=HTMLResponse)
def scan_page(request: Request, scan_id: int, session: DB, user: CurrentUser) -> HTMLResponse:
    scan = queries.scan(session, scan_id)
    if scan is None:
        raise _not_found("scan")
    return render(
        request,
        "scan.html",
        scan=scan,
        artifacts=queries.artifacts_for_scan(session, scan_id),
        findings=queries.findings_for_scan(session, scan_id),
        regressions=queries.regressions_for_scan(session, scan_id),
    )


def _finding_context(session: Session, finding_id: int, store: ArtifactStore) -> dict[str, Any]:
    finding = queries.finding(session, finding_id)
    if finding is None:
        raise _not_found("finding")
    artifacts = queries.artifacts_for_scan(session, finding["scan_id"])
    for a in artifacts:
        a["intact"] = a["purged_at"] is None and store.verify(a["sha256"])
    source = queries.evidence_artifact(finding["touchpoint_kind"], finding["target"], artifacts)
    screenshot = next((a for a in artifacts if a["kind"] == "screenshot"), None)
    return {
        "finding": finding,
        "rule": finding["basis"] or {},
        "artifacts": artifacts,
        "source": source,
        "screenshot": screenshot,
        "reviews": queries.reviews_for_finding(session, finding_id),
    }


@router.get("/findings/{finding_id}", response_class=HTMLResponse)
def finding_page(request: Request, finding_id: int, session: DB, user: CurrentUser) -> HTMLResponse:
    ctx = _finding_context(session, finding_id, request.app.state.store)
    return render(
        request, "finding.html", can_review=auth.can_review(user), form={}, errors={}, **ctx
    )


@router.post("/findings/{finding_id}/reviews", dependencies=[CSRF])
def add_review(
    request: Request,
    finding_id: int,
    session: DB,
    user: CurrentUser,
    decision: Annotated[str, Form()] = "",
    reason: Annotated[str, Form()] = "",
) -> Response:
    if not auth.can_review(user):
        raise HTTPException(403, "Only lawyers record review decisions.")
    ctx = _finding_context(session, finding_id, request.app.state.store)
    reason = reason.strip()
    errors: dict[str, str] = {}
    if decision not in REVIEW_DECISIONS:
        errors["decision"] = "Choose a decision."
    elif decision != "confirm" and not reason:
        errors["reason"] = (
            "Write the reason for this decision. Only a plain confirmation of the machine "
            "status can be recorded without one."
        )
    if errors:
        return render(
            request,
            "finding.html",
            status_code=422,
            can_review=True,
            form={"decision": decision, "reason": reason},
            errors=errors,
            **ctx,
        )
    review = Review(
        finding_id=finding_id, reviewer_id=user.id, decision=decision, reason=reason or None
    )
    session.add(review)
    session.flush()
    # The review row and its audit event commit together, or not at all.
    audit.append(
        session,
        user.email,
        "review.created",
        "review",
        review.id,
        {
            "finding_id": finding_id,
            "decision": decision,
            "reason": reason,
            "machine_status": ctx["finding"]["machine_status"],
            "previous_effective_status": ctx["finding"]["effective_status"],
        },
    )
    session.commit()
    flash(request, f"Decision recorded: {queries.DECISION_LABELS[decision]}.", "success")
    return redirect(f"/findings/{finding_id}")


@router.post("/touchpoints/{touchpoint_id}/scan", dependencies=[CSRF])
def scan_now(request: Request, touchpoint_id: int, session: DB, user: CurrentUser) -> Response:
    """Ask the worker to scan now. Scans never run inside a web request (D-025)."""
    tp = session.get(Touchpoint, touchpoint_id, with_for_update=True)
    if tp is None:
        raise _not_found("touchpoint")
    matter_id = tp.matter_id
    if not tp.active:
        flash(request, "This touchpoint is inactive; activate it before scanning.", "error")
        return redirect(f"/matters/{matter_id}")
    session.execute(
        text("UPDATE touchpoints SET next_run_at = now() WHERE id = :id"), {"id": tp.id}
    )
    audit.append(session, user.email, "scan.requested", "touchpoint", tp.id, {"target": tp.target})
    session.commit()
    flash(request, "Scan requested. The worker starts it within a few seconds.", "success")
    return redirect(f"/matters/{matter_id}#touchpoint-{touchpoint_id}")


@router.get("/artifacts/{artifact_id}")
def artifact(
    request: Request, artifact_id: int, session: DB, user: CurrentUser, download: bool = False
) -> Response:
    row = session.get(Artifact, artifact_id)
    if row is None:
        raise _not_found("artifact")
    if row.purged_at is not None:
        raise HTTPException(410, f"Purged on {_utc(row.purged_at)}. Its SHA-256 is kept.")
    store: ArtifactStore = request.app.state.store
    try:
        data = store.get(row.sha256)
    except FileNotFoundError:
        raise HTTPException(409, "The stored file is missing. Run evidence-room verify.") from None
    if store.verify(row.sha256) is False:
        raise HTTPException(409, "The stored file no longer matches its SHA-256. Not served.")
    media_type = {
        "html": "text/plain; charset=utf-8",  # shown as source, never rendered on our origin
        "transcript": "text/plain; charset=utf-8",
        "report_json": "application/json",
        "screenshot": "image/png",
    }.get(row.kind)
    if media_type is None:  # media: only recognised raster images are shown inline
        media_type = next(
            (t for magic, t in IMAGE_MAGIC.items() if data.startswith(magic)),
            "application/octet-stream",
        )
    headers = dict(ARTIFACT_HEADERS)
    headers["X-Evidence-SHA256"] = row.sha256
    filename = quote(Path(row.name).name or f"{row.kind}-{row.id}")
    inline = not download and media_type != "application/octet-stream"
    headers["Content-Disposition"] = (
        f"{'inline' if inline else 'attachment'}; filename*=UTF-8''{filename}"
    )
    return Response(data, media_type=media_type, headers=headers)
