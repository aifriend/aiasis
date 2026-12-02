"""Loop 1: Audio capture → Silero VAD → Deepgram Flux v2 STT → transcript buffer."""

import asyncio
import json
from collections.abc import Callable
from datetime import datetime

import numpy as np
import sounddevice as sd
import torch
import websockets

from config import Config

# ── Types ────────────────────────────────────────────────────────────────────

TranscriptEntry = dict  # {"timestamp": str, "text": str, "turn_index": int}


# ── Module state ─────────────────────────────────────────────────────────────

_stream: sd.InputStream | None = None
_ws: websockets.WebSocketClientProtocol | None = None
_vad_model: torch.jit.ScriptModule | None = None
_audio_queue: asyncio.Queue | None = None
_pause_reasons: set[str] = set()
_running = False
_tasks: list[asyncio.Task] = []
_dropped_audio_frames = 0


# ── VAD setup ────────────────────────────────────────────────────────────────

def _load_vad() -> torch.jit.ScriptModule:
    """Load Silero VAD model (cached after first call)."""
    global _vad_model
    if _vad_model is None:
        model, _ = torch.hub.load(
            repo_or_dir="snakers4/silero-vad",
            model="silero_vad",
            trust_repo=True,
        )
        _vad_model = model
    return _vad_model


def _reset_vad_state() -> None:
    """Clear recurrent VAD state at capture lifecycle boundaries."""
    if _vad_model is not None:
        _vad_model.reset_states()


def _is_speech(chunk_int16: np.ndarray) -> bool:
    """Run Silero VAD on a single chunk. Returns True if speech detected."""
    vad = _load_vad()
    sr = _current_config.sample_rate if _current_config else 16000
    threshold = _current_config.vad_threshold if _current_config else 0.5
    # int16 → float32 normalized to [-1, 1]
    audio_float = chunk_int16.astype(np.float32) / 32768.0
    tensor = torch.from_numpy(audio_float.squeeze())
    prob = vad(tensor, sr).item()
    return prob >= threshold


# ── Deepgram v2 Flux WebSocket ───────────────────────────────────────────────

def _build_deepgram_url(config: Config) -> str:
    """Build the Deepgram v2 Flux WebSocket URL with query params."""
    base = "wss://api.deepgram.com/v2/listen"
    params = (
        f"model={config.deepgram_model}"
        "&encoding=linear16"
        f"&sample_rate={config.sample_rate}"
        f"&eot_threshold={config.eot_threshold}"
        "&eot_timeout_ms=5000"
    )
    return f"{base}?{params}"


async def _connect_deepgram(config: Config) -> websockets.WebSocketClientProtocol:
    """Open WebSocket to Deepgram v2 Flux API with limited retries."""
    url = _build_deepgram_url(config)
    headers = {"Authorization": f"Token {config.deepgram_api_key}"}
    last_error: Exception | None = None
    retries = config.connection_retries
    timeout = config.connection_timeout
    for attempt in range(1, retries + 1):
        try:
            ws = await websockets.connect(
                url,
                additional_headers=headers,
                open_timeout=timeout,
            )
            print("  ✓ Deepgram v2 Flux connected")
            return ws
        except Exception as e:
            last_error = e
            if attempt < retries:
                print(f"  ⚠ Deepgram connect failed (attempt {attempt}/{retries}): {e}")
                await asyncio.sleep(1.5 * attempt)

    raise TimeoutError(f"Deepgram connection failed after {retries} attempts: {last_error}")


