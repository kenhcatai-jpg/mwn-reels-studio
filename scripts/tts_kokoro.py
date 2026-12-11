#!/usr/bin/env python3
"""
Kokoro-ONNX 3-Voice Narration Engine (bm_george, af_heart, am_michael).
Downloads official kokoro-v1.0.onnx & voices-v1.0.bin on first run if --download-models is passed.
"""
import argparse, json, os, re, urllib.request, zlib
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

def compute_natural_speed(base_speed: float, script: dict) -> float:
    title = (script.get("title") or "").strip()
    variant = (script.get("variant") or "").strip().lower()
    sc0 = (script.get("scenes") or [{}])[0]
    ctx = f"{title} {sc0.get('kicker', '')} {sc0.get('headline', '')}".lower()
    h = zlib.crc32((title or script.get("channel") or "mwn").encode("utf-8"))
    if re.search(r"\b(breaking|alert|urgent|storm|warning|emergency|strike|crash|surge|flash)\b", ctx) or variant in ("stat_flash", "daily_60s_brief", "versus_conflict"):
        mult = (1.01, 1.02, 1.03, 1.04)[h % 4]
    elif re.search(r"\b(analysis|explainer|why|how|report|timeline|investigation|deep|history)\b", ctx) or variant in ("timeline_chronicle", "document_reveal"):
        mult = (0.97, 0.98, 0.99, 1.00)[h % 4]
    else:
        mult = (0.97, 0.985, 1.00, 1.015, 1.03, 1.04)[h % 6]
    return round(max(0.92, min(1.15, float(base_speed) * mult)), 3)


INTRO_PAD_SEC = 0.8
OUTRO_PAD_SEC = 1.5


def synthesize_scenes(script_path: Path, voice: str, speed: float, model_dir: Path, out_dir: Path, fixed_speed: bool = False):
    import soundfile as sf
    import numpy as np
    from kokoro_onnx import Kokoro

    kokoro = Kokoro(str(model_dir / "kokoro-v1.0.onnx"), str(model_dir / "voices-v1.0.bin"))
    script = json.loads(script_path.read_text(encoding="utf-8"))
    out_dir.mkdir(parents=True, exist_ok=True)

    eff_speed = float(speed) if fixed_speed else compute_natural_speed(speed, script)
    print(f"[TTS SPEED] base={speed:.3f} -> effective={eff_speed:.3f}")

    full_audio = []
    timings = []
    sr = 24000
    full_audio.append(np.zeros(int(sr * INTRO_PAD_SEC), dtype=np.float32))
    cursor = 0.0
    n_scenes = len(script["scenes"])
    for idx, scene in enumerate(script["scenes"]):
        text = scene["narration"]
        sc_speed = eff_speed
        if not fixed_speed:
            stype = scene.get("type", "")
            if stype == "hook":
                sc_speed = min(1.15, round(eff_speed + 0.01, 3))
            elif stype == "evidence":
                sc_speed = max(0.92, round(eff_speed - 0.01, 3))
        samples, sr = kokoro.create(text, voice=voice, speed=sc_speed, lang="en-us")
        dur = len(samples) / sr
        speech_offset = INTRO_PAD_SEC if idx == 0 else 0.0
        tail_pad = OUTRO_PAD_SEC if idx == n_scenes - 1 else 0.25
        pause = np.zeros(int(sr * tail_pad), dtype=np.float32)
        full_audio.append(samples)
        full_audio.append(pause)
        scene_dur = speech_offset + dur + tail_pad
        timings.append({
            "scene_index": idx,
            "start": round(cursor, 3),
            "duration": round(scene_dur, 3),
            "speech_offset": round(speech_offset, 3),
            "speech_duration": round(dur, 3),
        })
        cursor += scene_dur

    wav_path = out_dir / f"{script['channel']}_narration.wav"
    sf.write(str(wav_path), np.concatenate(full_audio), sr)
    timing_path = out_dir / f"{script['channel']}_timings.json"
    timing_path.write_text(json.dumps({
        "wav": str(wav_path),
        "total_duration": round(cursor, 3),
        "intro_pad": INTRO_PAD_SEC,
        "outro_pad": OUTRO_PAD_SEC,
        "scenes": timings,
    }, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[TTS OK] {voice} -> {wav_path} ({cursor:.1f}s)")

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--download-models", action="store_true")
    ap.add_argument("--script", type=Path)
    ap.add_argument("--voice", default="bm_george")
    ap.add_argument("--speed", type=float, default=1.0)
    ap.add_argument("--fixed-speed", action="store_true")
    ap.add_argument("--model-dir", type=Path, default=Path("models/kokoro"))
    ap.add_argument("--out-dir", type=Path, default=Path("out"))
    args = ap.parse_args()
    if args.download_models:
        download_models(args.model_dir)
    if args.script:
        synthesize_scenes(args.script, args.voice, args.speed, args.model_dir, args.out_dir, fixed_speed=args.fixed_speed)
