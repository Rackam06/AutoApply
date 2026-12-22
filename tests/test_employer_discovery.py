#!/usr/bin/env python3
"""Offline tests for evidence-grounded employer discovery."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import ANY, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import db
import llm
import outreach_worker
import scraper


class EmployerDiscoveryQueryTests(unittest.TestCase):
    def test_queries_cross_industries_and_city_metro_country_variants(self) -> None:
        queries = scraper.build_employer_discovery_queries({
            "field": "Data Analytics",
            "functions": ["business intelligence analyst"],
            "industries": ["retail", "logistics"],
            "keywords": ["SQL", "forecasting"],
            "location": "Toronto",
            "location_variants": ["Toronto", "Greater Toronto Area", "Canada"],
        })

        self.assertTrue(any("retail" in query for query in queries))
        self.assertTrue(any("logistics" in query for query in queries))
        self.assertTrue(any("business intelligence analyst" in query for query in queries))
        self.assertTrue(any("Toronto" in query for query in queries))
        self.assertTrue(any("Greater Toronto Area" in query for query in queries))
        self.assertTrue(any("Canada" in query for query in queries))
        self.assertTrue(all("top " not in query.lower() and "best " not in query.lower() for query in queries))

    def test_search_results_keep_backend_query_and_source_url(self) -> None:
        def fake_text(query, region, max_results, backend):
            return [{
                "title": "Acme Analytics",
                "body": "Analytics roles at Acme",
                "href": "https://acme.example/",
            }]

        with patch.object(scraper, "DDGS") as ddgs_class, patch.object(
            scraper.time, "sleep"
        ):
            ddgs_class.return_value.text.side_effect = fake_text
            results = scraper.search_web_results(["retail analytics Toronto"])

        self.assertEqual(len(results), 1)
        ddgs_class.return_value.text.assert_called_once_with(
            "retail analytics Toronto",
            region="wt-wt",
            max_results=10,
            backend="auto",
        )
        self.assertEqual(results[0]["backend"], "auto")
        self.assertTrue(all(result["query"] == "retail analytics Toronto" for result in results))
        self.assertTrue(all(result["url"].startswith("https://") for result in results))

    def test_search_logs_zero_result_outcomes(self) -> None:
        messages: list[str] = []
        with patch.object(scraper, "DDGS") as ddgs_class, patch.object(
            scraper.time, "sleep"
        ):
            ddgs_class.return_value.text.return_value = []
            results = scraper.search_web_results(
                ["retail analytics Toronto"],
                debug_fn=messages.append,
            )

        self.assertEqual(results, [])
        self.assertTrue(any("results=0 new_urls=0" in message for message in messages))


class EmployerCandidateValidationTests(unittest.TestCase):
    def test_rejects_unverified_domains_directories_and_wrong_locations(self) -> None:
        results = [
            {
                "title": "Acme Analytics | Data insights",
                "snippet": "Official site for Acme Analytics in Toronto",
                "url": "https://acme.ca/",
            },
            {
                "title": "Top analytics companies in Toronto",
                "snippet": "A directory of analytics companies",
                "url": "https://medium.com/analytics-directory",
            },
        ]
        candidates = [
            {
                "company": "Acme Analytics",
                "website_url": "https://acme.ca/",
                "evidence_url": "https://acme.ca/",
                "location": "Toronto, Canada",
                "contact_search_terms": ["people team", "careers"],
            },
            {
                "company": "Invented Company",
                "website_url": "https://invented.example/",
                "evidence_url": "https://acme.ca/",
                "location": "Toronto",
            },
            {
                "company": "Toronto Analytics Directory",
                "website_url": "https://medium.com/analytics-directory",
                "evidence_url": "https://medium.com/analytics-directory",
                "location": "Toronto",
            },
            {
                "company": "Acme Analytics",
                "website_url": "https://acme.ca/",
                "evidence_url": "https://acme.ca/",
                "location": "Paris",
            },
        ]

        validation = scraper.validate_employer_candidates(
            candidates,
            results,
            allowed_locations=["Toronto", "Greater Toronto Area", "Canada"],
        )

        self.assertEqual([item["company"] for item in validation["accepted"]], ["Acme Analytics"])
        self.assertEqual(validation["accepted"][0]["contact_search_terms"], ["people team", "careers"])
        self.assertEqual(validation["rejected"]["missing or unsupported source URL"], 1)
        self.assertEqual(validation["rejected"]["blocked or directory domain"], 1)
        self.assertEqual(validation["rejected"]["candidate location outside search scope"], 1)

    def test_discovery_prompt_uses_result_evidence_and_discover_task(self) -> None:
        search_results = [{
            "title": "Acme Analytics",
            "snippet": "Business intelligence team in Toronto",
            "url": "https://acme.ca/",
            "query": "retail business intelligence Toronto",
            "backend": "auto",
        }]
        response = {
            "employers": [{
                "company": "Acme Analytics",
                "website_url": "https://acme.ca/",
                "industry": "retail",
                "location": "Toronto",
                "fit_reason": "Retail demand forecasting uses BI skills.",
                "hiring_evidence": "No explicit posting found.",
                "evidence_url": "https://acme.ca/",
                "contact_search_terms": ["careers"],
            }]
        }

        with patch.object(llm, "build_cv_text_for_llm", return_value="CV"), patch.object(
            llm, "_chat_json", return_value=response
        ) as chat:
            candidates = llm.discover_employers(
                {"bio": "Business intelligence analyst"},
                {"field": "Analytics", "industries": ["retail"]},
                search_results,
            )

        self.assertEqual(candidates, response["employers"])
        self.assertEqual(chat.call_args.kwargs["task"], "discover")
        self.assertIn("do not invent companies", chat.call_args.args[0].lower())
        self.assertIn("https://acme.ca/", chat.call_args.args[1])


class EmployerDiscoveryPipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = db.get_connection(":memory:")

    def tearDown(self) -> None:
        self.conn.close()

    def test_accepted_candidate_is_scraped_and_lead_is_saved(self) -> None:
        search = {
            "field": "Data Analytics",
            "functions": ["business intelligence analyst"],
            "industries": ["retail"],
            "keywords": ["SQL"],
            "app_type": "Full-time job",
            "location": "Toronto",
            "location_variants": ["Toronto", "GTA", "Canada"],
            "remote": False,
        }
        source = {
            "title": "Acme Analytics",
            "snippet": "Acme Analytics is in Toronto",
            "url": "https://acme.ca/",
            "query": "retail BI Toronto",
            "backend": "auto",
        }
        candidate = {
            "company": "Acme Analytics",
            "website_url": "https://acme.ca/",
            "industry": "retail",
            "location": "Toronto",
            "fit_reason": "Retail uses business intelligence.",
            "hiring_evidence": "No explicit posting found.",
            "evidence_url": "https://acme.ca/",
            "contact_search_terms": ["careers"],
        }
        raw_lead = {
            "Company": "Acme Analytics",
            "Website": "acme.ca",
            "Email": "jobs@acme.ca",
            "Email Type": "jobs",
            "Score": 80,
            "Country": "Canada",
            "page_context": "Acme Analytics careers",
        }
        stats = {
            "queries": 0,
            "search_results": 0,
            "backend_results": {},
            "attempted_domains": set(),
            "repeat_candidates_skipped": 0,
            "candidates": 0,
            "candidate_rejected": 0,
            "companies_scraped": 0,
            "emails_extracted": 0,
            "saved_leads": 0,
            "leads_found": 0,
            "skipped": 0,
            "ready": 0,
            "flagged": 0,
            "rejected": 0,
        }
        logger = Mock()

        with patch.object(
            outreach_worker, "search_web_results", return_value=[source]
        ), patch.object(
            outreach_worker.llm, "discover_employers", return_value=[candidate]
        ), patch.object(
            outreach_worker, "scrape_company_url", return_value=[raw_lead]
        ) as scrape_site, patch.object(
            outreach_worker, "process_lead_draft", return_value="ready_to_send"
        ):
            outreach_worker.run_one_search(
                search,
                conn=self.conn,
                profile={},
                min_score=40,
                max_results=10,
                stats=stats,
                logger=logger,
            )
            outreach_worker.run_one_search(
                search,
                conn=self.conn,
                profile={},
                min_score=40,
                max_results=10,
                stats=stats,
                logger=logger,
            )

        saved = db.get_leads(conn=self.conn)
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["email"], "jobs@acme.ca")
        self.assertEqual(stats["candidates"], 2)
        self.assertEqual(stats["companies_scraped"], 1)
        self.assertEqual(stats["repeat_candidates_skipped"], 1)
        self.assertEqual(stats["emails_extracted"], 1)
        self.assertEqual(stats["saved_leads"], 1)
        scrape_site.assert_called_once_with(
            "https://acme.ca/",
            debug_fn=ANY,
            contact_search_terms=["careers"],
        )

    def test_preview_prints_candidates_without_scraping_or_persistence(self) -> None:
        logger = Mock()
        search = {"field": "Analytics", "location": "Toronto"}
        candidates = [{
            "company": "Acme Analytics",
            "website_url": "https://acme.ca/",
            "industry": "retail",
            "location": "Toronto",
            "fit_reason": "Relevant",
            "evidence_url": "https://acme.ca/",
            "contact_search_terms": ["careers"],
        }]

        with patch.object(
            outreach_worker,
            "research_employers_for_search",
            return_value=(["query"], [{"url": "https://acme.ca/"}], candidates, {}),
        ), patch.object(outreach_worker, "scrape_company_url") as scrape_site, patch.object(
            db, "insert_lead"
        ) as insert_lead:
            outreach_worker.run_discovery_preview(
                [search],
                {},
                max_results=10,
                logger=logger,
            )

        scrape_site.assert_not_called()
        insert_lead.assert_not_called()
        logger.info.assert_any_call(
            "Candidate: %s | %s | industry=%s | location=%s | evidence=%s | "
            "fit=%s | contact terms=%s",
            "Acme Analytics",
            "https://acme.ca/",
            "retail",
            "Toronto",
            "https://acme.ca/",
            "Relevant",
            "careers",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
