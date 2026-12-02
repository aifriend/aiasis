# AIASIS (PoC)

Mac-first Python CLI for validating in-ear AI coaching during live conversations.

## What It Does

- **Loop 1:** Microphone capture -> Silero VAD -> Deepgram Flux STT -> transcript buffer
- **Loop 2:** Timer/manual trigger -> LLM coaching response -> TTS playback through an output device (for example, AirPods)
- **Coaching modes:** English practice (`prompts/v4.txt`), interview practice (`prompts/v3.txt`), and meeting coaching (`prompts/v1.txt`)
- Persistent JSONL session logs in `logs/`, including stage timings and explicit spoken/error/no-observation outcomes

This repository is a product-validation PoC, not a production system. English practice is the current default; the other modes require separate validation.

## Requirements

- macOS
- Python 3.11+
- `ffmpeg` installed (`brew install ffmpeg`)
- Deepgram API key
- LLM API access (OpenAI, Anthropic, or Azure OpenAI-compatible endpoint)

## Quick Start

```bash
# 1) Create and activate virtual environment
python3.12 -m venv .venv
source .venv/bin/activate

# 2) Install dependencies
pip install -r requirements.txt

# 3) Set required environment variables
export DEEPGRAM_API_KEY="..."
export LLM_PROVIDER="openai"     # openai | anthropic | azure
export LLM_API_KEY="..."
export LLM_MODEL="gpt-4o-mini"

# Optional (required for azure provider)
# export LLM_BASE_URL="https://<your-resource>.openai.azure.com"
# export LLM_API_VERSION="2025-04-01-preview"

# 4) Run
python src/main.py
```

For a uv-managed Python installation, `uv venv --python 3.12 --seed .venv` can replace the `venv` command above.

## Audio Device Setup

List available devices:

```bash
source .venv/bin/activate
python -m sounddevice
```

Run with explicit input/output device indices:

```bash
source .venv/bin/activate
python src/main.py --input-device 2 --output-device 4
```

If AirPods mic quality is poor, use built-in Mac mic for input and AirPods for output.

## CLI Options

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

- `--mode`: `english` (default), `interview`, or `meeting`; controls session orchestration
- `--prompt`: defaults to the selected mode's prompt: `prompts/v4.txt`, `prompts/v3.txt`, or `prompts/v1.txt`
- `--interval`: auto-trigger minutes from accumulated speech
- `--max-words`: spoken coaching hard cap (must be `>= 5`)
- `--llm-provider` / `--llm-model`: override environment values

## Keyboard Controls

- `s` start session
- `q` stop and quit
- `space` manual whisper trigger
- `n` cancel the current practice operation and skip to a new challenge
- `x` abort active TTS playback
- `p` pause/resume transcription
- `1-5` rate last whisper

## Logs

Session logs are created in `logs/` as `session-YYYY-MM-DD-HHMMSS-<id>.jsonl`.

Events and whisper records are appended immediately, including sessions with no whispers. Logs include:

- lifecycle and provider-stage events with monotonic timings
- whisper outcomes, raw LLM responses, spoken text, stage durations, ratings, and prompt versions
- a final summary with spoken-whisper, error, no-observation, rating, and abort counts

Full transcript payloads are included only when `--debug-logs` is enabled.

## Automated Tests

```bash
source .venv/bin/activate
python -m unittest discover -s src -p 'test_*.py' -v
python -m pip check
```

Provider APIs and playback are mocked in unit tests. Real microphone, AirPods, long-session, and product-quality validation remain separate checkpoints.

## Dashboard

```bash
source .venv/bin/activate
python src/dashboard.py
```

The local dashboard is available at `http://127.0.0.1:7860` and writes `config/active.json` for the next CLI startup.

## Security Notes

- API keys are read from environment variables (`.env` is supported via `python-dotenv`)
- Never hardcode secrets in source files
- Never commit `.env` or real credentials
- Transcript and LLM outputs may contain sensitive conversation content; treat `logs/` as sensitive data

## Project Docs

- Current architecture, behavior, and findings: `docs/aiasis-current-system-analysis.md`
- Product/validation plan: `docs/aiasis-poc.md`
- Internal project instructions: `CLAUDE.md`
