"""AIASIS PoC — Session orchestration, keyboard controls, logging."""

import asyncio
import atexit
import json
import os
import signal
import sys
import termios
import time
import tty
import uuid
from datetime import datetime
from enum import Enum
from pathlib import Path

from config import Config, parse_config, print_config
from loop1 import (
    start_listening,
    stop_listening,
    pause,
    resume,
    is_paused,
    get_speech_seconds,
    reset_speech_seconds,
    TranscriptEntry,
)
from loop2 import trigger_whisper, abort_playback, WhisperResult


# ── Session state ────────────────────────────────────────────────────────────

class PracticeStep(str, Enum):
    CHALLENGE = "challenge"
    FEEDBACK = "feedback"
    ASSESSMENT = "assessment"


class Session:
    def __init__(self, config: Config):
        self.config = config
        self.transcript_buffer: list[TranscriptEntry] = []
        self.previous_whispers: list[str] = []
        self.whisper_results: list[WhisperResult] = []
        self.started_at: str = ""
        self.active = False
        self._whisper_in_progress = False
        self._skip_requested = False
        self.session_id = uuid.uuid4().hex
        self.log_dir = Path("logs")
        self._log_file: str = ""
        self.last_sent_timestamp: str | None = None
        self.practice_step = PracticeStep.CHALLENGE
        self.current_challenge = ""
        self.retry_count = 0
        self._last_eot_timestamp: str | None = None
        self._whisper_task: asyncio.Task | None = None
        self._tasks: set[asyncio.Task] = set()


def _track_task(session: Session, coro) -> asyncio.Task:
    """Own a background task so it can be drained during shutdown."""
    task = asyncio.create_task(coro)
    session._tasks.add(task)

    def on_done(completed: asyncio.Task) -> None:
        session._tasks.discard(completed)
        if completed.cancelled():
            return
        error = completed.exception()
        if error:
            print(f"  ✖ Background task failed: {error}")

    task.add_done_callback(on_done)
    return task


def _start_whisper(session: Session, trigger_type: str) -> asyncio.Task:
    """Track the active whisper separately for cancellation and skip handling."""
    task = _track_task(session, _do_whisper(session, trigger_type))
    if session._whisper_in_progress:
        return task

    session._whisper_task = task

    def on_done(completed: asyncio.Task) -> None:
        if session._whisper_task is completed:
            session._whisper_task = None

    task.add_done_callback(on_done)
    return task


async def _cancel_session_tasks(session: Session) -> None:
    """Cancel and drain owned tasks with a bounded wait."""
    tasks = list(session._tasks)
    if not tasks:
        return
    for task in tasks:
        task.cancel()
    try:
        await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True),
            timeout=3,
        )
    except TimeoutError:
        print("  ⚠ Timed out waiting for background tasks to stop")
    session._tasks.clear()


# ── Terminal raw mode ────────────────────────────────────────────────────────

_original_termios = None


def _enter_cbreak() -> None:
    global _original_termios
    if not sys.stdin.isatty():
        return  # non-interactive shell, skip cbreak
    _original_termios = termios.tcgetattr(sys.stdin)
    tty.setcbreak(sys.stdin.fileno())


def _restore_terminal() -> None:
    if _original_termios is not None:
        termios.tcsetattr(sys.stdin, termios.TCSADRAIN, _original_termios)


# ── Rolling buffer management ────────────────────────────────────────────────

def _evict_old_entries(buffer: list[TranscriptEntry], buffer_max_age_min: int = 15) -> None:
    """Remove entries older than buffer_max_age_min from the buffer."""
    cutoff = time.time() - (buffer_max_age_min * 60)
    # Entries have ISO timestamps — compare via datetime
    i = 0
    while i < len(buffer):
        try:
            ts = datetime.fromisoformat(buffer[i]["timestamp"]).timestamp()
            if ts < cutoff:
                buffer.pop(i)
            else:
                i += 1
        except (ValueError, KeyError):
            i += 1


def _is_newer_timestamp(ts: str, last_ts: str | None) -> bool:
    """Return True if ts is newer than last_ts; parse failures are treated as new."""
    if last_ts is None:
        return True
    try:
        return datetime.fromisoformat(ts) > datetime.fromisoformat(last_ts)
    except (ValueError, TypeError):
        return True


