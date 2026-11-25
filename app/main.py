"""Web interface and small JSON API."""

import logging
import re
from urllib.parse import quote
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from . import captions, config, db, library, llm, subscriptions, summarize, transcribe, worker

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

HERE = Path(__file__).parent
URL_RE = re.compile(r"https?://\S+")
VIDEO_ID_RE = re.compile(r"(?:[?&]v=|youtu\.be/|/shorts/|/live/|/embed/)([\w-]{11})")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init()
    worker.start()
    subscriptions.start()
    yield


app = FastAPI(title="YT Captions Collector", lifespan=lifespan)
app.include_router(llm.router)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")
templates.env.filters["duration"] = library.duration_text


def _status() -> dict:
    return {
        "claude": summarize.enabled(),
        "whisper": transcribe.available(),
        "langs": ", ".join(config.CAPTION_LANGS),
    }


def _queue(text: str) -> int:
    urls = list(dict.fromkeys(URL_RE.findall(text)))
    with db.session() as conn:
        for url in urls:
            db.add_job(conn, url)
    worker.wake()
    return len(urls)


# --- pages ------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
def index(request: Request, q: str = "", tag: str = "", channel: str = "", added: int | None = None):
    with db.session() as conn:
        videos = db.list_videos(conn, q=q, tag=tag, channel_id=channel)
        jobs = db.recent_jobs(conn)
        queued = db.queued_count(conn)
        tags = db.all_tags(conn)
        total = conn.execute("SELECT count(*) FROM videos").fetchone()[0]
        channel_name = None
        if channel:
            row = conn.execute(
                "SELECT channel FROM videos WHERE channel_url = ? LIMIT 1", (db.channel_url(channel),)
            ).fetchone() or conn.execute(
                "SELECT name AS channel FROM subscriptions WHERE channel_id = ?", (channel,)
            ).fetchone()
            channel_name = row["channel"] if row else channel
    return templates.TemplateResponse(request, "index.html", {
        "videos": videos, "jobs": jobs, "tags": tags, "q": q, "tag": tag,
        "channel": channel, "channel_name": channel_name, "queued": queued,
        "total": total, "added": added, "status": _status(),
    })


@app.post("/add")
def add(urls: str = Form("")):
    count = _queue(urls)
    return RedirectResponse(f"/?added={count}", status_code=303)


@app.get("/add", response_class=HTMLResponse)
def add_page(request: Request, url: str = ""):
    """Target of the bookmarklet: a small popup that adds the link and shows its progress."""
    return templates.TemplateResponse(request, "add.html", {"url": url})


@app.get("/jobs", response_class=HTMLResponse)
def jobs_fragment(request: Request):
    with db.session() as conn:
        jobs = db.recent_jobs(conn)
        queued = db.queued_count(conn)
    return templates.TemplateResponse(request, "_jobs.html", {"jobs": jobs, "queued": queued})


# --- subscriptions ------------------------------------------------------------

@app.get("/subscriptions", response_class=HTMLResponse)
def subscriptions_page(request: Request, error: str = "", added: int | None = None):
    with db.session() as conn:
        subs = db.list_subscriptions(conn)
    return templates.TemplateResponse(request, "subscriptions.html", {
        "subs": subs, "error": error, "added": added, "hours": config.SUBSCRIPTION_CHECK_HOURS,
    })


@app.post("/subscriptions")
def subscriptions_add(link: str = Form(""), past: bool = Form(False), videos: bool = Form(False),
                      streams: bool = Form(False), shorts: bool = Form(False)):
    if not (videos or streams or shorts):
        return RedirectResponse("/subscriptions?error=" + quote("Pick at least one of videos, live streams or Shorts."), status_code=303)
    try:
        channel = subscriptions.resolve_channel(link)
    except subscriptions.ChannelNotFound as exc:
        return RedirectResponse("/subscriptions?error=" + quote(str(exc)), status_code=303)
    with db.session() as conn:
        sub_id = db.add_subscription(
            conn, channel["channel_id"], channel["name"], channel["handle"],
            include_videos=videos, include_streams=streams, include_shorts=shorts, backfill=past,
        )
    subscriptions.wake()
    return RedirectResponse(f"/subscriptions?added={sub_id}", status_code=303)


@app.post("/subscriptions/{sub_id}/{action}")
def subscriptions_action(sub_id: int, action: str):
    with db.session() as conn:
        if not db.get_subscription(conn, sub_id):
            raise HTTPException(404, "No such subscription")
        if action == "check":
            db.update_subscription(conn, sub_id, status="new", message="check requested")
        elif action == "pause":
            db.update_subscription(conn, sub_id, active=0)
        elif action == "resume":
            db.update_subscription(conn, sub_id, active=1)
        elif action == "delete":
            db.delete_subscription(conn, sub_id)
        else:
            raise HTTPException(404, "Unknown action")
    subscriptions.wake()
    return RedirectResponse("/subscriptions", status_code=303)


