"""Prompts for Welcome to Grass Valley episode summaries and titles."""

from __future__ import annotations

import re

PODCAST_NAME = "Welcome to Grass Valley"
HOSTS = ["Maxx", "Lindsay"]
HOSTS_TEXT = "Maxx and Lindsay"

# Chunking thresholds for the clean-and-summarize flow.
AI_CHUNK_CHAR_LIMIT = 24_000
SUMMARY_CONTEXT_LIMIT = 60_000

BASE_AI_RULES = (
    f"You are processing {PODCAST_NAME}. "
    f"The current hosts are {HOSTS_TEXT}. "
    "Spell Maxx with two x letters. Spell Lindsay exactly as Lindsay. "
    "The summary must be exactly one paragraph, no title, no bullets, no line breaks, "
    "60 to 110 words, factual and engaging, suitable for both Spotify and YouTube, "
    "and must not discuss intro music or opening housekeeping."
)


# Legacy single-shot summary prompt (still used if you want to call it directly).
SUMMARY_SYSTEM = BASE_AI_RULES + " Output only the paragraph itself, with no preamble or closing remark."

SUMMARY_USER_TEMPLATE = (
    "Based on this transcript, write a 60 to 110 word episode synopsis as one paragraph.\n\n"
    "Transcript:\n{transcript}"
)

TITLE_SYSTEM = (
    f"You are a podcast filename generator for \"{PODCAST_NAME}\" "
    f"hosted by {HOSTS_TEXT}. "
    "Create a concise, descriptive filename suffix based on the transcript. "
    "Format: \"Guest Name on Topic\" or \"Guest Name - Brief Description\". "
    "Examples: \"Matt Collins on Local MMA Training\", "
    "\"Julia Tracey - Historical Fiction Writing\". "
    "Rules: maximum 50 characters, focus on guest name and main topic, "
    "no special characters except hyphens and spaces, "
    "be specific but concise. "
    "Spell host names exactly as \"Maxx\" and \"Lindsay\". "
    "Output only the suffix text with no quotes or extra commentary."
)

TITLE_USER_TEMPLATE = (
    "Based on this transcript excerpt, create a filename suffix "
    "in the format \"Guest Name on Topic\":\n\n{transcript}"
)


def full_json_prompt(transcript: str) -> str:
    """Single-pass prompt: model returns JSON with cleanedTranscript + summary."""
    return (
        f"{BASE_AI_RULES}\n\n"
        "Return only valid JSON with this shape:\n"
        '{"cleanedTranscript":"...","summary":"...","notes":"optional short notes"}\n\n'
        "Clean the transcript enough for human review. Preserve the conversation "
        "content and do not invent speaker names or topics. Then write the platform "
        "summary.\n\n"
        f"Transcript:\n{transcript}"
    )


def chunk_clean_prompt(chunk: str, index: int, total: int) -> str:
    """Per-chunk cleaning prompt used when the transcript is long."""
    return (
        f"{BASE_AI_RULES}\n\n"
        f"Clean transcript chunk {index} of {total}. Preserve all conversation "
        "content. Fix obvious transcription errors, punctuation, casing, paragraph "
        "breaks, and the host spellings Maxx and Lindsay. Do not summarize this "
        "chunk. Return only the cleaned transcript text for this chunk.\n\n"
        f"Transcript chunk:\n{chunk}"
    )


def summary_prompt(transcript: str) -> str:
    """Final summary prompt, run over the joined cleaned transcript."""
    return (
        f"{BASE_AI_RULES}\n\n"
        "Write the final Spotify/YouTube summary from this cleaned transcript. "
        "Return only the summary paragraph.\n\n"
        f"Cleaned transcript:\n{transcript}"
    )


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


def truncate_transcript(text: str, max_chars: int = 10000) -> str:
    """Legacy alias for trim_middle with a tighter default."""
    return trim_middle(text, max_chars)
