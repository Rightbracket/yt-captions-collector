"""Web interface and small JSON API."""

import logging
import re
from urllib.parse import quote
from contextlib import asynccontextmanager
from pathlib import Path

from markupsafe import Markup, escape
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from . import captions, config, db, library, llm, settings, subscriptions, summarize, transcribe, worker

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


def _highlight(snippet: str) -> Markup:
    """A search snippet with matched words in <mark>, everything else escaped."""
    return Markup(str(escape(snippet or "")).replace(db.MATCH_START, "<mark>").replace(db.MATCH_END, "</mark>"))


templates.env.filters["highlight"] = _highlight
templates.env.filters["num"] = lambda x: (str(int(x)) if float(x).is_integer() else f"{x:g}") if x is not None else ""


def _status() -> dict:
    return {
        "claude": summarize.enabled(),
        "whisper": transcribe.available(),
        "langs": ", ".join(settings.caption_langs()),
    }


def _queue(text: str) -> int:
    urls = list(dict.fromkeys(URL_RE.findall(text)))
    with db.session() as conn:
        for url in urls:
            db.add_job(conn, url)
    worker.wake()
    return len(urls)


def _back(request: Request, fallback: str = "/") -> str:
    """Where to send the browser after a form: back to the page it came from."""
    referer = request.headers.get("referer") or ""
    host = request.headers.get("host") or ""
    return referer if host and f"//{host}/" in referer else fallback


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


# --- catalog ----------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
def index(request: Request, q: str = "", tag: str = "", channel: str = "", sort: str = "",
          added: int | None = None):
    with db.session() as conn:
        videos = db.list_videos(conn, q=q, tag=tag, channel_id=channel, sort=sort)
        tags = db.all_tags(conn)
        creators = db.creators(conn)
        total = conn.execute("SELECT count(*) FROM videos").fetchone()[0]
    channel_name = next((c["name"] for c in creators if c["id"] == channel), channel)
    return templates.TemplateResponse(request, "index.html", {
        "videos": videos, "tags": tags, "creators": creators, "q": q, "tag": tag,
        "channel": channel, "channel_name": channel_name, "sort": sort, "sorts": db.SORTS,
        "total": total, "added": added, "status": _status(),
    })


@app.post("/add")
def add(urls: str = Form("")):
    count = _queue(urls)
    return _redirect(f"/?added={count}")


@app.get("/add", response_class=HTMLResponse)
def add_page(request: Request, url: str = ""):
    """Target of the bookmarklet: a small popup that adds the link and shows its progress."""
    return templates.TemplateResponse(request, "add.html", {"url": url})


# --- queue ------------------------------------------------------------------

@app.get("/queue", response_class=HTMLResponse)
def queue_page(request: Request):
    with db.session() as conn:
        view = db.queue_view(conn)
    return templates.TemplateResponse(request, "queue.html", {
        **view, "paused": settings.get("queue_paused"), "delay": settings.get("job_delay_seconds"),
    })


@app.get("/queue/live", response_class=HTMLResponse)
def queue_live(request: Request):
    """The changing part of the Queue page, refreshed every few seconds."""
    with db.session() as conn:
        view = db.queue_view(conn)
    return templates.TemplateResponse(request, "_queue_live.html", {**view, "paused": settings.get("queue_paused")})


@app.post("/queue/{action}")
def queue_action(request: Request, action: str):
    with db.session() as conn:
        if action == "pause":
            settings.save({"queue_paused": True})
        elif action == "resume":
            settings.save({"queue_paused": False})
        elif action == "clear-waiting":
            db.clear_waiting(conn)
        elif action == "clear-failed":
            db.clear_failed(conn)
        elif action == "clear-finished":
            db.clear_finished_jobs(conn)
        else:
            raise HTTPException(404, "Unknown action")
    worker.wake()
    return _redirect(_back(request, "/queue"))


@app.post("/jobs/{job_id}/{action}")
def job_action(request: Request, job_id: int, action: str):
    with db.session() as conn:
        if action == "retry":
            db.set_job(conn, job_id, status="queued", message="retrying")
        elif action == "remove":
            db.remove_job(conn, job_id)
        elif action == "first":
            db.bump_job(conn, job_id)
        else:
            raise HTTPException(404, "Unknown action")
    worker.wake()
    return _redirect(_back(request, "/queue"))


@app.get("/api/status")
def api_status():
    """Small summary for the header: what's running and how much is waiting."""
    with db.session() as conn:
        counts = {r["status"]: r["n"] for r in conn.execute("SELECT status, count(*) AS n FROM jobs GROUP BY status")}
        running = conn.execute(db.JOB_SELECT + "WHERE j.status = 'running' LIMIT 1").fetchone()
    return {
        "paused": settings.get("queue_paused"),
        "waiting": counts.get("queued", 0),
        "failed": counts.get("error", 0),
        "running": dict(running) if running else None,
    }


# --- following ----------------------------------------------------------------

def _rule_form(form) -> dict:
    """Rule fields from a submitted form. Unticked boxes are sent as hidden '0' inputs."""
    raw = {}
    for key in ("include_videos", "include_streams", "include_shorts", "back_mode",
                "back_days", "back_count", "back_since"):
        values = form.getlist(key)
        if values:
            raw[key] = values[-1]
    return raw


