"""TOON endpoints: the catalog in Token-Oriented Object Notation, for LLMs.

TOON (https://toonformat.dev, spec 4.4) carries the same data as JSON in fewer
tokens; lists of videos come out as one header line plus one row per video.
Everything here is read-only.
"""

from datetime import date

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


SORT_HELP = "newest | oldest (by YouTube upload date), added (when collected), title, longest"


@router.get("")
def index(request: Request):
    """What an LLM can call here, and how."""
    base = str(request.base_url).rstrip("/")
    with db.session() as conn:
        total = conn.execute("SELECT count(*) FROM videos").fetchone()[0]
    filters = "creator (name, @handle or channel id), tag, since and until (YYYY-MM-DD upload dates)"
    return toon({
        "about": "Catalog of saved YouTube videos with their transcripts. All responses are TOON.",
        "videos_in_catalog": total,
        "endpoints": [
            {"call": f"GET {base}/toon/videos", "params": f"{filters}, sort ({SORT_HELP}; default newest), limit, offset",
             "returns": "videos with summaries, without transcripts"},
            {"call": f"GET {base}/toon/search", "params": f"q (required), {filters}, sort (default best match), limit",
             "returns": "videos matching words in title, summary, tags or transcript, with the matching transcript passage"},
            {"call": f"GET {base}/toon/creators", "params": "",
             "returns": "every creator in the catalog: video count, newest and oldest upload, whether followed"},
            {"call": f"GET {base}/toon/tags", "params": "", "returns": "every tag with its video count"},
            {"call": f"GET {base}/toon/videos/{{id}}", "params": "transcript=false to leave it out",
             "returns": "one video: details, summary, key points, description, notes and the timestamped transcript"},
        ],
        "tips": [
            "Latest from one creator: /toon/videos?creator=NAME&limit=5",
            "What was said recently about a topic: /toon/search?q=WORDS&since=YYYY-MM-DD&sort=newest",
        ],
    })


def _creator_id(creator: str) -> str:
    """Resolve a creator given by name, @handle or channel id. Unknown or ambiguous: 404 with the options."""
    wanted = creator.strip().lower().lstrip("@")
    if not wanted:
        return ""
    with db.session() as conn:
        everyone = db.creators(conn)
    exact = [c for c in everyone if wanted in (c["id"].lower(), (c["name"] or "").lower(),
                                               (c["handle"] or "").lower().lstrip("@"))]
    matches = exact or [c for c in everyone if wanted in (c["name"] or "").lower()]
    if len(matches) == 1:
        return matches[0]["id"]
    names = ", ".join(c["name"] for c in (matches or everyone))
    problem = f"'{creator}' matches several creators" if matches else f"No creator called '{creator}'"
    raise HTTPException(404, f"{problem}. Creators: {names}")


def _date(value: str, name: str) -> str:
    if not value:
        return ""
    try:
        return date.fromisoformat(value.strip()).isoformat()
    except ValueError:
        raise HTTPException(422, f"{name} must be a date like 2026-11-01")


def _sort(value: str) -> str:
    if value and value not in db.SORTS:
        raise HTTPException(422, f"sort must be one of: {', '.join(db.SORTS)}")
    return value


@router.get("/videos")
def videos(creator: str = "", tag: str = "", since: str = "", until: str = "", sort: str = "newest",
           limit: int = 100, offset: int = 0):
    with db.session() as conn:
        rows = db.list_videos(conn, tag=tag, channel_id=_creator_id(creator), sort=_sort(sort) or "newest",
                              since=_date(since, "since"), until=_date(until, "until"))
    page = rows[max(offset, 0): max(offset, 0) + max(min(limit, 1000), 1)]
    return toon({"total": len(rows), "offset": offset, "videos": [_row(v) for v in page]})


@router.get("/search")
def search(q: str, creator: str = "", tag: str = "", since: str = "", until: str = "", sort: str = "",
           limit: int = 20):
    if not q.strip():
        raise HTTPException(422, "q must not be empty")
    with db.session() as conn:
        rows = db.list_videos(conn, q=q, tag=tag, channel_id=_creator_id(creator), sort=_sort(sort),
                              since=_date(since, "since"), until=_date(until, "until"))
    return toon({"query": q, "total": len(rows), "videos": [_row(v) for v in rows[: max(min(limit, 200), 1)]]})


@router.get("/creators")
def creators():
    with db.session() as conn:
        rows = db.creators(conn)
    return toon({"creators": [
        {"name": c["name"], "handle": c["handle"] or "", "id": c["id"], "videos": c["n"],
         "newest": c["latest"] or "", "oldest": c["earliest"] or "", "followed": c["followed"]}
        for c in sorted(rows, key=lambda c: -c["n"])
    ]})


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
