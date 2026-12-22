#!/usr/bin/env python3
"""Tests for per-task Ollama model and request settings."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import llm


class OllamaTaskConfigTests(unittest.TestCase):
    def test_step_model_defaults_to_shared_model_and_empty_override(self) -> None:
        with patch.dict(
            os.environ,
            {
                "OLLAMA_DRAFT_MODEL": "",
                "OLLAMA_DRAFT_THINK": "false",
                "OLLAMA_DRAFT_NUM_CTX": "2048",
                "OLLAMA_DRAFT_NUM_PREDICT": "350",
                "OLLAMA_DRAFT_TEMPERATURE": "0.3",
            },
            clear=False,
        ):
            config = llm._task_config("draft")

        self.assertEqual(config.model, llm.OLLAMA_MODEL)
        self.assertFalse(config.think)
        self.assertEqual(config.num_ctx, 2048)
        self.assertEqual(config.num_predict, 350)
        self.assertEqual(config.temperature, 0.3)

    def test_step_reads_model_reasoning_and_context_overrides(self) -> None:
        with patch.dict(
            os.environ,
            {
                "OLLAMA_REVIEW_MODEL": "qwen3.5:4b",
                "OLLAMA_REVIEW_THINK": "true",
                "OLLAMA_REVIEW_NUM_CTX": "4096",
                "OLLAMA_REVIEW_NUM_PREDICT": "512",
                "OLLAMA_REVIEW_TEMPERATURE": "0.1",
            },
            clear=False,
        ):
            config = llm._task_config("review")

        self.assertEqual(config.model, "qwen3.5:4b")
        self.assertTrue(config.think)
        self.assertEqual(config.num_ctx, 4096)
        self.assertEqual(config.num_predict, 512)
        self.assertEqual(config.temperature, 0.1)

    def test_discovery_step_has_large_context_default(self) -> None:
        with patch.dict(
            os.environ,
            {
                "OLLAMA_DISCOVER_MODEL": "",
                "OLLAMA_DISCOVER_THINK": "false",
                "OLLAMA_DISCOVER_NUM_PREDICT": "1400",
                "OLLAMA_DISCOVER_TEMPERATURE": "0.1",
            },
            clear=False,
        ):
            os.environ.pop("OLLAMA_DISCOVER_NUM_CTX", None)
            config = llm._task_config("discover")

        self.assertEqual(config.model, llm.OLLAMA_MODEL)
        self.assertEqual(config.num_ctx, 8192)
        self.assertEqual(config.num_predict, 1400)

    def test_invalid_reasoning_or_context_settings_raise_clear_errors(self) -> None:
        with patch.dict(os.environ, {"OLLAMA_PLAN_THINK": "sometimes"}, clear=False):
            with self.assertRaisesRegex(ValueError, "OLLAMA_PLAN_THINK must be true or false"):
                llm._task_config("plan")

        with patch.dict(os.environ, {"OLLAMA_PLAN_NUM_CTX": "0"}, clear=False):
            with self.assertRaisesRegex(ValueError, "OLLAMA_PLAN_NUM_CTX must be a positive integer"):
                llm._task_config("plan")

        with patch.dict(os.environ, {"OLLAMA_PLAN_TEMPERATURE": "2.1"}, clear=False):
            with self.assertRaisesRegex(ValueError, "OLLAMA_PLAN_TEMPERATURE must be between 0 and 2"):
                llm._task_config("plan")

    def test_chat_uses_selected_task_configuration_in_ollama_payload(self) -> None:
        config = llm.OllamaTaskConfig(
            model="test-model",
            think=True,
            num_ctx=4096,
            num_predict=64,
            temperature=0.6,
        )
        response = Mock()
        response.json.return_value = {"message": {"content": '{"ok": true}'}}

        with patch.dict(llm.OLLAMA_TASK_CONFIG, {"draft": config}), patch.object(
            llm.requests, "post", return_value=response
        ) as post:
            result = llm._chat_json("system", "user", task="draft")

        payload = post.call_args.kwargs["json"]
        self.assertEqual(result, {"ok": True})
        self.assertEqual(payload["model"], "test-model")
        self.assertIs(payload["think"], True)
        self.assertEqual(payload["options"]["num_ctx"], 4096)
        self.assertEqual(payload["options"]["num_predict"], 64)
        self.assertEqual(payload["options"]["temperature"], 0.6)

    def test_thinking_only_response_reports_task_and_does_not_retry(self) -> None:
        config = llm.OllamaTaskConfig(
            model="review-model",
            think=True,
            num_ctx=4096,
            num_predict=400,
            temperature=0.2,
        )
        response = Mock()
        response.json.return_value = {
            "message": {"content": "", "thinking": "Still reasoning"},
            "done_reason": "length",
        }

        with patch.dict(llm.OLLAMA_TASK_CONFIG, {"review": config}), patch.object(
            llm.requests, "post", return_value=response
        ) as post:
            with self.assertRaisesRegex(
                RuntimeError,
                r"no final content for review .*done_reason=length.*"
                r"OLLAMA_REVIEW_NUM_PREDICT.*OLLAMA_REVIEW_THINK=false",
            ):
                llm._chat_json("system", "user", task="review")

        post.assert_called_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
