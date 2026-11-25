"""Whisper fallback for videos with no captions (faster-whisper, CPU)."""

import logging
import tempfile
import threading
from pathlib import Path

import yt_dlp

from . import config

log = logging.getLogger(__name__)
_model = None
_lock = threading.Lock()


def available() -> bool:
    if not config.WHISPER_ENABLED:
        return False
    try:
        import faster_whisper  # noqa: F401
    except ImportError:
        return False
    return True


def _get_model():
    global _model
    with _lock:
        if _model is None:
            from faster_whisper import WhisperModel

            log.info("loading whisper model %s", config.WHISPER_MODEL)
            config.MODELS_DIR.mkdir(parents=True, exist_ok=True)
            _model = WhisperModel(
                config.WHISPER_MODEL,
                device="cpu",
                compute_type="int8",
                download_root=str(config.MODELS_DIR),
            )
        return _model


def transcribe(url: str) -> tuple[str, list[tuple[float, str]]]:
    """Download the audio and transcribe it. Returns (language, segments)."""
    with tempfile.TemporaryDirectory() as tmp:
        opts = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "noplaylist": True,
            "format": "bestaudio/best",
            "outtmpl": str(Path(tmp) / "audio.%(ext)s"),
        }
        if config.COOKIES_FILE.is_file():
            opts["cookiefile"] = str(config.COOKIES_FILE)
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])
        audio = next(Path(tmp).glob("audio.*"))
        segments, info = _get_model().transcribe(str(audio), vad_filter=True)
        return info.language, [(s.start, s.text.strip()) for s in segments]
