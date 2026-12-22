#!/usr/bin/env python3
"""Tests for explicit location overrides in generated search plans."""

from __future__ import annotations

import sys
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import llm
import outreach_worker


class SearchPlanLocationTests(unittest.TestCase):
    def test_planner_normalizes_cross_industry_search_briefs(self) -> None:
        model_plan = {
            "summary": "Analytics roles across industries",
            "searches": [{
                "field": "Data Analytics",
                "functions": ["business intelligence analyst"],
                "industries": ["retail", "logistics", "manufacturing"],
                "keywords": ["SQL", "forecasting"],
                "location": "Paris",
                "location_variants": ["Toronto", "GTA", "Canada"],
                "remote": False,
                "why": "Transferable analytics skills.",
            }],
        }
        with patch.object(llm, "build_cv_text_for_llm", return_value="CV"), patch.object(
            llm, "profile_full_name", return_value="Applicant"
        ), patch.object(llm, "_chat_json", return_value=model_plan) as chat:
            plan = llm.suggest_search_plan(
                {"bio": "Data analyst"},
                requested_city="Toronto",
            )

        brief = plan["searches"][0]
        self.assertEqual(brief["functions"], ["business intelligence analyst"])
        self.assertEqual(brief["industries"], ["retail", "logistics", "manufacturing"])
        self.assertEqual(brief["keywords"], ["SQL", "forecasting"])
        self.assertEqual(brief["location"], "Toronto")
        self.assertEqual(brief["location_variants"], ["Toronto", "GTA", "Canada"])
        self.assertIn("Requested city: Toronto", chat.call_args.args[1])

    def test_explicit_city_overrides_every_generated_plan_location(self) -> None:
        generated_plan = {
            "summary": "Profile-based plan",
            "searches": [
                {
                    "field": "FinTech",
                    "location": "Paris",
                    "location_variants": ["Toronto", "Greater Toronto Area", "Canada"],
                    "remote": False,
                },
                {"field": "AI", "location": "", "remote": True},
            ],
        }
        args = Namespace(
            field=None,
            type=None,
            city="Toronto",
            location="",
            reuse_plan=False,
        )
        logger = Mock()

        with patch.object(
            outreach_worker.llm,
            "suggest_search_plan",
            return_value=generated_plan,
        ) as suggest, patch.object(outreach_worker, "save_search_plan") as save:
            searches = outreach_worker.resolve_search_plan(args, {}, logger)

        self.assertEqual([search["location"] for search in searches], ["Toronto", "Toronto"])
        self.assertEqual(
            searches[0]["location_variants"],
            ["Toronto", "Greater Toronto Area", "Canada"],
        )
        suggest.assert_called_once_with({}, requested_city="Toronto")
        self.assertEqual(
            [search["location"] for search in save.call_args.args[0]["searches"]],
            ["Toronto", "Toronto"],
        )

    def test_location_alias_overrides_reused_plan(self) -> None:
        saved_plan = {
            "summary": "Saved plan",
            "searches": [{"field": "FinTech", "location": "Paris", "remote": False}],
        }
        args = Namespace(
            field=None,
            type=None,
            city=None,
            location="Toronto",
            reuse_plan=True,
        )

        with patch.object(outreach_worker, "load_search_plan", return_value=saved_plan), patch.object(
            outreach_worker, "save_search_plan"
        ) as save, patch.object(outreach_worker.llm, "suggest_search_plan") as suggest:
            searches = outreach_worker.resolve_search_plan(args, {}, Mock())

        self.assertEqual(searches[0]["location"], "Toronto")
        save.assert_called_once()
        suggest.assert_not_called()

    def test_non_persistent_manual_plan_does_not_write_saved_plan(self) -> None:
        args = Namespace(
            field="Data Analytics",
            type="Full-time job",
            city="Toronto",
            location="",
            reuse_plan=False,
        )
        with patch.object(outreach_worker, "save_search_plan") as save:
            searches = outreach_worker.resolve_search_plan(
                args,
                {},
                Mock(),
                persist=False,
            )

        self.assertEqual(searches[0]["location"], "Toronto")
        save.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
