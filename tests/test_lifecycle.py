"""Regression tests for startup, provider timeouts, and playback cleanup."""

import asyncio
import os
import signal
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import loop1
import loop2
import main
from config import Config
from loop2 import trigger_whisper


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        loop2._playing.clear()
        loop2._abort_requested = False
        loop1._running = False
        loop1._ws = None
        loop1._stream = None
        loop1._tasks = []

    def tearDown(self) -> None:
        loop2._playing.clear()
        loop2._abort_requested = False
        loop1._running = False
        loop1._ws = None
        loop1._stream = None
        loop1._tasks = []

    async def test_play_audio_clears_playing_when_start_fails(self) -> None:
        with patch("loop2.sd.play", side_effect=RuntimeError("device failed")):
            with self.assertRaises(RuntimeError):
                await loop2._play_audio(
                    np.zeros((16, 1), dtype=np.float32),
                    16000,
                    Config(),
                )

        self.assertFalse(loop2._playing.is_set())

    async def test_fallback_tts_can_be_aborted(self) -> None:
        class FakeProcess:
            def __init__(self):
                self.returncode = None
                self.terminated = False

            async def wait(self):
                await asyncio.sleep(0.02)
                if self.returncode is None:
                    self.returncode = 0
                return self.returncode

            def terminate(self):
                self.terminated = True
                self.returncode = -15

        process = FakeProcess()
        with (
            patch("loop2.asyncio.create_subprocess_exec", new=AsyncMock(return_value=process)),
            patch("loop2.sd.stop"),
        ):
            task = asyncio.create_task(loop2._fallback_tts("Again."))
            await asyncio.sleep(0)
            loop2.abort_playback()
            result = await task

        self.assertTrue(process.terminated)
        self.assertTrue(result[0])

    async def test_llm_call_has_a_configured_timeout(self) -> None:
        config = Config(
            llm_provider="openai",
            llm_api_key="test-key",
            llm_model="test-model",
            prompt_file="prompts/v1.txt",
        )
        config.llm_timeout_sec = 0.001

        async def slow_llm(*args, **kwargs):
            await asyncio.sleep(0.02)
            return "Again."

        with (
            patch("loop2._call_llm", new=AsyncMock(side_effect=slow_llm)),
            patch("loop2._synthesize_tts", new=AsyncMock(return_value=([[0.0]], 16000))),
            patch("loop2._play_audio", new=AsyncMock(return_value=1.0)),
        ):
            result = await trigger_whisper(config, [], [])

        self.assertEqual(result.outcome, "error")
        self.assertIn("TimeoutError", result.error)

    async def test_audio_start_failure_cleans_up_deepgram(self) -> None:
        loop1._current_config = Config(deepgram_api_key="test-key")
        with (
            patch("loop1._connect_deepgram", new=AsyncMock(return_value=AsyncMock())),
            patch("loop1.sd.InputStream", side_effect=RuntimeError("audio failed")),
            patch("loop1.stop_listening", new=AsyncMock()) as stop_mock,
        ):
            with self.assertRaises(RuntimeError):
                await loop1.start_listening(Config(deepgram_api_key="test-key"), [])

        stop_mock.assert_awaited_once()

    async def test_session_tasks_are_cancelled_and_drained(self) -> None:
        session = main.Session(Config())
        task = main._track_task(session, asyncio.sleep(60))

        await main._cancel_session_tasks(session)

        self.assertTrue(task.cancelled())
        self.assertFalse(session._tasks)

    async def test_input_loop_wakes_on_sigint(self) -> None:
        read_fd, write_fd = os.pipe()
        session = main.Session(Config())
        task = None
        try:
            with patch("main.sys.stdin") as stdin:
                stdin.fileno.return_value = read_fd
                task = asyncio.create_task(main._input_loop(session))
                await asyncio.sleep(0.02)
                os.kill(os.getpid(), signal.SIGINT)
                await asyncio.wait_for(task, timeout=1)
        finally:
            os.close(read_fd)
            os.close(write_fd)
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        self.assertFalse(session.active)

    async def test_empty_llm_response_returns_error_without_tts(self) -> None:
        with (
            patch("loop2._call_llm", new=AsyncMock(return_value="   ")),
            patch("loop2._synthesize_tts", new=AsyncMock()) as tts_mock,
        ):
            result = await trigger_whisper(Config(prompt_file="prompts/v4.txt"), [], [])

        self.assertEqual(result.outcome, "error")
        self.assertEqual(result.spoken_text, "")
        self.assertIn("empty", result.error.lower())
        tts_mock.assert_not_awaited()

    async def test_cancelling_fallback_terminates_subprocess(self) -> None:
        class FakeProcess:
            def __init__(self):
                self.returncode = None
                self.terminated = False
                self.waiting = asyncio.Event()

            async def wait(self):
                await self.waiting.wait()
                return self.returncode

            def terminate(self):
                self.terminated = True
                self.returncode = -15
                self.waiting.set()

        process = FakeProcess()
        with patch("loop2.asyncio.create_subprocess_exec", new=AsyncMock(return_value=process)):
            task = asyncio.create_task(loop2._fallback_tts("Again."))
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        self.assertTrue(process.terminated)
        self.assertFalse(loop2._playing.is_set())


if __name__ == "__main__":
    unittest.main()
