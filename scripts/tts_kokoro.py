#!/usr/bin/env python3
"""
Kokoro-ONNX 3-Voice Narration Engine (bm_george, af_heart, am_michael).
Downloads official kokoro-v1.0.onnx & voices-v1.0.bin on first run if --download-models is passed.
"""
import argparse, json, os, urllib.request
from pathlib import Path

MODEL_URLS = {
    "kokoro-v1.0.onnx": "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx",
    "voices-v1.0.bin": "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin",
}

def download_models(model_dir: Path):
    model_dir.mkdir(parents=True, exist_ok=True)
    for fname, url in MODEL_URLS.items():
        dst = model_dir / fname
        if dst.exists() and dst.stat().st_size > 1_000_000:
            print(f"[OK] {dst} already exists.")
            continue
        print(f"Downloading {fname}...")
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"})
        with urllib.request.urlopen(req, timeout=180) as r, open(dst, "wb") as out:
            while chunk := r.read(1024 * 256):
                out.write(chunk)
        print(f"[DONE] {dst} ({dst.stat().st_size / 1e6:.1f} MB)")

def synthesize_scenes(script_path: Path, voice: str, speed: float, model_dir: Path, out_dir: Path):
    import soundfile as sf
    import numpy as np
    from kokoro_onnx import Kokoro

    kokoro = Kokoro(str(model_dir / "kokoro-v1.0.onnx"), str(model_dir / "voices-v1.0.bin"))
    script = json.loads(script_path.read_text(encoding="utf-8"))
    out_dir.mkdir(parents=True, exist_ok=True)

    full_audio = []
    timings = []
    sr = 24000
    cursor = 0.0
    for idx, scene in enumerate(script["scenes"]):
        text = scene["narration"]
        samples, sr = kokoro.create(text, voice=voice, speed=speed, lang="en-us")
        dur = len(samples) / sr
        pause = np.zeros(int(sr * 0.25), dtype=np.float32)
        full_audio.append(samples)
        full_audio.append(pause)
        timings.append({"scene_index": idx, "start": round(cursor, 3), "duration": round(dur + 0.25, 3)})
        cursor += dur + 0.25

    wav_path = out_dir / f"{script['channel']}_narration.wav"
    sf.write(str(wav_path), np.concatenate(full_audio), sr)
    timing_path = out_dir / f"{script['channel']}_timings.json"
    timing_path.write_text(json.dumps({"wav": str(wav_path), "total_duration": round(cursor, 3), "scenes": timings}, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[TTS OK] {voice} -> {wav_path} ({cursor:.1f}s)")

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--download-models", action="store_true")
    ap.add_argument("--script", type=Path)
    ap.add_argument("--voice", default="bm_george")
    ap.add_argument("--speed", type=float, default=1.0)
    ap.add_argument("--model-dir", type=Path, default=Path("models/kokoro"))
    ap.add_argument("--out-dir", type=Path, default=Path("out"))
    args = ap.parse_args()
    if args.download_models:
        download_models(args.model_dir)
    if args.script:
        synthesize_scenes(args.script, args.voice, args.speed, args.model_dir, args.out_dir)