@app.get("/subscriptions", response_class=HTMLResponse)
def subscriptions_page(request: Request, error: str = "", added: int | None = None,
                       saved: int | None = None):
    with db.session() as conn:
        subs = db.list_subscriptions(conn)
    for sub in subs:
        sub["rule_text"] = subscriptions.describe(sub)
    return templates.TemplateResponse(request, "subscriptions.html", {
        "subs": subs, "error": error, "added": added, "saved": saved,
        "hours": settings.get("check_hours"), "defaults": subscriptions.default_rules(),
        "back_modes": settings.BACK_MODES,
    })


@app.post("/subscriptions")
async def subscriptions_add(request: Request):
    form = await request.form()
    try:
        rules = subscriptions.clean_rules(_rule_form(form))
        channel = subscriptions.resolve_channel(str(form.get("link", "")))
    except ValueError as exc:  # includes ChannelNotFound
        return _redirect("/subscriptions?error=" + quote(str(exc)))
    with db.session() as conn:
        sub_id, created = db.add_subscription(conn, channel["channel_id"], channel["name"], channel["handle"], rules)
    if not created:
        return _redirect("/subscriptions?error=" + quote(f"You already follow {channel['name']}. Use Edit below to change what's collected."))
    subscriptions.wake()
    return _redirect(f"/subscriptions?added={sub_id}")


@app.post("/subscriptions/{sub_id}/edit")
async def subscriptions_edit(request: Request, sub_id: int):
    form = await request.form()
    with db.session() as conn:
        sub = db.get_subscription(conn, sub_id)
        if not sub:
            raise HTTPException(404, "No such subscription")
        try:
            rules = subscriptions.clean_rules(_rule_form(form), base=sub)
        except ValueError as exc:
            return _redirect("/subscriptions?error=" + quote(str(exc)))
        changed = any(rules[k] != sub[k] for k in rules)
        if changed:
            # List the whole channel again on the next check to apply the new rules.
            db.update_subscription(conn, sub_id, **rules, needs_full=1, status="new",
                                   message="settings changed; rechecking")
    subscriptions.wake()
    return _redirect(f"/subscriptions?saved={sub_id}")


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
    return _redirect("/subscriptions")


# --- settings ---------------------------------------------------------------

@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, saved: int | None = None):
    groups: dict[str, list] = {}
    for item in settings.SETTINGS:
        groups.setdefault(item.group, []).append(item)
    values = settings.all_values()
    with db.session() as conn:
        missing = db.without_ai_summary(conn)
    cost = summarize.estimate(missing["words"], missing["count"], values["summary_model"])
    model_name = dict(settings.BY_KEY["summary_model"].choices).get(values["summary_model"], values["summary_model"])
    return templates.TemplateResponse(request, "settings.html", {
        "groups": groups, "values": values, "saved": saved,
        "key_hint": settings.masked(values["anthropic_api_key"]),
        "missing": missing, "cost": cost, "model_name": model_name, "can_summarize": summarize.enabled(),
    })


@app.post("/settings")
async def settings_save(request: Request):
    form = await request.form()
    values = {}
    for item in settings.SETTINGS:
        got = form.getlist(item.key)
        if got:
            values[item.key] = got[-1]
    if form.get("clear_api_key"):
        settings.reset("anthropic_api_key")
        values.pop("anthropic_api_key", None)
    try:
        settings.save(values)
    except ValueError:
        raise HTTPException(422, "One of the numbers isn't a number")
    worker.wake()
    subscriptions.wake()
    return _redirect("/settings?saved=1")


# --- videos -----------------------------------------------------------------

def _video_or_404(conn, video_id: str) -> dict:
    video = db.get_video(conn, video_id)
    if not video:
        raise HTTPException(404, "Video not in the catalog")
    return video


@app.get("/video/{video_id}", response_class=HTMLResponse)
def video_page(request: Request, video_id: str, summarizing: int = 0):
    with db.session() as conn:
        video = _video_or_404(conn, video_id)
        job = conn.execute(
            "SELECT status, message FROM jobs WHERE kind = 'summarize' AND video_id = ? ORDER BY id DESC LIMIT 1",
            (video_id,),
        ).fetchone()
    return templates.TemplateResponse(request, "video.html", {
        "v": video, "summary_job": dict(job) if job else None, "can_summarize": summarize.enabled(),
    })


@app.post("/video/{video_id}/edit")
def video_edit(video_id: str, tags: str = Form(""), summary: str = Form(""), notes: str = Form("")):
    with db.session() as conn:
        video = _video_or_404(conn, video_id)
        new_tags = [t for t in dict.fromkeys(x.strip().lower() for x in tags.split(",")) if t]
        fields = {"tags": new_tags, "notes": notes.strip()}
        if new_tags != video["tags"]:
            fields["tags_edited"] = 1  # keep your tags when the AI summary is redone
        if summary.strip() != (video["summary"] or "").strip():
            fields.update(summary=summary.strip(), summary_source="manual")
        db.update_video(conn, video_id, **fields)
        library.write(conn, video_id)
    return RedirectResponse(f"/video/{video_id}", status_code=303)


@app.post("/video/{video_id}/summarize")
def video_summarize(video_id: str):
    """Write (or rewrite) the AI summary from the transcript already saved. No re-download."""
    with db.session() as conn:
        _video_or_404(conn, video_id)
        db.queue_summaries(conn, [video_id], priority=-1)  # you're waiting for it: do it next
    worker.wake()
    return _redirect(f"/video/{video_id}?summarizing=1")


@app.post("/summaries/all")
def summaries_all():
    """Queue AI summaries for every video that doesn't have one yet."""
    with db.session() as conn:
        missing = db.without_ai_summary(conn)
        db.queue_summaries(conn, missing["ids"], priority=1)
    worker.wake()
    return _redirect("/queue")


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