def _build_whisper_payload(
    buffer: list[TranscriptEntry],
    last_sent_timestamp: str | None,
    tail_entries: int = 3,
) -> tuple[list[TranscriptEntry], str | None]:
    """
    Build incremental payload: [tail context] + [new entries].

    Returns (payload_entries, newest_timestamp_in_payload_or_existing_cursor).
    """
    if not buffer:
        return [], last_sent_timestamp

    first_new_idx: int | None = None
    for idx, entry in enumerate(buffer):
        ts = entry.get("timestamp", "")
        if _is_newer_timestamp(ts, last_sent_timestamp):
            first_new_idx = idx
            break

    if first_new_idx is None:
        return [], last_sent_timestamp

    start_idx = max(0, first_new_idx - tail_entries)
    payload = buffer[start_idx:]
    newest_ts = payload[-1].get("timestamp", last_sent_timestamp)
    return payload, newest_ts


# ── Session logging ──────────────────────────────────────────────────────────

def _append_log_record(session: Session, record: dict) -> None:
    """Append and flush one record if session logging has started."""
    if not session._log_file:
        return
    log_path = Path(session._log_file)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    line = {"session_id": session.session_id, **record}
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(line) + "\n")
        f.flush()


def _begin_session_log(session: Session) -> None:
    """Create the session log before any provider or audio startup work."""
    if session._log_file:
        return
    session.log_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y-%m-%d-%H%M%S")
    log_path = session.log_dir / f"session-{ts}-{session.session_id[:8]}.jsonl"
    session._log_file = str(log_path)
    _log_event(session, "session_started", {
        "session_start": session.started_at,
        "coaching_mode": session.config.coaching_mode,
        "prompt_version": Path(session.config.prompt_file).stem,
    })


def _write_whisper_log(session: Session, wr: WhisperResult) -> None:
    """Persist one completed whisper result immediately."""
    line = {
        "type": "whisper",
        "whisper_id": wr.whisper_id,
        "timestamp": wr.timestamp,
        "trigger_type": wr.trigger_type,
        "outcome": wr.outcome,
        "transcript_chunk_length": wr.transcript_chunk_length,
        "raw_llm_response": wr.raw_llm_response,
        "llm_response": wr.llm_response,
        "spoken_text": wr.spoken_text,
        "llm_duration_ms": wr.llm_duration_ms,
        "llm_input_tokens": wr.llm_input_tokens,
        "llm_output_tokens": wr.llm_output_tokens,
        "tts_synthesis_duration_ms": wr.tts_synthesis_duration_ms,
        "trigger_to_playback_ms": wr.trigger_to_playback_ms,
        "tts_duration_ms": wr.tts_duration_ms,
        "user_rating": wr.user_rating,
        "aborted": wr.aborted,
        "prompt_version": wr.prompt_version,
        "practice_advance": wr.practice_advance,
        "error": wr.error,
    }
    if session.config.debug_logs:
        line["transcript_sent_to_llm"] = wr.transcript_sent_to_llm
    _append_log_record(session, line)


def _update_whisper_rating(session: Session, result: WhisperResult) -> None:
    """Persist a post-playback rating without duplicating the whisper record."""
    if not session._log_file:
        return
    path = Path(session._log_file)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    try:
        records = []
        with open(path, encoding="utf-8") as f:
            for line in f:
                record = json.loads(line)
                if (
                    record.get("type") == "whisper"
                    and record.get("whisper_id") == result.whisper_id
                ):
                    record["user_rating"] = result.user_rating
                records.append(record)
        with open(temp_path, "w", encoding="utf-8") as f:
            for record in records:
                f.write(json.dumps(record) + "\n")
        temp_path.replace(path)
        _log_event(session, "whisper_rated", {
            "whisper_id": result.whisper_id,
            "rating": result.user_rating,
        })
    except (OSError, json.JSONDecodeError) as e:
        print(f"  ⚠ Could not persist whisper rating: {e}")
        temp_path.unlink(missing_ok=True)


def _replace_summary_record(session: Session, summary: dict) -> None:
    """Keep exactly one current summary while allowing post-session ratings."""
    path = Path(session._log_file)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    try:
        with open(path, encoding="utf-8") as f:
            records = [
                json.loads(line)
                for line in f
                if json.loads(line).get("type") != "summary"
            ]
        records.append({"session_id": session.session_id, **summary})
        with open(temp_path, "w", encoding="utf-8") as f:
            for record in records:
                f.write(json.dumps(record) + "\n")
        temp_path.replace(path)
    except (OSError, json.JSONDecodeError) as e:
        print(f"  ⚠ Could not update session summary: {e}")
        temp_path.unlink(missing_ok=True)


