# AIASIS — Current System Analysis

> Original scope: design documents, runtime source, prompts, presets, tests, and aggregate local session-log metadata at commit `4182bd6`.
>
> Sections 1–11 are the initial analysis and diagnosis. Section 12 records the first stabilization phase. Section 13 records the current coaching-quality improvements and verified state. No private transcript contents or credentials are included.

## 1. Executive Summary

AIASIS is a **Mac-first coaching proof of concept**, not the always-on iOS assistant described in the long-term blueprint. It consists of a Python CLI, a local Gradio configuration dashboard, versioned prompts, and JSONL session logs.

The central product idea is broader than “speech-to-text plus an LLM.” AIASIS is intended to be an **attention-management system**:

1. Listen without constantly interrupting.
2. Accumulate enough context to notice something non-obvious.
3. Decide whether an insight deserves the user's attention.
4. Deliver the smallest useful intervention at the right moment.

This makes timing, restraint, and interruption quality more important than model sophistication. A false-positive interruption can cost more than a missed insight, so silence must remain a valid outcome.

The repository initially supported two overlapping product models:

- The original ambient **meeting coach**.
- A newer, manually driven **English and interview practice coach**.

These models share the same audio and LLM pipeline but have different orchestration requirements. The initial implementation mixed their behavior, which explained several contradictions in the code.

## 2. Product Thesis

### 2.1 The interruption budget

The user has limited tolerance for audio coaching. Useful interventions build trust; irrelevant or badly timed interventions train the user to ignore or disable the system.

The practical objective is therefore not to maximize the number of insights. It is to maximize behavior-changing value per interruption. Three highly rated whispers can be more valuable than ten mediocre ones.

### 2.2 Insight time horizons

The coaching design identifies three categories:

- **Tactical:** useful in the next few seconds, such as an unanswered question or unowned action.
- **Strategic:** useful over the next few minutes, such as agenda drift or missing stakeholder input.
- **Reflective:** more suitable for a debrief, such as recurring communication patterns.

These categories have different interruption permissions and expiry times. The future blackboard architecture is intended to arbitrate among them; that architecture is not implemented in the current PoC.

### 2.3 Why two loops

The intended architecture separates lightweight continuous listening from slower reasoning. This avoids calling an expensive model for every utterance and allows the coach to reason over a larger context before speaking.

The initial code implemented separate listener and coaching modules, but orchestration paused the listener throughout coaching. The loops were therefore not fully independent in practice.

## 3. Initial User Experiences

### 3.1 Meeting coach (`prompts/v1.txt`)

The meeting prompt receives an undifferentiated transcript and previous whisper outputs. It is instructed to return one actionable line of at most 14 words, or exactly `No notable observations.` when nothing deserves interruption.

Intended triggers:

- An accumulated-speech timer.
- A manual spacebar trigger.

Without speaker diarization, the system cannot reliably distinguish the user from other participants. It can analyze conversation-level patterns, but it should not confidently attribute statements or behavior to a specific person.

The generic session startup also emitted an empty-transcript `challenge`, which belonged to the practice-coach model and was not a meaningful meeting-coach operation.

### 3.2 English and interview practice (`prompts/v2.txt` and `prompts/v3.txt`)

The practice prompts implemented a challenge–feedback–retry cycle:

1. Starting a session automatically requested a question or speaking challenge.
2. The user heard the challenge through TTS.
3. The user answered while Loop 1 transcribed.
4. Pressing space sent the answer for feedback.
5. The model either requested another attempt or advanced.
6. Pressing `n` cleared the context and requested a new challenge.

Initially, there was no explicit challenge/feedback/assessment state machine in Python. Instead, the model received `previous_whispers` and inferred its current step from earlier wording.

That was lightweight and flexible, but fragile:

- The model, rather than deterministic code, owned the state transitions.
- State depended on earlier responses retaining recognizable wording.
- Previous-output history grew throughout the session.
- The application did not validate whether the model advanced, retried, or repeated itself correctly.

Loop 1 exposed an end-of-turn callback, but `main.py` did not supply one. Practice feedback was therefore primarily manual rather than automatically triggered when the user finished speaking.

## 4. Initial Implemented Architecture

