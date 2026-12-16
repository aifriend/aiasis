<h1 align="center">AIASIS</h1>

<p align="center">
  <em>An in-ear AI assistant that listens to live conversations and whispers coaching insights back through your AirPods.</em>
</p>

<p align="center">
  <img alt="CI" src="https://github.com/aifriend/aiasis/actions/workflows/ci.yml/badge.svg">
  <img alt="Python" src="https://img.shields.io/badge/python-3.11+-blue.svg">
  <img alt="Deepgram" src="https://img.shields.io/badge/Deepgram-13ef93?style=flat">
  <img alt="OpenAI" src="https://img.shields.io/badge/OpenAI-412991?style=flat&logo=openai&logoColor=white">
  <img alt="Anthropic" src="https://img.shields.io/badge/Anthropic-191919?style=flat">
  <img alt="License" src="https://img.shields.io/badge/license-MIT-green.svg">
  <img alt="Status" src="https://img.shields.io/badge/status-PoC-orange.svg">
</p>

<p align="center">
  <img src="docs/hero.png" alt="In-ear AI coaching during a live conversation" width="720">
</p>

## The idea

AIASIS is a Mac-first Python CLI for validating in-ear AI coaching during live conversations. It listens through the microphone, reasons over transcript context, and speaks concise feedback through the selected output device.

This repository is a **product-validation proof of concept**, not a production system. English practice is the current default; interview and meeting modes require separate validation.

## What it does

- **Loop 1 — Listen:** microphone capture → Silero VAD → Deepgram Flux streaming STT → transcript buffer.
- **Loop 2 — Coach:** timer/manual trigger → LLM response → TTS playback through an output device such as AirPods.
- **Coaching modes:** English practice (`prompts/v5.txt`), interview practice (`prompts/v3.txt`), and meeting coaching (`prompts/v1.txt`).
- **Persistent logs:** immediate JSONL lifecycle/provider events, stage timings, raw and spoken responses, and explicit spoken/error/no-observation outcomes.
- **Reliability:** Deepgram reconnection, bounded trailing silence, provider timeouts, independent pause ownership, cancellation, and clean task shutdown.

## Requirements

- macOS
- Python 3.11+
- `ffmpeg` installed (`brew install ffmpeg`)
- Deepgram API key
- LLM API access (OpenAI, Anthropic, or Azure OpenAI-compatible endpoint)

## Quick start

```bash
# 1) Create and activate the environment
python3.12 -m venv .venv
source .venv/bin/activate

# 2) Install dependencies
pip install -r requirements.txt -c requirements.lock

# 3) Configure credentials
export DEEPGRAM_API_KEY="..."
export LLM_PROVIDER="openai"     # openai | anthropic | azure
export LLM_API_KEY="..."
export LLM_MODEL="gpt-4o-mini"

# Optional (required for Azure)
# export LLM_BASE_URL="https://<your-resource>.openai.azure.com"
# export LLM_API_VERSION="2025-04-01-preview"

# 4) Run
python src/main.py
```

For a uv-managed Python installation, `uv venv --python 3.12 --seed .venv` can replace the `venv` command above.

## Dashboard and presets

```bash
source .venv/bin/activate
python src/dashboard.py
```

The local dashboard is available at `http://127.0.0.1:7860` and writes `config/active.json` for the next CLI startup. It provides audio, LLM, STT, TTS, session, prompt, preset, and log tabs. API keys are never written to that file.

Presets are complete coaching configurations stored in `config/presets/`: `english-coach`, `interview-prep`, and `meeting-coach`.

Configuration precedence is:

```text
CLI arguments > config/active.json > environment variables > hardcoded defaults
```

## Audio device setup

List available devices:

```bash
source .venv/bin/activate
python -m sounddevice
```

Run with explicit input/output indices:

```bash
python src/main.py --input-device 2 --output-device 4
```

If AirPods microphone quality is poor, use the built-in Mac microphone for input and AirPods for output only.

