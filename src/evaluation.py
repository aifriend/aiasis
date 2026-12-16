"""Deterministic practice replay evaluation with optional live provider calls."""

import argparse
import asyncio
import json
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import AsyncMock, patch

from config import Config, DEFAULT_PROMPT_BY_MODE, parse_config
from main import PracticeStep, Session, _do_whisper


@dataclass
class ReplayCase:
    id: str
    practice_step: str
    current_challenge: str
    transcript: str
    llm_response: str
    expected_outcome: str
    expected_step: str
    expected_advance: bool | None = None
    expected_retry_count: int | None = None
    retry_count: int = 0
    live_applicable: bool = True


def load_cases(path: Path) -> list[ReplayCase]:
    return [ReplayCase(**raw) for raw in json.loads(path.read_text(encoding="utf-8"))]


def replay_config() -> Config:
    return Config(
        coaching_mode="english",
        prompt_file=DEFAULT_PROMPT_BY_MODE["english"],
        llm_provider="openai",
        llm_api_key="test-key",
        llm_model="test-model",
        deepgram_api_key="test-deepgram",
    )


async def run_case(case: ReplayCase, config: Config, live: bool) -> dict:
    session = Session(config)
    session.practice_step = PracticeStep(case.practice_step)
    session.current_challenge = case.current_challenge
    session.retry_count = case.retry_count
    if case.transcript:
        session.transcript_buffer = [{
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
            "text": case.transcript,
        }]

    llm_mock = AsyncMock(return_value=case.llm_response)
    patches = [
        patch("main.pause"),
        patch("main.resume"),
        patch("main.reset_speech_seconds"),
        patch("loop2._synthesize_tts", new=AsyncMock(return_value=([[0.0]], 16000))),
        patch("loop2._play_audio", new=AsyncMock(return_value=100.0)),
    ]
    if not live:
        patches.append(patch("loop2._call_llm", new=llm_mock))

    for active_patch in patches:
        active_patch.start()
    try:
        await _do_whisper(session, "manual")
    finally:
        for active_patch in reversed(patches):
            active_patch.stop()

    result = session.whisper_results[-1] if session.whisper_results else None
    actual = {
        "outcome": result.outcome if result else "skipped",
        "practice_step": session.practice_step.value,
        "practice_advance": result.practice_advance if result else None,
        "retry_count": session.retry_count,
        "llm_input_tokens": result.llm_input_tokens if result else 0,
        "llm_output_tokens": result.llm_output_tokens if result else 0,
        "llm_duration_ms": result.llm_duration_ms if result else 0,
        "tts_synthesis_duration_ms": result.tts_synthesis_duration_ms if result else 0,
        "raw_llm_response": result.raw_llm_response if result else "",
        "spoken_text": result.spoken_text if result else "",
        "error": result.error if result else "",
    }
    expected = {
        "outcome": case.expected_outcome,
        "practice_step": case.expected_step,
        "practice_advance": case.expected_advance,
        "retry_count": case.expected_retry_count,
    }
    comparisons = {
        key: actual[key] == expected_value
        for key, expected_value in expected.items()
        if expected_value is not None
    }
    return {
        "id": case.id,
        "passed": all(comparisons.values()),
        "expected": expected,
        "actual": actual,
    }


async def evaluate_cases(
    cases: list[ReplayCase],
    config: Config,
    live: bool = False,
) -> dict:
    selected_cases = [case for case in cases if case.live_applicable or not live]
    results = [await run_case(case, config, live) for case in selected_cases]
    passed = sum(result["passed"] for result in results)
    false_corrections = sum(
        not result["passed"] and result["actual"]["outcome"] != "no_observation"
        for result in results
        if result["id"] == "correct_first_attempt"
    )
    return {
        "prompt_version": Path(config.prompt_file).stem,
        "live": live,
        "total_cases": len(results),
        "skipped_cases": len(cases) - len(results),
        "passed_cases": passed,
        "pass_rate": round(passed / len(results), 4) if results else 0,
        "correct_first_failures": false_corrections,
        "llm_input_tokens": sum(result["actual"]["llm_input_tokens"] for result in results),
        "llm_output_tokens": sum(result["actual"]["llm_output_tokens"] for result in results),
        "tts_characters": sum(len(result["actual"]["spoken_text"]) for result in results),
        "results": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--cases",
        type=Path,
        default=Path("config/evaluations/practice_cases.json"),
    )
    parser.add_argument("--output", type=Path)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()

    if args.live:
        with patch("sys.argv", [sys.argv[0]]):
            config = parse_config()
    else:
        config = replay_config()
    config.coaching_mode = "english"
    config.prompt_file = DEFAULT_PROMPT_BY_MODE["english"]
    report = asyncio.run(evaluate_cases(load_cases(args.cases), config, args.live))
    rendered = json.dumps(report, indent=2, ensure_ascii=False)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)


if __name__ == "__main__":
    main()
