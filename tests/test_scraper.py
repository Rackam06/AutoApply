#!/usr/bin/env python3
"""Offline scraper tests plus an optional single-URL inspection mode."""

from __future__ import annotations

import argparse
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import scraper


class EmailScrapingTests(unittest.TestCase):
    def test_extracts_mailto_and_visible_emails_and_filters_junk(self) -> None:
        soup = BeautifulSoup(
            """
            <html><body>
                <a href="mailto:HELLO@acme.ca?subject=Careers">Email us</a>
                <p>Recruiting: jobs@acme.ca</p>
                <p>Contact again: hello@acme.ca</p>
                <p>System address: noreply@acme.ca</p>
            </body></html>
            """,
            "html.parser",
        )

        results = scraper.extract_emails_from_page(soup, "https://acme.ca/contact")
        by_email = {item["email"]: item for item in results}

        self.assertEqual(set(by_email), {"hello@acme.ca", "jobs@acme.ca"})
        self.assertEqual(by_email["hello@acme.ca"]["email_type"], "contact")
        self.assertEqual(by_email["jobs@acme.ca"]["email_type"], "jobs")
        self.assertGreater(by_email["hello@acme.ca"]["score"], by_email["jobs@acme.ca"]["score"])

    def test_classifies_and_scores_useful_address_patterns(self) -> None:
        self.assertEqual(scraper.classify_email("careers"), "jobs")
        self.assertEqual(scraper.classify_email("hello"), "contact")
        self.assertEqual(scraper.classify_email("info"), "info")
        self.assertEqual(scraper.classify_email("jane.doe"), "person")
        self.assertGreater(
            scraper.score_email("jane.doe@acme.ca"),
            scraper.score_email("jobs@acme.ca"),
        )
        self.assertEqual(scraper.score_email("not-an-email"), 0)

    def test_matches_company_domain_and_rejects_unrelated_domain(self) -> None:
        self.assertTrue(scraper.email_matches_site("jobs@acme.ca", "https://www.acme.ca"))
        self.assertTrue(scraper.email_matches_site("jobs@mail.acme.ca", "https://acme.ca"))
        self.assertFalse(scraper.email_matches_site("jobs@other.ca", "https://acme.ca"))
        self.assertFalse(scraper.email_matches_site("invalid-address", "https://acme.ca"))


class CompanyScrapingTests(unittest.TestCase):
    def test_search_notifies_callback_as_company_leads_are_found(self) -> None:
        url = "https://acme.ca"
        soup = BeautifulSoup("<html><head><title>Acme Analytics</title></head></html>", "html.parser")
        leads = [{"Company": "Acme Analytics", "Website": "acme.ca", "Email": "jobs@acme.ca"}]
        callback = Mock()

        with patch.object(scraper, "DDGS") as ddgs_class, patch.object(
            scraper, "fetch_page", return_value=soup
        ), patch.object(scraper, "scrape_company_url", return_value=leads), patch.object(
            scraper.time, "sleep"
        ):
            ddgs_class.return_value.text.return_value = [{"href": url}]
            result = scraper.search_and_scrape(["FinTech companies"], on_lead=callback)

        self.assertEqual(result, leads)
        ddgs_class.return_value.text.assert_called_once_with(
            "FinTech companies",
            region="wt-wt",
            max_results=10,
            backend="auto",
        )
        callback.assert_called_once_with(leads[0])

    def test_scrapes_contact_page_and_returns_company_lead(self) -> None:
        base_url = "https://acme.ca"
        contact_url = f"{base_url}/contact-us"
        pages = {
            base_url: BeautifulSoup(
                """
                <html><head>
                    <title>Acme Analytics | Welcome</title>
                    <meta property="og:site_name" content="Acme Analytics">
                </head><body>
                    <p>Acme builds analytics products.</p>
                    <a href="/contact-us">Contact us</a>
                </body></html>
                """,
                "html.parser",
            ),
            contact_url: BeautifulSoup(
                """
                <html><head><title>Contact Acme Analytics</title></head><body>
                    <p>For career inquiries, email our recruiting team.</p>
                    <a href="mailto:jobs@acme.ca">Careers</a>
                </body></html>
                """,
                "html.parser",
            ),
        }
        fetched_urls: list[str] = []

        def fake_fetch_page(url: str) -> BeautifulSoup | None:
            fetched_urls.append(url)
            return pages.get(url)

        with patch.object(scraper, "fetch_page", side_effect=fake_fetch_page):
            leads = scraper.scrape_company_url(base_url)

        self.assertIn(contact_url, fetched_urls)
        self.assertEqual(len(leads), 1)
        self.assertEqual(leads[0]["Company"], "Acme Analytics")
        self.assertEqual(leads[0]["Website"], "acme.ca")
        self.assertEqual(leads[0]["Email"], "jobs@acme.ca")
        self.assertEqual(leads[0]["Email Type"], "jobs")
        self.assertEqual(leads[0]["Country"], "Canada")
        self.assertIn("Contact Acme Analytics", leads[0]["page_context"])

    def test_checks_contact_pages_even_with_homepage_email_and_deduplicates(self) -> None:
        base_url = "https://acme.ca"
        contact_url = f"{base_url}/contact-us"
        pages = {
            base_url: BeautifulSoup(
                """
                <html><head><title>Acme Analytics</title></head><body>
                    <a href="mailto:info@acme.ca">Email us</a>
                    <a href="/contact-us">Contact</a>
                </body></html>
                """,
                "html.parser",
            ),
            contact_url: BeautifulSoup(
                """
                <html><head><title>Contact Acme Analytics</title></head><body>
                    <a href="mailto:info@acme.ca">General inquiries</a>
                    <a href="mailto:jane.doe@acme.ca">Jane Doe</a>
                </body></html>
                """,
                "html.parser",
            ),
        }
        fetched_urls: list[str] = []

        def fake_fetch_page(url: str) -> BeautifulSoup | None:
            fetched_urls.append(url)
            return pages.get(url)

        with patch.object(scraper, "fetch_page", side_effect=fake_fetch_page):
            leads = scraper.scrape_company_url(base_url)

        emails = [lead["Email"] for lead in leads]
        self.assertIn(contact_url, fetched_urls)
        self.assertEqual(set(emails), {"info@acme.ca", "jane.doe@acme.ca"})
        self.assertEqual(len(emails), len(set(emails)))

    def test_skips_blocked_domain_before_fetching(self) -> None:
        with patch.object(scraper, "fetch_page") as fetch_page:
            leads = scraper.scrape_company_url("https://www.linkedin.com/company/acme")

        self.assertEqual(leads, [])
        fetch_page.assert_not_called()


def inspect_url(url: str) -> None:
    """Run the real scraper against one explicitly supplied URL for local inspection."""
    leads = scraper.scrape_company_url(url, debug_fn=print)
    if not leads:
        print("\nNo matching leads returned.")
        return

    print(f"\n{len(leads)} lead(s) returned:")
    for lead in leads:
        print(
            f"\n{lead['Company']} | {lead['Website']} | {lead['Email']} | "
            f"{lead['Email Type']} | score {lead['Score']} | {lead['Country']}"
        )
        print(f"Page context:\n{lead['page_context']}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Test or inspect AutoApply scraping")
    parser.add_argument(
        "--url",
        help="Scrape one company URL live and print the results; omit to run offline tests",
    )
    args = parser.parse_args()
    if args.url:
        inspect_url(args.url)
    else:
        unittest.main(argv=[sys.argv[0]], verbosity=2)


if __name__ == "__main__":
    main()
