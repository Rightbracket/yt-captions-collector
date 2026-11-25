"""Choose a caption track and turn it into readable, timestamped paragraphs."""

import html
import json
import re

Segment = tuple[float, str]  # (start time in seconds, text)

# --- choosing a track -------------------------------------------------------


def _matches(key: str, lang: str) -> bool:
    key, lang = key.lower(), lang.lower()
    return key == lang or key.startswith(lang + "-")


def pick_track(info: dict, prefs: list[str]) -> tuple[str, str, list[dict]] | None:
    """Return (source, language, formats) for the best caption track, or None.

    Order: your languages written by a person, then your languages auto-generated
    from the video's own speech, then the video's own language (by a person, then
    auto), and last an auto-translation into your language.
    """
    manual = {k: v for k, v in (info.get("subtitles") or {}).items() if k != "live_chat" and v}
    auto = {k: v for k, v in (info.get("automatic_captions") or {}).items() if v}
    spoken = (info.get("language") or "").lower()

    for lang in prefs:
        for key, formats in manual.items():
            if _matches(key, lang):
                return "manual", key, formats

    for lang in prefs:
        if f"{lang}-orig" in auto:
            return "auto", lang, auto[f"{lang}-orig"]
        if spoken and _matches(spoken, lang):
            for key, formats in auto.items():
                if _matches(key, lang):
                    return "auto", key, formats

    if spoken:
        for key, formats in manual.items():
            if _matches(key, spoken):
                return "manual", key, formats
    if manual:
        key = next(iter(manual))
        return "manual", key, manual[key]

    for key, formats in auto.items():
        if key.endswith("-orig"):
            return "auto", key.removesuffix("-orig"), formats

    for lang in prefs:
        for key, formats in auto.items():
            if _matches(key, lang):
                return "auto-translated", key, formats
    return None


def pick_format(formats: list[dict]) -> dict | None:
    by_ext = {f.get("ext"): f for f in formats if f.get("url")}
    for ext in ("json3", "vtt", "srv1", "ttml"):
        if ext in by_ext:
            return by_ext[ext]
    return None


# --- parsing ----------------------------------------------------------------


def parse_json3(raw: str) -> list[Segment]:
    data = json.loads(raw)
    segments: list[Segment] = []
    for event in data.get("events", []):
        segs = event.get("segs")
        if not segs:
            continue
        text = "".join(s.get("utf8", "") for s in segs).replace("\n", " ").strip()
        if text:
            segments.append((event.get("tStartMs", 0) / 1000.0, text))
    return segments


_TS = re.compile(r"(?:(\d+):)?(\d{2}):(\d{2})[.,](\d{3})\s+-->")
_TAG = re.compile(r"<[^>]+>")


def _seconds(match: re.Match) -> float:
    h, m, s, ms = match.groups()
    return int(h or 0) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0


def parse_vtt(raw: str) -> list[Segment]:
    """Parse WebVTT, dropping the rolling repeats that auto-captions contain."""
    segments: list[Segment] = []
    recent: list[str] = []
    for block in re.split(r"\n\s*\n", raw.replace("\r\n", "\n")):
        lines = block.strip().split("\n")
        for i, line in enumerate(lines):
            match = _TS.match(line)
            if not match:
                continue
            start = _seconds(match)
            for text_line in lines[i + 1:]:
                text = html.unescape(_TAG.sub("", text_line)).strip()
                if not text or text in recent:
                    continue
                segments.append((start, text))
                recent = (recent + [text])[-3:]
            break
    return segments


def parse(raw: str, ext: str) -> list[Segment]:
    if ext == "json3":
        return parse_json3(raw)
    return parse_vtt(raw)


# --- formatting -------------------------------------------------------------


def timestamp(seconds: float) -> str:
    seconds = int(seconds)
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def paragraphs(segments: list[Segment], target: float = 45.0, limit: float = 90.0) -> str:
    """Group segments into paragraphs of roughly `target` seconds, each with a timestamp.

    A paragraph closes after `target` seconds at the end of a sentence or a pause,
    and always after `limit` seconds.
    """
    out: list[str] = []
    current: list[str] = []
    start = 0.0
    prev_start = 0.0
    for seg_start, text in segments:
        text = re.sub(r"\s+", " ", text).strip()
        if not text:
            continue
        if current:
            elapsed = seg_start - start
            sentence_end = current[-1].endswith((".", "?", "!", "]", ")"))
            pause = seg_start - prev_start > 3.0
            if elapsed >= limit or (elapsed >= target and (sentence_end or pause)):
                out.append(f"[{timestamp(start)}] " + " ".join(current))
                current = []
        if not current:
            start = seg_start
        current.append(text)
        prev_start = seg_start
    if current:
        out.append(f"[{timestamp(start)}] " + " ".join(current))
    return "\n\n".join(out)


def strip_timestamps(transcript: str) -> str:
    return re.sub(r"^\[[\d:]+\] ", "", transcript, flags=re.MULTILINE)