def _write_session_log(session: Session) -> None:
    """Write or replace the final summary, including sessions with no whispers."""
    if not session._log_file:
        print("  No session activity to log.")
        return

    spoken = [w for w in session.whisper_results if w.outcome in ("spoken", "aborted")]
    rated = [w for w in spoken if w.user_rating is not None]
    avg_rating = sum(w.user_rating for w in rated) / len(rated) if rated else 0
    duration_min = 0
    if session.started_at:
        start = datetime.fromisoformat(session.started_at)
        duration_min = round((datetime.now() - start).total_seconds() / 60, 1)

    summary = {
        "type": "summary",
        "session_start": session.started_at,
        "session_end": datetime.now().isoformat(),
        "total_whispers": len(spoken),
        "total_whisper_results": len(session.whisper_results),
        "no_observation_count": sum(w.outcome == "no_observation" for w in session.whisper_results),
        "error_count": sum(w.outcome == "error" for w in session.whisper_results),
        "avg_rating": round(avg_rating, 1),
        "rated_whispers": len(rated),
        "abort_count": sum(w.outcome == "aborted" for w in spoken),
        "duration_minutes": duration_min,
        "prompt_version": Path(session.config.prompt_file).stem,
    }
    _replace_summary_record(session, summary)
    print(f"\n  📄 Session log saved: {session._log_file}")


def _log_event(session: Session, event: str, details: dict | None = None) -> None:
    """Persist a lightweight event immediately; print it only in debug mode."""
    record = {
        "type": "event",
        "timestamp": datetime.now().isoformat(),
        "event": event,
        "monotonic_time": time.monotonic(),
    }
    if details:
        record.update(details)
    _append_log_record(session, record)
    if session.config.debug_logs:
        print(f"  📍 LOG_EVENT {event}")


# ── Whisper trigger (guarded) ────────────────────────────────────────────────

def _reset_practice_context(session: Session) -> None:
    session.transcript_buffer.clear()
    session.previous_whispers.clear()
    session.last_sent_timestamp = None
    session.current_challenge = ""
    session.practice_step = PracticeStep.CHALLENGE
    session.retry_count = 0
    session._last_eot_timestamp = None


def _slowed_challenge(challenge: str) -> str:
    """Return a deterministic simplified task after retry exhaustion."""
    for prefix in ("Good. Now: ", "Good. Next question: ", "Say this: "):
        if challenge.startswith(prefix):
            challenge = challenge[len(prefix):]
    return f"Say this slowly: {challenge}"


def _on_end_of_turn(session: Session, turn_index: int) -> None:
    """Trigger practice feedback once per completed turn when explicitly enabled."""
    if (
        not session.config.auto_eot
        or not session.active
        or session.practice_step == PracticeStep.CHALLENGE
        or session._whisper_in_progress
        or is_paused()
        or not session.transcript_buffer
    ):
        return

    latest_timestamp = session.transcript_buffer[-1].get("timestamp", "")
    if latest_timestamp == session._last_eot_timestamp:
        return
    session._last_eot_timestamp = latest_timestamp
    _log_event(session, "end_of_turn_triggered", {
        "turn_index": turn_index,
        "trigger_type": "eot",
    })
    _start_whisper(session, "eot")


