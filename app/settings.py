"""Settings you can change on the Settings page.

Each setting starts from its environment variable (see .env.example) or a
built-in default. A value saved on the Settings page is stored in the database
and wins over both. Values are read fresh on every use, so changes apply
without a restart.
"""

import os
from dataclasses import dataclass, field

from . import db


@dataclass(frozen=True)
class Setting:
    key: str
    group: str
    label: str
    kind: str                      # 'int' | 'float' | 'bool' | 'text' | 'choice' | 'secret'
    default: object
    help: str = ""
    env: str | None = None
    choices: tuple[tuple[str, str], ...] = field(default_factory=tuple)
    minimum: float | None = None
    maximum: float | None = None
    suffix: str = ""


BACK_MODES = (
    ("days", "Videos from the last N days"),
    ("count", "Their latest N videos"),
    ("since", "Everything since a date"),
    ("all", "Everything they've ever posted"),
    ("none", "Nothing old; only new uploads"),
)

SETTINGS: tuple[Setting, ...] = (
    # Following creators
    Setting("check_hours", "Following creators", "Check for new uploads every", "float", 6,
            "How often each followed creator is checked.", env="SUBSCRIPTION_CHECK_HOURS",
            minimum=0.25, maximum=168, suffix="hours"),
    Setting("default_back_mode", "Following creators", "When you follow someone, also collect", "choice",
            "days", "How far back to go into their past videos. Each creator can be changed later.",
            choices=BACK_MODES),
    Setting("default_back_days", "Following creators", "N days", "int", 365,
            "Used when the choice above is 'the last N days'.", minimum=1, maximum=36500, suffix="days"),
    Setting("default_back_count", "Following creators", "N videos", "int", 50,
            "Used when the choice above is 'their latest N videos'.", minimum=1, maximum=10000, suffix="videos"),
    Setting("default_include_videos", "Following creators", "Collect regular videos", "bool", True),
    Setting("default_include_streams", "Following creators", "Collect past live streams", "bool", True),
    Setting("default_include_shorts", "Following creators", "Collect Shorts", "bool", False,
            "Shorts rarely carry much information."),

    # Queue
    Setting("queue_paused", "Queue", "Pause the queue", "bool", False,
            "Nothing new starts while paused. The video being processed finishes."),
    Setting("job_delay_seconds", "Queue", "Wait between videos from followed creators", "float", 3,
            "Keeps big back catalogs gentle on YouTube, which blocks clients that ask too fast. "
            "Links you add yourself don't wait.", env="JOB_DELAY_SECONDS", minimum=0, maximum=600, suffix="seconds"),
    Setting("max_playlist_items", "Queue", "Most videos to take from one playlist link", "int", 200,
            env="MAX_PLAYLIST_ITEMS", minimum=1, maximum=10000, suffix="videos"),

    # Captions
    Setting("caption_langs", "Captions", "Caption languages, in order of preference", "text", "en",
            "Comma separated language codes. 'en' also matches en-US, en-GB and so on.", env="CAPTION_LANGS"),
    Setting("whisper_enabled", "Captions", "Transcribe videos that have no captions (Whisper)", "bool", True,
            "Downloads the audio and transcribes it on this computer. Slow for long videos.",
            env="WHISPER_ENABLED"),
    Setting("whisper_model", "Captions", "Whisper model", "choice", "small",
            "Bigger is more accurate and much slower. A model downloads the first time it's used.",
            env="WHISPER_MODEL",
            choices=(("tiny", "tiny (fastest)"), ("base", "base"), ("small", "small (balanced)"),
                     ("medium", "medium"), ("large-v3", "large-v3 (best, slowest)"))),

    # Summaries
    Setting("summaries_enabled", "Summaries", "Write summaries, key points and tags with Claude", "bool", True,
            "Needs an Anthropic API key. Without one, the summary is the start of the YouTube description."),
    Setting("anthropic_api_key", "Summaries", "Anthropic API key", "secret", "",
            "Stored in this app's database on your Mac. Leave blank to keep the current key.",
            env="ANTHROPIC_API_KEY"),
    Setting("summary_model", "Summaries", "Claude model", "choice", "claude-opus-5-5",
            env="SUMMARY_MODEL",
            choices=(("claude-opus-5-5", "Claude Opus 5.5 (best)"), ("claude-sonnet-5-5", "Claude Sonnet 5.5"),
                     ("claude-haiku-5-5", "Claude Haiku 5.5 (cheapest)"))),
    Setting("summary_effort", "Summaries", "Effort", "choice", "low",
            "Higher effort thinks longer and costs more.", env="SUMMARY_EFFORT",
            choices=(("low", "low"), ("medium", "medium"), ("high", "high"))),
)

BY_KEY = {s.key: s for s in SETTINGS}


def _coerce(setting: Setting, raw):
    if raw is None:
        return setting.default
    if setting.kind == "bool":
        if isinstance(raw, bool):
            return raw
        return str(raw).strip().lower() in {"1", "true", "yes", "on"}
    if setting.kind == "int":
        value = int(float(raw))
    elif setting.kind == "float":
        value = float(raw)
    else:
        value = str(raw).strip()
        if setting.kind == "choice" and setting.choices and value not in {c for c, _ in setting.choices}:
            return setting.default
        return value
    if setting.minimum is not None:
        value = max(value, type(value)(setting.minimum))
    if setting.maximum is not None:
        value = min(value, type(value)(setting.maximum))
    return value


def env_default(setting: Setting):
    raw = os.environ.get(setting.env) if setting.env else None
    if raw is None or raw.strip() == "":
        return setting.default
    try:
        return _coerce(setting, raw)
    except ValueError:
        return setting.default


def get(key: str):
    setting = BY_KEY[key]
    with db.session() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if row is None:
        return env_default(setting)
    try:
        return _coerce(setting, row["value"])
    except ValueError:
        return env_default(setting)


def all_values() -> dict:
    with db.session() as conn:
        saved = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings")}
    values = {}
    for s in SETTINGS:
        try:
            values[s.key] = _coerce(s, saved[s.key]) if s.key in saved else env_default(s)
        except ValueError:
            values[s.key] = env_default(s)
    return values


def save(values: dict) -> None:
    """Save the given settings. A blank secret keeps the stored one."""
    with db.session() as conn:
        for key, raw in values.items():
            setting = BY_KEY.get(key)
            if setting is None:
                continue
            if setting.kind == "secret" and not str(raw or "").strip():
                continue
            value = _coerce(setting, raw)
            stored = ("1" if value else "0") if setting.kind == "bool" else str(value)
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, stored),
            )


def reset(key: str) -> None:
    with db.session() as conn:
        conn.execute("DELETE FROM settings WHERE key = ?", (key,))


def caption_langs() -> list[str]:
    return [part.strip() for part in get("caption_langs").split(",") if part.strip()] or ["en"]


def masked(secret: str) -> str:
    return f"…{secret[-4:]}" if secret else ""