@app.post("/jobs/clear")
def jobs_clear():
    with db.session() as conn:
        db.clear_finished_jobs(conn)
    return RedirectResponse("/", status_code=303)


@app.post("/jobs/{job_id}/retry")
def job_retry(job_id: int):
    with db.session() as conn:
        db.set_job(conn, job_id, status="queued", message="retrying")
    worker.wake()
    return RedirectResponse("/", status_code=303)


def _video_or_404(conn, video_id: str) -> dict:
    video = db.get_video(conn, video_id)
    if not video:
        raise HTTPException(404, "Video not in the catalog")
    return video


@app.get("/video/{video_id}", response_class=HTMLResponse)
def video_page(request: Request, video_id: str):
    with db.session() as conn:
        video = _video_or_404(conn, video_id)
    return templates.TemplateResponse(request, "video.html", {"v": video})


@app.post("/video/{video_id}/edit")
def video_edit(video_id: str, tags: str = Form(""), summary: str = Form(""), notes: str = Form("")):
    with db.session() as conn:
        video = _video_or_404(conn, video_id)
        fields = {
            "tags": [t for t in dict.fromkeys(x.strip().lower() for x in tags.split(",")) if t],
            "notes": notes.strip(),
        }
        if summary.strip() != (video["summary"] or "").strip():
            fields.update(summary=summary.strip(), summary_source="manual")
        db.update_video(conn, video_id, **fields)
        library.write(conn, video_id)
    return RedirectResponse(f"/video/{video_id}", status_code=303)


@app.post("/video/{video_id}/reprocess")
def video_reprocess(video_id: str):
    with db.session() as conn:
        video = _video_or_404(conn, video_id)
        db.add_job(conn, video["url"])
    worker.wake()
    return RedirectResponse("/", status_code=303)


@app.post("/video/{video_id}/delete")
def video_delete(video_id: str):
    with db.session() as conn:
        video = _video_or_404(conn, video_id)
        if video["transcript_path"]:
            library.remove_file(video["transcript_path"])
        db.delete_video(conn, video_id)
        library.write_catalog(conn)
    return RedirectResponse("/", status_code=303)


@app.get("/video/{video_id}/transcript.txt")
def video_text(video_id: str, download: bool = False):
    with db.session() as conn:
        video = _video_or_404(conn, video_id)
    path = config.DATA_DIR / (video["transcript_path"] or "")
    if not video["transcript_path"] or not path.is_file():
        return PlainTextResponse(library.render(video))
    return FileResponse(
        path, media_type="text/plain; charset=utf-8",
        filename=path.name if download else None,
        content_disposition_type="attachment" if download else "inline",
    )


@app.get("/catalog.json")
def catalog_json():
    with db.session() as conn:
        return JSONResponse(library.catalog_entries(conn))


@app.get("/catalog.md", response_class=PlainTextResponse)
def catalog_md():
    path = config.DATA_DIR / "catalog.md"
    return path.read_text(encoding="utf-8") if path.is_file() else ""


# --- JSON API ---------------------------------------------------------------

class AddRequest(BaseModel):
    url: str
    force: bool = False  # re-fetch even if the video is already in the catalog


@app.post("/api/videos", status_code=202)
def api_add(body: AddRequest):
    """Queue a link. A video already in the catalog is not queued again unless force is set."""
    url = body.url.strip()
    if not URL_RE.fullmatch(url):
        raise HTTPException(422, "url must be an http(s) link")
    match = VIDEO_ID_RE.search(url)
    with db.session() as conn:
        existing = db.get_video(conn, match.group(1)) if match else None
        if existing and not body.force:
            return {"job_id": None, "existing": {"id": existing["id"], "title": existing["title"]}}
        job_id = db.add_job(conn, url)
    worker.wake()
    return {"job_id": job_id, "existing": None}


@app.get("/api/jobs/{job_id}")
def api_job(job_id: int):
    with db.session() as conn:
        job = db.get_job(conn, job_id)
    if not job:
        raise HTTPException(404, "No such job")
    return job


@app.get("/api/jobs")
def api_jobs():
    with db.session() as conn:
        return db.recent_jobs(conn, finished=100)


@app.get("/api/videos")
def api_videos(q: str = "", tag: str = ""):
    with db.session() as conn:
        return library.catalog_entries(conn) if not (q or tag) else [
            {k: v[k] for k in library.CATALOG_FIELDS} for v in db.list_videos(conn, q=q, tag=tag)
        ]


@app.get("/api/videos/{video_id}")
def api_video(video_id: str):
    with db.session() as conn:
        video = _video_or_404(conn, video_id)
    video["transcript_plain"] = captions.strip_timestamps(video["transcript"] or "")
    return video


@app.get("/healthz", response_class=PlainTextResponse)
def healthz():
    return "ok"
