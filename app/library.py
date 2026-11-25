"""The files on disk: one text file per video, plus catalog.json and catalog.md."""

import json
import re
from pathlib import Path

from . import captions, config, db


def _safe(name: str, limit: int = 120) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "", name or "")
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name[:limit].rstrip(" .") or "untitled"


def relative_path(video: dict) -> str:
    channel = _safe(video.get("channel") or "Unknown channel", 80)
    date = video.get("upload_date") or "undated"
    return f"transcripts/{channel}/{date} - {_safe(video['title'])} [{video['id']}].txt"


def duration_text(seconds: int | None) -> str:
    return captions.timestamp(seconds) if seconds else "unknown"


def render(video: dict) -> str:
    lines = [
        f"Title: {video['title']}",
        f"Channel: {video.get('channel') or 'unknown'}",
        f"URL: {video['url']}",
        f"Published: {video.get('upload_date') or 'unknown'}",
        f"Duration: {duration_text(video.get('duration'))}",
        f"Tags: {', '.join(video.get('tags') or []) or 'none'}",
        f"Captions: {video.get('caption_source') or 'none'}"
        + (f" ({video['caption_lang']})" if video.get("caption_lang") else ""),
        f"Collected: {(video.get('added_at') or '')[:10]}",
        "",
    ]
    if video.get("summary"):
        label = "Summary (AI):" if video.get("summary_source") == "claude" else "Summary:"
        lines += [label, video["summary"], ""]
    if video.get("key_points"):
        lines += ["Key points:", *[f"- {p}" for p in video["key_points"]], ""]
    if video.get("notes"):
        lines += ["Notes:", video["notes"], ""]
    if video.get("description"):
        lines += ["YouTube description:", video["description"].strip(), ""]
    lines += ["Transcript:", video.get("transcript") or "(no transcript available)", ""]
    return "\n".join(lines)


def write(conn, video_id: str) -> None:
    """(Re)write a video's text file and the catalog indexes."""
    video = db.get_video(conn, video_id)
    if not video:
        return
    rel = relative_path(video)
    if video.get("transcript_path") and video["transcript_path"] != rel:
        remove_file(video["transcript_path"])
    path = config.DATA_DIR / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render(video), encoding="utf-8")
    if video.get("transcript_path") != rel:
        conn.execute("UPDATE videos SET transcript_path=? WHERE id=?", (rel, video_id))
    write_catalog(conn)


def remove_file(rel: str) -> None:
    path = config.DATA_DIR / rel
    path.unlink(missing_ok=True)
    parent = path.parent
    if parent != config.TRANSCRIPTS_DIR and parent.is_dir() and not any(parent.iterdir()):
        parent.rmdir()


CATALOG_FIELDS = (
    "id", "title", "channel", "url", "upload_date", "duration", "tags", "summary", "description",
    "key_points", "caption_source", "caption_lang", "word_count", "transcript_path",
    "notes", "added_at",
)


def catalog_entries(conn) -> list[dict]:
    return [{k: v[k] for k in CATALOG_FIELDS} for v in db.list_videos(conn)]


def write_catalog(conn) -> None:
    entries = catalog_entries(conn)
    (config.DATA_DIR / "catalog.json").write_text(
        json.dumps(entries, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    md = ["# YT Captions Collector catalog", "", f"{len(entries)} videos, newest first.", ""]
    for e in entries:
        md += [
            f"## [{e['title']}]({e['url']})",
            "",
            f"{e['channel'] or 'unknown channel'} · {e['upload_date'] or 'undated'} · "
            f"{duration_text(e['duration'])} · tags: {', '.join(e['tags']) or 'none'}",
            "",
        ]
        if e["summary"]:
            md += [e["summary"], ""]
        if e["transcript_path"]:
            md += [f"Transcript: [{Path(e['transcript_path']).name}](<{e['transcript_path']}>)", ""]
    (config.DATA_DIR / "catalog.md").write_text("\n".join(md), encoding="utf-8")
