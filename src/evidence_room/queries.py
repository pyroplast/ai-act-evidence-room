"""Read models for the review UI: plain SQL over the tables and the views in sql/views.sql.

Nothing here writes. Effective statuses come from ``v_effective_findings`` (latest review
wins), summaries from ``v_matter_summary``, regressions from ``v_regressions``.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

# Display order: most in need of attention first.
STATUS_ORDER = ["gap", "needs_client_input", "review", "pass", "not_applicable", "info"]
STATUS_LABELS = {
    "gap": "Gap",
    "review": "Review",
    "pass": "Pass",
    "info": "Info",
    "not_applicable": "Not applicable",
    "needs_client_input": "Needs client input",
    "absent": "Absent",
}
DECISION_LABELS = {
    "confirm": "Confirm the machine status",
    "override_pass": "Override: treat as pass",
    "override_gap": "Override: treat as gap",
    "not_applicable": "Not applicable to this client",
    "needs_client_input": "Needs input from the client",
}

Row = dict[str, Any]


def _rows(session: Session, sql: str, **params: Any) -> list[Row]:
    return [dict(r._mapping) for r in session.execute(text(sql), params)]


def _one(session: Session, sql: str, **params: Any) -> Row | None:
    rows = _rows(session, sql, **params)
    return rows[0] if rows else None


def clients(session: Session) -> list[Row]:
    return _rows(
        session,
        """
        SELECT c.id, c.name, c.notes,
               count(m.id)                                   AS matters,
               count(m.id) FILTER (WHERE m.status = 'open')  AS open_matters
        FROM clients c LEFT JOIN matters m ON m.client_id = c.id
        GROUP BY c.id ORDER BY c.name
        """,
    )


def client(session: Session, client_id: int) -> Row | None:
    return _one(session, "SELECT * FROM clients WHERE id = :id", id=client_id)


def matters_for_client(session: Session, client_id: int) -> list[Row]:
    return _rows(
        session,
        """
        SELECT m.*,
               (SELECT count(*) FROM touchpoints t WHERE t.matter_id = m.id) AS touchpoints,
               (SELECT max(s.finished_at) FROM scans s JOIN touchpoints t
                  ON t.id = s.touchpoint_id WHERE t.matter_id = m.id)        AS last_scan_at
        FROM matters m WHERE m.client_id = :id ORDER BY m.opened_at DESC, m.id DESC
        """,
        id=client_id,
    )


def matter(session: Session, matter_id: int) -> Row | None:
    return _one(
        session,
        """
        SELECT m.*, c.name AS client_name
        FROM matters m JOIN clients c ON c.id = m.client_id WHERE m.id = :id
        """,
        id=matter_id,
    )


def matter_summary(session: Session, matter_id: int) -> dict[str, Any]:
    """Pivot of v_matter_summary: paragraphs x effective statuses."""
    rows = _rows(
        session,
        "SELECT paragraph, effective_status, findings FROM v_matter_summary "
        "WHERE matter_id = :id",
        id=matter_id,
    )
    paragraphs = sorted({r["paragraph"] for r in rows})
    statuses = [s for s in STATUS_ORDER if any(r["effective_status"] == s for r in rows)]
    cells = {(r["paragraph"], r["effective_status"]): r["findings"] for r in rows}
    totals = {s: sum(cells.get((p, s), 0) for p in paragraphs) for s in statuses}
    return {"paragraphs": paragraphs, "statuses": statuses, "cells": cells, "totals": totals}


def touchpoints_for_matter(session: Session, matter_id: int) -> list[Row]:
    return _rows(
        session,
        """
        SELECT t.*,
               ls.scan_id                      AS latest_done_scan_id,
               ls.finished_at                  AS latest_done_at,
               last.id                         AS last_scan_id,
               last.status                     AS last_scan_status,
               last.error                      AS last_scan_error,
               (SELECT count(*) FROM v_regressions r
                 WHERE r.scan_id = ls.scan_id AND r.change = 'regressed') AS regressed,
               (SELECT count(*) FROM v_regressions r
                 WHERE r.scan_id = ls.scan_id AND r.change = 'resolved')  AS resolved,
               EXISTS (SELECT 1 FROM scans s WHERE s.touchpoint_id = t.id
                         AND s.status IN ('queued', 'running'))           AS running,
               (t.next_run_at IS NOT NULL AND t.next_run_at <= now())    AS due
        FROM touchpoints t
        LEFT JOIN v_latest_scan ls ON ls.touchpoint_id = t.id
        LEFT JOIN LATERAL (
            SELECT s.id, s.status, s.error FROM scans s WHERE s.touchpoint_id = t.id
            ORDER BY s.id DESC LIMIT 1
        ) last ON true
        WHERE t.matter_id = :id
        ORDER BY t.id
        """,
        id=matter_id,
    )


def scans_for_matter(session: Session, matter_id: int, limit: int = 100) -> list[Row]:
    return _rows(
        session,
        """
        SELECT s.id, s.touchpoint_id, s.status, s.error, s.started_at, s.finished_at,
               s.triggered_by, s.scanner_version, t.kind, t.target,
               (SELECT count(*) FROM findings f WHERE f.scan_id = s.id) AS findings,
               (SELECT count(*) FROM v_regressions r
                 WHERE r.scan_id = s.id AND r.change = 'regressed')     AS regressed,
               (SELECT count(*) FROM v_regressions r
                 WHERE r.scan_id = s.id AND r.change = 'resolved')      AS resolved
        FROM scans s JOIN touchpoints t ON t.id = s.touchpoint_id
        WHERE t.matter_id = :id
        ORDER BY s.started_at DESC NULLS LAST, s.id DESC
        LIMIT :limit
        """,
        id=matter_id,
        limit=limit,
    )


def latest_findings_for_matter(session: Session, matter_id: int) -> list[Row]:
    rows = _rows(
        session,
        """
        SELECT e.*, t.kind AS touchpoint_kind, t.target AS touchpoint_target,
               EXISTS (SELECT 1 FROM v_regressions r WHERE r.finding_id = e.finding_id
                         AND r.change = 'regressed')            AS regressed
        FROM v_latest_scan ls
        JOIN touchpoints t           ON t.id = ls.touchpoint_id AND t.active
        JOIN v_effective_findings e  ON e.scan_id = ls.scan_id
        WHERE t.matter_id = :id
        """,
        id=matter_id,
    )
    order = {s: i for i, s in enumerate(STATUS_ORDER)}
    return sorted(
        rows,
        key=lambda r: (
            order.get(r["effective_status"], 99),
            r["paragraph"],
            r["rule_id"],
            r["target"],
        ),
    )


def scan(session: Session, scan_id: int) -> Row | None:
    return _one(
        session,
        """
        SELECT s.*, t.kind, t.target, t.matter_id, m.title AS matter_title,
               c.id AS client_id, c.name AS client_name
        FROM scans s
        JOIN touchpoints t ON t.id = s.touchpoint_id
        JOIN matters m     ON m.id = t.matter_id
        JOIN clients c     ON c.id = m.client_id
        WHERE s.id = :id
        """,
        id=scan_id,
    )


def artifacts_for_scan(session: Session, scan_id: int) -> list[Row]:
    return _rows(session, "SELECT * FROM artifacts WHERE scan_id = :id ORDER BY id", id=scan_id)


def findings_for_scan(session: Session, scan_id: int) -> list[Row]:
    rows = _rows(session, "SELECT * FROM v_effective_findings WHERE scan_id = :id", id=scan_id)
    order = {s: i for i, s in enumerate(STATUS_ORDER)}
    return sorted(
        rows, key=lambda r: (order.get(r["effective_status"], 99), r["rule_id"], r["target"])
    )


def regressions_for_scan(session: Session, scan_id: int) -> list[Row]:
    return _rows(
        session,
        "SELECT * FROM v_regressions WHERE scan_id = :id ORDER BY change, rule_id",
        id=scan_id,
    )


def finding(session: Session, finding_id: int) -> Row | None:
    return _one(
        session,
        """
        SELECT e.*, s.status AS scan_status, s.started_at AS scan_started_at,
               s.finished_at AS scan_finished_at, s.scanner_version,
               t.kind AS touchpoint_kind, t.target AS touchpoint_target,
               m.title AS matter_title, c.id AS client_id, c.name AS client_name,
               r.change AS change, r.prev_status AS change_from
        FROM v_effective_findings e
        JOIN scans s       ON s.id = e.scan_id
        JOIN touchpoints t ON t.id = e.touchpoint_id
        JOIN matters m     ON m.id = e.matter_id
        JOIN clients c     ON c.id = m.client_id
        LEFT JOIN v_regressions r ON r.finding_id = e.finding_id
        WHERE e.finding_id = :id
        """,
        id=finding_id,
    )


def reviews_for_finding(session: Session, finding_id: int) -> list[Row]:
    return _rows(
        session,
        """
        SELECT r.id, r.decision, r.reason, r.created_at,
               u.name AS reviewer_name, u.email AS reviewer_email, u.role AS reviewer_role
        FROM reviews r JOIN users u ON u.id = r.reviewer_id
        WHERE r.finding_id = :id
        ORDER BY r.created_at, r.id
        """,
        id=finding_id,
    )


def evidence_artifact(kind: str, target: str, artifacts: list[Row]) -> Row | None:
    """The stored file a finding was computed from (same rule as the webhook payload)."""
    if kind == "page":
        return next((a for a in artifacts if a["kind"] == "html"), None)
    path = target.split("#", 1)[0]
    return next((a for a in artifacts if a["name"] == path), None)