## CLI options

```bash
python src/main.py \
  --input-device 2 \
  --output-device 4 \
  --mode meeting \
  --prompt prompts/v1.txt \
  --interval 10 \
  --max-words 20 \
  --llm-provider openai \
  --llm-model gpt-4o-mini
```

| Flag | Default | Meaning |
|---|---|---|
| `--mode` | `english` | `english`, `interview`, or `meeting`; controls orchestration independently of the prompt |
| `--prompt` | Mode-specific | `prompts/v5.txt` for English, `v3.txt` for interview, `v1.txt` for meeting |
| `--interval` | 10 | Auto-trigger after N minutes of accumulated speech |
| `--max-words` | 80 (≥5 required) | Hard cap for spoken coaching |
| `--max-retries` | 2 | Switch to a slowed challenge after this many failed assessment retries |
| `--auto-eot` | Off | Trigger practice feedback at end of turn; requires echo-free input |
| `--debug-logs` | Off | Include full transcript payloads and verbose event output |
| `--llm-provider` | Environment | Override `LLM_PROVIDER` |
| `--llm-model` | Environment | Override `LLM_MODEL` |
| `--tts-provider` | `edge` | `edge`, `azure`, or `cartesia`; alternative providers require separate credentials |

## Keyboard controls

| Key | Action |
|---|---|
| `s` | Start session |
| `q` | Stop and quit |
| `space` | Manual whisper trigger |
| `n` | Cancel the current practice operation and start a new challenge |
| `x` | Abort active TTS playback |
| `p` | Pause/resume transcription independently of automatic whisper pauses |
| `1`–`5` | Rate the last spoken whisper |

## Session logs

Session logs are created in `logs/` as `session-YYYY-MM-DD-HHMMSS-<id>.jsonl`.

Events and whisper records are appended immediately, including zero-whisper sessions. They include:

- Lifecycle and provider-stage events with monotonic timings.
- Whisper outcomes, raw LLM responses, spoken text, stage durations, ratings, and prompt versions.
- A single current summary with spoken-whisper, error, no-observation, rating, and abort counts.

Post-playback ratings update the existing whisper record and refresh the summary without duplication. Full transcript payloads are included only when `--debug-logs` is enabled.

## Automated tests

```bash
source .venv/bin/activate
pip install -r requirements-dev.txt -c requirements.lock
python -m unittest discover -s tests -t . -p 'test_*.py' -v
python -m pip check

# Equivalent discovery for the canonical tests/ suite
python -m pytest -q
```

Provider APIs and playback are mocked in unit tests. Real microphone, AirPods, long-session, and product-quality validation remain separate checkpoints.

## Replay and provider evaluation

Run deterministic practice fixtures without external calls:

```bash
python src/evaluation.py --output logs/evaluation.json
```

Evaluate the current prompt against the configured live LLM (TTS and playback remain mocked):

```bash
python src/evaluation.py --live --output logs/evaluation-live.json
```

Compare Deepgram English and multilingual models on identical synthetic speech:

```bash
python src/stt_evaluation.py \
  --models flux-general-en flux-general-multi \
  --output logs/stt-evaluation.json
```

Reports include state outcomes, retry behavior, raw and spoken text, token usage, latency, and word error rate. Logs are gitignored and must be treated as sensitive data.

## Security and privacy

- API keys are read from environment variables (`.env` is supported via `python-dotenv`).
- Never hardcode secrets in source files or commit `.env` or real credentials.
- Transcript and LLM outputs may contain sensitive conversation content; treat `logs/` as sensitive data.

## Project docs

- Current architecture, behavior, and verified findings: `docs/aiasis-current-system-analysis.md`
- Product/validation plan: `docs/aiasis-poc.md`
- Long-term blueprint: `docs/aiasis-blueprint.md`
- Coaching design: `docs/aiasis-coacher.md`
- Internal project instructions: `CLAUDE.md`

## License

MIT. See `LICENSE`.
