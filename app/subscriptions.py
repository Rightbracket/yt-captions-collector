"""Follow YouTube channels: collect their back catalog and pick up new uploads.

A background thread checks each active subscription every
SUBSCRIPTION_CHECK_HOURS. A check lists the channel's tabs (Videos, Live,
Shorts, as chosen), queues every video it has not listed before, and remembers
them, so a video you delete from the catalog is not collected again.
"""

import logging
import re
import threading
from datetime import datetime, timedelta, timezone

from . import config, db, worker, youtube

log = logging.getLogger(__name__)
_wake = threading.Event()

TABS = (("include_videos", "videos"), ("include_streams", "streams"), ("include_shorts", "shorts"))
# How far down each tab a routine check looks for new uploads.
RECENT_WINDOW = 50

VIDEO_ID_RE = re.compile(r"(?:[?&]v=|youtu\.be/|/shorts/|/live/|/embed/)([\w-]{11})")


class ChannelNotFound(ValueError):
    pass


def resolve_channel(link: str) -> dict:
    """Find the channel behind a channel link, @handle, or any of its video links."""
    link = link.strip()
    if link.startswith("@"):
        link = f"https://www.youtube.com/{link}"
    elif not link.startswith("http"):
        link = f"https://www.youtube.com/@{link}"
    try:
        if VIDEO_ID_RE.search(link):
            info = youtube.extract(link)
        else:
            # Any channel URL form works; strip a tab so we land on the channel itself.
            base = re.sub(r"/(videos|shorts|streams|featured|playlists|community|about)/?$", "", link)
            info = youtube.extract(base, playlistend=1)
    except Exception as exc:
        log.info("could not resolve channel %r: %s", link, exc)
        raise ChannelNotFound("Couldn't find a YouTube channel at that link. "
                              "Try the channel's page, its @handle, or one of its videos.") from exc
    channel_id = info.get("channel_id")
    if not channel_id:
        raise ChannelNotFound("That link doesn't point to a YouTube channel or video")
    handle = info.get("uploader_id") if str(info.get("uploader_id") or "").startswith("@") else None
    return {
        "channel_id": channel_id,
        "name": info.get("channel") or info.get("uploader") or channel_id,
        "handle": handle,
    }


def list_tab(channel_id: str, tab: str, limit: int | None) -> list[tuple[str, str]]:
    """(video id, title) on one channel tab, newest first. A missing tab is empty."""
    try:
        info = youtube.extract(f"{db.channel_url(channel_id)}/{tab}", playlistend=limit)
    except Exception as exc:
        if "does not have a" in str(exc):
            return []
        raise
    entries = []
    for entry in info.get("entries") or []:
        if entry and entry.get("id") and entry.get("ie_key", "Youtube") == "Youtube":
            if entry.get("live_status") in ("is_live", "is_upcoming"):
                continue  # not finished yet; a later check will pick it up
            entries.append((entry["id"], entry.get("title") or ""))
    return entries


def check(sub_id: int) -> None:
    with db.session() as conn:
        sub = db.get_subscription(conn, sub_id)
        if not sub:
            return
        db.update_subscription(conn, sub_id, status="checking", message="checking for videos")
        seen = db.seen_ids(conn, sub_id)
        first = sub["last_checked"] is None

    try:
        # The first check of a back-catalog subscription lists whole tabs.
        limit = None if (first and sub["backfill"]) else RECENT_WINDOW
        listed: list[tuple[str, str]] = []
        for flag, tab in TABS:
            if sub[flag]:
                listed += list_tab(sub["channel_id"], tab, limit)
    except Exception as exc:
        log.warning("subscription %s check failed: %s", sub_id, exc)
        with db.session() as conn:
            db.update_subscription(conn, sub_id, status="error", message=str(exc)[:300],
                                   last_checked=db.now())
        return

    new = [(vid, title) for vid, title in dict(listed).items() if vid not in seen]
    # Without back catalog, the first check only remembers what's already there.
    to_queue = new if (sub["backfill"] or not first) else []
    queued = already = 0
    with db.session() as conn:
        for vid, title in reversed(to_queue):  # oldest first
            url = f"https://www.youtube.com/watch?v={vid}"
            if db.get_video(conn, vid) or db.job_pending(conn, url):
                already += 1
                continue
            db.add_job(conn, url, priority=1, title=title or None)
            queued += 1
        db.mark_seen(conn, sub_id, [vid for vid, _ in new])
        if first and not sub["backfill"]:
            message = f"following; {len(new)} existing videos skipped, new uploads will be collected"
        else:
            parts = []
            if queued:
                parts.append(f"queued {queued} video{'s' if queued != 1 else ''}")
            if already:
                parts.append(f"{already} already in your catalog")
            message = ", ".join(parts) or "no new videos"
        db.update_subscription(conn, sub_id, status="ok", message=message, last_checked=db.now())
    if queued:
        worker.wake()


def wake() -> None:
    _wake.set()


def start() -> threading.Thread:
    thread = threading.Thread(target=_loop, name="subscriptions", daemon=True)
    thread.start()
    return thread


def _loop() -> None:
    while True:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=config.SUBSCRIPTION_CHECK_HOURS)
        with db.session() as conn:
            due = db.subscriptions_due(conn, cutoff.replace(microsecond=0).isoformat())
        for sub in due:
            try:
                check(sub["id"])
            except Exception:
                log.exception("subscription %s check crashed", sub["id"])
        _wake.wait(timeout=60)
        _wake.clear()