```text
Microphone
   │
   ▼
sounddevice → bounded audio queue → Silero VAD
   │                                      │
   │                                      ▼
   │                         Deepgram Flux WebSocket
   │                                      │
   │                                      ▼
   │                         In-memory transcript list
   │
   │         Timer / spacebar / initial challenge / skip
   ▼
Session orchestration
   │
   ├─ Pause transcription
   ├─ Build transcript + previous-whisper payload
   ├─ Call OpenAI, Azure OpenAI, or Anthropic
   ├─ Compress output to the configured word limit
   ├─ edge-tts synthesis
   ├─ sounddevice playback
   └─ Resume transcription
          │
          ▼
Ratings, abort state, and eventual JSONL session log
```

### 4.1 Component responsibilities

| Module | Responsibility |
|---|---|
| `src/loop1.py` | Audio capture, VAD, Deepgram connection, transcript accumulation, speech-time counter |
| `src/loop2.py` | LLM provider dispatch, response compression, TTS synthesis, playback and abort state |
| `src/main.py` | Session state, payload selection, triggers, keyboard controls, logging and shutdown |
| `src/config.py` | CLI/JSON/environment configuration, startup checks and device reporting |
| `src/dashboard.py` | Local configuration UI, prompt editor, presets and session-log viewer |

There is no application backend, database, iOS client, Vocal Bridge integration, or LiveKit integration. `docs/Vocal_Bridge_Developer_Guide.md` is reference material, not a description of the active runtime.

### 4.2 External data flow

- VAD-selected microphone audio is sent to **Deepgram**.
- Transcript text and previous coaching outputs are sent to the configured **LLM provider**.
- Coaching text is sent to Microsoft's **edge-tts** service unless synthesis fails and the local macOS `say` fallback is used.
- Session metadata remains local in JSONL files. Full transcript payloads are included only when debug logging is enabled.

The system is therefore local in orchestration and storage, but not fully local in data processing.

### 4.3 Initial configuration model

The documented precedence is:

```text
CLI arguments > config/active.json > environment variables > hardcoded defaults
```

API keys come from environment variables and are excluded from saved JSON. The dashboard writes `config/active.json`; it does not control an already-running CLI session.

Initially, selecting the newest prompt by default meant adding a prompt file could silently change the default product domain. Section 12 documents the mode-aware replacement.

## 5. Initial Session Lifecycle

### Startup

1. Parse configuration and check for `ffmpeg` and an audio input device.
2. Require Deepgram and LLM credentials and validate provider-specific settings.
3. Load the selected prompt and print the audio/configuration summary.
4. Enter terminal cbreak mode and wait for keyboard commands.

### Starting a session

1. Set the session active and record its start time.
2. Connect to Deepgram with limited retries.
3. Start the microphone stream and the audio-processor/transcript-receiver tasks.
4. Start the accumulated-speech timer.
5. Launch an initial empty-transcript challenge.

If Deepgram startup failed, the CLI remained available and allowed an `s` retry.

### Running a whisper

1. Reject concurrent whisper execution.
2. Evict transcript entries older than the configured buffer age.
3. Build an incremental payload with a nominal context tail.
4. Pause transcription unless the user already paused it.
5. Call the LLM with the transcript and previous whisper outputs.
6. Compress the response and skip TTS only for an exact no-observation match.
7. Synthesize and play the response.
8. Store the result, clear the transcript buffer, reset the transcript cursor, and reset speech time.
9. Resume transcription if the trigger paused it.

### Shutdown

The initial quit path aborted playback, stopped listening, wrote the session log, and restored the terminal. Pending whisper tasks were not explicitly awaited or cancelled by session teardown.

## 6. Strong Design Choices

Several decisions were appropriate for a product-validation prototype:

- **Product risk comes first.** The validation plan prioritizes usefulness and distraction before iOS engineering.
- **Small, understandable modules.** The main pipeline can be followed without framework-specific knowledge.
- **Provider flexibility.** OpenAI, Azure OpenAI, and Anthropic share a small common interface.
- **Bounded audio backpressure.** Queue overflow drops frames rather than crashing the session.
- **Privacy-conscious defaults.** Full transcript logging is opt-in, secrets are excluded from JSON configuration, and logs are gitignored.
- **Cheap prompt iteration.** Versioned prompts and presets allow large behavior changes without rewriting the engine.
- **Basic operational resilience.** Startup retries, shutdown timeouts, output compression, and a local TTS fallback address real prototype operating conditions.

## 7. Principal Initial Findings

### 7.1 High: Coaching created capture blind spots

Before every whisper, `main.py` paused listening for the entire LLM, synthesis, and playback pipeline. While paused, Loop 1 discarded incoming chunks.

This prevented the coach from transcribing its own voice, but also missed everything said while the system thought and spoke.

