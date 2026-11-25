"""Follow YouTube channels: collect their back catalog and pick up new uploads.

A background thread checks each active subscription every `check_hours`. A
check lists the channel's chosen tabs (Videos, Live, Shorts), keeps the videos
the creator's back-catalog rule wants plus anything uploaded since you followed,
and queues the ones it hasn't queued before. Queued videos are remembered, so a
video you delete from the catalog is not collected again.

The first check after following, or after changing a creator's rules, lists the
whole channel; later checks only look at the newest RECENT_WINDOW videos of each
tab. Upload times in channel listings are YouTube's approximate ones ("3 weeks
ago"), so date limits are accurate to about a day for recent videos and to about
a month for videos years old.
"""

import logging
import re
import threading
from datetime import date, datetime, timedelta, timezone

from . import db, settings, worker, youtube

log = logging.getLogger(__name__)
_wake = threading.Event()

TABS = (("include_videos", "videos"), ("include_streams", "streams"), ("include_shorts", "shorts"))
RECENT_WINDOW = 50
DAY = 86400

VIDEO_ID_RE = re.compile(r"(?:[?&]v=|youtu\.be/|/shorts/|/live/|/embed/)([\w-]{11})")
ChannelNotFound = youtube.ChannelNotFound


# --- rules ------------------------------------------------------------------

def default_rules() -> dict:
    return {
        "include_videos": int(settings.get("default_include_videos")),
        "include_streams": int(settings.get("default_include_streams")),
        "include_shorts": int(settings.get("default_include_shorts")),
        "back_mode": settings.get("default_back_mode"),
        "back_days": settings.get("default_back_days"),
        "back_count": settings.get("default_back_count"),
        "back_since": None,
    }


def clean_rules(raw: dict, base: dict | None = None) -> dict:
    """Rules from a form, filled in from `base` (or the defaults) and validated."""
    rules = {k: v for k, v in (base or default_rules()).items() if k in db.SUB_FIELDS}
    for key in ("include_videos", "include_streams", "include_shorts"):
        if key in raw:
            rules[key] = int(str(raw[key]).lower() in {"1", "true", "on", "yes"})
    if raw.get("back_mode") in {m for m, _ in settings.BACK_MODES}:
        rules["back_mode"] = raw["back_mode"]
    for key, top in (("back_days", 36500), ("back_count", 10000)):
        if str(raw.get(key, "")).strip():
            try:
                rules[key] = max(1, min(int(float(raw[key])), top))
            except ValueError:
                raise ValueError("Use a whole number for the number of days or videos.")
    if "back_since" in raw:
        try:
            rules["back_since"] = date.fromisoformat(str(raw["back_since"]).strip()).isoformat()
        except ValueError:
            rules["back_since"] = None
    if rules["back_mode"] == "since" and not rules.get("back_since"):
        raise ValueError("Pick a date for 'everything since a date'.")
    if not (rules["include_videos"] or rules["include_streams"] or rules["include_shorts"]):
        raise ValueError("Pick at least one of videos, live streams or Shorts.")
    return rules


def describe(sub: dict) -> str:
    """Plain words for a creator's back-catalog rule."""
    mode = sub["back_mode"]
    if mode == "days":
        days = sub["back_days"]
        if days % 365 == 0:
            years = days // 365
            return f"the last {'year' if years == 1 else f'{years} years'}"
        return f"the last {days} days"
    if mode == "count":
        return f"their latest {sub['back_count']} videos"
    if mode == "since":
        return f"everything since {sub['back_since']}"
    if mode == "all":
        return "everything they've posted"
    return "only new uploads"


def wanted(listed: list[tuple[str, str, int]], sub: dict, now: float) -> list[tuple[str, str, int]]:
    """Which listed videos (newest first) this creator's rules collect."""
    followed = datetime.fromisoformat(sub["created_at"]).timestamp() - DAY  # dates are approximate
    mode = sub["back_mode"]
    if mode == "days":
        cutoff = now - sub["back_days"] * DAY
    elif mode == "since":
        cutoff = datetime.fromisoformat(sub["back_since"]).replace(tzinfo=timezone.utc).timestamp()
    elif mode == "all":
        cutoff = float("-inf")
    else:  # count, none: by date only new uploads
        cutoff = followed
    keep = []
    for index, (vid, title, published) in enumerate(listed):
        if published >= followed or published >= cutoff or (mode == "count" and index < sub["back_count"]):
            keep.append((vid, title, published))
    return keep


