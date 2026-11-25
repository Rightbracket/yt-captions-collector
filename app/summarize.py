"""Short summary, key points, and tags for a video.

Uses Claude when ANTHROPIC_API_KEY is set. Without a key, the summary is the
opening of the video description and the tags come from YouTube's own tags.
"""

import json
import logging
import re

from . import settings

log = logging.getLogger(__name__)

SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "key_points": {"type": "array", "items": {"type": "string"}},
        "tags": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary", "key_points", "tags"],
    "additionalProperties": False,
}

SYSTEM = (
    "You catalog YouTube videos for someone who saves them for the useful information "
    "they contain. Given a video's metadata and transcript, write:\n"
    "- summary: 2 to 4 plain sentences on what the video covers and what a viewer learns.\n"
    "- key_points: 3 to 10 concrete, self-contained takeaways (facts, steps, numbers, "
    "recommendations) that are worth keeping even without watching the video. Skip "
    "sponsor reads and calls to subscribe.\n"
    "- tags: 3 to 8 short lowercase topic tags (one or two words each) useful for "
    "finding this video later."
)


def enabled() -> bool:
    return bool(settings.get("summaries_enabled") and settings.get("anthropic_api_key"))


def summarize(video: dict, transcript: str) -> dict:
    """Return {summary, key_points, tags, source}."""
    if enabled() and transcript.strip():
        try:
            return _claude(video, transcript)
        except Exception as exc:  # fall back rather than fail the whole job
            log.warning("Claude summary failed for %s: %s", video["id"], exc)
    return _plain(video)


def _claude(video: dict, transcript: str) -> dict:
    import anthropic

    client = anthropic.Anthropic(api_key=settings.get("anthropic_api_key"))
    prompt = (
        f"Title: {video['title']}\n"
        f"Channel: {video.get('channel') or 'unknown'}\n"
        f"YouTube tags: {', '.join(video.get('youtube_tags') or []) or 'none'}\n\n"
        f"Description:\n{video.get('description') or '(none)'}\n\n"
        f"Transcript:\n{transcript}"
    )
    response = client.beta.messages.create(
        model=settings.get("summary_model"),
        max_tokens=16000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        system=SYSTEM,
        output_config={
            "effort": settings.get("summary_effort"),
            "format": {"type": "json_schema", "schema": SCHEMA},
        },
        messages=[{"role": "user", "content": prompt}],
    )
    if response.stop_reason == "refusal":
        raise RuntimeError("Claude declined to summarize this video")
    if response.stop_reason == "max_tokens":
        raise RuntimeError("summary was cut off at max_tokens")
    text = "".join(b.text for b in response.content if b.type == "text")
    data = json.loads(text)
    return {
        "summary": data["summary"].strip(),
        "key_points": [p.strip() for p in data["key_points"] if p.strip()],
        "tags": _clean_tags(data["tags"]),
        "source": "claude",
    }


def _plain(video: dict) -> dict:
    description = video.get("description") or ""
    # First paragraph of the description, skipping lines that carry links (those
    # are usually sponsor, Patreon, or social lines), capped at ~3 sentences.
    first = ""
    for paragraph in re.split(r"\n\s*\n", description):
        lines = [ln.strip() for ln in paragraph.splitlines()]
        kept = [ln for ln in lines if ln and not re.search(r"https?://|www\.", ln)]
        if kept:
            first = " ".join(kept)
            break
    sentences = re.split(r"(?<=[.!?])\s+", first)
    summary = " ".join(sentences[:3]).strip()
    return {
        "summary": summary,
        "key_points": [],
        "tags": _clean_tags((video.get("youtube_tags") or [])[:8]),
        "source": "description",
    }


def _clean_tags(tags: list[str]) -> list[str]:
    seen: list[str] = []
    for tag in tags:
        tag = re.sub(r"\s+", " ", str(tag)).strip().lower()
        if tag and tag not in seen:
            seen.append(tag)
    return seen
