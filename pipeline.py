"""Audio/video/AI pipeline for Welcome to Grass Valley episodes."""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Optional

import prompts

ProgressCallback = Callable[[str, str, dict], None]  # (step, status, detail)

ROOT = Path(__file__).resolve().parent
ASSETS = ROOT / "assets"
DEFAULT_EPISODES = ROOT / "episodes"
LOGS = ROOT / "logs"
CONFIG_PATH = ROOT / "config.json"


def _load_config() -> dict:
    if CONFIG_PATH.exists():
        try:
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def _save_config(cfg: dict) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def _initial_episodes() -> Path:
    cfg = _load_config()
    custom = cfg.get("output_root")
    if custom:
        try:
            return Path(custom).expanduser().resolve()
        except Exception:
            pass
    return DEFAULT_EPISODES


EPISODES = _initial_episodes()


def get_output_root() -> Path:
    return EPISODES


def set_output_root(path: str | None) -> tuple[Path, bool]:
    """Update the output root and persist it. Empty/None restores the default.

    Returns (current_root, is_default).
    """
    global EPISODES
    cfg = _load_config()
    if path is None or str(path).strip() == "":
        EPISODES = DEFAULT_EPISODES
        cfg.pop("output_root", None)
        _save_config(cfg)
        EPISODES.mkdir(parents=True, exist_ok=True)
        return EPISODES, True
    p = Path(str(path)).expanduser().resolve()
    p.mkdir(parents=True, exist_ok=True)
    EPISODES = p
    cfg["output_root"] = str(p)
    _save_config(cfg)
    return EPISODES, EPISODES == DEFAULT_EPISODES


def pick_ffmpeg() -> tuple[str, bool]:
    """Return (ffmpeg_path, has_nvenc). Prefer apt ffmpeg when NVENC is available."""
    candidates = ["/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg", shutil.which("ffmpeg")]
    seen = set()
    for path in candidates:
        if not path or path in seen:
            continue
        seen.add(path)
        if not Path(path).exists():
            continue
        try:
            r = subprocess.run(
                [path, "-hide_banner", "-encoders"],
                capture_output=True, text=True, timeout=10,
            )
            if "h264_nvenc" in r.stdout:
                return path, True
        except Exception:
            continue
    # No NVENC found — fall back to whatever is on PATH.
    fallback = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"
    return fallback, False


FFMPEG, HAS_NVENC = pick_ffmpeg()


def pick_ffprobe() -> str:
    base = Path(FFMPEG).parent / "ffprobe"
    if base.exists():
        return str(base)
    return shutil.which("ffprobe") or "/usr/bin/ffprobe"


FFPROBE = pick_ffprobe()


@dataclass
class Settings:
    include_intro: bool = True
    encoder: str = "auto"  # "auto" | "nvenc" | "cpu"
    quality: str = "balanced"  # "fastest" | "balanced" | "high"
    resolution: str = "1080"  # "720" | "1080" | "2160"
    whisper_model: str = "large-v3"
    run_claude: bool = True
    run_codex: bool = True
    run_ollama: bool = True
    ollama_model: str = "qwen3-coder-emergency"
    primary_summarizer: str = "claude"
    episode_number: str = ""