- For one-person practice, this could be desirable.
- For live meeting coaching, it contradicted continuous listening and could remove important context.

A manual pause toggle during an automatic whisper could also resume capture early, weakening self-voice protection.

### 7.2 High: The rolling-context mechanism was neutralized

`_build_whisper_payload()` correctly implemented “new transcript plus a short context tail,” and its isolated tests covered that helper.

After a normal trigger completed, however, orchestration cleared the entire transcript buffer and reset `last_sent_timestamp` to `None`.

Consequently, the next ordinary trigger had no retained entries from which to construct the context tail. The model generally received only newly captured speech plus previous coaching outputs, not a rolling 15-minute conversational history.

For meeting coaching, this limited longitudinal observations such as recurring concerns, repeated topics, changing commitments, and filler-word trends.

### 7.3 High: Deepgram reconnection did not restore receiving

When the WebSocket closed, `_receive_transcripts()` attempted to reconnect and then unconditionally exited.

Even if reconnection succeeded, no receive task remained to consume subsequent transcript messages. Audio could continue to be sent, but transcription effectively stopped.

There was also a protocol mismatch: the comment said binary Deepgram messages could contain base64-encoded JSON, but the implementation directly UTF-8 decoded them without base64 decoding.

### 7.4 Medium: Measurement semantics could distort product metrics

The logging system did not reliably measure the product thesis:

- Logs were written only at teardown, so a crash could lose the session.
- A session with no whisper results produced no log at all.
- Pressing `x` marked the latest result as aborted even when nothing was playing.
- Error and no-observation results counted toward `total_whispers`, although nothing was spoken.
- `tts_duration_ms` measured playback duration, not trigger-to-audible-coaching latency.
- Summary ratings aggregated all trigger types, obstructing manual-versus-timer comparison.
- `llm_response` was overwritten with the compressed version, so the raw model response was not preserved for prompt evaluation.

These issues mattered because the project aimed to make decisions from small samples; a few misclassified events could materially change the result.

### 7.5 Medium: Lifecycle and cancellation paths were incomplete

- The signal handler set `session.active = False` but did not stop the keyboard-input loop.
- There were no explicit orchestration-level timeouts around LLM and TTS operations.
- Fallback `say` playback was not abortable through the existing playback handle.
- If audio-stream startup failed after Deepgram connected, startup cleanup was incomplete until teardown.
- Ongoing whisper tasks were not explicitly drained before the session log was written.

### 7.6 Medium: The practice state machine was implicit and fragile

The practice workflow was encoded in prompts rather than application state. This was suitable for rapid experimentation but made progression difficult to test, recover, or explain. Output compression could also alter the wording on which the implicit state machine depended.

### 7.7 Low: Dashboard preset error paths had an output-count mismatch

The preset-loading event was wired to 28 outputs, but its no-selection, missing-file, and JSON-error branches returned 19 values. These paths needed to be exercised before relying on the dashboard for preset management.

## 8. Evidence from Existing Session Logs

Aggregate analysis of the ten local JSONL files found:

| Metric | Observed value |
|---|---:|
| Whisper results | 99 |
| Manual triggers | 79 |
| Challenge triggers | 20 |
| Timer triggers | 0 |
| Rated results | 0 |
| Recorded aborts | 8 |
| v1 meeting-coach results | 15 |
| v2 English-coach results | 84 |
| v3 interview-prep results | 0 |

Every recorded session was shorter than nine minutes, below the validation protocol's 20-minute minimum. The two exact no-observation responses also counted among the 99 results.

These logs demonstrated that the pipeline had been exercised, especially for English practice. They did **not** provide enough evidence for the documented go/no-go decision:

- There were no ratings from which to calculate useful-whisper rate.
- There were no timer triggers for a manual-versus-automatic comparison.
- No recorded session met the minimum duration.
- The then-current default interview prompt had no recorded sessions.
- The logs alone could not establish behavior change, conversation disruption, or performance across contexts.

This conclusion applies to the logs present in the repository environment; it does not prove that no other unrecorded testing occurred.

## 9. Initial Test Environment

The initial test baseline contained 15 unit tests across six modules. They covered:

- Audio queue overflow and listener shutdown helpers.
- Coaching-text compression.
- Debug payload gating and playback event hooks.
- Incremental payload selection.
- Startup failure handling and teardown.

