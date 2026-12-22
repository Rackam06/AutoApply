"""Persistent queue operations for dashboard email sending."""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

import db


def get_send_queue(
    conn=None,
    *,
    include_sending: bool = True,
) -> List[Dict[str, Any]]:
    """Return queued leads in the order they were added."""
    own_conn = conn is None
    if own_conn:
        conn = db.get_connection()
    try:
        statuses = ("queued", "sending") if include_sending else ("queued",)
        placeholders = ", ".join("?" for _ in statuses)
        rows = conn.execute(
            f"""
            SELECT * FROM leads
            WHERE status IN ({placeholders})
            ORDER BY queued_at, id
            """,
            statuses,
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        if own_conn:
            conn.close()


def enqueue_ready_leads(lead_ids: List[int], conn=None) -> List[int]:
    """Persist eligible ready-to-send leads as queued."""
    own_conn = conn is None
    if own_conn:
        conn = db.get_connection()
    queued_ids: List[int] = []
    seen: set[int] = set()
    try:
        for lead_id in lead_ids:
            lead_id = int(lead_id)
            if lead_id in seen:
                continue
            seen.add(lead_id)
            queued_at = datetime.now(timezone.utc).isoformat(timespec="microseconds")
            cursor = conn.execute(
                """
                UPDATE leads
                SET status = 'queued', queued_at = ?, self_review_notes = NULL
                WHERE id = ?
                  AND draft_status = 'ready_to_send'
                  AND status IN ('pending', 'failed')
                """,
                (queued_at, lead_id),
            )
            if cursor.rowcount:
                queued_ids.append(lead_id)
        conn.commit()
        return queued_ids
    finally:
        if own_conn:
            conn.close()


def cancel_queued_leads(conn=None) -> int:
    """Return queued, unsent leads to the ordinary pending-send state."""
    own_conn = conn is None
    if own_conn:
        conn = db.get_connection()
    try:
        cursor = conn.execute(
            "UPDATE leads SET status = 'pending', queued_at = NULL WHERE status = 'queued'"
        )
        conn.commit()
        return cursor.rowcount
    finally:
        if own_conn:
            conn.close()


def recover_interrupted_sends(conn=None) -> int:
    """Make interrupted in-flight sends retryable after user confirmation."""
    own_conn = conn is None
    if own_conn:
        conn = db.get_connection()
    try:
        cursor = conn.execute(
            """
            UPDATE leads
            SET status = 'failed',
                queued_at = NULL,
                self_review_notes =
                    'Send was interrupted while in progress; verify your Sent folder before retrying.'
            WHERE status = 'sending'
            """
        )
        conn.commit()
        return cursor.rowcount
    finally:
        if own_conn:
            conn.close()


def process_send_queue(
    send_one: Callable[[Dict[str, Any]], Tuple[bool, Optional[str]]],
    *,
    delay_seconds: int,
    sent_today: int,
    daily_cap: int,
    sleep_fn: Callable[[float], None] = time.sleep,
    on_progress: Optional[Callable[[str, List[Dict[str, Any]]], None]] = None,
    conn=None,
) -> Dict[str, Any]:
    """Send queued leads sequentially, persisting every outcome immediately."""
    own_conn = conn is None
    if own_conn:
        conn = db.get_connection()
    queue = get_send_queue(conn, include_sending=False)
    result: Dict[str, Any] = {
        "sent": [],
        "failed": [],
        "remaining": [],
    }

    try:
        for index, lead in enumerate(queue):
            if sent_today + len(result["sent"]) >= daily_cap:
                break

            lead_id = int(lead["id"])
            claim = conn.execute(
                "UPDATE leads SET status = 'sending' WHERE id = ? AND status = 'queued'",
                (lead_id,),
            )
            conn.commit()
            if not claim.rowcount:
                continue
            if on_progress:
                on_progress(
                    f"Sending {index + 1}/{len(queue)} to {lead.get('email', '')}",
                    get_send_queue(conn),
                )

            try:
                ok, error = send_one(lead)
            except Exception as exc:
                ok, error = False, f"Unexpected send error: {exc}"

            if ok:
                sent_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
                db.update_lead(
                    lead_id,
                    conn=conn,
                    status="sent",
                    sent_at=sent_at,
                    queued_at=None,
                    self_review_notes=None,
                )
                result["sent"].append(lead)
            else:
                error_text = error or "Unknown send failure"
                db.update_lead(
                    lead_id,
                    conn=conn,
                    status="failed",
                    queued_at=None,
                    self_review_notes=f"Send failed: {error_text}",
                )
                result["failed"].append({
                    "lead": lead,
                    "error": error_text,
                })

            remaining = get_send_queue(conn)
            if on_progress:
                on_progress(
                    f"Sent {len(result['sent'])}; failed {len(result['failed'])}; "
                    f"{len(remaining)} still queued",
                    remaining,
                )

            if remaining and sent_today + len(result["sent"]) < daily_cap:
                if on_progress:
                    on_progress(
                        f"Waiting {delay_seconds}s before the next queued email",
                        remaining,
                    )
                sleep_fn(delay_seconds)

        result["remaining"] = get_send_queue(conn, include_sending=False)
        return result
    finally:
        if own_conn:
            conn.close()
