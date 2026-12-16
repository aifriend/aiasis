"""Tests for optional TTS provider adapters."""

import base64
import json
import unittest
from unittest.mock import AsyncMock, patch

import numpy as np

from config import Config
from loop2 import _synthesize_azure_tts, _synthesize_cartesia_tts, _synthesize_tts


class FakeCartesiaWebSocket:
    def __init__(self):
        audio = np.array([0, 1000, -1000], dtype=np.int16).tobytes()
        self.messages = [
            json.dumps({"type": "chunk", "data": base64.b64encode(audio).decode()}),
            json.dumps({"type": "done", "done": True}),
        ]
        self.sent = []
        self.closed = False

    async def send(self, data):
        self.sent.append(json.loads(data))

    async def recv(self):
        return self.messages.pop(0)

    async def close(self):
        self.closed = True


class FakeAzureResponse:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    def raise_for_status(self):
        return None

    async def read(self):
        return b"mp3"


class FakeAzureSession:
    def __init__(self):
        self.last_url = ""
        self.last_headers = {}

    def post(self, url, headers, data):
        self.last_url = url
        self.last_headers = headers
        return FakeAzureResponse()


class FakeAzureClientSession:
    def __init__(self):
        self.session = FakeAzureSession()

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *args):
        return None


class TTSProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_azure_rest_request_and_mp3_decode(self) -> None:
        client = FakeAzureClientSession()
        config = Config(
            tts_provider="azure",
            azure_speech_key="test-key",
            azure_speech_region="westeurope",
        )
        with (
            patch("aiohttp.ClientSession", return_value=client),
            patch("loop2._decode_mp3", return_value=(np.zeros((1, 1)), 24000)) as decode_mock,
        ):
            samples, rate = await _synthesize_azure_tts("Hello", config)

        self.assertIn("westeurope.tts.speech.microsoft.com", client.session.last_url)
        self.assertEqual(client.session.last_headers["Ocp-Apim-Subscription-Key"], "test-key")
        decode_mock.assert_called_once_with(b"mp3")
        self.assertEqual(rate, 24000)

    async def test_edge_is_the_default_dispatch(self) -> None:
        with patch(
            "loop2._synthesize_edge_tts",
            new=AsyncMock(return_value=(np.zeros((1, 1), dtype=np.float32), 24000)),
        ) as edge_mock:
            await _synthesize_tts("Hello", Config())
        edge_mock.assert_awaited_once()

    async def test_cartesia_chunks_decode_to_pcm(self) -> None:
        ws = FakeCartesiaWebSocket()
        config = Config(
            tts_provider="cartesia",
            cartesia_api_key="test-key",
            cartesia_voice_id="voice-id",
        )
        with patch("loop2.websockets.connect", new=AsyncMock(return_value=ws)):
            samples, rate = await _synthesize_cartesia_tts("Hello", config)

        self.assertEqual(rate, 24000)
        self.assertEqual(samples.shape, (3, 1))
        self.assertAlmostEqual(samples[1, 0], 1000 / 32768)
        self.assertEqual(ws.sent[0]["voice"]["id"], "voice-id")
        self.assertTrue(ws.closed)


if __name__ == "__main__":
    unittest.main()