async def _do_whisper(session: Session, trigger_type: str) -> None:
    """Trigger Loop 2 with mode-specific context and progression semantics."""
    whisper_id = uuid.uuid4().hex
    _log_event(session, "whisper_trigger_received", {
        "whisper_id": whisper_id,
        "trigger_type": trigger_type,
    })
    if session._whisper_in_progress:
        print("  ⚠ Whisper already in progress, skipping")
        _log_event(session, "whisper_skipped", {
            "whisper_id": whisper_id,
            "reason": "already_in_progress",
        })
        return

    if not session.transcript_buffer and trigger_type != "challenge":
        print("  ⚠ No transcript data yet, skipping")
        _log_event(session, "whisper_skipped", {
            "whisper_id": whisper_id,
            "reason": "no_transcript",
        })
        return

    session._whisper_in_progress = True
    pause_reason = f"whisper:{whisper_id}"
    next_sent_timestamp = session.last_sent_timestamp
    practice_mode = session.config.coaching_mode in ("english", "interview")
    if trigger_type == "challenge" and practice_mode:
        session.practice_step = PracticeStep.CHALLENGE

    try:
        if trigger_type == "challenge":
            payload_entries = []
        else:
            _evict_old_entries(session.transcript_buffer, session.config.buffer_max_age_min)
            payload_entries, next_sent_timestamp = _build_whisper_payload(
                session.transcript_buffer,
                session.last_sent_timestamp,
                tail_entries=session.config.tail_context_entries,
            )
            if not payload_entries:
                print("  ⚠ No new transcript since last whisper, skipping")
                _log_event(session, "whisper_skipped_no_new_transcript", {
                    "whisper_id": whisper_id,
                })
                return

        pause(pause_reason)
        _log_event(session, "transcription_paused", {
            "whisper_id": whisper_id,
            "reason": pause_reason,
        })

        def on_pipeline_event(event: str, payload: dict) -> None:
            _log_event(session, event, {"whisper_id": whisper_id, **payload})

        result = await trigger_whisper(
            config=session.config,
            transcript_buffer=payload_entries,
            previous_whispers=session.previous_whispers,
            trigger_type=trigger_type,
            on_playback_event=on_pipeline_event,
            on_stage_event=on_pipeline_event,
            whisper_id=whisper_id,
            practice_step=session.practice_step.value if practice_mode else None,
            current_challenge=session.current_challenge,
            retry_count=session.retry_count,
            max_retries=session.config.max_retries,
        )

        session.whisper_results.append(result)
        _write_whisper_log(session, result)

        if session.config.coaching_mode == "meeting":
            if result.outcome != "error":
                session.last_sent_timestamp = next_sent_timestamp
                if result.llm_response:
                    session.previous_whispers.append(result.llm_response)
        elif result.outcome == "spoken":
            if result.llm_response:
                session.previous_whispers.append(result.llm_response)
            session.transcript_buffer.clear()
            session.last_sent_timestamp = None

            if session.practice_step == PracticeStep.CHALLENGE:
                session.current_challenge = result.llm_response
                session.practice_step = PracticeStep.FEEDBACK
                session.retry_count = 0
            elif session.practice_step == PracticeStep.FEEDBACK:
                if result.practice_advance is True:
                    session.current_challenge = result.llm_response
                    session.practice_step = PracticeStep.FEEDBACK
                    session.retry_count = 0
                else:
                    session.practice_step = PracticeStep.ASSESSMENT
                    session.retry_count = 0
            elif result.practice_advance is True:
                session.current_challenge = result.llm_response
                session.practice_step = PracticeStep.FEEDBACK
                session.retry_count = 0
            else:
                session.retry_count += 1
                if session.retry_count >= session.config.max_retries:
                    session.current_challenge = _slowed_challenge(session.current_challenge)
                    session.practice_step = PracticeStep.FEEDBACK
                    session.retry_count = 0

        session.previous_whispers = session.previous_whispers[-4:]
        _log_event(session, "whisper_completed", {
            "whisper_id": whisper_id,
            "outcome": result.outcome,
            "trigger_to_playback_ms": result.trigger_to_playback_ms,
            "practice_step": session.practice_step.value,
            "practice_advance": result.practice_advance,
            "retry_count": session.retry_count,
        })
        reset_speech_seconds()

    except asyncio.CancelledError:
        _log_event(session, "whisper_cancelled", {
            "whisper_id": whisper_id,
            "outcome": "cancelled",
        })
        raise
    except Exception as e:
        print(f"  ✖ Whisper error: {e}")
        _log_event(session, "whisper_failed", {
            "whisper_id": whisper_id,
            "error": str(e),
        })
    finally:
        resume(pause_reason)
        _log_event(session, "transcription_resumed", {
            "whisper_id": whisper_id,
            "reason": pause_reason,
        })
        session._whisper_in_progress = False

        if session._skip_requested:
            session._skip_requested = False
            _reset_practice_context(session)
            _start_whisper(session, "challenge")


# ── Timer trigger check ─────────────────────────────────────────────────────

async def _timer_loop(session: Session) -> None:
    """Periodically check if enough speech has accumulated to auto-trigger."""
    interval_sec = session.config.trigger_interval_min * 60

    while session.active:
        await asyncio.sleep(session.config.timer_check_interval_sec)

        if not session.active:
            break

        speech = get_speech_seconds()
        if speech >= interval_sec:
            print(f"\n  ⏰ Auto-trigger ({speech:.0f}s speech accumulated)")
            await _do_whisper(session, "timer")