External APIs and playback were mocked. There were no end-to-end microphone/API tests, and no focused tests for WebSocket reconnection, transcript-event filtering, pause behavior, signal shutdown, abort accuracy, or dashboard event wiring.

The standard test discovery command was attempted with both available Python 3.15 and Python 3.12 interpreters:

```bash
python3 -m unittest discover -s src -p 'test_*.py' -v
python3.12 -m unittest discover -s src -p 'test_*.py' -v
```

In both environments, all six modules failed during import because dependencies including `numpy`, `edge-tts`, and `python-dotenv` were absent. No tests executed, and no project virtual environment was present. These were environment/setup failures, not observed logical failures in the tests themselves.

Real audio devices, external APIs, and the complete user scenario were not exercised during the initial analysis. Section 12 records the subsequent 48-test result and successful synthetic-provider verification.

## 10. Blueprint Features That Are Not Current Capabilities

The following belong to future design or production requirements, not the implemented PoC:

- iOS background capture and AirPods lifecycle handling.
- Offline audio buffering and robust deferred processing.
- Speaker diarization and speaker-aware coaching.
- Prepared whispers aligned to natural silence.
- Multi-agent tier analysis and blackboard arbitration.
- Persistent cross-session memory and rating-based learning.
- Production encryption, retention, consent, audit, and short-lived-token architecture.
- Battery measurements and mobile release gates.

Their absence is not itself a PoC defect. They should not, however, be described as existing system behavior.

## 11. Initial Architectural Conclusion

The strongest part of AIASIS was its **product reasoning**: it identified attention, restraint, and timing as the real problem. The code was a credible experimental shell, but it was neither a validated product nor a production-ready voice system.

The next architectural decision was which interaction model was primary.

### If meeting coaching is primary

Prioritize uninterrupted capture, genuine rolling context, resilient reconnection, silence-aware delivery, and measurement of interruption cost. Pausing capture throughout reasoning and clearing every transcript are incompatible with those goals.

### If practice coaching is primary

Pausing capture during coach speech and resetting each attempt can be reasonable. Prioritize an explicit practice state machine, automatic end-of-turn triggering where appropriate, and clear separation from generic meeting-trigger behavior.

### Shared prerequisites

Regardless of product direction, reliable session persistence, accurate abort/latency metrics, bounded external calls, and end-to-end verification are necessary before trusting evaluation results.

The project should resolve this interaction-model choice before adding more intelligence or beginning production iOS work. Otherwise, improvements for one product may continue to regress the other.


## 12. Stabilization Update and Verified Current State

The approved practice-first schedule has begun. The following changes are implemented and covered by automated regressions.

### 12.1 Environment and packaging

- Python 3.12.11 is installed in `.venv` through `uv`'s seeded environment support.
- The original 15 tests passed before runtime changes.
- `audioop-lts` is now installed only on Python 3.13+, restoring installation on Python 3.11/3.12.
- The verified key package versions include numpy 2.5.5, sounddevice 0.5.6, websockets 17.4, OpenAI 3.61.0, Anthropic 2.16.0, edge-tts 7.4.2, and Gradio 6.32.0.
- `ffmpeg` and Mac microphone/speaker devices were detected. `python -m pip check` reports no broken requirements.

### 12.2 Listener and lifecycle repairs

- Deepgram receiving now continues after successful reconnection and retries failed reconnects with capped exponential delay.
- Only Flux `EndOfTurn` transcripts enter the buffer. `StartOfTurn`, `Update`, and `EagerEndOfTurn` no longer create duplicate entries.
- VAD forwards speech plus up to six seconds of trailing silence so Flux can emit `EndOfTurn`; leading and extended silence remain filtered. This fixes the real-device failure where speech arrived but no final transcript was produced.
- Audio-start failures clean up partially opened Deepgram resources.
- LLM and TTS calls, including fallback playback, have configurable timeouts, defaulting to 60 and 45 seconds. Empty LLM responses become explicit errors instead of reaching TTS.
- Background tasks are owned, cancelled, and drained during teardown.
- SIGINT/SIGTERM wakes the signal-aware input loop without requiring another keypress.
- Normal playback clears its state on startup failures, and fallback `say` subprocesses are terminated on cancellation.
- Recurrent VAD state resets at capture start and full resume boundaries.
- Independent pause reasons stop capture on the first pause and restart it only after the final owner releases; stale queued audio is discarded. Hardware echo is still a separate validation risk.

### 12.3 Persistent observability

