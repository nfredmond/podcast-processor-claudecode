# Welcome to Grass Valley — Episode Processor (Linux)

Local drop-in GUI for processing "Welcome to Grass Valley" podcast episodes
with Maxx and Lindsay. Linux Mint native replacement for the old PowerShell
scripts.

## What it does

For each episode you drop in:

1. Concatenate `intro.wav` + your raw episode WAV.
2. Build an MP4 (static logo + concat audio) for YouTube.
3. Save a concat WAV for Spotify.
4. Make a tiny 16 kHz mono MP3 for transcription.
5. Transcribe locally with Whisper on CUDA (RTX 4070 Ti SUPER).
6. Fan out three summarizers in parallel so you can compare them per episode:
   - Claude Code CLI
   - GPT Codex CLI
   - Local Ollama `qwen3-coder-emergency`
7. Generate a filename-safe title from your chosen **primary** summarizer.
8. Write all outputs to `episodes/<date>-<slug>/`.

## First-time setup

### One-time system prerequisites

```bash
# ffmpeg with NVENC (ships h264_nvenc on this machine via apt)
sudo apt install -y ffmpeg

# already installed on this machine, confirm with:
whisper --help >/dev/null && echo whisper ok
claude --version && codex --version && ollama list
```

The built-in `~/.local/bin/ffmpeg` is a static build without NVENC. The
pipeline auto-detects the apt ffmpeg at `/usr/bin/ffmpeg` and prefers it
when `h264_nvenc` is available.

### App setup

```bash
cd "/home/narford/code/podcast/Made by Claude/grass-valley-processor"
./run.sh
```

The first run creates `.venv/` and installs `requests`. It opens the GUI at
<http://127.0.0.1:8190>.

## Using the GUI

1. Drop a `.wav` episode into the drop zone (or click to select).
2. Check the settings panel:
   - **Quality**: Fastest / Balanced / High
   - **Encoder**: Auto (NVENC if available) / Force NVENC / CPU (libx264)
   - **Whisper model**: large-v3 is the default and fits in your 16 GB VRAM.
   - **Summaries**: toggle Claude / Codex / Ollama. All three on by default.
   - **Primary**: which summarizer writes the filename title and the "copy
     primary summary" clipboard button. Default is Claude.
3. Click **Process Episode**. Progress streams live.
4. Output folder: `episodes/<YYYY-MM-DD>-<slug>/`
   - `Welcome to Grass Valley #NN - <title>.mp4`
   - `Welcome to Grass Valley #NN - <title>.wav`
   - `transcript.txt`
   - `summary_claude.txt`, `summary_codex.txt`, `summary_ollama.txt`
   - `summaries_compare.md` (all three side-by-side with timings)
   - `run.log`

## Comparing summarizers

Open `summaries_compare.md` inside any episode folder. It shows each
summary with its word count and generation time so you can pick a winner
after a few episodes. When you settle, just uncheck the other two
checkboxes in the GUI to stop running them.

## Cancel / resume

The **Cancel** button kills the active ffmpeg or whisper subprocess tree.
Partial files stay on disk. Re-running the same episode starts over in
the same folder; completed outputs get overwritten.

## Host names in prompts

`prompts.py` pins host names as `Maxx` (two x's) and `Lindsay`. All three
CLIs get the same system prompt. Edit `prompts.py` if the lineup changes.

## Troubleshooting

- Badges at the top of the GUI show tool health. A red `nvenc` badge
  means the running ffmpeg lacks NVENC — install the apt ffmpeg.
- If Ollama is red, start it: `ollama serve &`. There is no systemd unit
  for Ollama on this machine.
- If Ollama returns `model requires more system memory`: the
  `qwen3-coder-emergency` model needs ~24 GiB resident. If ComfyUI or a
  large model is loaded (check `nvidia-smi` + `free -g`), unload it
  before running, or swap the model in the GUI for something lighter
  (edit `Settings.ollama_model` default in `app.py` — e.g. `qwen2.5:7b`).
- If Claude takes a long time, run `claude -p --bare "hello"` once in a
  terminal to confirm auth is cached. Same idea for `codex exec "hi"`.
- For a smoke run without waiting on transcription, drop a short WAV and
  set the Whisper model to `tiny`.

## Port

Default: `127.0.0.1:8190` (keeps 8189 free for your ComfyUI dashboard).
Override with `GVP_PORT=9000 ./run.sh`.
