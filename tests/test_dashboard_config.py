"""Tests for dashboard event wiring and mode-aware configuration."""

import asyncio
import builtins
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import dashboard
from config import (
    Config,
    DEFAULT_PROMPT_BY_MODE,
    config_to_json,
    print_config,
    save_json_config,
    _load_json_config,
)


class DashboardConfigTests(unittest.TestCase):
    def test_preset_error_matches_registered_output_count(self) -> None:
        error = dashboard._preset_load_error("No preset selected", 32)
        self.assertEqual(len(error), 32)
        self.assertEqual(error[-1], "No preset selected")

    def test_load_preset_registration_has_one_output_per_value(self) -> None:
        with (
            patch("dashboard._list_tts_voices", return_value=["en-US-AriaNeural"]),
            patch("dashboard._list_input_devices", return_value=["System default"]),
            patch("dashboard._list_output_devices", return_value=["System default"]),
        ):
            async def build_app():
                return dashboard.create_app()

            app = asyncio.run(build_app())

        dependency = next(
            item for item in app.config["dependencies"]
            if item.get("api_name") == "load_preset"
        )
        self.assertEqual(len(dependency["outputs"]), 32)

    def test_config_round_trip_preserves_mode_and_timeouts_without_secrets(self) -> None:
        config = Config(
            coaching_mode="english",
            llm_api_key="llm-secret",
            deepgram_api_key="deepgram-secret",
            azure_speech_key="azure-secret",
            cartesia_api_key="cartesia-secret",
            llm_timeout_sec=12,
            tts_timeout_sec=9,
            max_retries=3,
            auto_eot=True,
            tts_provider="cartesia",
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "active.json"
            save_json_config(config_to_json(config), path)
            loaded = _load_json_config(path)

        self.assertEqual(loaded["coaching_mode"], "english")
        self.assertEqual(loaded["llm_timeout_sec"], 12)
        self.assertEqual(loaded["tts_timeout_sec"], 9)
        self.assertEqual(loaded["max_retries"], 3)
        self.assertTrue(loaded["auto_eot"])
        self.assertEqual(loaded["tts_provider"], "cartesia")
        self.assertNotIn("llm-secret", str(loaded))
        self.assertNotIn("deepgram-secret", str(loaded))
        self.assertNotIn("azure-secret", str(loaded))
        self.assertNotIn("cartesia-secret", str(loaded))

    def test_print_config_distinguishes_device_zero_from_default(self) -> None:
        output = []
        with (
            patch("sounddevice.query_devices", return_value=[]),
            patch.object(builtins, "print", side_effect=lambda *args, **kwargs: output.append(args)),
        ):
            print_config(Config(input_device=0, output_device=0, prompt_file="prompts/v4.txt"))

        text = "\n".join(str(args) for args in output)
        self.assertIn("Input device:  0", text)
        self.assertIn("Output device: 0", text)
        self.assertNotIn("Input device:  system default", text)

    def test_mode_prompt_defaults_exist(self) -> None:
        self.assertEqual(Config().coaching_mode, "english")
        for prompt_file in DEFAULT_PROMPT_BY_MODE.values():
            self.assertTrue(Path(prompt_file).is_file(), prompt_file)


if __name__ == "__main__":
    unittest.main()
