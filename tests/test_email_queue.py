#!/usr/bin/env python3
"""Tests for the persistent dashboard email queue."""

from __future__ import annotations

import sys
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import db
import email_queue


class EmailQueueTests(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = db.get_connection(":memory:")

    def tearDown(self) -> None:
        self.conn.close()

    def add_ready_lead(self, email: str, *, status: str = "pending") -> int:
        lead_id = db.insert_lead(
            {
                "company": email.split("@")[0],
                "website": email.split("@")[1],
                "email": email,
                "draft_status": "ready_to_send",
                "draft_subject": "Hello",
                "draft_body": "A message",
                "status": status,
            },
            conn=self.conn,
        )
        self.assertIsNotNone(lead_id)
        return int(lead_id)

    def test_selected_ready_leads_are_persisted_in_queue(self) -> None:
        first_id = self.add_ready_lead("first@example.ca")
        second_id = self.add_ready_lead("second@example.ca", status="failed")

        queued = email_queue.enqueue_ready_leads(
            [first_id, second_id, first_id],
            conn=self.conn,
        )

        self.assertEqual(queued, [first_id, second_id])
        self.assertEqual(
            {lead["id"] for lead in email_queue.get_send_queue(self.conn)},
            {first_id, second_id},
        )
        self.assertTrue(all(db.get_lead(lead_id, self.conn)["queued_at"] for lead_id in queued))

    def test_queue_sends_every_lead_with_exact_configured_delay(self) -> None:
        first_id = self.add_ready_lead("first@example.ca")
        second_id = self.add_ready_lead("second@example.ca")
        email_queue.enqueue_ready_leads([first_id, second_id], conn=self.conn)
        sent_emails: list[str] = []
        sleeps: list[float] = []

        def fake_send(lead: dict) -> tuple[bool, None]:
            sent_emails.append(lead["email"])
            return True, None

        result = email_queue.process_send_queue(
            fake_send,
            delay_seconds=60,
            sent_today=0,
            daily_cap=50,
            sleep_fn=sleeps.append,
            conn=self.conn,
        )

        self.assertEqual(sent_emails, ["first@example.ca", "second@example.ca"])
        self.assertEqual(sleeps, [60])
        self.assertEqual(len(result["sent"]), 2)
        self.assertEqual(result["remaining"], [])
        self.assertEqual(db.get_lead(first_id, self.conn)["status"], "sent")
        self.assertEqual(db.get_lead(second_id, self.conn)["status"], "sent")

    def test_failures_do_not_abort_remaining_queue_and_are_retryable(self) -> None:
        first_id = self.add_ready_lead("first@example.ca")
        second_id = self.add_ready_lead("second@example.ca")
        email_queue.enqueue_ready_leads([first_id, second_id], conn=self.conn)
        send = Mock(side_effect=[
            (False, "SMTP unavailable"),
            (True, None),
        ])

        result = email_queue.process_send_queue(
            send,
            delay_seconds=30,
            sent_today=0,
            daily_cap=50,
            sleep_fn=Mock(),
            conn=self.conn,
        )

        self.assertEqual(send.call_count, 2)
        self.assertEqual(len(result["failed"]), 1)
        self.assertEqual(result["sent"][0]["email"], "second@example.ca")
        failed = db.get_lead(first_id, self.conn)
        self.assertEqual(failed["status"], "failed")
        self.assertIn("SMTP unavailable", failed["self_review_notes"])
        self.assertIsNone(failed["queued_at"])

    def test_daily_cap_leaves_unsent_items_queued(self) -> None:
        first_id = self.add_ready_lead("first@example.ca")
        second_id = self.add_ready_lead("second@example.ca")
        email_queue.enqueue_ready_leads([first_id, second_id], conn=self.conn)
        send = Mock(return_value=(True, None))

        result = email_queue.process_send_queue(
            send,
            delay_seconds=60,
            sent_today=49,
            daily_cap=50,
            sleep_fn=Mock(),
            conn=self.conn,
        )

        send.assert_called_once()
        self.assertEqual(len(result["sent"]), 1)
        self.assertEqual([lead["id"] for lead in result["remaining"]], [second_id])
        self.assertEqual(db.get_lead(second_id, self.conn)["status"], "queued")

    def test_cancel_queue_and_confirmed_interruption_recovery(self) -> None:
        queued_id = self.add_ready_lead("queued@example.ca")
        interrupted_id = self.add_ready_lead("interrupted@example.ca")
        email_queue.enqueue_ready_leads([queued_id], conn=self.conn)
        db.update_lead(interrupted_id, conn=self.conn, status="sending")

        self.assertEqual(email_queue.cancel_queued_leads(conn=self.conn), 1)
        self.assertEqual(email_queue.recover_interrupted_sends(conn=self.conn), 1)
        self.assertEqual(db.get_lead(queued_id, self.conn)["status"], "pending")
        recovered = db.get_lead(interrupted_id, self.conn)
        self.assertEqual(recovered["status"], "failed")
        self.assertIn("verify your Sent folder", recovered["self_review_notes"])

    def test_existing_database_is_migrated_with_queue_timestamp(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.db"
            legacy = sqlite3.connect(path)
            legacy.execute(
                """
                CREATE TABLE leads (
                    id INTEGER PRIMARY KEY,
                    company TEXT,
                    website TEXT,
                    email TEXT UNIQUE,
                    email_type TEXT,
                    score INTEGER,
                    country TEXT,
                    page_context TEXT,
                    contact_quality TEXT,
                    draft_subject TEXT,
                    draft_body TEXT,
                    draft_status TEXT DEFAULT 'none',
                    self_review_notes TEXT,
                    status TEXT DEFAULT 'pending',
                    created_at TEXT,
                    sent_at TEXT
                )
                """
            )
            legacy.commit()
            legacy.close()

            migrated = db.get_connection(str(path))
            try:
                columns = {
                    row["name"]
                    for row in migrated.execute("PRAGMA table_info(leads)").fetchall()
                }
            finally:
                migrated.close()

        self.assertIn("queued_at", columns)


if __name__ == "__main__":
    unittest.main(verbosity=2)
