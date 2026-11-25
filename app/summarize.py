"""Short summary, key points, and tags for a video.

Uses Claude when an API key is set (Settings page or ANTHROPIC_API_KEY). Without
one there is no summary (the YouTube description is kept separately) and the
tags come from YouTube's own tags.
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


class SummaryError(RuntimeError):
    """Claude couldn't write a summary; the message says why in plain words."""


def summarize(video: dict, transcript: str, strict: bool = False) -> dict:
    """Return {summary, key_points, tags, source}.

    While collecting a video, a failed summary falls back to none so the video is
    still saved. With strict=True (you asked for a summary) failures raise.
    """
    if strict and not enabled():
        raise SummaryError("Add an Anthropic API key in Settings (and turn summaries on) first.")
    if strict and not transcript.strip():
        raise SummaryError("This video has no transcript to summarize.")
    if enabled() and transcript.strip():
        try:
            return _claude(video, transcript)
        except Exception as exc:
            log.warning("Claude summary failed for %s: %s", video["id"], exc)
            if strict:
                raise SummaryError(_explain(exc)) from exc
    return _plain(video)


def _explain(exc: Exception) -> str:
    import anthropic

    if isinstance(exc, anthropic.AuthenticationError):
        return "The Anthropic API key was rejected. Check it in Settings."
    if isinstance(exc, anthropic.PermissionDeniedError):
        return "The API key isn't allowed to use this model. Try another model in Settings."
    if isinstance(exc, anthropic.RateLimitError):
        return "Anthropic's rate limit was hit; retry in a minute."
    if isinstance(exc, anthropic.APIStatusError) and exc.status_code == 400 and "credit" in str(exc).lower():
        return "The Anthropic account is out of credit."
    if isinstance(exc, anthropic.APIConnectionError):
        return "Couldn't reach Anthropic's API (network problem)."
    return f"Claude couldn't summarize it: {exc}"[:400]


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
    return {
        "summary": None,
        "key_points": [],
        "tags": _clean_tags((video.get("youtube_tags") or [])[:8]),
        "source": None,
    }


# Rough prices in US dollars per million tokens (input, output), for the estimate
# shown before summarizing many videos at once.
PRICES = {
    "claude-opus-5-5": (4.00, 20.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
}


def estimate(words: int, videos: int, model: str) -> dict:
    """Approximate tokens and cost to summarize `videos` transcripts totalling `words` words."""
    tokens_in = int(words * 1.35) + videos * 400      # transcript + prompt and metadata
    tokens_out = videos * 2500                         # thinking + summary, generously
    price_in, price_out = PRICES.get(model, PRICES["claude-opus-5-5"])
    return {
        "tokens": tokens_in + tokens_out,
        "dollars": tokens_in / 1e6 * price_in + tokens_out / 1e6 * price_out,
    }


def _clean_tags(tags: list[str]) -> list[str]:
    seen: list[str] = []
    for tag in tags:
        tag = re.sub(r"\s+", " ", str(tag)).strip().lower()
        if tag and tag not in seen:
            seen.append(tag)
    return seen
