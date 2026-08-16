"""Prompt builders for episode transcript cleanup, summaries, and titles.

All prompts are built from the live Config (podcast name + host names) so the
show identity can change from the GUI without touching code. Host spellings are
pinned into every prompt because Whisper mis-hears proper nouns.
"""

from __future__ import annotations

import re

from config import Config

# Chunking thresholds for the clean-and-summarize flow.
AI_CHUNK_CHAR_LIMIT = 24_000
SUMMARY_CONTEXT_LIMIT = 60_000


def _spelling_rule(cfg: Config) -> str:
    names = [h.strip() for h in cfg.hosts if h.strip()]
    if not names:
        return ""
    quoted = ", ".join(f'"{n}"' for n in names)
    return f"The current hosts are {cfg.hosts_text}. Spell the host names exactly as {quoted}. "


def base_rules(cfg: Config) -> str:
    return (
        f"You are processing the podcast \"{cfg.podcast_name}\". "
        + _spelling_rule(cfg)
        + "The summary must be exactly one paragraph, no title, no bullets, no line breaks, "
        "60 to 110 words, factual and engaging, suitable for both Spotify and YouTube, "
        "and must not discuss the intro music or opening housekeeping."
    )


def full_json_prompt(cfg: Config, transcript: str) -> str:
    """Single-pass prompt: model returns JSON with cleanedTranscript + summary."""
    return (
        f"{base_rules(cfg)}\n\n"
        "Return only valid JSON with this shape:\n"
        '{"cleanedTranscript":"...","summary":"...","notes":"optional short notes"}\n\n'
        "Clean the transcript enough for human review: fix obvious transcription errors, "
        "punctuation, casing, and paragraph breaks, and correct the host name spellings. "
        "Preserve the conversation content and do not invent speaker names or topics. "
        "Then write the platform summary.\n\n"
        f"Transcript:\n{transcript}"
    )


def chunk_clean_prompt(cfg: Config, chunk: str, index: int, total: int) -> str:
    """Per-chunk cleaning prompt used when the transcript is long."""
    return (
        f"{base_rules(cfg)}\n\n"
        f"Clean transcript chunk {index} of {total}. Preserve all conversation "
        "content. Fix obvious transcription errors, punctuation, casing, paragraph "
        "breaks, and the host name spellings. Do not summarize this chunk. Return "
        "only the cleaned transcript text for this chunk.\n\n"
        f"Transcript chunk:\n{chunk}"
    )


def summary_prompt(cfg: Config, transcript: str) -> str:
    """Final summary prompt, run over the joined cleaned transcript."""
    return (
        f"{base_rules(cfg)}\n\n"
        "Write the final Spotify/YouTube summary from this cleaned transcript. "
        "Return only the summary paragraph.\n\n"
        f"Cleaned transcript:\n{transcript}"
    )


def title_system(cfg: Config) -> str:
    return (
        f"You are a podcast filename generator for \"{cfg.podcast_name}\" "
        f"hosted by {cfg.hosts_text}. "
        "Create a concise, descriptive filename suffix based on the transcript. "
        "Format: \"Guest Name on Topic\" or \"Guest Name - Brief Description\". "
        "Examples: \"Matt Collins on Local MMA Training\", "
        "\"Julia Tracey - Historical Fiction Writing\". "
        "Rules: maximum 50 characters, focus on guest name and main topic, "
        "no special characters except hyphens and spaces, be specific but concise. "
        + _spelling_rule(cfg)
        + "Output only the suffix text with no quotes or extra commentary."
    )


def title_user(transcript: str) -> str:
    return (
        "Based on this transcript excerpt, create a filename suffix "
        "in the format \"Guest Name on Topic\":\n\n"
        f"{transcript}"
    )


# ---- text utilities ----

def strip_code_fence(text: str) -> str:
    text = re.sub(r"^```(?:json|text)?\s*", "", text, flags=re.I)
    text = re.sub(r"\s*```$", "", text)
    return text.strip()


def sanitize_paragraph(text: str) -> str:
    """Flatten model output to a single clean paragraph."""
    text = strip_code_fence(text)
    text = re.sub(r"^summary\s*:\s*", "", text, flags=re.I)
    text = re.sub(r"^\s*[-*]\s+", "", text, flags=re.M)
    text = re.sub(r"\s*\n+\s*", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip().strip('"').strip("'")


def trim_middle(text: str, max_chars: int) -> str:
    """Trim a long transcript to first half + last half for summary context."""
    if len(text) <= max_chars:
        return text
    keep = (max_chars - 80) // 2
    return (
        text[:keep]
        + "\n\n[... middle transcript omitted for summary context ...]\n\n"
        + text[-keep:]
    )


def truncate_transcript(text: str, max_chars: int = 8000) -> str:
    return trim_middle(text, max_chars)
