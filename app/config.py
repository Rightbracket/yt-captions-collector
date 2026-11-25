"""Settings, all read from environment variables (see .env.example)."""

import os
from pathlib import Path


def _bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _list(name: str, default: str) -> list[str]:
    raw = os.environ.get(name, default)
    return [part.strip() for part in raw.split(",") if part.strip()]


DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
DB_PATH = DATA_DIR / "catalog.db"
TRANSCRIPTS_DIR = DATA_DIR / "transcripts"
MODELS_DIR = DATA_DIR / "models"
COOKIES_FILE = DATA_DIR / "cookies.txt"

# Caption languages to prefer, in order. "en" also matches "en-US", "en-GB", ...
CAPTION_LANGS = _list("CAPTION_LANGS", "en")

# Playlists and channel pages are expanded into one job per video, up to this many.
MAX_PLAYLIST_ITEMS = int(os.environ.get("MAX_PLAYLIST_ITEMS", "200"))

# Whisper is used only when a video has no usable captions.
WHISPER_ENABLED = _bool("WHISPER_ENABLED", True)
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "small")

# Summaries and tags come from Claude when an API key is set; otherwise a plain
# extract from the video description is used.
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()
SUMMARY_MODEL = os.environ.get("SUMMARY_MODEL", "claude-opus-5-5")
SUMMARY_EFFORT = os.environ.get("SUMMARY_EFFORT", "low")

# How often each followed channel is checked for new uploads.
SUBSCRIPTION_CHECK_HOURS = float(os.environ.get("SUBSCRIPTION_CHECK_HOURS", "6"))

# Pause between videos collected from subscriptions, to stay gentle with YouTube
# while a large back catalog is being collected.
JOB_DELAY_SECONDS = float(os.environ.get("JOB_DELAY_SECONDS", "3"))
