"""Audio / video / AI pipeline for podcast episodes.

For each episode WAV:
  1. Stage the source file into the episode folder.
  2. Concatenate intro.wav + episode (optional).
  3. Encode an MP4 (static logo + audio) for YouTube — NVENC when available.
  4. Save the concatenated WAV for Spotify.
  5. Make a tiny 16 kHz mono MP3 for fast transcription.
  6. Transcribe locally on the GPU with faster-whisper (subprocess in .venv).
  7. Clean the transcript + write a one-paragraph summary with each enabled AI
     backend (Claude CLI, plus Codex if it is installed) in parallel.
  8. Generate a filename-safe title from the primary backend.
  9. Rename final media to "<Podcast> #NN - <Title>.{mp4,wav}" and write metadata.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Optional

import prompts
from config import Config

ProgressCallback = Callable[[str, str, dict], None]  # (step, status, detail)

ROOT = Path(__file__).resolve().parent
ASSETS = ROOT / "assets"
LOGS = ROOT / "logs"
VENV_PYTHON = ROOT / ".venv" / "bin" / "python"


# ---- external tool discovery ----

def pick_ffmpeg() -> tuple[str, bool]:
    """Return (ffmpeg_path, has_nvenc). Prefer an ffmpeg that exposes NVENC."""
    candidates = ["/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg", shutil.which("ffmpeg")]
    seen: set[str] = set()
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
    fallback = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"
    return fallback, False


FFMPEG, HAS_NVENC = pick_ffmpeg()


def pick_ffprobe() -> str:
    base = Path(FFMPEG).parent / "ffprobe"
    if base.exists():
        return str(base)
    return shutil.which("ffprobe") or "/usr/bin/ffprobe"


FFPROBE = pick_ffprobe()


def transcriber_python() -> str:
    """Python that has faster-whisper installed (the pinned venv)."""
    if VENV_PYTHON.exists():
        return str(VENV_PYTHON)
    return sys.executable


def has_codex() -> bool:
    return shutil.which("codex") is not None


def has_claude() -> bool:
    return shutil.which("claude") is not None


# ---- settings & episode state ----

@dataclass
class Settings:
    include_intro: bool = True
    encoder: str = "auto"            # "auto" | "nvenc" | "cpu"
    quality: str = "balanced"        # "fastest" | "balanced" | "high"
    resolution: str = "1080"         # "720" | "1080" | "2160"
    whisper_model: str = "large-v3"
    run_claude: bool = True
    run_codex: bool = False
    primary_summarizer: str = "claude"
    episode_number: str = ""


@dataclass
class Episode:
    source_path: Path
    slug: str
    settings: Settings
    cfg: Config
    folder: Path = field(init=False)
    progress: ProgressCallback = field(default=lambda *a, **k: None)
    procs: list[subprocess.Popen] = field(default_factory=list)
    artifacts: list[dict] = field(default_factory=list)
    cancelled: bool = False

    def __post_init__(self) -> None:
        self.folder = self.cfg.output_root_path() / self.slug
        self.folder.mkdir(parents=True, exist_ok=True)

    @property
    def log_path(self) -> Path:
        return self.folder / "run.log"

    def log(self, msg: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{stamp}] {msg}\n")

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


# ---- helpers ----

def slugify(name: str) -> str:
    base = Path(name).stem
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", base).strip("-")
    return f"{time.strftime('%Y-%m-%d')}-{base}"[:120]


def extract_episode_number(name: str) -> str:
    m = re.search(r"#(\d+)", name)
    if m:
        return m.group(1)
    m = re.search(r"\b(\d{1,3})\b", Path(name).stem)
    return m.group(1) if m else "XX"


def _run(cmd: list[str], episode: Episode, capture: bool = False, timeout: Optional[float] = None) -> subprocess.CompletedProcess:
    """Run a subprocess in its own group so cancel() can SIGTERM the whole tree."""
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
        proc.communicate()
        raise RuntimeError(f"Timed out: {' '.join(cmd[:3])}")
    if proc.returncode != 0:
        raise RuntimeError(err.strip() or f"exit {proc.returncode}: {cmd[0]}")
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def _run_with_progress(cmd: list[str], ep: Episode, step_key: str, duration_s: Optional[float]) -> None:
    """Run ffmpeg with -progress pipe:1 and emit live percent."""
    if ep.cancelled:
        raise RuntimeError("cancelled")
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True, text=True, bufsize=1,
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


# ---- media steps ----

def stage_file(ep: Episode) -> Path:
    dest = ep.folder / "source.wav"
    try:
        if dest.exists() and dest.samefile(ep.source_path):
            return dest
    except Exception:
        pass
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
        "-map", "[out]", "-ar", "44100", "-ac", "2", "-c:a", "pcm_s16le",
        "-loglevel", "error", str(out),
    ]
    _run(cmd, ep)
    ep.record_artifact("concat", out)
    ep.step("concat", "done", size_mb=round(out.stat().st_size / 1024 / 1024, 2))
    return out


def _nvenc_preset(quality: str) -> tuple[str, int]:
    return {"fastest": ("p1", 28), "balanced": ("p5", 23), "high": ("p7", 19)}.get(quality, ("p5", 23))


def _cpu_preset(quality: str) -> tuple[str, int]:
    return {"fastest": ("veryfast", 26), "balanced": ("medium", 20), "high": ("slow", 18)}.get(quality, ("medium", 20))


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
            "-i", str(logo), "-i", str(concat_wav), "-vf", vf,
            "-c:v", "h264_nvenc", "-preset", preset, "-rc", "constqp", "-qp", str(qp), "-bf", "0",
            "-c:a", "aac", "-b:a", "192k", "-shortest", "-movflags", "+faststart",
            *progress_args, "-loglevel", "error", str(out),
        ]
    else:
        preset, crf = _cpu_preset(ep.settings.quality)
        ep.step("mp4", "running", encoder="libx264", preset=preset, crf=crf, resolution=f"{w}x{h}")
        cmd = [
            FFMPEG, "-y", "-loop", "1",
            "-i", str(logo), "-i", str(concat_wav), "-vf", vf,
            "-c:v", "libx264", "-preset", preset, "-crf", str(crf), "-r", "30",
            "-c:a", "aac", "-b:a", "192k", "-shortest", "-movflags", "+faststart",
            *progress_args, "-loglevel", "error", str(out),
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
        target = max(16, min(target, 48))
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
    """Transcribe via the pinned venv's faster-whisper subprocess.

    No initial prompt is passed: with VAD + beam search, faster-whisper tends to
    regurgitate a hinted prompt over music/silence. Host-name spelling is fixed
    downstream in the AI cleanup pass instead.
    """
    out = ep.folder / "transcript.txt"
    ep.step("transcribe", "running", model=ep.settings.whisper_model, device="auto")
    cmd = [
        transcriber_python(), str(ROOT / "transcribe.py"),
        str(tiny_mp3), str(out),
        "--model", ep.settings.whisper_model,
        "--device", "auto",
        "--language", "en",
    ]
    if ep.cancelled:
        raise RuntimeError("cancelled")
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=True, text=True, bufsize=1,
    )
    ep.track(proc)
    device_used = "auto"
    err_msg = ""
    assert proc.stdout is not None
    for line in proc.stdout:
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            evt = json.loads(line)
        except Exception:
            continue
        kind = evt.get("event")
        if kind == "load":
            device_used = evt.get("device", "auto")
            ep.step("transcribe", "running", device=device_used, model=evt.get("model"))
        elif kind == "fallback":
            device_used = evt.get("to", "cpu")
            ep.step("transcribe", "running", fallback=evt.get("to"), reason=evt.get("reason", "")[:120])
        elif kind == "progress":
            ep.progress("transcribe", "running", {"percent": evt.get("percent", 0), "device": device_used})
        elif kind == "error":
            err_msg = evt.get("message", "transcription error")
        elif kind == "done":
            device_used = evt.get("device", device_used)
    stderr = proc.stderr.read() if proc.stderr else ""
    proc.wait()
    if proc.returncode != 0 or not out.exists() or out.stat().st_size == 0:
        raise RuntimeError(err_msg or (stderr or "").strip()[-400:] or "transcription failed")
    ep.record_artifact("transcript", out, backend="faster-whisper")
    ep.step("transcribe", "done", chars=out.stat().st_size, device=device_used)
    return out


# ---- AI summaries ----

def _tracked_communicate(ep: Episode, cmd: list[str], stdin_text: Optional[str], timeout: float, label: str) -> tuple[str, str]:
    if ep.cancelled:
        raise RuntimeError(f"{label}: cancelled")
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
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
            ep, ["codex", "exec", "--skip-git-repo-check", "-o", last_file, prompt],
            None, timeout, "codex",
        )
        return Path(last_file).read_text(encoding="utf-8").strip()
    finally:
        try:
            os.unlink(last_file)
        except Exception:
            pass


def _invoke_backend(ep: Episode, backend: str, prompt: str) -> str:
    if backend == "codex":
        return _invoke_codex(ep, prompt)
    return _invoke_claude(ep, prompt)


def _parse_model_json(raw: str) -> dict:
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
    return {"cleaned_transcript": stripped, "summary": ""}


def _chunk_text(text: str, max_chars: int) -> list[str]:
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
    cfg = ep.cfg
    if len(transcript) <= prompts.AI_CHUNK_CHAR_LIMIT:
        raw = _invoke_backend(ep, backend, prompts.full_json_prompt(cfg, transcript))
        parsed = _parse_model_json(raw)
        cleaned = parsed["cleaned_transcript"].strip() or transcript
        summary = prompts.sanitize_paragraph(parsed["summary"])
        if not summary:
            summary_raw = _invoke_backend(
                ep, backend,
                prompts.summary_prompt(cfg, prompts.trim_middle(cleaned, prompts.SUMMARY_CONTEXT_LIMIT)),
            )
            summary = prompts.sanitize_paragraph(summary_raw)
        return {"cleaned_transcript": cleaned, "summary": summary}

    chunks = _chunk_text(transcript, prompts.AI_CHUNK_CHAR_LIMIT)
    cleaned_parts: list[str] = []
    for i, chunk in enumerate(chunks, 1):
        ep.progress(f"summary_{backend}", "running", {"chunk": i, "of": len(chunks)})
        raw = _invoke_backend(ep, backend, prompts.chunk_clean_prompt(cfg, chunk, i, len(chunks)))
        cleaned_parts.append(prompts.strip_code_fence(raw).strip())
    cleaned = "\n\n".join(part for part in cleaned_parts if part)
    summary_input = prompts.trim_middle(cleaned, prompts.SUMMARY_CONTEXT_LIMIT)
    summary_raw = _invoke_backend(ep, backend, prompts.summary_prompt(cfg, summary_input))
    return {"cleaned_transcript": cleaned, "summary": prompts.sanitize_paragraph(summary_raw)}


def enabled_backends(settings: Settings) -> list[str]:
    jobs = []
    if settings.run_claude:
        jobs.append("claude")
    if settings.run_codex:
        jobs.append("codex")
    return jobs


def summarize_all(ep: Episode, transcript_path: Path) -> dict[str, dict]:
    transcript = transcript_path.read_text(encoding="utf-8")
    results: dict[str, dict] = {}
    names = enabled_backends(ep.settings)
    if not names:
        ep.step("summarize", "skipped")
        return results

    ep.step("summarize", "running", models=names)
    jobs: list[tuple[str, Callable]] = [
        (name, (lambda n=name: _run_backend(ep, n, transcript))) for name in names
    ]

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
                results[name] = {
                    "text": summary,
                    "seconds": round(elapsed, 1),
                    "words": len(summary.split()),
                    "transcript_chars": len(cleaned),
                }
                (ep.folder / f"summary_{name}.txt").write_text(summary + "\n", encoding="utf-8")
                ep.record_artifact("summary", ep.folder / f"summary_{name}.txt", backend=name)
                if cleaned.strip():
                    cp = ep.folder / f"transcript_{name}.txt"
                    cp.write_text(cleaned.rstrip() + "\n", encoding="utf-8")
                    ep.record_artifact("transcript_cleaned", cp, backend=name)
                ep.step(f"summary_{name}", "done", words=results[name]["words"])
            except Exception as e:
                results[name] = {"error": str(e)}
                ep.step(f"summary_{name}", "failed", error=str(e)[:200])

    lines = [f"# Summaries for {ep.slug}", ""]
    for name, info in results.items():
        lines.append(f"## {name}")
        if "error" in info:
            lines.append(f"_failed: {info['error']}_")
        else:
            meta = f"{info['words']} words · {info['seconds']}s"
            if info.get("transcript_chars"):
                meta += f" · cleaned transcript {info['transcript_chars']} chars"
            lines += [f"_{meta}_", "", info["text"]]
        lines.append("")
    (ep.folder / "summaries_compare.md").write_text("\n".join(lines), encoding="utf-8")
    ep.record_artifact("compare", ep.folder / "summaries_compare.md")
    return results


# ---- title & finalize ----

_REFUSAL_PREFIXES = (
    "i ", "i'm ", "i am ", "i'll ", "sorry", "unfortunately",
    "i cannot", "i can't", "i need", "i don't", "as an ai",
    "here is", "here's", "the transcript", "this transcript",
)


def _looks_like_refusal(text: str) -> bool:
    if not text:
        return True
    lower = text.lower()
    if lower.startswith(_REFUSAL_PREFIXES):
        return True
    if len(text.split()) > 14:
        return True
    if text.endswith("."):
        return True
    return False


def generate_title(ep: Episode, transcript_path: Path, summaries: dict) -> str:
    cfg = ep.cfg
    transcript = transcript_path.read_text(encoding="utf-8")
    truncated = prompts.truncate_transcript(transcript, max_chars=8000)
    user_prompt = prompts.title_user(truncated)
    system = prompts.title_system(cfg)

    primary = ep.settings.primary_summarizer
    if not summaries.get(primary) or "error" in (summaries.get(primary) or {}):
        # Primary failed or wasn't run — fall back to any backend that succeeded.
        for name, info in summaries.items():
            if "error" not in info:
                primary = name
                break

    try:
        if primary == "claude":
            cmd = ["claude", "-p", "--permission-mode", "bypassPermissions",
                   "--append-system-prompt", system]
            out, _ = _tracked_communicate(ep, cmd, user_prompt, 180, "claude-title")
            title = out.strip()
        elif primary == "codex":
            import tempfile
            full = system + "\n\n" + user_prompt
            with tempfile.NamedTemporaryFile(mode="r", delete=False, suffix=".txt") as tf:
                last_file = tf.name
            try:
                _tracked_communicate(
                    ep, ["codex", "exec", "--skip-git-repo-check", "-o", last_file, full],
                    None, 180, "codex-title",
                )
                title = Path(last_file).read_text(encoding="utf-8").strip()
            finally:
                try:
                    os.unlink(last_file)
                except Exception:
                    pass
        else:
            raise RuntimeError("no summarizer available for the title")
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


def finalize(ep: Episode, mp4: Optional[Path], wav: Optional[Path], title: str) -> dict:
    number = ep.settings.episode_number.strip() or extract_episode_number(ep.source_path.name)
    final_base = f"{ep.cfg.podcast_name} #{number} - {title}"
    final_base = re.sub(r"[\\/:*?\"<>|]", "-", final_base)
    result: dict = {"folder": str(ep.folder), "episode_number": number, "title": title}

    if mp4 and mp4.exists():
        final_mp4 = ep.folder / f"{final_base}.mp4"
        if final_mp4.exists():
            final_mp4.unlink()
        mp4.rename(final_mp4)
        for e in ep.artifacts:
            if e["path"] == str(mp4):
                e["path"] = str(final_mp4)
        result["mp4"] = str(final_mp4)
    if wav and wav.exists():
        final_wav = ep.folder / f"{final_base}.wav"
        if final_wav.exists():
            final_wav.unlink()
        wav.rename(final_wav)
        for e in ep.artifacts:
            if e["path"] == str(wav):
                e["path"] = str(final_wav)
        result["wav"] = str(final_wav)

    ep.step("finalize", "done", base=final_base)
    return result


def run_pipeline(ep: Episode) -> dict:
    started_at = time.strftime("%Y-%m-%dT%H:%M:%S%z") or time.strftime("%Y-%m-%dT%H:%M:%S")
    ep.log(f"run starting: source={ep.source_path} settings={ep.settings} cfg={ep.cfg.to_dict()}")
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
        primary_info = summaries.get(primary) or next(
            (v for v in summaries.values() if "error" not in v), {}
        )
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
        "podcast": ep.cfg.podcast_name,
        "hosts": ep.cfg.hosts,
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
    (ep.folder / "run-metadata.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