@dataclass
class Episode:
    source_path: Path
    slug: str
    settings: Settings
    folder: Path = field(init=False)
    progress: ProgressCallback = field(default=lambda *a, **k: None)
    procs: list[subprocess.Popen] = field(default_factory=list)
    artifacts: list[dict] = field(default_factory=list)
    cancelled: bool = False

    def __post_init__(self) -> None:
        self.folder = EPISODES / self.slug
        self.folder.mkdir(parents=True, exist_ok=True)

    @property
    def log_path(self) -> Path:
        return self.folder / "run.log"

    def log(self, msg: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        line = f"[{stamp}] {msg}\n"
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(line)

    def step(self, step: str, status: str, **detail) -> None:
        self.log(f"{step}: {status} {detail if detail else ''}")
        self.progress(step, status, detail)

    def track(self, proc: subprocess.Popen) -> None:
        self.procs.append(proc)

    def record_artifact(self, kind: str, path: Path, backend: Optional[str] = None) -> None:
        entry: dict = {"kind": kind, "path": str(path)}
        if backend:
            entry["backend"] = backend
        self.artifacts.append(entry)

    def cancel(self) -> None:
        self.cancelled = True
        for p in self.procs:
            try:
                if p.poll() is None:
                    os.killpg(os.getpgid(p.pid), signal.SIGTERM)
            except Exception:
                pass


def slugify(name: str) -> str:
    base = Path(name).stem
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", base).strip("-")
    return f"{time.strftime('%Y-%m-%d')}-{base}"[:120]


def extract_episode_number(name: str) -> str:
    m = re.search(r"#(\d+)", name)
    return m.group(1) if m else "XX"


def _run(cmd: list[str], episode: Episode, capture: bool = False, timeout: Optional[float] = None) -> subprocess.CompletedProcess:
    """Run a subprocess in its own process group so cancel() can SIGTERM the whole tree."""
    if episode.cancelled:
        raise RuntimeError("cancelled")
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        start_new_session=True,
        text=True,
    )
    episode.track(proc)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:
            pass
        out, err = proc.communicate()
        raise RuntimeError(f"Timed out: {' '.join(cmd[:3])}")
    if proc.returncode != 0:
        raise RuntimeError(err.strip() or f"exit {proc.returncode}: {cmd[0]}")
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def _run_with_progress(cmd: list[str], ep: Episode, step_key: str, duration_s: Optional[float]) -> None:
    """Run ffmpeg with -progress pipe:1 and emit live percent via ep.progress.

    Logs only start/finish; percent updates skip the on-disk log to keep it readable.
    """
    if ep.cancelled:
        raise RuntimeError("cancelled")
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        text=True,
        bufsize=1,
    )
    ep.track(proc)
    last_percent = -1
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if "=" not in line:
                continue
            key, _, value = line.partition("=")
            if key in ("out_time_ms", "out_time_us") and duration_s:
                try:
                    current_s = int(value) / 1_000_000
                    percent = min(99, int(current_s / duration_s * 100))
                    if percent != last_percent:
                        last_percent = percent
                        ep.progress(step_key, "running", {"percent": percent})
                except Exception:
                    pass
            elif key == "progress" and value == "end":
                break
        err = proc.stderr.read() if proc.stderr else ""
        proc.wait()
        if proc.returncode != 0:
            raise RuntimeError((err or "").strip() or f"exit {proc.returncode}: {cmd[0]}")
    except Exception:
        if proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except Exception:
                pass
        raise


