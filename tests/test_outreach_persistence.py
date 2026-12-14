#!/usr/bin/env python3
"""Tests for saving scraped leads before draft generation."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import db
import outreach_worker


class ScrapedLeadPersistenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = db.get_connection(":memory:")

    def tearDown(self) -> None:
        self.conn.close()

    def test_lead_is_saved_without_waiting_for_a_draft(self) -> None:
        lead = outreach_worker.scrape_lead_to_db(
            {
                "Company": "Acme Analytics",
                "Website": "https://www.acme.ca",
                "Email": "jobs@acme.ca",
                "Email Type": "jobs",
                "Score": 80,
                "Country": "Canada",
                "page_context": "Company profile",
            },
            self.conn,
            min_score=40,
        )

        self.assertIsNotNone(lead)
        self.assertEqual(lead["draft_status"], "none")
        self.assertIsNone(lead["draft_subject"])
        self.assertIsNone(lead["draft_body"])
        self.assertEqual(db.count_leads(conn=self.conn), 1)

    def test_existing_undrafted_company_is_returned_for_resume(self) -> None:
        first = outreach_worker.scrape_lead_to_db(
            {
                "Company": "Acme Analytics",
                "Website": "https://acme.ca",
                "Email": "jobs@acme.ca",
                "Score": 80,
            },
            self.conn,
            min_score=40,
        )
        resumed = outreach_worker.scrape_lead_to_db(
            {
                "Company": "Acme Analytics",
                "Website": "https://acme.ca",
                "Email": "contact@acme.ca",
                "Score": 75,
            },
            self.conn,
            min_score=40,
        )

        self.assertEqual(resumed["id"], first["id"])
        self.assertEqual(resumed["email"], "jobs@acme.ca")
        self.assertEqual(db.count_leads(conn=self.conn), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
