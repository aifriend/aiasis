"""Loop 2: LLM coaching call → TTS synthesis → audio playback."""

import asyncio
import json
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from pathlib import Path
from collections.abc import Callable
import re

import edge_tts
import numpy as np
import sounddevice as sd
from pydub import AudioSegment

from config import Config


# ── Types ────────────────────────────────────────────────────────────────────

@dataclass
class WhisperResult:
    whisper_id: str = ""
    timestamp: str = ""
    trigger_type: str = ""            # "challenge" | "manual" | "timer"
    outcome: str = ""                 # "spoken" | "aborted" | "no_observation" | "error" | "cancelled"
    transcript_chunk_length: int = 0
    transcript_sent_to_llm: str = ""
    raw_llm_response: str = ""
    llm_response: str = ""
    spoken_text: str = ""
    llm_duration_ms: int = 0
    tts_synthesis_duration_ms: int = 0
    trigger_to_playback_ms: int | None = None
    tts_duration_ms: int = 0
    user_rating: int | None = None
    aborted: bool = False
    prompt_version: str = ""
    practice_advance: bool | None = None
    error: str = ""


# ── Module state ─────────────────────────────────────────────────────────────

_playing = asyncio.Event()  # set when playback is active
_abort_requested = False
_fallback_process: asyncio.subprocess.Process | None = None


# ── LLM call (provider-agnostic) ─────────────────────────────────────────────

async def _call_llm(
    system_prompt: str,
    user_message: str,
    config: Config,
) -> str:
    """Call LLM. Dispatches to the right SDK based on config.llm_provider."""

    if config.llm_provider == "openai":
        return await _call_openai(system_prompt, user_message, config)
    elif config.llm_provider == "azure":
        return await _call_azure(system_prompt, user_message, config)
    elif config.llm_provider == "anthropic":
        return await _call_anthropic(system_prompt, user_message, config)
    else:
        raise ValueError(f"Unknown LLM provider: {config.llm_provider}")


async def _call_openai(
    system_prompt: str,
    user_message: str,
    config: Config,
) -> str:
    """Call OpenAI-compatible API (works with Azure, local endpoints too)."""
    from openai import AsyncOpenAI

    client_kwargs = {"api_key": config.llm_api_key}
    if config.llm_base_url:
        client_kwargs["base_url"] = config.llm_base_url

    client = AsyncOpenAI(**client_kwargs)

    response = await client.chat.completions.create(
        model=config.llm_model,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_message},
        ],
        temperature=config.temperature,
        max_tokens=config.max_tokens,
    )
    return response.choices[0].message.content.strip()


async def _call_azure(
    system_prompt: str,
    user_message: str,
    config: Config,
) -> str:
    """Call Azure OpenAI API (uses AsyncAzureOpenAI with endpoint + api_version)."""
    from openai import AsyncAzureOpenAI

    client = AsyncAzureOpenAI(
        api_key=config.llm_api_key,
        azure_endpoint=config.llm_base_url,
        api_version=config.llm_api_version,
    )

    response = await client.chat.completions.create(
        model=config.llm_model,  # = Azure deployment name
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_message},
        ],
        temperature=config.temperature,
        max_tokens=config.max_tokens,
    )
    return response.choices[0].message.content.strip()


async def _call_anthropic(
    system_prompt: str,
    user_message: str,
    config: Config,
) -> str:
    """Call Anthropic API."""
    from anthropic import AsyncAnthropic

    client = AsyncAnthropic(api_key=config.llm_api_key)

    response = await client.messages.create(
        model=config.llm_model,
        system=system_prompt,
        messages=[{"role": "user", "content": user_message}],
        temperature=config.temperature,
        max_tokens=config.max_tokens,
    )
    return response.content[0].text.strip()


# ── TTS ──────────────────────────────────────────────────────────────────────

async def _synthesize_tts(text: str, config: Config) -> tuple[np.ndarray, int]:
    """Synthesize text via edge-tts → numpy array + sample rate."""
    communicate = edge_tts.Communicate(
        text,
        config.tts_voice,
        rate=config.tts_rate,
        volume=config.tts_volume,
        pitch=config.tts_pitch,
    )

    mp3_bytes = b""
    async for chunk in communicate.stream():
        if chunk["type"] == "audio":
            mp3_bytes += chunk["data"]

    # Decode MP3 → PCM via pydub
    audio = AudioSegment.from_file(BytesIO(mp3_bytes), format="mp3")
    samples = np.array(audio.get_array_of_samples(), dtype=np.float32)
    samples /= 2 ** (audio.sample_width * 8 - 1)  # normalize to [-1, 1]
    samples = samples.reshape((-1, audio.channels))

    return samples, audio.frame_rate


