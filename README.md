# MWN Multi-Channel Automated News Reels Studio (1080×1920 + Kokoro-ONNX)

Automatically transforms stories from `https://mwnwire.live/` into **distinct English 9:16 vertical news & explainer Reels** across active Facebook Fanpages, YouTube (`@mwnwire`, `@FoldedWorldv1`), Bluesky (`@mwnwire.live`), and Telegram (`@mwnwire`). See [`OPERATIONS_PLAYBOOK.md`](OPERATIONS_PLAYBOOK.md) and [`channels.json`](channels.json) for the full 13-page / 3-cluster matrix.

| Channel | Fanpage | Visual Theme | Writing Angle | Kokoro-ONNX Voice |
| :--- | :--- | :--- | :--- | :--- |
| `mwn` | Meridian World News | Dark Navy + White Cards + Crimson Highlighter | Analytical Global Correspondent | `bm_george` (British Male) |

## Quick Start (Windows / Linux)
```bash
pip install pillow kokoro-onnx soundfile numpy
python scripts/tts_kokoro.py --download-models
python scripts/tts_kokoro.py --script samples/mwn_sample.json --voice bm_george --out-dir out
python scripts/render_reel.py --channel mwn --script samples/mwn_sample.json --audio out/mwn_narration.wav --out out/mwn_reel.mp4
```