- Session logs are created before provider/audio startup and appended immediately, including zero-whisper sessions.
- Events include session/whisper IDs, wall timestamps, and monotonic stage times.
- Whisper records distinguish raw LLM responses, compressed responses, and actual spoken text.
- Outcomes distinguish spoken, aborted, no-observation, and error results. Only audible results count as spoken whispers in the summary.
- Abort is no longer assigned to an older result when `x` is pressed without active playback.
- Post-playback ratings atomically update the existing whisper record, so per-whisper ratings and the final summary remain consistent.
- Summary updates are idempotent and preserve `session_id`, allowing reviewed sessions to be refreshed without duplicate summaries.
- Full transcript payloads remain debug-only.

### 12.4 Mode-aware practice and meeting behavior

- `coaching_mode` is explicit: `english`, `interview`, or `meeting`. It is available in CLI configuration, presets, and the dashboard.
- English is the current default and uses `prompts/v4.txt`. The earlier English and interview prompts remain available as controls.
- Practice progression is application-owned: challenge, feedback, and assessment state no longer depends only on interpreting previous prose.
- Assessment responses use `ADVANCE:` or `RETRY:` directives. Directives are removed before TTS.
- Only fully delivered practice feedback clears an attempt or advances state. Failed and aborted operations preserve the attempt.
- Previous-output history is bounded, and the current challenge is passed explicitly.
- Meeting mode no longer creates an initial practice challenge and retains its rolling buffer and transcript cursor between triggers. Continuous capture during reasoning remains a separate meeting-track requirement.
- Dashboard preset errors now return one value per registered output, and device index `0` is no longer displayed as the system default.

### 12.5 Verified results

The final automated suite contains 48 passing tests. CLI help, preset JSON parsing, dashboard dependency wiring, and package consistency checks also pass.

A real synthetic-provider scenario completed successfully:

1. Edge TTS generated a known English sentence.
2. Deepgram Flux transcribed it exactly after sufficient trailing silence.
3. The configured LLM corrected the sentence.
4. Edge TTS synthesized the correction, with local playback mocked to avoid unexpected audio.

The measured single-sample durations were approximately 1.72 seconds for the LLM call and 1.94 seconds for TTS synthesis. These are not p95 measurements.

A second real assessment call returned `RETRY:` as required by `prompts/v4.txt`; parsing removed the directive from spoken text. This confirms actual model compliance for the tested case, not compliance across the full evaluation set.

A scripted smoke using the built-in Mac microphone and speakers then passed end to end: a final Deepgram turn arrived, real LLM feedback played, playback was aborted, a 4/5 rating was persisted in the manual whisper record, skip generated a new challenge, pause/resume worked, and shutdown completed cleanly. AirPods were not connected during these checks.

A subsequent 29.9-minute recovery soak used clean PCM injection and three simulated Deepgram disconnects. Every disconnect reconnected successfully, each recovery was followed by a final transcript, and all five whispers completed without an error result. No VAD, queue-overflow, or residual-process errors were observed. A second controlled session brought the total to 11 real triggers, all spoken: p50 trigger-to-playback latency was 3.30 seconds and nearest-rank p95 was 4.54 seconds, below the 15-second PoC target.

After driver and echo failures were corrected, one valid 20-minute review produced four outputs averaging 3.0/5. Three clearly announced two-minute cycles then covered clean English, accent plus mild noise, and Spanish/English code-switching. All nine short-cycle outputs were rated 4/5 with no errors or aborts. Across all 13 reviewed outputs, the descriptive average was 3.69/5. In the code-switching case, Deepgram rendered “tienda” as “Tianda,” and the coach supplied the correct English correction before accepting the English retry.

### 12.6 Still unverified or pending

- AirPods-specific input/output routing has not been validated.
- Recovery was tested with simulated WebSocket disconnects, not by disabling physical Wi-Fi.
- The original gate of three controlled 20-minute sessions across two contexts has not been completed. The short cycles are useful product evidence but are not equivalent to that gate.
- Interview practice has not received separate validation.
- Meeting mode has not been validated with real multi-speaker audio or an echo/capture strategy.
- Azure OpenAI and Anthropic provider-specific behavior, Azure Speech, and Cartesia have not been evaluated or purchased.
- Offline audio buffering, diarization, production privacy controls, iOS behavior, and long-term product validation remain future work.

The recovery and latency checkpoints now pass. Provider comparison can proceed subject to credential and subscription approval; controlled product validation and AirPods routing remain separate requirements.


## 13. Coaching Quality and Interaction Improvements