async def _fallback_tts(text: str) -> tuple[bool, float]:
    """Run macOS `say`; return (aborted, elapsed_ms). No output-device selection."""
    global _fallback_process, _abort_requested

    _playing.set()
    _abort_requested = False
    started = time.monotonic()
    try:
        proc = await asyncio.create_subprocess_exec(
            "say", "-r", "180", text,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        _fallback_process = proc
        if _abort_requested and proc.returncode is None:
            proc.terminate()
        await proc.wait()
        return _abort_requested, (time.monotonic() - started) * 1000
    finally:
        if _fallback_process is not None and _fallback_process.returncode is None:
            _fallback_process.terminate()
        _fallback_process = None
        _playing.clear()


def _compress_coaching_text(text: str, max_words: int) -> str:
    """Normalize coach text, keep the highest-leverage line, then cap words."""
    normalized_lines = [
        re.sub(r"^[\-\*\u2022\d\)\.\s]+", "", line.strip())
        for line in text.splitlines()
        if line.strip()
    ]
    normalized = " ".join(normalized_lines).strip()
    if not normalized:
        return ""

    # If the full text fits within max_words, return as-is (no sentence picking)
    if len(normalized.split()) <= max_words:
        return normalized

    # Only pick the best sentence when we need to compress
    sentence_candidates = [
        s.strip() for s in re.split(r"(?<=[.!?])\s+", normalized) if s.strip()
    ]
    if sentence_candidates:
        action_keywords = {
            "ask", "confirm", "address", "clarify", "commit", "assign",
            "summarize", "close", "decide", "state", "redirect", "answer",
        }
        insight_keywords = {
            "risk", "blocker", "deadline", "owner", "decision", "objection",
            "concern", "priority", "tradeoff", "scope",
        }

        def score(sentence: str) -> tuple[int, int]:
            lower = sentence.lower()
            action_score = sum(1 for k in action_keywords if k in lower)
            insight_score = sum(1 for k in insight_keywords if k in lower)
            # Prefer richer/actionable sentences; tie-breaker prefers shorter.
            return (action_score * 3 + insight_score * 2, -len(sentence.split()))

        normalized = max(sentence_candidates, key=score)

    words = normalized.split()
    if len(words) <= max_words:
        return normalized

    clipped = " ".join(words[:max_words]).rstrip(".,;:!?")
    return f"{clipped}..."


# ── Playback ─────────────────────────────────────────────────────────────────

async def _play_audio(
    samples: np.ndarray,
    sample_rate: int,
    config: Config,
) -> float:
    """Play numpy audio via sounddevice. Returns duration in ms. Abortable."""
    global _abort_requested

    _playing.set()
    _abort_requested = False
    duration_ms = len(samples) / sample_rate * 1000
    start = time.monotonic()

    try:
        sd.play(samples, samplerate=sample_rate, device=config.output_device, blocking=False)
        while sd.get_stream().active and not _abort_requested:
            await asyncio.sleep(0.1)

        if _abort_requested:
            sd.stop()
            elapsed = (time.monotonic() - start) * 1000
            print("  ⏹ Playback aborted")
            return elapsed

        sd.wait()
        return duration_ms
    finally:
        _playing.clear()


# ── Public interface ─────────────────────────────────────────────────────────

async def trigger_whisper(
    config: Config,
    transcript_buffer: list[dict],
    previous_whispers: list[str],
    trigger_type: str = "manual",
    on_playback_event: Callable[[str, dict], None] | None = None,
    on_stage_event: Callable[[str, dict], None] | None = None,
    whisper_id: str | None = None,
    practice_step: str | None = None,
    current_challenge: str = "",
) -> WhisperResult:
    """Full Loop 2 pipeline with staged metrics and an explicit outcome."""
    result = WhisperResult(
        whisper_id=whisper_id or uuid.uuid4().hex,
        timestamp=datetime.now().isoformat(),
        trigger_type=trigger_type,
        prompt_version=Path(config.prompt_file).stem,
    )
    trigger_started = time.monotonic()

    def emit_stage(event: str, details: dict | None = None) -> None:
        if on_stage_event:
            on_stage_event(event, details or {})

    transcript_text = "\n".join(
        f"[{e['timestamp']}] {e['text']}" for e in transcript_buffer
    )
    result.transcript_chunk_length = len(transcript_text)
    if config.debug_logs:
        result.transcript_sent_to_llm = transcript_text

    try:
        system_prompt = Path(config.prompt_file).read_text(encoding="utf-8")
    except Exception as e:
        print(f"  ✖ Cannot read prompt file: {e}")
        result.outcome = "error"
        result.error = f"Prompt read failed: {e}"
        emit_stage("prompt_read_failed", {"error": result.error})
        return result

    user_payload = {
        "transcript": transcript_text,
        "previous_whispers": previous_whispers,
    }
    if practice_step is not None:
        user_payload["practice_step"] = practice_step
        user_payload["current_challenge"] = current_challenge
    user_message = json.dumps(user_payload)

    print("  🧠 Calling LLM...")
    emit_stage("llm_started", {"provider": config.llm_provider, "model": config.llm_model})
    llm_started = time.monotonic()
    try:
        llm_response = await asyncio.wait_for(
            _call_llm(system_prompt, user_message, config),
            timeout=config.llm_timeout_sec,
        )
        result.llm_duration_ms = int((time.monotonic() - llm_started) * 1000)
        emit_stage("llm_finished", {"duration_ms": result.llm_duration_ms})
    except Exception as e:
        result.llm_duration_ms = int((time.monotonic() - llm_started) * 1000)
        print(f"  ✖ LLM error: {type(e).__name__}: {e}")
        result.outcome = "error"
        result.error = f"LLM failed: {type(e).__name__}: {e}"
        result.llm_response = f"[ERROR] {type(e).__name__}: {e}"
        emit_stage("llm_failed", {
            "duration_ms": result.llm_duration_ms,
            "error": result.error,
        })
        return result

    result.raw_llm_response = llm_response
    if not llm_response or not llm_response.strip():
        result.outcome = "error"
        result.error = "LLM returned an empty response"
        emit_stage("llm_failed", {"error": result.error})
        return result

    response_text = llm_response.strip()
    if practice_step == "assessment":
        if response_text.startswith("ADVANCE:"):
            result.practice_advance = True
            response_text = response_text.removeprefix("ADVANCE:").strip()
        elif response_text.startswith("RETRY:"):
            result.practice_advance = False
            response_text = response_text.removeprefix("RETRY:").strip()
        elif response_text.startswith(("Good. Now:", "Good. Next question:")):
            result.practice_advance = True

    result.llm_response = response_text
    if response_text == config.no_observation_text:
        result.outcome = "no_observation"
        print("  — No notable observations, skipping TTS")
        emit_stage("tts_skipped", {"reason": "no_observation"})
        return result

    compressed = _compress_coaching_text(response_text, config.coaching_max_words)
    if compressed and compressed != response_text:
        print(
            f"  ✂ Compressed coaching from {len(response_text.split())} to "
            f"{len(compressed.split())} words"
        )
    result.llm_response = compressed or response_text
    print(f"  💬 {result.llm_response}")

    print("  🔊 Synthesizing speech...")
    emit_stage("tts_started", {"engine": "edge_tts"})
    tts_started = time.monotonic()
    try:
        samples, sample_rate = await asyncio.wait_for(
            _synthesize_tts(result.llm_response, config),
            timeout=config.tts_timeout_sec,
        )
        result.tts_synthesis_duration_ms = int((time.monotonic() - tts_started) * 1000)
        emit_stage("tts_finished", {
            "engine": "edge_tts",
            "duration_ms": result.tts_synthesis_duration_ms,
        })
        result.spoken_text = result.llm_response
        result.trigger_to_playback_ms = int((time.monotonic() - trigger_started) * 1000)
        if on_playback_event:
            on_playback_event("coaching_voice_started", {
                "trigger_type": trigger_type,
                "char_count": len(result.llm_response),
                "engine": "edge_tts",
            })
        print("  🔈 COACHING_VOICE_STARTED")
        duration = await _play_audio(samples, sample_rate, config)
        result.tts_duration_ms = int(duration)
        result.aborted = _abort_requested
        result.outcome = "aborted" if result.aborted else "spoken"
        if on_playback_event:
            on_playback_event("coaching_voice_finished", {
                "trigger_type": trigger_type,
                "duration_ms": int(duration),
                "aborted": result.aborted,
                "engine": "edge_tts",
            })
        print(f"  🔇 COACHING_VOICE_FINISHED (aborted={result.aborted})")
    except Exception as e:
        result.tts_synthesis_duration_ms = int((time.monotonic() - tts_started) * 1000)
        emit_stage("tts_failed", {"engine": "edge_tts", "error": str(e)})
        print(f"  ⚠ TTS error, trying fallback: {e}")
        try:
            result.spoken_text = result.llm_response
            result.trigger_to_playback_ms = int((time.monotonic() - trigger_started) * 1000)
            if on_playback_event:
                on_playback_event("coaching_voice_started", {
                    "trigger_type": trigger_type,
                    "char_count": len(result.llm_response),
                    "engine": "fallback_say",
                })
            print("  🔈 COACHING_VOICE_STARTED (fallback_say)")
            aborted, duration = await asyncio.wait_for(
                _fallback_tts(result.llm_response),
                timeout=config.tts_timeout_sec,
            )
            result.aborted = aborted
            result.outcome = "aborted" if aborted else "spoken"
            result.tts_duration_ms = int(duration)
            if on_playback_event:
                on_playback_event("coaching_voice_finished", {
                    "trigger_type": trigger_type,
                    "duration_ms": int(duration),
                    "aborted": aborted,
                    "engine": "fallback_say",
                })
            print(f"  🔇 COACHING_VOICE_FINISHED (fallback_say, aborted={aborted})")
        except Exception as e2:
            print(f"  ✖ Fallback TTS also failed: {e2}")
            result.outcome = "error"
            result.error = f"TTS failed: {e}; fallback failed: {e2}"
            result.spoken_text = ""
            result.trigger_to_playback_ms = None
            emit_stage("tts_failed", {"engine": "fallback_say", "error": str(e2)})

    return result


def abort_playback() -> None:
    """Abort active sounddevice or fallback playback immediately."""
    global _abort_requested
    if not _playing.is_set():
        return
    _abort_requested = True
    sd.stop()
    if _fallback_process is not None and _fallback_process.returncode is None:
        _fallback_process.terminate()


def is_playing() -> bool:
    """Check if Loop 2 is currently playing audio."""
    return _playing.is_set()
