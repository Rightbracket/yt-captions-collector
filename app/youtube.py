"""yt-dlp wrapper: metadata, playlist expansion, and caption download."""

from datetime import datetime

import yt_dlp

from . import captions, config


def _opts(**extra) -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "extract_flat": "in_playlist",
        "playlistend": config.MAX_PLAYLIST_ITEMS,
    }
    if config.COOKIES_FILE.is_file():
        opts["cookiefile"] = str(config.COOKIES_FILE)
    opts.update(extra)
    return opts


def extract(url: str, **extra) -> dict:
    """Return yt-dlp's info dict. A playlist or channel comes back with flat entries.

    Extra yt-dlp options override the defaults, e.g. playlistend=None for a whole channel.
    """
    with yt_dlp.YoutubeDL(_opts(**extra)) as ydl:
        return ydl.sanitize_info(ydl.extract_info(url, download=False))


def is_playlist(info: dict) -> bool:
    return info.get("_type") in ("playlist", "multi_video")


def playlist_urls(info: dict) -> list[str]:
    urls = []
    for entry in info.get("entries") or []:
        if not entry:
            continue
        if entry.get("_type") == "playlist" or entry.get("ie_key") == "YoutubeTab":
            # A channel page lists its tabs (Videos, Shorts, ...) as nested playlists.
            urls.extend(playlist_urls(extract(entry["url"])))
            continue
        vid = entry.get("id")
        if vid and entry.get("ie_key", "Youtube") == "Youtube":
            urls.append(f"https://www.youtube.com/watch?v={vid}")
        elif entry.get("url"):
            urls.append(entry["url"])
    return urls[: config.MAX_PLAYLIST_ITEMS]


def metadata(info: dict) -> dict:
    upload = info.get("upload_date")  # YYYYMMDD
    if upload and len(upload) == 8:
        upload = datetime.strptime(upload, "%Y%m%d").date().isoformat()
    return {
        "id": info["id"],
        "url": info.get("webpage_url") or f"https://www.youtube.com/watch?v={info['id']}",
        "title": info.get("title") or info["id"],
        "channel": info.get("channel") or info.get("uploader"),
        "channel_url": info.get("channel_url") or info.get("uploader_url"),
        "upload_date": upload,
        "duration": int(info["duration"]) if info.get("duration") else None,
        "description": info.get("description") or "",
        "youtube_tags": info.get("tags") or [],
    }


def fetch_captions(info: dict) -> tuple[str, str, list[captions.Segment]] | None:
    """Return (source, language, segments) from YouTube's captions, or None if there are none."""
    track = captions.pick_track(info, config.CAPTION_LANGS)
    if not track:
        return None
    source, lang, formats = track
    fmt = captions.pick_format(formats)
    if not fmt:
        return None
    with yt_dlp.YoutubeDL(_opts()) as ydl:
        raw = ydl.urlopen(fmt["url"]).read().decode("utf-8", errors="replace")
    segments = captions.parse(raw, fmt["ext"])
    if not segments:
        return None
    return source, lang, segments
