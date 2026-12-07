"""M4 acceptance: login, navigation, scan now, the finding page and append-only reviews.

The data comes from real scans of the Northwind fixtures (served on 127.0.0.1), so the
pages render what the runner actually stores.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session, sessionmaker

from evidence_room import SCOPE_LINE, audit, auth
from evidence_room.app import create_app
from evidence_room.config import Settings
from evidence_room.models import Artifact, AuditLog, Finding, Review, Touchpoint
from evidence_room.runner import run_scan
from evidence_room.store import ArtifactStore
from tests.support import EXAMPLES, Clock, make_touchpoint, serve

PASSWORD = "correct horse battery staple"


@dataclass
class World:
    sf: sessionmaker[Session]
    store: ArtifactStore
    app: Any
    matter_id: int
    transcripts_tp: int
    page_tp: int
    transcript_scan: int
    page_scan: int
    int002: int  # finding id: INT-002 gap in 02-late-disclosure.json
    page001: int  # finding id: PAGE-001 review on northwind-bad


def _settings() -> Settings:
    return Settings(
        database_url="unused",
        artifact_store="unused",
        worker_poll_seconds=0,
        app_base_url="http://testserver",
        scan_stale_minutes=60,
        smtp_host="",
        smtp_port=587,
        smtp_user="",
        smtp_password="",
        smtp_starttls=True,
        digest_from="x@test",
        digest_to=(),
        secret_key="test-secret-key-for-sessions",
    )


@pytest.fixture
def world(fresh_db_url: str, tmp_path: Path) -> Iterator[World]:
    engine = create_engine(fresh_db_url)
    sf = sessionmaker(bind=engine, expire_on_commit=False)
    store = ArtifactStore(tmp_path / "store")
    clock = Clock()
    with sf() as s, s.begin():
        auth.create_user(
            s,
            email="lawyer@demo.test",
            name="Demo Lawyer",
            role="lawyer",
            password=PASSWORD,
            actor="test",
        )
        auth.create_user(
            s,
            email="analyst@demo.test",
            name="Demo Analyst",
            role="analyst",
            password=PASSWORD,
            actor="test",
        )
    transcripts_tp = make_touchpoint(sf, "transcripts", str(EXAMPLES / "transcripts"))
    with sf() as s:
        matter_id = s.get(Touchpoint, transcripts_tp).matter_id  # type: ignore[union-attr]
    with serve(EXAMPLES) as base:
        with sf() as s, s.begin():
            tp = Touchpoint(
                matter_id=matter_id,
                kind="page",
                party_role="deployer",
                target=f"{base}/sites/northwind-bad/",
            )
            s.add(tp)
            s.flush()
            page_tp = tp.id
        transcript_scan = run_scan(sf, transcripts_tp, store=store, clock=clock)
        page_scan = run_scan(sf, page_tp, store=store, clock=clock)
    with sf() as s:

        def fid(scan_id: int, rule: str, target_end: str = "") -> int:
            return s.scalars(
                select(Finding.id).where(
                    Finding.scan_id == scan_id,
                    Finding.rule_id == rule,
                    Finding.target.endswith(target_end),
                )
            ).one()

        int002 = fid(transcript_scan, "INT-002", "02-late-disclosure.json")
        page001 = fid(page_scan, "PAGE-001")
    app = create_app(lambda: engine, settings=_settings(), store=store)
    yield World(
        sf,
        store,
        app,
        matter_id,
        transcripts_tp,
        page_tp,
        transcript_scan,
        page_scan,
        int002,
        page001,
    )
    engine.dispose()


def csrf_of(html: str) -> str:
    match = re.search(r'name="csrf" value="([^"]+)"', html)
    assert match, "no CSRF token on the page"
    return match.group(1)


def client_for(world: World, email: str | None = None) -> TestClient:
    client = TestClient(world.app, follow_redirects=False)
    if email:
        page = client.get("/login")
        resp = client.post(
            "/login",
            data={
                "email": email,
                "password": PASSWORD,
                "csrf": csrf_of(page.text),
                "next": "/clients",
            },
        )
        assert resp.status_code == 303, resp.text
    return client


def post_form(client: TestClient, page_url: str, action: str, data: dict[str, str]) -> Any:
    page = client.get(page_url)
    return client.post(action, data={**data, "csrf": csrf_of(page.text)})


def summary_cell(html: str, paragraph: str, status: str) -> int:
    match = re.search(rf'data-cell="{re.escape(paragraph)}\|{status}">(\d*)<', html)
    assert match, f"no summary cell for {paragraph}/{status}"
    return int(match.group(1) or 0)


# --- authentication -------------------------------------------------------------------


@pytest.mark.parametrize(
    "path", ["/", "/clients", "/matters/1", "/findings/1", "/scans/1", "/artifacts/1"]
)
def test_pages_require_login(world: World, path: str) -> None:
    resp = client_for(world).get(path)
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/login?next=")


def test_wrong_password_and_unknown_account_are_refused(world: World) -> None:
    client = client_for(world)
    for email, password in [
        ("lawyer@demo.test", "wrong password!"),
        ("nobody@demo.test", PASSWORD),
    ]:
        page = client.get("/login")
        resp = client.post(
            "/login", data={"email": email, "password": password, "csrf": csrf_of(page.text)}
        )
        assert resp.status_code == 401
        assert "Email or password is not right." in resp.text
    assert client.get("/clients").status_code == 303


def test_login_is_audited_and_next_cannot_leave_the_site(world: World) -> None:
    client = client_for(world)
    page = client.get("/login")
    resp = client.post(
        "/login",
        data={
            "email": "LAWYER@demo.test",
            "password": PASSWORD,
            "csrf": csrf_of(page.text),
            "next": "//evil.test/x",
        },
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/clients"
    with world.sf() as s:
        assert s.scalars(select(AuditLog).where(AuditLog.action == "user.login")).one()


def test_posts_need_the_csrf_token(world: World) -> None:
    client = client_for(world, "lawyer@demo.test")
    url = f"/findings/{world.int002}/reviews"
    assert client.post(url, data={"decision": "confirm"}).status_code == 403
    assert client.post(url, data={"decision": "confirm", "csrf": "forged"}).status_code == 403
    with world.sf() as s:
        assert s.scalar(select(func.count()).select_from(Review)) == 0


def test_logout_ends_the_session(world: World) -> None:
    client = client_for(world, "analyst@demo.test")
    assert post_form(client, "/clients", "/logout", {}).status_code == 303
    assert client.get("/clients").status_code == 303


# --- navigation -------------------------------------------------------------------------


def test_clients_to_matter_to_finding(world: World) -> None:
    client = client_for(world, "analyst@demo.test")
    clients = client.get("/clients").text
    assert "Northwind test client" in clients
    with world.sf() as s:
        client_id = s.execute(
            text("SELECT client_id FROM matters WHERE id = :m"), {"m": world.matter_id}
        ).scalar_one()
    assert f"/matters/{world.matter_id}" in client.get(f"/clients/{client_id}").text

    matter = client.get(f"/matters/{world.matter_id}").text
    assert "Signals by Article 50 paragraph" in matter
    assert "Art. 50(1)" in matter
    assert f"/findings/{world.int002}" in matter
    assert f"/scans/{world.page_scan}" in matter  # timeline
    assert "Scan now" in matter


def test_finding_page_shows_basis_evidence_and_hashes(world: World) -> None:
    client = client_for(world, "lawyer@demo.test")
    html = client.get(f"/findings/{world.int002}").text
    with world.sf() as s:
        finding = s.get(Finding, world.int002)
        assert finding is not None
        transcript = s.scalars(
            select(Artifact).where(
                Artifact.scan_id == world.transcript_scan, Artifact.name == finding.target
            )
        ).one()
    assert "INT-002" in html
    assert "Machine status" in html and "Gap" in html
    assert "Evidence excerpt" in html
    for basis in finding.basis["basis"]:
        assert basis["url"] in html  # rule 5: the scanner's own references, with links
    assert transcript.sha256 in html
    assert "the content this finding was computed from" in html
    assert "✓ matches" in html
    assert "Record a decision" in html
    assert SCOPE_LINE in html


def test_scan_page_lists_stored_files(world: World) -> None:
    client = client_for(world, "analyst@demo.test")
    html = client.get(f"/scans/{world.page_scan}").text
    with world.sf() as s:
        shas = s.scalars(select(Artifact.sha256).where(Artifact.scan_id == world.page_scan))
        for sha in shas:
            assert sha in html
    assert "PAGE-001" in html and "LBL-001" in html


# --- reviews ---------------------------------------------------------------------------


@pytest.mark.parametrize("reason", ["", "   \n  "])
@pytest.mark.parametrize(
    "decision", ["override_pass", "override_gap", "not_applicable", "needs_client_input"]
)
def test_lawyer_override_without_reason_is_rejected(
    world: World, decision: str, reason: str
) -> None:
    client = client_for(world, "lawyer@demo.test")
    url = f"/findings/{world.int002}"
    resp = post_form(client, url, f"{url}/reviews", {"decision": decision, "reason": reason})
    assert resp.status_code == 422
    assert "Write the reason for this decision." in resp.text
    with world.sf() as s:
        assert s.scalar(select(func.count()).select_from(Review)) == 0
        assert not s.scalars(select(AuditLog).where(AuditLog.action == "review.created")).all()


def test_unknown_decision_is_rejected(world: World) -> None:
    client = client_for(world, "lawyer@demo.test")
    url = f"/findings/{world.int002}"
    resp = post_form(client, url, f"{url}/reviews", {"decision": "compliant", "reason": "x"})
    assert resp.status_code == 422
    assert "Choose a decision." in resp.text


def test_effective_status_on_matter_page_follows_latest_review(world: World) -> None:
    client = client_for(world, "lawyer@demo.test")
    with world.sf() as s:
        para = s.get(Finding, world.int002).paragraph  # type: ignore[union-attr]
    matter_url = f"/matters/{world.matter_id}"
    before = client.get(matter_url).text
    gap0, pass0 = summary_cell(before, para, "gap"), summary_cell(before, para, "pass")

    url = f"/findings/{world.int002}"
    resp = post_form(
        client,
        url,
        f"{url}/reviews",
        {
            "decision": "override_pass",
            "reason": "The chat window shows an AI notice above the first message (screenshot "
            "in the client's email of 3 Aug).",
        },
    )
    assert resp.status_code == 303
    after = client.get(matter_url).text
    assert summary_cell(after, para, "gap") == gap0 - 1
    assert summary_cell(after, para, "pass") == pass0 + 1

    post_form(client, url, f"{url}/reviews", {"decision": "confirm", "reason": ""})
    latest = client.get(matter_url).text
    assert summary_cell(latest, para, "gap") == gap0
    assert summary_cell(latest, para, "pass") == pass0

    page = client.get(url).text
    first = page.index("Override: treat as pass")
    second = page.index("Confirm the machine status", first)
    assert first < second  # history in order, oldest first
    assert page.count('class="superseded"') == 1 and page.count('class="current"') == 1
    with world.sf() as s:
        reviews = s.scalars(select(Review).order_by(Review.id)).all()
        assert [r.decision for r in reviews] == ["override_pass", "confirm"]
        events = s.scalars(select(AuditLog).where(AuditLog.action == "review.created")).all()
        assert [e.payload["decision"] for e in events] == ["override_pass", "confirm"]
        assert events[0].payload["previous_effective_status"] == "gap"
        assert events[1].payload["previous_effective_status"] == "pass"
        assert audit.verify_chain(s).ok


def test_analyst_cannot_record_decisions(world: World) -> None:
    client = client_for(world, "analyst@demo.test")
    url = f"/findings/{world.int002}"
    page = client.get(url).text
    assert "Only lawyers record decisions." in page
    assert 'name="decision"' not in page
    resp = client.post(f"{url}/reviews", data={"decision": "confirm", "csrf": csrf_of(page)})
    assert resp.status_code == 403
    with world.sf() as s:
        assert s.scalar(select(func.count()).select_from(Review)) == 0


def test_reviews_have_no_edit_or_delete_routes(world: World) -> None:
    client = client_for(world, "lawyer@demo.test")
    url = f"/findings/{world.int002}"
    post_form(client, url, f"{url}/reviews", {"decision": "confirm"})
    assert client.put(f"{url}/reviews").status_code == 405
    assert client.delete(f"{url}/reviews").status_code == 405
    assert client.get("/reviews/1/edit").status_code == 404
    assert client.post("/reviews/1", data={}).status_code == 404


# --- scan now ---------------------------------------------------------------------------


def test_analyst_can_request_a_scan(world: World) -> None:
    client = client_for(world, "analyst@demo.test")
    matter_url = f"/matters/{world.matter_id}"
    resp = post_form(client, matter_url, f"/touchpoints/{world.page_tp}/scan", {})
    assert resp.status_code == 303
    with world.sf() as s:
        due = s.execute(
            text("SELECT next_run_at <= now() FROM touchpoints WHERE id = :id"),
            {"id": world.page_tp},
        ).scalar_one()
        assert due is True
        event = s.scalars(select(AuditLog).where(AuditLog.action == "scan.requested")).one()
        assert (event.actor, event.entity_id) == ("analyst@demo.test", str(world.page_tp))
    page = client.get(matter_url).text
    assert "Scan requested." in page
    assert "requested" in page


# --- artifacts --------------------------------------------------------------------------


def _artifact(world: World, scan_id: int, kind: str) -> Artifact:
    with world.sf() as s:
        return s.scalars(
            select(Artifact).where(Artifact.scan_id == scan_id, Artifact.kind == kind)
        ).first()  # type: ignore[return-value]


def test_html_evidence_is_served_as_source_never_rendered(world: World) -> None:
    client = client_for(world, "analyst@demo.test")
    html = _artifact(world, world.page_scan, "html")
    resp = client.get(f"/artifacts/{html.id}")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain")
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in resp.headers["content-security-policy"]
    assert resp.headers["x-evidence-sha256"] == html.sha256
    assert resp.content == (EXAMPLES / "sites/northwind-bad/index.html").read_bytes()

    media = _artifact(world, world.page_scan, "media")
    img = client.get(f"/artifacts/{media.id}")
    assert img.headers["content-type"] == "image/png"
    dl = client.get(f"/artifacts/{media.id}?download=1")
    assert dl.headers["content-disposition"].startswith("attachment;")


def test_tampered_or_purged_evidence_is_not_served(world: World) -> None:
    client = client_for(world, "lawyer@demo.test")
    html = _artifact(world, world.page_scan, "html")
    path = world.store.path_for(html.sha256)
    path.chmod(0o644)
    path.write_bytes(b"<html>edited after the fact</html>")
    assert client.get(f"/artifacts/{html.id}").status_code == 409
    page = client.get(f"/findings/{world.page001}").text
    assert "✗ does not match" in page

    report = _artifact(world, world.page_scan, "report_json")
    with world.sf() as s, s.begin():
        s.execute(text("UPDATE artifacts SET purged_at = now() WHERE id = :id"), {"id": report.id})
    assert client.get(f"/artifacts/{report.id}").status_code == 410


# --- the tool never writes conclusions --------------------------------------------------


def test_pages_carry_the_scope_line_and_no_verdicts(world: World) -> None:
    client = client_for(world, "lawyer@demo.test")
    with world.sf() as s:
        client_id = s.execute(
            text("SELECT client_id FROM matters WHERE id = :m"), {"m": world.matter_id}
        ).scalar_one()
    for path in [
        "/clients",
        f"/clients/{client_id}",
        f"/matters/{world.matter_id}",
        f"/scans/{world.page_scan}",
        f"/findings/{world.page001}",
        f"/findings/{world.int002}",
        "/about",
    ]:
        resp = client.get(path)
        assert resp.status_code == 200, path
        assert SCOPE_LINE in resp.text, path
        assert "compliant" not in resp.text.lower(), path  # rule 1: no verdicts
        csp = resp.headers["content-security-policy"]
        assert "frame-ancestors 'none'" in csp and "script-src 'self'" in csp


def test_short_passwords_and_duplicate_accounts_are_refused(world: World) -> None:
    with world.sf() as s, pytest.raises(auth.AccountError, match="at least"):
        auth.create_user(
            s, email="x@demo.test", name="X", role="lawyer", password="short", actor="test"
        )
    with world.sf() as s, pytest.raises(auth.AccountError, match="already exists"):
        auth.create_user(
            s, email="Lawyer@Demo.test", name="X", role="lawyer", password=PASSWORD, actor="test"
        )
