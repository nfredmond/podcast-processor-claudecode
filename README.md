# Episode Studio 🎙️

A local, GPU-accelerated processor for your podcast episodes. Drop a raw WAV,
click **Process**, and get everything you need to publish:

- **MP4 for YouTube** — your logo held full-frame over the whole episode (NVENC on your GPU)
- **WAV for Spotify** — intro + episode, ready to upload
- **Transcript** — transcribed locally on your GPU with faster-whisper (no cloud, no API keys)
- **Summaries** — a Spotify/YouTube-ready synopsis written by Claude (and Codex too, if you ever install it), shown side-by-side so you can pick the best
- **Auto title + filenames** — `Welcome to Grass Valley #NN - Guest on Topic.mp4`

Everything runs on your machine. Nothing is uploaded anywhere.

---

## Quick start

```bash
cd grass-valley-processor
./run.sh
```

The first run builds a small Python environment and downloads the transcription
model (a few hundred MB, once). After that it starts instantly and opens your
browser at <http://127.0.0.1:8190>.

Then: **drop a `.wav` → pick settings → Process.** Watch progress live.

Want a menu/desktop icon? Run `./install-desktop-shortcut.sh` once.

---

## What each run produces

Output lands in `episodes/<date>-<slug>/` (change the folder in the app):

| File | For |
|------|-----|
| `Welcome to Grass Valley #NN - <Title>.mp4` | YouTube |
| `Welcome to Grass Valley #NN - <Title>.wav` | Spotify |
| `transcript.txt` | raw transcript |
| `transcript_claude.txt` | AI-cleaned transcript (host spellings fixed) |
| `summary_claude.txt` | one-paragraph synopsis per AI |
| `summaries_compare.md` | all summaries side-by-side with word counts + timings |
| `run-metadata.json`, `run.log` | what was run, with what settings |

Use the **Copy** button under any summary, or **Copy primary summary** for the
one your chosen primary AI wrote.

---

## Settings

- **Video quality** — Fastest / Balanced / High. **Resolution** — 720p / 1080p / 4K.
- **Encoder** — Auto prefers your GPU (NVENC) and falls back to CPU automatically.
- **Transcription model** — `large-v3` is the most accurate and fits your 16 GB GPU.
  Drop to `medium`/`small` for a quick pass.
- **Summarizers** — Claude writes the summary. If a `codex` CLI is ever installed
  it appears as a second option and the two run in parallel; the **Primary** one
  writes the episode title and the "copy primary summary" button.
- **Include intro** — prepends `assets/intro.wav`. Replace it any time from the UI.
- **Episode number** — auto-detected from `#NN` in the filename; override for a single file.

### Batch

Drop several WAVs at once. They process one at a time so FFmpeg and the GPU
don't fight over memory. Each file takes its own `#NN` from its filename.

---

## Identity & folders (editable, no code)

Open **Show identity & output folder** in the app to change:

- **Podcast name** — used in filenames and every AI prompt.
- **Hosts** — comma-separated; spellings get pinned into the AI cleanup so
  names come out right (e.g. `Maxx, Lindsay`).
- **Output folder** — where finished episodes are written.

These persist in `config.json`.

---

## Requirements

Detected automatically; health badges at the top show what's live.

| Tool | Purpose | If missing |
|------|---------|-----------|
| `ffmpeg` (with NVENC) | video/audio | `sudo apt install ffmpeg` |
| `uv` | builds the transcription env | <https://docs.astral.sh/uv/> |
| NVIDIA GPU + driver | GPU transcription & encode | falls back to CPU |
| `claude` CLI | summaries + episode title | summaries are skipped |
| `codex` CLI | optional third summarizer | hidden when absent |

Transcription runs in `.venv` (Python 3.12 + faster-whisper) so it never
conflicts with your system Python. It uses CUDA when available and quietly falls
back to CPU otherwise.

---

## Troubleshooting

- **whisper badge red** → the `.venv` didn't build; re-run `./run.sh` and watch for errors (needs `uv`).
- **Slow transcription / "CPU"** in the log → CUDA wasn't found; check `nvidia-smi`. It still completes on CPU, just slower.
- **Change the port** → `GVP_PORT=9000 ./run.sh`.
- **A summarizer is slow the first time** → run `claude -p "hi"` once to cache auth.

---

## How it fits together

```
run.sh ──> app.py (local web server + GUI)
              │
              ├─ pipeline.py   concat · MP4 (NVENC) · WAV · tiny MP3 · title · finalize
              ├─ transcribe.py faster-whisper on CUDA (own .venv, isolated CUDA libs)
              ├─ prompts.py    cleanup / summary / title prompts (built from your identity)
              └─ config.py     podcast name · hosts · output folder
```

Built as a clean successor to the old PowerShell processor and the two earlier
rebuilds — same workflow, adapted to run entirely locally on this machine.
