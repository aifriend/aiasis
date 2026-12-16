"""Tests for provider usage capture and STT quality metrics."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from config import Config
from loop2 import _call_openai
from stt_evaluation import word_error_rate


class ProviderUsageTests(unittest.IsolatedAsyncioTestCase):
    async def test_openai_token_usage_is_reported(self) -> None:
        response = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="Again."))],
            usage=SimpleNamespace(prompt_tokens=12, completion_tokens=3, total_tokens=15),
        )
        client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(create=AsyncMock(return_value=response))
            )
        )
        usage = []
        with patch("openai.AsyncOpenAI", return_value=client):
            text = await _call_openai(
                "system",
                "user",
                Config(llm_provider="openai", llm_api_key="test-key"),
                on_usage=usage.append,
            )

        self.assertEqual(text, "Again.")
        self.assertEqual(usage, [{
            "input_tokens": 12,
            "output_tokens": 3,
            "total_tokens": 15,
        }])


class WordErrorRateTests(unittest.TestCase):
    def test_word_error_rate_handles_substitutions_and_empty_input(self) -> None:
        self.assertAlmostEqual(word_error_rate("a b c", "a x c"), 1 / 3)
        self.assertEqual(word_error_rate("", ""), 0)
        self.assertEqual(word_error_rate("", "extra"), 1)


if __name__ == "__main__":
    unittest.main()
