"""Regression tests for coaching modes, practice progression, pause, and aborts."""

import asyncio
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import loop1
import main
from config import Config
from loop2 import WhisperResult


def _config(mode: str = "english") -> Config:
    config = Config(
        llm_provider="openai",
        llm_api_key="test-key",
        llm_model="test-model",
        prompt_file=f"prompts/{'v1' if mode == 'meeting' else 'v2'}.txt",
    )
    config.coaching_mode = mode
    return config


def _result(text: str, outcome: str = "spoken", advance=None) -> WhisperResult:
    result = WhisperResult(
        outcome=outcome,
        raw_llm_response=text,
        llm_response=text,
        spoken_text=text if outcome in ("spoken", "aborted") else "",
    )
    result.practice_advance = advance
    return result


class PauseAndAbortTests(unittest.IsolatedAsyncioTestCase):
    def tearDown(self) -> None:
        loop1._pause_reasons.clear()

    async def test_pause_reasons_are_independent(self) -> None:
        loop1.pause("whisper")
        loop1.pause("user")
        loop1.resume("whisper")
        self.assertTrue(loop1.is_paused())
        self.assertTrue(loop1.is_paused("user"))
        loop1.resume("user")
        self.assertFalse(loop1.is_paused())

    async def test_abort_without_playback_does_not_change_previous_result(self) -> None:
        session = main.Session(_config())
        previous = _result("Earlier feedback")
        session.whisper_results.append(previous)

        with patch("main.abort_playback"):
            await main._handle_key("x", session)

        self.assertFalse(previous.aborted)
        self.assertEqual(previous.outcome, "spoken")


class CoachingModeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self) -> None:
        if hasattr(self, "session"):
            await main._cancel_session_tasks(self.session)
        loop1._pause_reasons.clear()

    async def test_meeting_start_does_not_create_practice_challenge(self) -> None:
        self.session = main.Session(_config("meeting"))
        with (
            patch("main.start_listening", new=AsyncMock()),
            patch("main._do_whisper", new=AsyncMock()) as whisper_mock,
            patch("main._begin_session_log"),
            patch("main._log_event"),
        ):
            await main._handle_key("s", self.session)
            await asyncio.sleep(0)

        whisper_mock.assert_not_awaited()

    async def test_practice_state_advances_through_attempt_cycle(self) -> None:
        self.session = main.Session(_config())
        responses = [
            _result("Say this: introduce yourself."),
            _result("Use the past tense. Again."),
            _result("RETRY: Use the past tense. Again.", advance=False),
            _result("ADVANCE: Good. Now: describe a project.", advance=True),
        ]

        with patch("main.trigger_whisper", new=AsyncMock(side_effect=responses)):
            await main._do_whisper(self.session, "challenge")
            self.assertEqual(self.session.practice_step.value, "feedback")

            for expected_step in ("assessment", "assessment", "feedback"):
                self.session.transcript_buffer = [{
                    "timestamp": datetime.now().isoformat(),
                    "text": "an attempt",
                }]
                await main._do_whisper(self.session, "manual")
                self.assertEqual(self.session.practice_step.value, expected_step)

    async def test_retry_limit_switches_to_simplified_challenge(self) -> None:
        self.session = main.Session(_config())
        self.session.practice_step = main.PracticeStep.ASSESSMENT
        self.session.current_challenge = "Say this: I go to work by bus."
        self.session.retry_count = 1
        self.session.transcript_buffer = [{
            "timestamp": datetime.now().isoformat(),
            "text": "go to work by bus.",
        }]

        with patch(
            "main.trigger_whisper",
            new=AsyncMock(return_value=_result("RETRY: Say: I go to work by bus. Again.", advance=False)),
        ):
            await main._do_whisper(self.session, "manual")

        self.assertEqual(self.session.practice_step, main.PracticeStep.FEEDBACK)
        self.assertEqual(self.session.retry_count, 0)
        self.assertEqual(self.session.current_challenge, "Say this slowly: I go to work by bus.")

    async def test_failed_llm_preserves_the_current_attempt(self) -> None:
        self.session = main.Session(_config())
        self.session.practice_step = main.PracticeStep.FEEDBACK
        self.session.transcript_buffer = [{
            "timestamp": datetime.now().isoformat(),
            "text": "an unanswered attempt",
        }]

        with patch("main.trigger_whisper", new=AsyncMock(return_value=_result("LLM failed", "error"))):
            await main._do_whisper(self.session, "manual")

        self.assertEqual(len(self.session.transcript_buffer), 1)
        self.assertEqual(self.session.transcript_buffer[0]["text"], "an unanswered attempt")
        self.assertEqual(self.session.previous_whispers, [])

    async def test_concurrent_trigger_preserves_active_task_handle(self) -> None:
        self.session = main.Session(_config())

        async def pending(*args, **kwargs):
            await asyncio.sleep(60)

        with patch("main.trigger_whisper", new=AsyncMock(side_effect=pending)):
            first = main._start_whisper(self.session, "challenge")
            await asyncio.sleep(0)
            second = main._start_whisper(self.session, "manual")
            await asyncio.sleep(0.01)

        self.assertTrue(second.done())
        self.assertFalse(first.done())
        self.assertIs(self.session._whisper_task, first)

    async def test_skip_cancels_current_whisper_and_starts_another(self) -> None:
        self.session = main.Session(_config())
        self.session.active = True

        async def pending(*args, **kwargs):
            await asyncio.sleep(60)

        with patch("main.trigger_whisper", new=AsyncMock(side_effect=pending)):
            first = main._start_whisper(self.session, "challenge")
            await asyncio.sleep(0)
            await main._handle_key("n", self.session)
            await asyncio.sleep(0.01)

        self.assertTrue(first.cancelled())
        self.assertIsNotNone(self.session._whisper_task)
        self.assertIsNot(self.session._whisper_task, first)
        self.assertEqual(self.session.practice_step, main.PracticeStep.CHALLENGE)

    async def test_meeting_whispers_retain_rolling_context_and_cursor(self) -> None:
        self.session = main.Session(_config("meeting"))
        self.session.transcript_buffer = [{
            "timestamp": datetime.now().isoformat(),
            "text": "first turn",
        }]
        whisper_mock = AsyncMock(side_effect=[
            _result("First insight."),
            _result("Second insight."),
        ])

        with patch("main.trigger_whisper", new=whisper_mock):
            await main._do_whisper(self.session, "manual")
            first_cursor = self.session.last_sent_timestamp
            self.assertIsNotNone(first_cursor)
            self.assertEqual(len(self.session.transcript_buffer), 1)

            await asyncio.sleep(0.001)
            self.session.transcript_buffer.append({
                "timestamp": datetime.now().isoformat(),
                "text": "second turn",
            })
            await main._do_whisper(self.session, "manual")

        self.assertEqual(len(self.session.transcript_buffer), 2)
        self.assertGreater(self.session.last_sent_timestamp, first_cursor)
        second_payload = whisper_mock.await_args_list[1].kwargs["transcript_buffer"]
        self.assertEqual(
            [entry["text"] for entry in second_payload],
            ["first turn", "second turn"],
        )


if __name__ == "__main__":
    unittest.main()
