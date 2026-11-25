"""Background worker: takes queued jobs one at a time and processes them."""

import logging
import threading
import time

import yt_dlp

from . import captions, db, library, settings, summarize, transcribe, youtube

log = logging.getLogger(__name__)
_wake = threading.Event()


def wake() -> None:
    _wake.set()


def start() -> threading.Thread:
    thread = threading.Thread(target=_loop, name="worker", daemon=True)
    thread.start()
    return thread


def _backfill_titles() -> None:
    """Older finished jobs whose video is gone: look the title up once on YouTube."""
    with db.session() as conn:
        missing = db.jobs_missing_title(conn)
    for job in missing:
        try:
            title = youtube.extract(job["url"]).get("title")
        except Exception as exc:
            log.warning("could not look up title for job %s: %s", job["id"], exc)
            continue
        if title:
            with db.session() as conn:
                db.set_job(conn, job["id"], title=title)


def _loop() -> None:
    _backfill_titles()
    while True:
        if settings.get("queue_paused"):
            _wake.wait(timeout=5)
            _wake.clear()
            continue
        with db.session() as conn:
            job = db.next_job(conn)
        if job is None:
            _wake.wait(timeout=5)
            _wake.clear()
            continue
        try:
            process(job)
        except Exception as exc:
            log.exception("job %s failed", job["id"])
            with db.session() as conn:
                db.set_job(conn, job["id"], status="error", message=_short_error(exc))
        if job.get("priority") and job.get("kind", "fetch") == "fetch":
            time.sleep(settings.get("job_delay_seconds"))


def _short_error(exc: Exception) -> str:
    if isinstance(exc, (yt_dlp.utils.DownloadError, youtube.ChannelNotFound, summarize.SummaryError)):
        text = str(exc).replace("ERROR: ", "").strip()
    else:  # a bug on our side: say so rather than show a bare "'url'"
        text = f"something went wrong inside the app ({exc.__class__.__name__}: {exc}); see the container log"
    return text[:400]


def _progress(job_id: int, message: str, video_id: str | None = None, title: str | None = None) -> None:
    with db.session() as conn:
        db.set_job(conn, job_id, message=message, video_id=video_id, title=title)


def _queue_many(job: dict, urls: list[str], label: str, note: str = "") -> None:
    with db.session() as conn:
        known = {r["url"] for r in conn.execute("SELECT url FROM videos")}
        new = [u for u in urls if u not in known and not db.job_pending(conn, u)]
        for url in new:
            db.add_job(conn, url, priority=1)  # bulk: single links you add still go first
        message = f"{label}: queued {len(new)} video{'s' if len(new) != 1 else ''}"
        if len(urls) > len(new):
            message += f", skipped {len(urls) - len(new)} already collected"
        db.set_job(conn, job["id"], status="done", message=message + note)
    wake()


def _follow_channel(job: dict) -> None:
    """A channel link pasted in the add box: follow that creator.

    Same as the Following page with its defaults: their back catalog, videos and
    past live streams, then new uploads as they appear.
    """
    from . import subscriptions  # imported here: subscriptions imports this module

    _progress(job["id"], "reading the channel")
    channel = subscriptions.resolve_channel(job["url"])
    with db.session() as conn:
        db.set_job(conn, job["id"], title=f"{channel['name']} (channel)")
        already = conn.execute(
            "SELECT 1 FROM subscriptions WHERE channel_id = ?", (channel["channel_id"],)
        ).fetchone()
        sub_id, _ = db.add_subscription(
            conn, channel["channel_id"], channel["name"], channel["handle"], subscriptions.default_rules(),
        )
    if already:
        message = f"already following {channel['name']}"
    else:
        _progress(job["id"], "listing their videos")
        subscriptions.check(sub_id)
        with db.session() as conn:
            result = db.get_subscription(conn, sub_id)["message"]
        message = f"now following {channel['name']}: {result}"
    with db.session() as conn:
        db.set_job(conn, job["id"], status="done", message=message)


def _summarize_existing(job: dict) -> None:
    """Write the AI summary, key points and tags for a video already in the catalog."""
    with db.session() as conn:
        video = db.get_video(conn, job["video_id"])
    if not video:
        raise summarize.SummaryError("This video is no longer in the catalog.")
    _progress(job["id"], "writing summary with Claude", video["id"], video["title"])
    result = summarize.summarize(video, captions.strip_timestamps(video["transcript"] or ""), strict=True)
    with db.session() as conn:
        fields = {"summary": result["summary"], "summary_source": "claude", "key_points": result["key_points"]}
        if not video["tags_edited"]:
            fields["tags"] = result["tags"]
        db.update_video(conn, video["id"], **fields)
        library.write(conn, video["id"])
        db.set_job(conn, job["id"], status="done", message="AI summary written")


def process(job: dict) -> None:
    job_id = job["id"]
    if job.get("kind") == "summarize":
        _summarize_existing(job)
        return
    if youtube.is_channel_url(job["url"]):
        _follow_channel(job)
        return

    _progress(job_id, "reading video details")
    info = youtube.extract(job["url"])

    if youtube.is_playlist(info):
        _queue_many(job, youtube.playlist_urls(info), f"playlist “{info.get('title') or job['url']}”")
        return

    video = youtube.metadata(info)
    _progress(job_id, "fetching captions", video["id"], video["title"])

    result = youtube.fetch_captions(info)
    if result:
        source, lang, segments = result
    elif transcribe.available():
        _progress(job_id, "no captions: transcribing audio with Whisper (this can take a while)")
        lang, segments = transcribe.transcribe(video["url"])
        source = "whisper"
    else:
        source, lang, segments = "none", None, []

    transcript = captions.paragraphs(segments)
    video.update(
        caption_source=source,
        caption_lang=lang,
        transcript=transcript,
        word_count=len(captions.strip_timestamps(transcript).split()),
    )

    _progress(job_id, "writing summary" + (" with Claude" if summarize.enabled() else ""))
    result = summarize.summarize(video, captions.strip_timestamps(transcript))
    video.update(
        summary=result["summary"],
        summary_source=result["source"],
        key_points=result["key_points"],
        tags=result["tags"],
    )

    with db.session() as conn:
        db.save_video(conn, video)
        library.write(conn, video["id"])
        note = "done" if source != "none" else "done, but this video has no captions"
        db.set_job(conn, job_id, status="done", message=note, video_id=video["id"])
