"""Regression tests for forwarding speech and end-of-turn silence padding."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import loop1
from config import Config


class ChunkQueue:
    def __init__(self, chunks):
        self.chunks = list(chunks)

    async def get(self):
        chunk = self.chunks.pop(0)
        if not self.chunks:
            loop1._running = False
        return chunk


class CollectingWebSocket:
    def __init__(self):
        self.sent = []

    async def send(self, data):
        self.sent.append(data)


class Loop1AudioStreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_speech_includes_bounded_trailing_silence_only(self) -> None:
        speech = np.ones((512, 1), dtype=np.int16)
        silence = np.zeros((512, 1), dtype=np.int16)
        loop1._audio_queue = ChunkQueue([silence, silence, speech] + [silence] * 5)
        loop1._ws = CollectingWebSocket()
        loop1._running = True
        loop1._speech_seconds = 0.0
        loop1._pause_reasons.clear()
        config = Config()
        config.silence_padding_sec = 0.064

        with patch("loop1._is_speech", side_effect=lambda chunk: bool(chunk[0, 0])):
            await loop1._audio_processor(config)

        self.assertEqual(len(loop1._ws.sent), 3)
        self.assertAlmostEqual(loop1.get_speech_seconds(), 0.032)
        loop1._ws = None


if __name__ == "__main__":
    unittest.main()