# --- channels ---------------------------------------------------------------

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
            base = re.sub(r"/(videos|shorts|streams|featured|playlists|community|about)/?$", "", link)
            info = youtube.extract(base, playlistend=1)
    except Exception as exc:
        log.info("could not resolve channel %r: %s", link, exc)
        raise ChannelNotFound("Couldn't find a YouTube channel at that link. "
                              "Try the channel's page, its @handle, or one of its videos.") from exc
    channel_id = info.get("channel_id")
    if not channel_id:
        raise ChannelNotFound("That link doesn't point to a YouTube channel or video.")
    handle = info.get("uploader_id") if str(info.get("uploader_id") or "").startswith("@") else None
    return {
        "channel_id": channel_id,
        "name": info.get("channel") or info.get("uploader") or channel_id,
        "handle": handle,
    }


def list_tab(channel_id: str, tab: str, limit: int | None) -> list[tuple[str, str, int | None]]:
    """(video id, title, approximate upload time) on one channel tab, newest first."""
    try:
        info = youtube.extract(
            f"{db.channel_url(channel_id)}/{tab}", playlistend=limit,
            extractor_args={"youtubetab": {"approximate_date": [""]}},
        )
    except Exception as exc:
        if "does not have a" in str(exc):
            return []
        raise
    entries = []
    for entry in info.get("entries") or []:
        if entry and entry.get("id") and entry.get("ie_key", "Youtube") == "Youtube":
            if entry.get("live_status") in ("is_live", "is_upcoming"):
                continue  # not finished yet; a later check will pick it up
            entries.append((entry["id"], entry.get("title") or "", entry.get("timestamp")))
    return entries


def list_channel(sub: dict, full: bool) -> list[tuple[str, str, int]]:
    """All chosen tabs, newest first, every entry with an upload time."""
    limit = None if full else RECENT_WINDOW
    listed: dict[str, tuple[str, str, int]] = {}
    for flag, tab in TABS:
        if not sub[flag]:
            continue
        newer = datetime.now(timezone.utc).timestamp()
        for vid, title, published in list_tab(sub["channel_id"], tab, limit):
            # A missing time inherits its newer neighbour's, keeping the tab's order.
            published = published if published is not None else newer
            newer = published
            listed.setdefault(vid, (vid, title, int(published)))
    return sorted(listed.values(), key=lambda e: e[2], reverse=True)


# --- checking ---------------------------------------------------------------

def check(sub_id: int) -> None:
    with db.session() as conn:
        sub = db.get_subscription(conn, sub_id)
        if not sub:
            return
        db.update_subscription(conn, sub_id, status="checking", message="checking for videos")
        seen = db.seen(conn, sub_id)
    full = bool(sub["needs_full"]) or sub["last_checked"] is None

    try:
        listed = list_channel(sub, full)
    except Exception as exc:
        log.warning("subscription %s check failed: %s", sub_id, exc)
        with db.session() as conn:
            db.update_subscription(conn, sub_id, status="error", message=str(exc).replace("ERROR: ", "")[:300],
                                   last_checked=db.now())
        return

    keep = wanted(listed, sub, datetime.now(timezone.utc).timestamp())
    keep_ids = {vid for vid, _, _ in keep}
    queued = already = 0
    with db.session() as conn:
        for vid, title, published in reversed(keep):  # oldest first
            if vid in seen:
                continue
            url = f"https://www.youtube.com/watch?v={vid}"
            if db.get_video(conn, vid) or db.job_pending(conn, url):
                already += 1
            else:
                db.add_job(conn, url, priority=1, title=title or None)
                queued += 1
            db.mark_seen(conn, sub_id, [(vid, published)])
        dropped = 0
        if full:
            # Rules got narrower: take back what's still waiting and no longer wanted.
            listed_ids = {vid for vid, _, _ in listed}
            dropped = db.drop_waiting(conn, sub_id, [v for v in seen if v in listed_ids and v not in keep_ids])
        left_out = len(listed) - len(keep) if full else 0

        parts = []
        if queued:
            parts.append(f"queued {queued} video{'s' if queued != 1 else ''}")
        if already:
            parts.append(f"{already} already collected or waiting")
        if dropped:
            parts.append(f"took {dropped} back out of the queue")
        if left_out:
            parts.append(f"{left_out} older video{'s' if left_out != 1 else ''} left out ({describe(sub)} only)")
        message = "; ".join(parts) or "no new videos"
        db.update_subscription(conn, sub_id, status="ok", message=message, last_checked=db.now(), needs_full=0)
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
        cutoff = datetime.now(timezone.utc) - timedelta(hours=settings.get("check_hours"))
        with db.session() as conn:
            due = db.subscriptions_due(conn, cutoff.replace(microsecond=0).isoformat())
        for sub in due:
            try:
                check(sub["id"])
            except Exception:
                log.exception("subscription %s check crashed", sub["id"])
        _wake.wait(timeout=60)
        _wake.clear()