async def _receive_transcripts(
    transcript_buffer: list[TranscriptEntry],
    on_end_of_turn: Callable[[int], None] | None = None,
) -> None:
    """Read Flux events, append final turns, and keep receiving after reconnects."""
    global _ws, _running

    while _running:
        ws = _ws
        if ws is None:
            await asyncio.sleep(0.1)
            continue

        try:
            raw = await ws.recv()
            if isinstance(raw, bytes):
                data = json.loads(raw.decode("utf-8"))
            else:
                data = json.loads(raw)

            event = data.get("event", "")
            turn_index = data.get("turn_index")
            transcript = data.get("transcript", "").strip()

            if event == "StartOfTurn":
                print(f"  🎙 Turn {turn_index} started")

            if event == "EndOfTurn":
                if transcript:
                    entry: TranscriptEntry = {
                        "timestamp": datetime.now().isoformat(),
                        "text": transcript,
                        "turn_index": turn_index or 0,
                    }
                    transcript_buffer.append(entry)
                    print(f"  📝 [{turn_index}] {transcript}")

                confidence = data.get("end_of_turn_confidence", 0)
                print(f"  ⏹ Turn {turn_index} ended (confidence: {confidence})")
                if on_end_of_turn:
                    on_end_of_turn(turn_index)

        except websockets.ConnectionClosed:
            if _ws is ws:
                _ws = None
            if not _running:
                break

            reconnect_delay = 2
            while _running and _ws is None:
                print(f"  ⚠ Deepgram connection lost. Reconnecting in {reconnect_delay}s...")
                await asyncio.sleep(reconnect_delay)
                try:
                    _ws = await _connect_deepgram(_current_config)
                except Exception as e:
                    print(f"  ✖ Reconnect failed: {e}")
                    reconnect_delay = min(reconnect_delay * 2, 30)

        except json.JSONDecodeError as e:
            print(f"  ⚠ Bad JSON from Deepgram: {e}")
        except Exception as e:
            if _running:
                print(f"  ⚠ Receive error: {e}")
            break


# ── Audio capture → VAD → Deepgram ──────────────────────────────────────────

_current_config: Config = None  # set on start_listening
_speech_seconds: float = 0.0


def _enqueue_audio_chunk(chunk: np.ndarray) -> None:
    """Queue one audio chunk without raising on overflow."""
    global _dropped_audio_frames
    if _audio_queue is None:
        return
    try:
        _audio_queue.put_nowait(chunk)
    except asyncio.QueueFull:
        _dropped_audio_frames += 1
        # Throttle logs to avoid flooding terminal under sustained overload.
        if _dropped_audio_frames in (1, 10) or _dropped_audio_frames % 100 == 0:
            print(
                f"  ⚠ Audio queue full, dropping frames "
                f"(total dropped: {_dropped_audio_frames})"
            )


def _schedule_audio_chunk(loop: asyncio.AbstractEventLoop, chunk: np.ndarray) -> None:
    """Safely schedule chunk enqueue from the sounddevice callback thread."""
    if loop.is_closed():
        return
    try:
        loop.call_soon_threadsafe(_enqueue_audio_chunk, chunk)
    except RuntimeError:
        # Happens during interpreter/loop shutdown races; safe to ignore.
        return


async def _audio_processor(
    config: Config,
    on_speech_time: Callable[[float], None] | None = None,
) -> None:
    """Consume audio queue and forward speech plus bounded trailing silence."""
    global _ws, _running, _speech_seconds

    chunk_duration = config.vad_chunk_size / config.sample_rate
    silence_after_speech: float | None = None

    while _running:
        try:
            chunk = await asyncio.wait_for(_audio_queue.get(), timeout=1.0)
        except asyncio.TimeoutError:
            continue

        if is_paused():
            continue

        try:
            should_send = False
            if _is_speech(chunk):
                silence_after_speech = 0.0
                should_send = True
                _speech_seconds += chunk_duration
                if on_speech_time:
                    on_speech_time(_speech_seconds)
            elif (
                silence_after_speech is not None
                and silence_after_speech < config.silence_padding_sec
            ):
                should_send = True
                silence_after_speech += chunk_duration
            else:
                silence_after_speech = None

            if should_send and _ws is not None:
                try:
                    await _ws.send(chunk.tobytes())
                except websockets.ConnectionClosed:
                    print("  ⚠ WS closed during send")
        except Exception as e:
            print(f"  ⚠ VAD/send error: {e}")


# ── Public interface ─────────────────────────────────────────────────────────

