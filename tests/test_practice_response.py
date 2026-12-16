"""Tests for practice directives and state passed to the LLM."""

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from config import Config
from loop2 import trigger_whisper


class PracticeResponseTests(unittest.IsolatedAsyncioTestCase):
    def _config(self) -> Config:
        return Config(
            coaching_mode="english",
            llm_provider="openai",
            llm_api_key="test-key",
            llm_model="test-model",
            prompt_file="prompts/v4.txt",
        )

    async def test_advance_directive_is_not_spoken(self) -> None:
        llm_mock = AsyncMock(return_value="ADVANCE: Good. Now: describe your routine.")
        with (
            patch("loop2._call_llm", new=llm_mock),
            patch("loop2._synthesize_tts", new=AsyncMock(return_value=([[0.0]], 16000))),
            patch("loop2._play_audio", new=AsyncMock(return_value=100.0)),
        ):
            result = await trigger_whisper(
                self._config(),
                [],
                [],
                practice_step="assessment",
                current_challenge="Say this: introduce yourself.",
            )

        self.assertTrue(result.practice_advance)
        self.assertEqual(result.raw_llm_response, "ADVANCE: Good. Now: describe your routine.")
        self.assertEqual(result.spoken_text, "Good. Now: describe your routine.")
        self.assertNotIn("ADVANCE:", result.spoken_text)

        payload = json.loads(llm_mock.await_args.args[1])
        self.assertEqual(payload["practice_step"], "assessment")
        self.assertEqual(payload["current_challenge"], "Say this: introduce yourself.")

    async def test_retry_directive_is_parsed_without_advancing(self) -> None:
        with (
            patch("loop2._call_llm", new=AsyncMock(return_value="RETRY: I went yesterday. Again.")),
            patch("loop2._synthesize_tts", new=AsyncMock(return_value=([[0.0]], 16000))),
            patch("loop2._play_audio", new=AsyncMock(return_value=100.0)),
        ):
            result = await trigger_whisper(
                self._config(),
                [],
                [],
                practice_step="assessment",
            )

        self.assertFalse(result.practice_advance)
        self.assertEqual(result.spoken_text, "I went yesterday. Again.")
    async def test_missing_required_directive_is_an_error_not_speech(self) -> None:
        config = self._config()
        config.prompt_file = "prompts/v5.txt"
        with (
            patch("loop2._call_llm", new=AsyncMock(return_value="Your sentence is correct.")),
            patch("loop2._synthesize_tts", new=AsyncMock()) as tts_mock,
        ):
            result = await trigger_whisper(
                config,
                [],
                [],
                practice_step="assessment",
            )

        self.assertEqual(result.outcome, "error")
        self.assertEqual(result.spoken_text, "")
        self.assertIn("directive", result.error)
        tts_mock.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