The next improvement phase focused on measurable coaching quality, natural interaction, provider evaluation, and reproducibility.

### 13.1 Replay evaluation and behavior

`src/evaluation.py` now replays full practice orchestration using versioned fixtures in `config/evaluations/practice_cases.json`. It supports deterministic mocked runs and opt-in live LLM evaluation while keeping TTS and playback mocked.

The fixtures cover correct first attempts, incorrect attempts, correct and failed retries, retry exhaustion, malformed responses, code-switching, and empty model responses. Reports include expected and actual state, raw and spoken text, retry counts, token usage, TTS character counts, and latencies.

The v4 baseline passed 2 of 8 desired behavior cases and failed the correct-first case. The v5 implementation passes all 8 mocked cases.

### 13.2 Correct-first feedback and bounded retries

- English now defaults to `prompts/v5.txt`; earlier prompts remain available for comparison.
- `ADVANCE:` and `RETRY:` directives are supported in both feedback and assessment.
- v5 requires an explicit directive. A missing directive returns an error without TTS and preserves the attempt rather than guessing a state transition.
- Correct first attempts advance immediately instead of receiving a fabricated correction.
- Assessment retry counts are tracked and included in the LLM payload.
- After the configured retry limit, the application switches to a deterministic slowed version of the challenge and resets the retry count instead of looping indefinitely.
- `max_retries` is configurable through CLI, JSON, presets, and the dashboard.

A live v5 run passed all 6 applicable quality cases after excluding the two mock-only fault injections. It recorded 3,329 input tokens, 135 output tokens, and 430 TTS characters.

### 13.3 Optional automatic end-of-turn feedback

- `auto_eot` and `--auto-eot` enable feedback when Deepgram completes a turn.
- Duplicate timestamps, active whispers, user/automatic pauses, and the challenge stage block triggering.
- Practice speech-timer triggering is disabled when auto-EOT is enabled so the policies do not compete.
- Manual triggering remains available and is still the default.

A real automatic-EOT cycle produced two `eot` whispers without manual feedback keypresses. The incorrect attempt received correction feedback and the correct retry advanced. Trigger-to-playback times for those two results were approximately 4.04 and 3.35 seconds, and token usage was persisted.

Auto-EOT remains unsafe for real use until input is proven echo-free; it is not enabled by default.

### 13.4 Provider adapters and evaluation

- OpenAI, Azure OpenAI, and Anthropic token usage can now be captured in whisper records and evaluation reports.
- `tts_provider` supports `edge`, `azure`, and `cartesia`.
- Edge behavior remains the default and unchanged.
- Azure Speech uses the documented REST SSML endpoint with `AZURE_SPEECH_KEY` and `AZURE_SPEECH_REGION`.
- Cartesia uses the documented PCM WebSocket protocol with `CARTESIA_API_KEY` and `CARTESIA_VOICE_ID`.
- Provider credentials remain environment-only and are excluded from saved JSON.

The adapters are mock-tested. Azure Speech and Cartesia have not been live-tested because their separate credentials were not supplied.

`src/stt_evaluation.py` compares Deepgram models on identical synthetic speech using punctuation-normalized word error rate. On four English/code-switching test phrases, `flux-general-en` and `flux-general-multi` tied with mean WER 0.119. This small synthetic set does not justify switching models; consented real accented recordings are still needed.

### 13.5 Reproducibility and test layout

- All tests now live under `tests/`; `pytest.ini` discovers that directory only.
- `tests/__init__.py` supports direct unittest discovery without importing the root configuration directory accidentally.
- Both runners execute the same canonical suite: 80 tests pass via pytest and 80 via unittest.
- `requirements.lock` records the known-good direct and transitive dependency versions, including the Python 3.13 audioop shim.
- CI installs `requirements-dev.txt` constrained by the universal `requirements.lock` on Python 3.11, 3.12, and 3.13.
- The lockfile resolves without changes in the verified Python 3.12 environment, and `pip check` passes.

### 13.6 Remaining gates

Completed implementation and automated/provider checks do not complete the product gates:

- Three real-user 20-minute sessions across two contexts are still required.
- AirPods routing and real-hardware echo behavior remain unvalidated.
- Alternative LLM, Azure Speech, and Cartesia comparisons require authorized credentials and possibly subscriptions.
- Automatic EOT needs a separate real-user comparison against manual triggering.
- Interview practice and meeting mode require their own validation.
- No real-user ratings are inferred from replay scores; replay measures behavior and provider compliance, not learner value.