async def start_listening(
    config: Config,
    transcript_buffer: list[TranscriptEntry],
    on_speech_time: Callable[[float], None] | None = None,
    on_end_of_turn: Callable[[int], None] | None = None,
) -> None:
    """Start the full Loop 1 pipeline: mic → VAD → Deepgram → buffer."""
    global _stream, _ws, _audio_queue, _running, _speech_seconds
    global _current_config, _tasks
    global _dropped_audio_frames

    _current_config = config
    _reset_vad_state()
    _running = True
    _pause_reasons.clear()
    _speech_seconds = 0.0
    _dropped_audio_frames = 0
    _audio_queue = asyncio.Queue(maxsize=config.audio_queue_max)

    loop = asyncio.get_event_loop()

    # 1. Connect to Deepgram
    try:
        _ws = await _connect_deepgram(config)
    except Exception as e:
        print(f"  ✖ Cannot connect to Deepgram: {e}")
        _running = False
        raise

    # 2. Start audio capture
    def audio_callback(indata: np.ndarray, frames: int, time_info, status):
        if status:
            print(f"  ⚠ Audio: {status}")
        # Thread-safe push to asyncio queue
        _schedule_audio_chunk(loop, indata.copy())

    try:
        _stream = sd.InputStream(
            samplerate=config.sample_rate,
            blocksize=config.vad_chunk_size,
            device=config.input_device,
            channels=1,
            dtype="int16",
            callback=audio_callback,
        )
        _stream.start()
        print("  ✓ Microphone capture started")

        _tasks = [asyncio.create_task(_audio_processor(config, on_speech_time))]
        _tasks.append(
            asyncio.create_task(_receive_transcripts(transcript_buffer, on_end_of_turn))
        )
    except Exception:
        await stop_listening()
        raise


async def stop_listening() -> None:
    """Stop capture, close Deepgram, cancel tasks."""
    global _stream, _ws, _running, _tasks

    _running = False

    # Stop audio stream
    stream = _stream
    _stream = None
    if stream is not None:
        try:
            await asyncio.wait_for(
                asyncio.to_thread(_stop_and_close_stream, stream),
                timeout=2.0,
            )
            print("  ✓ Microphone stopped")
        except TimeoutError:
            print("  ⚠ Timed out stopping microphone stream")
        except Exception as e:
            print(f"  ⚠ Error stopping microphone stream: {e}")

    # Close Deepgram
    ws = _ws
    _ws = None
    if ws is not None:
        try:
            await asyncio.wait_for(ws.close(), timeout=2.0)
            print("  ✓ Deepgram disconnected")
        except TimeoutError:
            print("  ⚠ Timed out disconnecting Deepgram")
        except Exception as e:
            print(f"  ⚠ Error disconnecting Deepgram: {e}")

    # Cancel tasks
    tasks = list(_tasks)
    _tasks = []
    for t in tasks:
        t.cancel()
    for t in tasks:
        try:
            await asyncio.wait_for(t, timeout=1.0)
        except asyncio.CancelledError:
            pass
        except TimeoutError:
            print("  ⚠ Timed out waiting for Loop 1 task shutdown")
        except Exception as e:
            print(f"  ⚠ Loop 1 task shutdown error: {e}")


def _stop_and_close_stream(stream: sd.InputStream) -> None:
    """Stop and close stream from a worker thread to avoid blocking asyncio loop."""
    stream.stop()
    stream.close()


def pause(reason: str = "user") -> None:
    """Pause forwarding and stop capture for an independent owner."""
    was_paused = bool(_pause_reasons)
    _pause_reasons.add(reason)
    if not was_paused:
        if _stream is not None:
            try:
                _stream.stop()
            except Exception as e:
                print(f"  ⚠ Could not pause microphone stream: {e}")
        print("  ⏸ Listening paused")


def resume(reason: str = "user") -> None:
    """Release one owner, discard stale audio, and restart capture when ready."""
    was_paused = bool(_pause_reasons)
    _pause_reasons.discard(reason)
    if was_paused and not _pause_reasons:
        if _audio_queue is not None:
            while True:
                try:
                    _audio_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
        if _stream is not None:
            try:
                _stream.start()
            except Exception as e:
                print(f"  ⚠ Could not resume microphone stream: {e}")
        _reset_vad_state()
        print("  ▶ Listening resumed")


def is_paused(reason: str | None = None) -> bool:
    """Return whether any owner, or a specific owner, has paused forwarding."""
    if reason is not None:
        return reason in _pause_reasons
    return bool(_pause_reasons)


def get_speech_seconds() -> float:
    """Return accumulated speech seconds since last reset."""
    return _speech_seconds


def reset_speech_seconds() -> None:
    """Reset the speech counter (after a trigger)."""
    global _speech_seconds
    _speech_seconds = 0.0
