"""Unit tests for persistent session logs and whisper stage metrics."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from config import Config
from loop2 import WhisperResult, trigger_whisper
from main import (
    Session,
    _begin_session_log,
    _handle_key,
    _log_event,
    _write_session_log,
    _write_whisper_log,
)


def _config(debug_logs: bool = False) -> Config:
    return Config(
        llm_provider="openai",
        llm_api_key="test-key",
        llm_model="test-model",
        deepgram_api_key="test-deepgram",
        prompt_file="prompts/v1.txt",
        debug_logs=debug_logs,
    )


def _read_records(session: Session) -> list[dict]:
    return [
        json.loads(line)
        for line in Path(session._log_file).read_text(encoding="utf-8").splitlines()
    ]


class SessionObservabilityTests(unittest.TestCase):
    def test_zero_whisper_session_is_logged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session = Session(_config())
            session.log_dir = Path(tmp)
            session.started_at = "2026-01-01T00:00:00"

            _begin_session_log(session)
            _log_event(session, "listener_started")

            records = _read_records(session)
            self.assertEqual(records[0]["event"], "session_started")
            self.assertEqual(records[1]["event"], "listener_started")
            self.assertTrue(all("session_id" in record for record in records))

            _write_session_log(session)
            summary = _read_records(session)[-1]
            self.assertEqual(summary["type"], "summary")
            self.assertEqual(summary["session_id"], session.session_id)
            self.assertEqual(summary["total_whispers"], 0)
            self.assertEqual(summary["total_whisper_results"], 0)

            _write_session_log(session)
            records = _read_records(session)
            self.assertEqual(sum(record.get("type") == "summary" for record in records), 1)

    def test_whisper_records_persist_before_summary_and_count_outcomes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session = Session(_config())
            session.log_dir = Path(tmp)
            session.started_at = "2026-01-01T00:00:00"
            _begin_session_log(session)

            results = [
                WhisperResult(
                    whisper_id="spoken",
                    outcome="spoken",
                    raw_llm_response="Say it again.",
                    llm_response="Say it again.",
                    spoken_text="Say it again.",
                    user_rating=4,
                ),
                WhisperResult(whisper_id="silent", outcome="no_observation"),
                WhisperResult(whisper_id="failed", outcome="error"),
            ]
            for result in results:
                session.whisper_results.append(result)
                _write_whisper_log(session, result)

            records = _read_records(session)
            self.assertEqual(len(records), 4)
            self.assertNotEqual(records[-1]["type"], "summary")
            self.assertEqual(records[1]["raw_llm_response"], "Say it again.")
            self.assertEqual(records[1]["spoken_text"], "Say it again.")
            self.assertNotIn("transcript_sent_to_llm", records[1])

            _write_session_log(session)
            summary = _read_records(session)[-1]
            self.assertEqual(summary["total_whispers"], 1)
            self.assertEqual(summary["total_whisper_results"], 3)
            self.assertEqual(summary["no_observation_count"], 1)
            self.assertEqual(summary["error_count"], 1)
            self.assertEqual(summary["avg_rating"], 4.0)


class Loop2ObservabilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_observation_skips_compression_and_tts(self) -> None:
        with (
            patch("loop2._call_llm", new=AsyncMock(return_value=" No notable observations. ")),
            patch("loop2._compress_coaching_text") as compress_mock,
            patch("loop2._synthesize_tts", new=AsyncMock()) as tts_mock,
        ):
            result = await trigger_whisper(
                config=_config(),
                transcript_buffer=[],
                previous_whispers=[],
            )

        self.assertEqual(result.outcome, "no_observation")
        self.assertEqual(result.spoken_text, "")
        compress_mock.assert_not_called()
        tts_mock.assert_not_awaited()

    async def test_stage_events_and_latency_metrics_are_recorded(self) -> None:
        stages: list[str] = []
        with (
            patch("loop2._call_llm", new=AsyncMock(return_value="Confirm the deadline.")),
            patch("loop2._synthesize_tts", new=AsyncMock(return_value=([[0.0]], 16000))),
            patch("loop2._play_audio", new=AsyncMock(return_value=500.0)),
        ):
            result = await trigger_whisper(
                config=_config(),
                transcript_buffer=[],
                previous_whispers=[],
                on_stage_event=lambda event, payload: stages.append(event),
            )

        self.assertEqual(result.outcome, "spoken")
        self.assertIsNotNone(result.trigger_to_playback_ms)
        self.assertGreaterEqual(result.llm_duration_ms, 0)
        self.assertGreaterEqual(result.tts_synthesis_duration_ms, 0)
        self.assertEqual(
            stages,
            ["llm_started", "llm_finished", "tts_started", "tts_finished"],
        )


class SessionRatingTests(unittest.IsolatedAsyncioTestCase):
    async def test_rating_updates_existing_whisper_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session = Session(_config())
            session.log_dir = Path(tmp)
            session.started_at = "2026-01-01T00:00:00"
            _begin_session_log(session)
            result = WhisperResult(
                whisper_id="rated-whisper",
                outcome="aborted",
                aborted=True,
            )
            session.whisper_results.append(result)
            _write_whisper_log(session, result)

            await _handle_key("4", session)

            records = _read_records(session)
            whisper = next(record for record in records if record.get("type") == "whisper")
            self.assertEqual(whisper["user_rating"], 4)
            self.assertEqual(records[-1]["event"], "whisper_rated")
            self.assertEqual(records[-1]["whisper_id"], "rated-whisper")

            _write_session_log(session)
            summary = _read_records(session)[-1]
            self.assertEqual(summary["avg_rating"], 4.0)
            self.assertEqual(summary["abort_count"], 1)


if __name__ == "__main__":
    unittest.main()
