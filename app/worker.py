"""Background worker: takes queued jobs one at a time and processes them."""

import logging
import threading
import time

from . import captions, config, db, library, summarize, transcribe, youtube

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
        if job.get("priority"):
            time.sleep(config.JOB_DELAY_SECONDS)


def _short_error(exc: Exception) -> str:
    text = str(exc).replace("ERROR: ", "").strip() or exc.__class__.__name__
    return text[:400]


def _progress(job_id: int, message: str, video_id: str | None = None, title: str | None = None) -> None:
    with db.session() as conn:
        db.set_job(conn, job_id, message=message, video_id=video_id, title=title)


def process(job: dict) -> None:
    job_id = job["id"]
    _progress(job_id, "reading video details")
    info = youtube.extract(job["url"])

    if youtube.is_playlist(info):
        urls = youtube.playlist_urls(info)
        with db.session() as conn:
            known = {r["url"] for r in conn.execute("SELECT url FROM videos")}
            new = [u for u in urls if u not in known]
            for url in new:
                db.add_job(conn, url)
            db.set_job(
                conn, job_id, status="done",
                message=f"playlist “{info.get('title') or job['url']}”: queued {len(new)} videos"
                + (f", skipped {len(urls) - len(new)} already in the catalog" if len(urls) > len(new) else ""),
            )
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
