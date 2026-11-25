"""TOON endpoints: the catalog in Token-Oriented Object Notation, for LLMs.

TOON (https://toonformat.dev, spec 4.4) carries the same data as JSON in fewer
tokens; lists of videos come out as one header line plus one row per video.
Everything here is read-only.
"""

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from toon_format import encode

from . import captions, db

router = APIRouter(prefix="/toon", tags=["toon"])

MEDIA_TYPE = "text/toon; charset=utf-8"


def toon(data) -> Response:
    return Response(encode(data), media_type=MEDIA_TYPE)


def _row(video: dict) -> dict:
    """One flat row per video, so a list encodes as a TOON table."""
    row = {
        "id": video["id"],
        "title": video["title"],
        "channel": video["channel"] or "",
        "date": video["upload_date"] or "",
        "duration": library_duration(video["duration"]),
        "tags": "; ".join(video["tags"]),
        "summary": video["summary"] or "",
        # The opening of the YouTube description; the full text is on the video call.
        "description": _first(video["description"], 280),
    }
    if "snippet" in video:
        # Matched words in **bold**, as in Markdown.
        row["match"] = (video["snippet"] or "").replace(db.MATCH_START, "**").replace(db.MATCH_END, "**")
    return row


def _first(text: str | None, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rsplit(" ", 1)[0] + "…"


def library_duration(seconds: int | None) -> str:
    return captions.timestamp(seconds) if seconds else ""


@router.get("")
def index(request: Request):
    """What an LLM can call here, and how."""
    base = str(request.base_url).rstrip("/")
    with db.session() as conn:
        total = conn.execute("SELECT count(*) FROM videos").fetchone()[0]
    return toon({
        "about": "Catalog of saved YouTube videos with their transcripts. All responses are TOON.",
        "videos_in_catalog": total,
        "endpoints": [
            {"call": f"GET {base}/toon/videos", "params": "limit, offset", "returns": "all videos, newest first"},
            {"call": f"GET {base}/toon/search", "params": "q (required), tag, limit",
             "returns": "videos matching words in title, summary, tags or transcript, best first, with the matching transcript passage"},
            {"call": f"GET {base}/toon/tags", "params": "", "returns": "every tag with its video count"},
            {"call": f"GET {base}/toon/videos/{{id}}", "params": "transcript=false to leave it out",
             "returns": "one video: details, summary, key points, notes and the timestamped transcript"},
        ],
    })


@router.get("/videos")
def videos(tag: str = "", limit: int = 100, offset: int = 0):
    with db.session() as conn:
        rows = db.list_videos(conn, tag=tag)
    page = rows[max(offset, 0): max(offset, 0) + max(min(limit, 1000), 1)]
    return toon({"total": len(rows), "offset": offset, "videos": [_row(v) for v in page]})


@router.get("/search")
def search(q: str, tag: str = "", limit: int = 20):
    if not q.strip():
        raise HTTPException(422, "q must not be empty")
    with db.session() as conn:
        rows = db.list_videos(conn, q=q, tag=tag)
    return toon({"query": q, "total": len(rows), "videos": [_row(v) for v in rows[: max(min(limit, 200), 1)]]})


@router.get("/tags")
def tags():
    with db.session() as conn:
        return toon({"tags": [{"tag": t, "videos": n} for t, n in db.all_tags(conn)]})


@router.get("/videos/{video_id}")
def video(video_id: str, transcript: bool = True):
    with db.session() as conn:
        v = db.get_video(conn, video_id)
    if not v:
        raise HTTPException(404, "Video not in the catalog")
    data = {
        "id": v["id"],
        "title": v["title"],
        "channel": v["channel"] or "",
        "url": v["url"],
        "date": v["upload_date"] or "",
        "duration": library_duration(v["duration"]),
        "tags": v["tags"],
        "summary": v["summary"] or "",
        "summary_by": {"claude": "AI", "manual": "you"}.get(v["summary_source"], "none"),
        "key_points": v["key_points"],
        "description": v["description"] or "",
        "notes": v["notes"],
        "captions": v["caption_source"] or "none",
        "words": v["word_count"],
    }
    if transcript:
        # One string per paragraph, each starting with its [mm:ss] timestamp.
        data["transcript"] = [p for p in (v["transcript"] or "").split("\n\n") if p]
    return toon(data)
