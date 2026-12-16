"""Regression tests for Deepgram receiver recovery."""

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import loop1
from config import Config


class FakeConnectionClosed(Exception):
    pass


class ClosedWebSocket:
    async def recv(self):
        raise FakeConnectionClosed("connection lost")


class RecoveredWebSocket:
    def __init__(self, text: str):
        self.text = text

    async def recv(self):
        loop1._running = False
        return json.dumps({
            "event": "EndOfTurn",
            "turn_index": 2,
            "transcript": self.text,
            "end_of_turn_confidence": 0.9,
        })


class Loop1ReconnectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        loop1._running = True
        loop1._current_config = Config(deepgram_api_key="test-key")
        self.buffer = []

    def tearDown(self) -> None:
        loop1._running = False
        loop1._ws = None
        loop1._current_config = None

    async def test_receive_continues_after_successful_reconnect(self) -> None:
        recovered = RecoveredWebSocket("after reconnect")
        loop1._ws = ClosedWebSocket()

        with (
            patch("loop1.websockets.ConnectionClosed", FakeConnectionClosed),
            patch("loop1._connect_deepgram", new=AsyncMock(return_value=recovered)) as connect_mock,
            patch("loop1.asyncio.sleep", new=AsyncMock()),
        ):
            await loop1._receive_transcripts(self.buffer)

        self.assertEqual([entry["text"] for entry in self.buffer], ["after reconnect"])
        self.assertEqual(connect_mock.await_count, 1)

    async def test_receive_retries_when_first_reconnect_fails(self) -> None:
        recovered = RecoveredWebSocket("recovered after retry")
        loop1._ws = ClosedWebSocket()

        with (
            patch("loop1.websockets.ConnectionClosed", FakeConnectionClosed),
            patch(
                "loop1._connect_deepgram",
                new=AsyncMock(side_effect=[TimeoutError("timed out"), recovered]),
            ) as connect_mock,
            patch("loop1.asyncio.sleep", new=AsyncMock()),
        ):
            await loop1._receive_transcripts(self.buffer)

        self.assertEqual([entry["text"] for entry in self.buffer], ["recovered after retry"])
        self.assertEqual(connect_mock.await_count, 2)


class SequenceWebSocket:
    def __init__(self, messages):
        self.messages = list(messages)

    async def recv(self):
        message = self.messages.pop(0)
        if not self.messages:
            loop1._running = False
        return message


class Loop1TranscriptEventTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_end_of_turn_is_appended(self) -> None:
        messages = [
            {"event": "StartOfTurn", "turn_index": 1, "transcript": "partial"},
            {"event": "Update", "turn_index": 1, "transcript": "partial update"},
            {"event": "EagerEndOfTurn", "turn_index": 1, "transcript": "final text"},
            {
                "event": "EndOfTurn",
                "turn_index": 1,
                "transcript": "final text",
                "end_of_turn_confidence": 0.8,
            },
        ]
        loop1._ws = SequenceWebSocket([
            json.dumps(message) if index < 3 else json.dumps(message).encode("utf-8")
            for index, message in enumerate(messages)
        ])
        loop1._running = True
        buffer = []
        ended_turns = []

        await loop1._receive_transcripts(buffer, on_end_of_turn=ended_turns.append)

        self.assertEqual([entry["text"] for entry in buffer], ["final text"])
        self.assertEqual(ended_turns, [1])
        loop1._ws = None


if __name__ == "__main__":
    unittest.main()
