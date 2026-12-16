"""Regression tests for stale audio queued across pause transitions."""

import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import loop1


class FakeStream:
    def __init__(self):
        self.stop_calls = 0
        self.start_calls = 0

    def stop(self):
        self.stop_calls += 1

    def start(self):
        self.start_calls += 1


class FakeVAD:
    def __init__(self):
        self.reset_calls = 0

    def reset_states(self):
        self.reset_calls += 1


class PauseQueueTests(unittest.TestCase):
    def setUp(self) -> None:
        loop1._audio_queue = asyncio.Queue()
        loop1._audio_queue.put_nowait(object())
        loop1._pause_reasons.clear()
        loop1._stream = FakeStream()
        loop1._vad_model = FakeVAD()

    def tearDown(self) -> None:
        loop1._audio_queue = None
        loop1._pause_reasons.clear()
        loop1._stream = None
        loop1._vad_model = None

    def test_resume_discards_stale_audio_only_when_fully_resumed(self) -> None:
        loop1.pause("user")
        loop1.pause("whisper")
        self.assertEqual(loop1._stream.stop_calls, 1)

        loop1.resume("whisper")
        self.assertTrue(loop1.is_paused("user"))
        self.assertEqual(loop1._audio_queue.qsize(), 1)
        self.assertEqual(loop1._stream.start_calls, 0)

        loop1.resume("user")
        self.assertFalse(loop1.is_paused())
        self.assertEqual(loop1._audio_queue.qsize(), 0)
        self.assertEqual(loop1._stream.start_calls, 1)
        self.assertEqual(loop1._vad_model.reset_calls, 1)


if __name__ == "__main__":
    unittest.main()
