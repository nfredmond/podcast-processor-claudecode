"""Persistent configuration for the Grass Valley processor.

Everything here survives across runs and is editable from the GUI: the podcast
identity (name + host names that get baked into prompts), where finished
episodes are written.

Per-run choices (quality, resolution, which summarizers to run, etc.) are NOT
stored here — they live in pipeline.Settings and are chosen in the UI each time.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
DEFAULT_EPISODES = ROOT / "episodes"


@dataclass
class Config:
    podcast_name: str = "Welcome to Grass Valley"
    hosts: list[str] = field(default_factory=lambda: ["Maxx", "Lindsay"])
    output_root: str = ""  # empty => DEFAULT_EPISODES

    # --- derived helpers ---
    @property
    def hosts_text(self) -> str:
        names = [h.strip() for h in self.hosts if h.strip()]
        if not names:
            return "the hosts"
        if len(names) == 1:
            return names[0]
        if len(names) == 2:
            return f"{names[0]} and {names[1]}"
        return ", ".join(names[:-1]) + f", and {names[-1]}"

    def output_root_path(self) -> Path:
        if self.output_root.strip():
            return Path(self.output_root).expanduser().resolve()
        return DEFAULT_EPISODES

    def is_default_output(self) -> bool:
        return self.output_root_path().resolve() == DEFAULT_EPISODES.resolve()

    def to_dict(self) -> dict:
        return {
            "podcast_name": self.podcast_name,
            "hosts": self.hosts,
            "output_root": self.output_root,
        }


def load() -> Config:
    if CONFIG_PATH.exists():
        try:
            raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            hosts = raw.get("hosts")
            if isinstance(hosts, str):
                hosts = [h.strip() for h in hosts.split(",") if h.strip()]
            return Config(
                podcast_name=raw.get("podcast_name", "Welcome to Grass Valley"),
                hosts=hosts or ["Maxx", "Lindsay"],
                output_root=raw.get("output_root", "") or "",
            )
        except Exception:
            pass
    return Config()


def save(cfg: Config) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg.to_dict(), indent=2) + "\n", encoding="utf-8")
