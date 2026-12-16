"""Compare Deepgram models on identical synthetic speech and report word error rate."""

import argparse
import asyncio
import json
import re
import sys
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import edge_tts
import numpy as np
from pydub import AudioSegment

from config import parse_config
from loop1 import _connect_deepgram


def word_error_rate(reference: str, hypothesis: str) -> float:
    ref = re.findall(r"[\w']+", reference.lower())
    hyp = re.findall(r"[\w']+", hypothesis.lower())
    if not ref:
        return 0.0 if not hyp else 1.0
    previous = list(range(len(hyp) + 1))
    for i, ref_word in enumerate(ref, start=1):
        current = [i]
        for j, hyp_word in enumerate(hyp, start=1):
            current.append(min(
                current[-1] + 1,
                previous[j] + 1,
                previous[j - 1] + (ref_word != hyp_word),
            ))
        previous = current
    return previous[-1] / len(ref)


async def make_pcm(text: str, voice: str) -> np.ndarray:
    communicate = edge_tts.Communicate(text, voice)
    mp3 = bytearray()
    async for chunk in communicate.stream():
        if chunk["type"] == "audio":
            mp3.extend(chunk["data"])
    audio = AudioSegment.from_file(BytesIO(mp3), format="mp3")
    audio = audio.set_frame_rate(16000).set_channels(1).set_sample_width(2)
    speech = np.array(audio.get_array_of_samples(), dtype=np.int16)
    pcm = np.concatenate([speech, np.zeros(6 * 16000, dtype=np.int16)])
    return np.pad(pcm, (0, -len(pcm) % 512))


async def transcribe(config, pcm: np.ndarray) -> str:
    ws = await _connect_deepgram(config)
    try:
        for offset in range(0, len(pcm), 512):
            await ws.send(pcm[offset:offset + 512].tobytes())
            await asyncio.sleep(0.032)
        while True:
            raw = await asyncio.wait_for(ws.recv(), timeout=20)
            data = json.loads(raw)
            if data.get("event") == "EndOfTurn":
                return data.get("transcript", "").strip()
    finally:
        await ws.close()


async def evaluate_models(config, texts: list[str], models: list[str]) -> dict:
    results = []
    for text in texts:
        pcm = await make_pcm(text, config.tts_voice)
        for model in models:
            model_config = replace(config, deepgram_model=model)
            transcript = await transcribe(model_config, pcm)
            results.append({
                "model": model,
                "reference": text,
                "transcript": transcript,
                "word_error_rate": word_error_rate(text, transcript),
            })
    summary = {
        model: round(sum(
            result["word_error_rate"]
            for result in results
            if result["model"] == model
        ) / len(texts), 4)
        for model in models
    }
    return {"mean_word_error_rate": summary, "results": results}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", nargs="+", default=["flux-general-en", "flux-general-multi"])
    parser.add_argument("--text", nargs="+", default=["Need to buy some pan at the tienda."])
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    with patch("sys.argv", [sys.argv[0]]):
        config = parse_config()
    report = asyncio.run(evaluate_models(config, args.text, args.models))
    rendered = json.dumps(report, indent=2, ensure_ascii=False)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)


if __name__ == "__main__":
    main()
