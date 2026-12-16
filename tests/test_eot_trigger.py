"""Tests for opt-in end-of-turn practice triggering."""

import unittest
from unittest.mock import AsyncMock, patch

import main
from config import Config


def _session(auto_eot: bool = True) -> main.Session:
    session = main.Session(Config(
        coaching_mode="english",
        prompt_file="prompts/v5.txt",
        auto_eot=auto_eot,
    ))
    session.active = True
    session.practice_step = main.PracticeStep.FEEDBACK
    session.current_challenge = "Say this: I go to work by bus."
    session.transcript_buffer = [{
        "timestamp": "2026-12-16T10:00:00",
        "text": "I go to work by bus.",
    }]
    return session


class EndOfTurnTriggerTests(unittest.TestCase):
    def test_enabled_turn_triggers_once_per_timestamp(self) -> None:
        session = _session()
        with (
            patch("main._start_whisper") as start_mock,
            patch("main._log_event"),
            patch("main.is_paused", return_value=False),
        ):
            main._on_end_of_turn(session, 0)
            main._on_end_of_turn(session, 0)

        start_mock.assert_called_once_with(session, "eot")
        self.assertEqual(session._last_eot_timestamp, "2026-12-16T10:00:00")

    def test_disabled_turn_does_not_trigger(self) -> None:
        session = _session(auto_eot=False)
        with patch("main._start_whisper") as start_mock:
            main._on_end_of_turn(session, 0)
        start_mock.assert_not_called()

    def test_active_whisper_or_pause_blocks_trigger(self) -> None:
        session = _session()
        session._whisper_in_progress = True
        with patch("main._start_whisper") as start_mock:
            main._on_end_of_turn(session, 0)
        start_mock.assert_not_called()

        session._whisper_in_progress = False
        with (
            patch("main._start_whisper") as start_mock,
            patch("main.is_paused", return_value=True),
        ):
            main._on_end_of_turn(session, 0)
        start_mock.assert_not_called()


class EndOfTurnStartupTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_wires_callback_and_disables_competing_timer(self) -> None:
        session = _session()
        session.active = False
        with (
            patch("main.start_listening", new=AsyncMock()) as listen_mock,
            patch("main._start_whisper") as start_mock,
            patch("main._track_task") as timer_mock,
            patch("main._begin_session_log"),
            patch("main._log_event"),
        ):
            await main._handle_key("s", session)

        self.assertTrue(callable(listen_mock.await_args.kwargs["on_end_of_turn"]))
        start_mock.assert_called_once_with(session, "challenge")
        timer_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