def probe_duration(path: Path) -> Optional[float]:
    try:
        r = subprocess.run(
            [FFPROBE, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, timeout=15,
        )
        if r.returncode == 0 and r.stdout.strip():
            return float(r.stdout.strip())
    except Exception:
        pass
    return None


# ---- Steps ----

def stage_file(ep: Episode) -> Path:
    dest = ep.folder / "source.wav"
    if dest.exists() and dest.samefile(ep.source_path):
        return dest
    if dest.exists():
        dest.unlink()
    shutil.copy2(ep.source_path, dest)
    ep.record_artifact("source", dest)
    ep.step("stage", "done", size_mb=round(dest.stat().st_size / 1024 / 1024, 2))
    return dest


def concat_audio(ep: Episode, source: Path) -> Path:
    out = ep.folder / "concat.wav"
    if not ep.settings.include_intro:
        if out.exists():
            out.unlink()
        shutil.copy2(source, out)
        ep.step("concat", "skipped-no-intro")
        return out
    intro = ASSETS / "intro.wav"
    if not intro.exists():
        raise RuntimeError(f"intro.wav missing at {intro}")
    ep.step("concat", "running")
    cmd = [
        FFMPEG, "-y", "-i", str(intro), "-i", str(source),
        "-filter_complex",
        "[0:a]aresample=44100[a0];[1:a]aresample=44100[a1];[a0][a1]concat=n=2:v=0:a=1[out]",
        "-map", "[out]",
        "-ar", "44100", "-ac", "2", "-c:a", "pcm_s16le",
        "-loglevel", "error", str(out),
    ]
    _run(cmd, ep)
    ep.record_artifact("concat", out)
    ep.step("concat", "done", size_mb=round(out.stat().st_size / 1024 / 1024, 2))
    return out


def _nvenc_preset(quality: str) -> tuple[str, int]:
    return {
        "fastest": ("p1", 28),
        "balanced": ("p5", 23),
        "high": ("p7", 19),
    }.get(quality, ("p5", 23))


def _cpu_preset(quality: str) -> tuple[str, int]:
    return {
        "fastest": ("veryfast", 26),
        "balanced": ("medium", 20),
        "high": ("slow", 18),
    }.get(quality, ("medium", 20))


def _resolution(res: str) -> tuple[int, int]:
    return {"720": (1280, 720), "1080": (1920, 1080), "2160": (3840, 2160)}.get(res, (1920, 1080))


def make_mp4(ep: Episode, concat_wav: Path) -> Path:
    out = ep.folder / "video.mp4"
    w, h = _resolution(ep.settings.resolution)
    vf = (
        f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
        f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,format=yuv420p"
    )
    logo = ASSETS / "logo.png"
    if not logo.exists():
        raise RuntimeError(f"logo.png missing at {logo}")

    duration_s = probe_duration(concat_wav)
    progress_args = ["-progress", "pipe:1", "-nostats"]

    use_nvenc = ep.settings.encoder == "nvenc" or (ep.settings.encoder == "auto" and HAS_NVENC)
    if use_nvenc:
        preset, qp = _nvenc_preset(ep.settings.quality)
        ep.step("mp4", "running", encoder="h264_nvenc", preset=preset, qp=qp, resolution=f"{w}x{h}")
        cmd = [
            FFMPEG, "-y", "-loop", "1", "-framerate", "30",
            "-i", str(logo), "-i", str(concat_wav),
            "-vf", vf,
            "-c:v", "h264_nvenc", "-preset", preset,
            "-rc", "constqp", "-qp", str(qp), "-bf", "0",
            "-c:a", "aac", "-b:a", "192k", "-shortest",
            "-movflags", "+faststart",
            *progress_args,
            "-loglevel", "error",
            str(out),
        ]
    else:
        preset, crf = _cpu_preset(ep.settings.quality)
        ep.step("mp4", "running", encoder="libx264", preset=preset, crf=crf, resolution=f"{w}x{h}")
        cmd = [
            FFMPEG, "-y", "-loop", "1",
            "-i", str(logo), "-i", str(concat_wav),
            "-vf", vf,
            "-c:v", "libx264", "-preset", preset, "-crf", str(crf),
            "-r", "30",
            "-c:a", "aac", "-b:a", "192k", "-shortest",
            "-movflags", "+faststart",
            *progress_args,
            "-loglevel", "error",
            str(out),
        ]
    _run_with_progress(cmd, ep, "mp4", duration_s)
    ep.record_artifact("mp4", out)
    ep.step("mp4", "done", size_mb=round(out.stat().st_size / 1024 / 1024, 2))
    return out


def make_wav(ep: Episode, concat_wav: Path) -> Path:
    out = ep.folder / "spotify.wav"
    if out.exists():
        out.unlink()
    shutil.copy2(concat_wav, out)
    ep.record_artifact("wav", out)
    ep.step("wav", "done", size_mb=round(out.stat().st_size / 1024 / 1024, 2))
    return out


def make_tiny_mp3(ep: Episode, concat_wav: Path) -> Path:
    out = ep.folder / "tiny.mp3"
    duration = probe_duration(concat_wav)
    if duration:
        max_bytes = 24 * 1024 * 1024
        target = int((max_bytes * 8) / duration / 1000)
        target = max(16, min(target, 32))
    else:
        target = 24
    ep.step("tiny_mp3", "running", bitrate_kbps=target)
    cmd = [
        FFMPEG, "-y", "-i", str(concat_wav), "-vn",
        "-ar", "16000", "-ac", "1", "-b:a", f"{target}k",
        "-loglevel", "error", str(out),
    ]
    _run(cmd, ep)
    ep.record_artifact("tiny_mp3", out)
    ep.step("tiny_mp3", "done", size_mb=round(out.stat().st_size / 1024 / 1024, 2))
    return out


def transcribe(ep: Episode, tiny_mp3: Path) -> Path:
    out = ep.folder / "transcript.txt"
    whisper = shutil.which("whisper") or "/home/narford/.local/bin/whisper"
    if not Path(whisper).exists():
        raise RuntimeError("whisper CLI not found")
    ep.step("transcribe", "running", model=ep.settings.whisper_model)
    cmd = [
        whisper, str(tiny_mp3),
        "--model", ep.settings.whisper_model,
        "--device", "cuda",
        "--language", "en",
        "--output_format", "txt",
        "--output_dir", str(ep.folder),
        "--verbose", "False",
        "--initial_prompt",
        "This is the podcast Welcome to Grass Valley. "
        "The current hosts are Maxx and Lindsay. "
        "Spell Maxx with two x letters and Lindsay with an a.",
    ]
    _run(cmd, ep, timeout=3600)
    produced = ep.folder / f"{tiny_mp3.stem}.txt"
    if produced.exists():
        shutil.move(str(produced), str(out))
    if not out.exists() or out.stat().st_size == 0:
        raise RuntimeError("transcription produced no text")
    ep.record_artifact("transcript", out, backend="whisper")
    ep.step("transcribe", "done", chars=out.stat().st_size)
    return out


def _tracked_communicate(ep: Episode, cmd: list[str], stdin_text: Optional[str], timeout: float, label: str) -> tuple[str, str]:
    """Popen + track so Episode.cancel() can SIGTERM mid-run."""
    if ep.cancelled:
        raise RuntimeError(f"{label}: cancelled")
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    ep.track(proc)
    try:
        out, err = proc.communicate(input=stdin_text, timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:
            pass
        proc.communicate()
        raise RuntimeError(f"{label}: timed out after {timeout}s")
    if proc.returncode != 0:
        raise RuntimeError(f"{label} failed: {(err or '').strip() or (out or '').strip()[-400:]}")
    return out, err


def _invoke_claude(ep: Episode, prompt: str, timeout: float = 600) -> str:
    cmd = ["claude", "-p", "--permission-mode", "bypassPermissions"]
    out, _ = _tracked_communicate(ep, cmd, prompt, timeout, "claude")
    return out.strip()


def _invoke_codex(ep: Episode, prompt: str, timeout: float = 600) -> str:
    import tempfile
    with tempfile.NamedTemporaryFile(mode="r", delete=False, suffix=".txt") as tf:
        last_file = tf.name
    try:
        _tracked_communicate(
            ep,
            ["codex", "exec", "--skip-git-repo-check", "-o", last_file, prompt],
            None, timeout, "codex",
        )
        return Path(last_file).read_text(encoding="utf-8").strip()
    finally:
        try:
            os.unlink(last_file)
        except Exception:
            pass


def _invoke_ollama(prompt: str, model: str, timeout: float = 600) -> str:
    import requests
    r = requests.post(
        "http://127.0.0.1:11434/api/generate",
        json={
            "model": model,
            "prompt": prompt,
            "stream": False,
            "options": {"temperature": 0.2, "num_ctx": 8192, "num_predict": 4096},
        },
        timeout=timeout,
    )
    r.raise_for_status()
    return (r.json().get("response") or "").strip()


def _invoke_backend(ep: Episode, backend: str, prompt: str) -> str:
    if backend == "claude":
        return _invoke_claude(ep, prompt)
    if backend == "codex":
        return _invoke_codex(ep, prompt)
    return _invoke_ollama(prompt, ep.settings.ollama_model)


def _parse_model_json(raw: str) -> dict:
    """Tolerant JSON extractor. Tries raw stripped, then the largest {...} run."""
    stripped = prompts.strip_code_fence(raw).strip()
    candidates = [stripped]
    m = re.search(r"\{[\s\S]*\}", stripped)
    if m:
        candidates.append(m.group(0))
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
            return {
                "cleaned_transcript": str(parsed.get("cleanedTranscript", "") or ""),
                "summary": str(parsed.get("summary", "") or ""),
            }
        except Exception:
            continue
    # Model didn't return JSON — treat the raw text as a cleaned transcript and
    # let the caller run a separate summary pass.
    return {"cleaned_transcript": stripped, "summary": ""}


def _chunk_text(text: str, max_chars: int) -> list[str]:
    """Split on paragraph boundaries; hard-cut paragraphs longer than max_chars."""
    if len(text) <= max_chars:
        return [text]
    paragraphs = re.split(r"\n{2,}", text)
    chunks: list[str] = []
    current = ""
    for p in paragraphs:
        candidate = f"{current}\n\n{p}" if current else p
        if len(candidate) <= max_chars:
            current = candidate
            continue
        if current:
            chunks.append(current)
            current = ""
        if len(p) <= max_chars:
            current = p
        else:
            for i in range(0, len(p), max_chars):
                chunks.append(p[i:i + max_chars])
    if current:
        chunks.append(current)
    return chunks


def _run_backend(ep: Episode, backend: str, transcript: str) -> dict:
    """Produce {cleaned_transcript, summary} for one backend.

    Short transcripts go through a single JSON pass. Long ones get chunked:
    each chunk is cleaned separately, the pieces are joined, and a final
    summary pass runs over the middle-trimmed cleaned transcript.
    """
    if len(transcript) <= prompts.AI_CHUNK_CHAR_LIMIT:
        raw = _invoke_backend(ep, backend, prompts.full_json_prompt(transcript))
        parsed = _parse_model_json(raw)
        cleaned = parsed["cleaned_transcript"].strip() or transcript
        summary = prompts.sanitize_paragraph(parsed["summary"])
        if not summary:
            # JSON didn't carry a summary — run a dedicated summary pass.
            summary_raw = _invoke_backend(
                ep, backend,
                prompts.summary_prompt(prompts.trim_middle(cleaned, prompts.SUMMARY_CONTEXT_LIMIT)),
            )
            summary = prompts.sanitize_paragraph(summary_raw)
        return {"cleaned_transcript": cleaned, "summary": summary}

    chunks = _chunk_text(transcript, prompts.AI_CHUNK_CHAR_LIMIT)
    cleaned_parts: list[str] = []
    for i, chunk in enumerate(chunks, 1):
        ep.progress(f"summary_{backend}", "running", {"chunk": i, "of": len(chunks)})
        raw = _invoke_backend(ep, backend, prompts.chunk_clean_prompt(chunk, i, len(chunks)))
        cleaned_parts.append(prompts.strip_code_fence(raw).strip())
    cleaned = "\n\n".join(part for part in cleaned_parts if part)
    summary_input = prompts.trim_middle(cleaned, prompts.SUMMARY_CONTEXT_LIMIT)
    summary_raw = _invoke_backend(ep, backend, prompts.summary_prompt(summary_input))
    return {
        "cleaned_transcript": cleaned,
        "summary": prompts.sanitize_paragraph(summary_raw),
    }


def summarize_all(ep: Episode, transcript_path: Path) -> dict[str, dict]:
    transcript = transcript_path.read_text(encoding="utf-8")
    results: dict[str, dict] = {}

    jobs: list[tuple[str, Callable]] = []
    if ep.settings.run_claude:
        jobs.append(("claude", lambda: _run_backend(ep, "claude", transcript)))
    if ep.settings.run_codex:
        jobs.append(("codex", lambda: _run_backend(ep, "codex", transcript)))
    if ep.settings.run_ollama:
        jobs.append(("ollama", lambda: _run_backend(ep, "ollama", transcript)))

    ep.step("summarize", "running", models=[j[0] for j in jobs])

    with ThreadPoolExecutor(max_workers=len(jobs) or 1) as pool:
        futures = {pool.submit(fn): name for name, fn in jobs}
        for fut in as_completed(futures):
            name = futures[fut]
            t0 = time.monotonic()
            try:
                data = fut.result()
                elapsed = time.monotonic() - t0
                cleaned = data["cleaned_transcript"]
                summary = data["summary"]
                word_count = len(summary.split())
                results[name] = {
                    "text": summary,
                    "seconds": round(elapsed, 1),
                    "words": word_count,
                    "transcript_chars": len(cleaned),
                }
                summary_path = ep.folder / f"summary_{name}.txt"
                summary_path.write_text(summary + "\n", encoding="utf-8")
                ep.record_artifact("summary", summary_path, backend=name)
                if cleaned.strip():
                    transcript_path_cleaned = ep.folder / f"transcript_{name}.txt"
                    transcript_path_cleaned.write_text(cleaned.rstrip() + "\n", encoding="utf-8")
                    ep.record_artifact("transcript_cleaned", transcript_path_cleaned, backend=name)
                ep.step(f"summary_{name}", "done", words=word_count)
            except Exception as e:
                results[name] = {"error": str(e)}
                ep.step(f"summary_{name}", "failed", error=str(e)[:200])

    # Comparison file
    lines = [f"# Summaries for {ep.slug}", ""]
    for name, info in results.items():
        lines.append(f"## {name}")
        if "error" in info:
            lines.append(f"_failed: {info['error']}_")
        else:
            meta = f"{info['words']} words · {info['seconds']}s"
            if info.get("transcript_chars"):
                meta += f" · cleaned transcript {info['transcript_chars']} chars"
            lines.append(f"_{meta}_")
            lines.append("")
            lines.append(info["text"])
        lines.append("")
    compare_path = ep.folder / "summaries_compare.md"
    compare_path.write_text("\n".join(lines), encoding="utf-8")
    ep.record_artifact("compare", compare_path)
    return results


def generate_title(ep: Episode, transcript_path: Path, summaries: dict) -> str:
    transcript = transcript_path.read_text(encoding="utf-8")
    truncated = prompts.truncate_transcript(transcript, max_chars=8000)
    user_prompt = prompts.TITLE_USER_TEMPLATE.format(transcript=truncated)

    primary = ep.settings.primary_summarizer
    try:
        if primary == "claude" and ep.settings.run_claude:
            cmd = [
                "claude", "-p",
                "--permission-mode", "bypassPermissions",
                "--append-system-prompt", prompts.TITLE_SYSTEM,
            ]
            out, _ = _tracked_communicate(ep, cmd, user_prompt, 180, "claude-title")
            title = out.strip()
        elif primary == "codex" and ep.settings.run_codex:
            import tempfile
            full = prompts.TITLE_SYSTEM + "\n\n" + user_prompt
            with tempfile.NamedTemporaryFile(mode="r", delete=False, suffix=".txt") as tf:
                last_file = tf.name
            try:
                _tracked_communicate(
                    ep,
                    ["codex", "exec", "--skip-git-repo-check", "-o", last_file, full],
                    None, 180, "codex-title",
                )
                title = Path(last_file).read_text(encoding="utf-8").strip()
            finally:
                try:
                    os.unlink(last_file)
                except Exception:
                    pass
        elif primary == "ollama" and ep.settings.run_ollama:
            import requests
            r = requests.post(
                "http://127.0.0.1:11434/api/generate",
                json={
                    "model": ep.settings.ollama_model,
                    "system": prompts.TITLE_SYSTEM,
                    "prompt": user_prompt,
                    "stream": False,
                    "options": {"temperature": 0.3, "num_predict": 60},
                },
                timeout=180,
            )
            r.raise_for_status()
            title = r.json().get("response", "").strip()
        else:
            raise RuntimeError(f"primary summarizer '{primary}' is not enabled")
    except Exception as e:
        ep.step("title", "failed", error=str(e)[:200])
        title = "Episode"
    title = title.strip().strip('"').strip("'")
    title = re.sub(r"[\\/:*?<>|]", "-", title)
    title = re.sub(r"\s+", " ", title)
    if _looks_like_refusal(title):
        title = "Episode"
    if len(title) > 80:
        title = title[:80].rstrip(" -")
    ep.step("title", "done", title=title)
    return title


_REFUSAL_PREFIXES = (
    "i ", "i'm ", "i am ", "i'll ", "sorry", "unfortunately",
    "i cannot", "i can't", "i need", "i don't", "as an ai",
    "here is", "here's", "the transcript", "this transcript",
)


def _looks_like_refusal(text: str) -> bool:
    """Reject refusal/explanation prose that slipped past the filename format."""
    if not text:
        return True
    lower = text.lower()
    if lower.startswith(_REFUSAL_PREFIXES):
        return True
    # Filenames should be short; a title with a period or colon is almost
    # certainly prose rather than the requested "Guest on Topic" format.
    if len(text.split()) > 14:
        return True
    if text.endswith("."):
        return True
    return False


def finalize(ep: Episode, mp4: Path, wav: Path, title: str) -> dict:
    number = ep.settings.episode_number.strip() or extract_episode_number(ep.source_path.name)
    final_base = f"Welcome to Grass Valley #{number} - {title}"
    final_base = re.sub(r"[\\/:*?\"<>|]", "-", final_base)
    final_mp4 = ep.folder / f"{final_base}.mp4"
    final_wav = ep.folder / f"{final_base}.wav"
    if final_mp4.exists():
        final_mp4.unlink()
    if final_wav.exists():
        final_wav.unlink()
    mp4.rename(final_mp4)
    wav.rename(final_wav)
    # Point the mp4/wav artifacts at their renamed paths.
    for entry in ep.artifacts:
        if entry["path"] == str(mp4):
            entry["path"] = str(final_mp4)
        elif entry["path"] == str(wav):
            entry["path"] = str(final_wav)
    ep.step("finalize", "done", mp4=str(final_mp4.name), wav=str(final_wav.name))
    return {
        "mp4": str(final_mp4),
        "wav": str(final_wav),
        "folder": str(ep.folder),
        "episode_number": number,
        "title": title,
    }


def run_pipeline(ep: Episode) -> dict:
    started_at = time.strftime("%Y-%m-%dT%H:%M:%S%z") or time.strftime("%Y-%m-%dT%H:%M:%S")
    ep.log(f"run starting: source={ep.source_path}  settings={ep.settings}")
    try:
        src = stage_file(ep)
        concat = concat_audio(ep, src)
        mp4 = make_mp4(ep, concat)
        wav = make_wav(ep, concat)
        tiny = make_tiny_mp3(ep, concat)
        transcript = transcribe(ep, tiny)
        summaries = summarize_all(ep, transcript)
        title = generate_title(ep, transcript, summaries)
        result = finalize(ep, mp4, wav, title)
        primary = ep.settings.primary_summarizer
        primary_info = summaries.get(primary) or next(iter(summaries.values()), {})
        result["primary_summary"] = primary_info.get("text", "")
        result["summaries"] = summaries
        result["transcript_path"] = str(transcript)
        _write_run_metadata(ep, started_at, status="ok", result=result)
        ep.step("done", "ok")
        return result
    except Exception as e:
        ep.step("error", "failed", error=str(e)[:400])
        try:
            _write_run_metadata(ep, started_at, status="failed", error=str(e)[:400])
        except Exception:
            pass
        raise


def _write_run_metadata(ep: Episode, started_at: str, status: str, result: Optional[dict] = None, error: Optional[str] = None) -> None:
    payload: dict = {
        "podcast": prompts.PODCAST_NAME,
        "hosts": prompts.HOSTS,
        "slug": ep.slug,
        "source_path": str(ep.source_path),
        "output_dir": str(ep.folder),
        "settings": asdict(ep.settings),
        "started_at": started_at,
        "completed_at": time.strftime("%Y-%m-%dT%H:%M:%S%z") or time.strftime("%Y-%m-%dT%H:%M:%S"),
        "status": status,
        "ffmpeg": FFMPEG,
        "nvenc_available": HAS_NVENC,
        "artifacts": list(ep.artifacts),
    }
    if result:
        payload["title"] = result.get("title")
        payload["episode_number"] = result.get("episode_number")
    if error:
        payload["error"] = error
    meta_path = ep.folder / "run-metadata.json"
    meta_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
