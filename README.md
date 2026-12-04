# MWN 3-Channel Automated News Reels Studio (1080×1920 + Kokoro-ONNX)

Automatically transforms stories from `https://kenhcatai-jpg.github.io/` into **3 completely distinct English 9:16 vertical news explainer Reels** — one tailored for each Facebook Fanpage:

| Channel | Fanpage | Visual Theme | Writing Angle | Kokoro-ONNX Voice |
| :--- | :--- | :--- | :--- | :--- |
| `mwn` | Meridian World News | Dark Navy + White Cards + Crimson Highlighter | Analytical Global Correspondent | `bm_george` (British Male) |
| `aw` | The American Wire | Broadsheet Paper + Navy Cards + Gold Highlighter | Fast U.S. Market & Wallet Brief | `af_heart` (American Female) |
| `usfd` | US Frontline Dispatch | Tactical Charcoal + Olive Cards + Red/Orange Alerts | High-Urgency Readiness + `elesurvivor.com` CTA | `am_michael` (American Male) |

## Quick Start (Windows / Linux)
```bash
pip install pillow kokoro-onnx soundfile numpy
python scripts/tts_kokoro.py --download-models
python scripts/tts_kokoro.py --script samples/mwn_sample.json --voice bm_george --out-dir out
python scripts/render_reel.py --channel mwn --script samples/mwn_sample.json --audio out/mwn_narration.wav --out out/mwn_reel.mp4
```
