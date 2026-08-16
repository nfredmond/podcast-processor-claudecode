"""Local GPU transcription for the Grass Valley processor.

Uses faster-whisper (CTranslate2) on CUDA when available, falling back to CPU.
Run as a subprocess from the pipeline so the heavy CUDA libraries live only in
the pinned .venv and never touch the ambient Python.

Usage:
    python transcribe.py <audio_path> <output_txt> [--model large-v3]
        [--language en] [--device auto] [--initial-prompt "..."]

Prints JSON progress lines to stdout, one per line:
    {"event": "load", "device": "cuda", "model": "large-v3"}
    {"event": "info", "duration": 3600.0, "language": "en"}
    {"event": "progress", "percent": 42}
    {"event": "done", "chars": 12345, "device": "cuda"}
    {"event": "error", "message": "..."}
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


def _prime_cuda_libs() -> None:
    """Make the pip-installed NVIDIA cuBLAS/cuDNN libraries loadable.

    CTranslate2 dlopen()s libcublas / libcudnn at runtime. The wheels ship them
    under site-packages/nvidia/*/lib but that dir is not on the loader path, so
    we add it. Re-exec once with the updated LD_LIBRARY_PATH because the dynamic
    loader reads it only at process start.
    """
    import site

    lib_dirs = []
    roots = list(site.getsitepackages())
    user_site = site.getusersitepackages()
    if isinstance(user_site, str):
        roots.append(user_site)
    for sp in roots:
        nvidia = Path(sp) / "nvidia"
        if nvidia.is_dir():
            for lib in nvidia.glob("*/lib"):
                lib_dirs.append(str(lib))
    if not lib_dirs:
        return
    current = os.environ.get("LD_LIBRARY_PATH", "")
    have = set(current.split(":")) if current else set()
    missing = [d for d in lib_dirs if d not in have]
    if not missing:
        return
    os.environ["LD_LIBRARY_PATH"] = ":".join(missing + ([current] if current else []))
    if os.environ.get("_GVP_CUDA_REEXEC") != "1":
        os.environ["_GVP_CUDA_REEXEC"] = "1"
        os.execv(sys.executable, [sys.executable] + sys.argv)


def emit(**payload) -> None:
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


def pick_device(requested: str):
    """Return (device, compute_type). 'auto' prefers CUDA, falls back to CPU."""
    if requested in ("cpu",):
        return "cpu", "int8"
    # Probe CUDA availability through CTranslate2.
    try:
        import ctranslate2

        if ctranslate2.get_cuda_device_count() > 0:
            return "cuda", "float16"
    except Exception:
        pass
    if requested == "cuda":
        # Explicit CUDA request but none available — surface it rather than
        # silently crawling on CPU for an hour.
        raise RuntimeError("CUDA requested but no CUDA device is available")
    return "cpu", "int8"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("audio")
    ap.add_argument("output")
    ap.add_argument("--model", default="large-v3")
    ap.add_argument("--language", default="en")
    ap.add_argument("--device", default="auto", choices=["auto", "cuda", "cpu"])
    ap.add_argument("--initial-prompt", default="")
    args = ap.parse_args()

    _prime_cuda_libs()

    from faster_whisper import WhisperModel

    try:
        device, compute_type = pick_device(args.device)
    except Exception as e:
        emit(event="error", message=str(e))
        return 2

    emit(event="load", device=device, model=args.model, compute_type=compute_type)
    try:
        model = WhisperModel(args.model, device=device, compute_type=compute_type)
    except Exception as e:
        # Common failure: CUDA libs missing or VRAM exhausted. Fall back to CPU
        # once so a run still completes rather than dying outright.
        if device == "cuda":
            emit(event="fallback", to="cpu", reason=str(e)[:200])
            device, compute_type = "cpu", "int8"
            model = WhisperModel(args.model, device=device, compute_type=compute_type)
        else:
            emit(event="error", message=str(e))
            return 2

    segments, info = model.transcribe(
        args.audio,
        language=args.language or None,
        vad_filter=True,
        beam_size=5,
        initial_prompt=args.initial_prompt or None,
    )
    total = float(getattr(info, "duration", 0) or 0)
    emit(event="info", duration=round(total, 2), language=getattr(info, "language", args.language))

    out = Path(args.output)
    last_percent = -1
    pieces: list[str] = []
    with out.open("w", encoding="utf-8") as fh:
        for seg in segments:
            text = seg.text.strip()
            if text:
                fh.write(text + "\n")
                pieces.append(text)
            if total > 0:
                percent = min(99, int(seg.end / total * 100))
                if percent != last_percent:
                    last_percent = percent
                    emit(event="progress", percent=percent)

    chars = sum(len(p) for p in pieces)
    if chars == 0:
        emit(event="error", message="transcription produced no text")
        return 3
    emit(event="done", chars=chars, device=device)
    return 0


if __name__ == "__main__":
    sys.exit(main())