# ── Keyboard handler ─────────────────────────────────────────────────────────

async def _handle_key(key: str, session: Session) -> bool:
    """Process a keypress. Returns False if should quit."""

    if key == "s" and not session.active:
        # Start session
        session.active = True
        session.started_at = datetime.now().isoformat()
        _begin_session_log(session)
        _log_event(session, "listener_start_requested")
        print("\n  🟢 Session started. Listening...")

        try:
            await start_listening(
                config=session.config,
                transcript_buffer=session.transcript_buffer,
                on_speech_time=lambda secs: None,  # tracked internally in loop1
                on_end_of_turn=lambda turn_index: _on_end_of_turn(session, turn_index),
            )
        except Exception as e:
            session.active = False
            _log_event(session, "listener_start_failed", {"error": str(e)})
            print(f"  ✖ Session failed to start: {e}")
            print("  ↺ Press [s] to retry after checking network/Deepgram access.")
            return True

        _log_event(session, "listener_started")
        if session.config.coaching_mode == "meeting" or not session.config.auto_eot:
            _track_task(session, _timer_loop(session))
        if session.config.coaching_mode in ("english", "interview"):
            _start_whisper(session, "challenge")
        return True

    elif key == "q":
        # Quit
        print("\n  🔴 Stopping session...")
        session.active = False
        return False

    elif key == " " and session.active:
        # Manual trigger
        print("\n  👆 Manual trigger")
        _log_event(session, "manual_trigger_pressed", {
            "buffer_entries": len(session.transcript_buffer),
        })
        _start_whisper(session, "manual")
        return True

    elif key == "n" and session.active and session.config.coaching_mode != "meeting":
        print("\n  ⏭ Skip requested")
        abort_playback()
        _log_event(session, "skip_to_next_challenge")
        if session._whisper_task is not None and not session._whisper_task.done():
            session._skip_requested = True
            session._whisper_task.cancel()
        else:
            _reset_practice_context(session)
            _start_whisper(session, "challenge")
        return True

    elif key == "x":
        abort_playback()
        return True

    elif key == "p" and session.active:
        if is_paused("user"):
            resume("user")
            _log_event(session, "transcription_resumed", {"reason": "manual_pause_toggle"})
        else:
            pause("user")
            _log_event(session, "transcription_paused", {"reason": "manual_pause_toggle"})
        return True

    elif key in "12345" and session.whisper_results:
        result = next(
            (
                whisper
                for whisper in reversed(session.whisper_results)
                if whisper.outcome in ("spoken", "aborted")
            ),
            None,
        )
        if result is None:
            print("  ⚠ No spoken whisper to rate")
            return True
        rating = int(key)
        result.user_rating = rating
        _update_whisper_rating(session, result)
        print(f"  ⭐ Rated last whisper: {rating}/5")
        return True

    return True


# ── Main ─────────────────────────────────────────────────────────────────────

async def _input_loop(session: Session) -> None:
    """Read stdin without a blocking worker thread; wake immediately on signals."""
    loop = asyncio.get_event_loop()
    keys: asyncio.Queue[str | None] = asyncio.Queue()
    stdin_fd = sys.stdin.fileno()

    def on_input() -> None:
        try:
            data = os.read(stdin_fd, 1)
            keys.put_nowait(data.decode() if data else None)
        except (EOFError, OSError):
            keys.put_nowait(None)

    def on_signal() -> None:
        session.active = False
        keys.put_nowait(None)

    loop.add_reader(stdin_fd, on_input)
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, on_signal)

    try:
        while True:
            key = await keys.get()
            if key is None:
                break
            if not await _handle_key(key, session):
                break
    finally:
        loop.remove_reader(stdin_fd)
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)


async def main() -> None:
    config = parse_config()
    print_config(config)
    session = Session(config)

    _enter_cbreak()
    atexit.register(_restore_terminal)

    print("  Press [s] to start session, [q] to quit.\n")
    await _input_loop(session)
    await _teardown(session)


async def _teardown(session: Session) -> None:
    """Cancel work, close devices, and finish the persistent session log."""
    abort_playback()
    session.active = False
    await _cancel_session_tasks(session)
    await stop_listening()
    _log_event(session, "session_ended")
    _write_session_log(session)
    _restore_terminal()

    print("\n  👋 Session ended. Goodbye.\n")


if __name__ == "__main__":
    asyncio.run(main())
