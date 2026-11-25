"""SQLite catalog: videos, the job queue, and a full-text index."""

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS videos (
    id              TEXT PRIMARY KEY,          -- YouTube video id
    url             TEXT NOT NULL,
    title           TEXT NOT NULL,
    channel         TEXT,
    channel_url     TEXT,
    upload_date     TEXT,                      -- YYYY-MM-DD
    duration        INTEGER,                   -- seconds
    description     TEXT,
    youtube_tags    TEXT NOT NULL DEFAULT '[]',-- JSON list, from YouTube
    tags            TEXT NOT NULL DEFAULT '[]',-- JSON list, yours (editable)
    summary         TEXT,
    summary_source  TEXT,                      -- 'claude' | 'description' | 'manual'
    key_points      TEXT NOT NULL DEFAULT '[]',-- JSON list
    caption_source  TEXT,                      -- 'manual' | 'auto' | 'auto-translated' | 'whisper' | 'none'
    caption_lang    TEXT,
    transcript      TEXT,
    word_count      INTEGER NOT NULL DEFAULT 0,
    transcript_path TEXT,                      -- relative to DATA_DIR
    notes           TEXT NOT NULL DEFAULT '',
    added_at        TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    url         TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'queued', -- queued | running | done | error
    message     TEXT NOT NULL DEFAULT '',
    video_id    TEXT,
    title       TEXT,                           -- kept even if the video is later removed
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, id);

CREATE VIRTUAL TABLE IF NOT EXISTS videos_fts USING fts5(
    video_id UNINDEXED, title, channel, tags, summary, transcript,
    tokenize = 'porter unicode61'
);
"""


def now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(config.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def session():
    conn = connect()
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init() -> None:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    with session() as conn:
        conn.executescript(SCHEMA)
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(jobs)")}
        if "title" not in columns:  # databases made before jobs kept their title
            conn.execute("ALTER TABLE jobs ADD COLUMN title TEXT")
        conn.execute(
            "UPDATE jobs SET title = (SELECT title FROM videos WHERE videos.id = jobs.video_id) "
            "WHERE title IS NULL AND video_id IN (SELECT id FROM videos)"
        )
        # A job left 'running' means the container stopped mid-job: run it again.
        conn.execute(
            "UPDATE jobs SET status='queued', message='restarted', updated_at=? WHERE status='running'",
            (now(),),
        )


# --- videos -----------------------------------------------------------------

JSON_FIELDS = ("youtube_tags", "tags", "key_points")


def video_dict(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    video = dict(row)
    for field in JSON_FIELDS:
        video[field] = json.loads(video.get(field) or "[]")
    return video


def get_video(conn, video_id: str) -> dict | None:
    return video_dict(conn.execute("SELECT * FROM videos WHERE id=?", (video_id,)).fetchone())


def save_video(conn, video: dict) -> None:
    """Insert or update a video. Keeps your tags and notes when re-processing."""
    existing = get_video(conn, video["id"])
    record = dict(video)
    stamp = now()
    record["updated_at"] = stamp
    record["added_at"] = existing["added_at"] if existing else stamp
    if existing:
        record["notes"] = existing["notes"]
        if existing["tags"]:
            record["tags"] = existing["tags"]
        if existing.get("summary_source") == "manual":
            record["summary"] = existing["summary"]
            record["summary_source"] = "manual"
    for field in JSON_FIELDS:
        if field in record and not isinstance(record[field], str):
            record[field] = json.dumps(record[field])
    columns = list(record)
    conn.execute(
        f"INSERT INTO videos ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)}) "
        f"ON CONFLICT(id) DO UPDATE SET "
        + ", ".join(f"{c}=excluded.{c}" for c in columns if c not in ("id", "added_at")),
        [record[c] for c in columns],
    )
    reindex(conn, video["id"])


def update_video(conn, video_id: str, **fields) -> None:
    for field in JSON_FIELDS:
        if field in fields and not isinstance(fields[field], str):
            fields[field] = json.dumps(fields[field])
    fields["updated_at"] = now()
    conn.execute(
        f"UPDATE videos SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?",
        [*fields.values(), video_id],
    )
    reindex(conn, video_id)


def delete_video(conn, video_id: str) -> None:
    conn.execute(
        "UPDATE jobs SET title = (SELECT title FROM videos WHERE id = ?) WHERE video_id = ?",
        (video_id, video_id),
    )
    conn.execute("DELETE FROM videos WHERE id=?", (video_id,))
    conn.execute("DELETE FROM videos_fts WHERE video_id=?", (video_id,))


def reindex(conn, video_id: str) -> None:
    conn.execute("DELETE FROM videos_fts WHERE video_id=?", (video_id,))
    video = get_video(conn, video_id)
    if video:
        conn.execute(
            "INSERT INTO videos_fts (video_id, title, channel, tags, summary, transcript) VALUES (?,?,?,?,?,?)",
            (
                video_id,
                video["title"],
                video["channel"] or "",
                " ".join(video["tags"]),
                video["summary"] or "",
                video["transcript"] or "",
            ),
        )


def _fts_query(text: str) -> str:
    # Quote each word so punctuation in the search box can't break FTS syntax.
    words = [w.replace('"', "") for w in text.split()]
    return " ".join(f'"{w}"' for w in words if w)


def list_videos(conn, q: str = "", tag: str = "") -> list[dict]:
    """Videos newest first, or by relevance when searching.

    A search also returns `snippet`: the best-matching stretch of the transcript
    with the matched words in [brackets].
    """
    sql = (
        "SELECT v.*, snippet(videos_fts, 5, '[', ']', ' … ', 32) AS snippet FROM videos v"
        if q.strip() else "SELECT v.* FROM videos v"
    )
    params: list = []
    where = []
    if q.strip():
        sql += " JOIN videos_fts f ON f.video_id = v.id"
        where.append("videos_fts MATCH ?")
        params.append(_fts_query(q))
    if tag:
        where.append("EXISTS (SELECT 1 FROM json_each(v.tags) WHERE lower(value) = lower(?))")
        params.append(tag)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY bm25(videos_fts), v.added_at DESC" if q.strip() else " ORDER BY v.added_at DESC"
    return [video_dict(r) for r in conn.execute(sql, params).fetchall()]


def all_tags(conn) -> list[tuple[str, int]]:
    rows = conn.execute(
        "SELECT value AS tag, count(*) AS n FROM videos, json_each(videos.tags) "
        "GROUP BY lower(value) ORDER BY n DESC, tag"
    ).fetchall()
    return [(r["tag"], r["n"]) for r in rows]


# --- jobs -------------------------------------------------------------------

def add_job(conn, url: str) -> int:
    stamp = now()
    cur = conn.execute(
        "INSERT INTO jobs (url, created_at, updated_at) VALUES (?, ?, ?)", (url, stamp, stamp)
    )
    return cur.lastrowid


def next_job(conn) -> dict | None:
    row = conn.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
    if row is None:
        return None
    conn.execute(
        "UPDATE jobs SET status='running', message='starting', updated_at=? WHERE id=?",
        (now(), row["id"]),
    )
    return dict(row)


def set_job(conn, job_id: int, status: str | None = None, message: str | None = None,
            video_id: str | None = None, title: str | None = None) -> None:
    fields = {"updated_at": now()}
    if title is not None:
        fields["title"] = title
    if status is not None:
        fields["status"] = status
    if message is not None:
        fields["message"] = message
    if video_id is not None:
        fields["video_id"] = video_id
    conn.execute(
        f"UPDATE jobs SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?",
        [*fields.values(), job_id],
    )


JOB_SELECT = (
    "SELECT j.*, COALESCE(v.title, j.title) AS title, v.id IS NOT NULL AS in_catalog "
    "FROM jobs j LEFT JOIN videos v ON v.id = j.video_id "
)


def get_job(conn, job_id: int) -> dict | None:
    row = conn.execute(JOB_SELECT + "WHERE j.id = ?", (job_id,)).fetchone()
    if row is None:
        return None
    job = dict(row)
    job["ahead"] = conn.execute(
        "SELECT count(*) FROM jobs WHERE id < ? AND status IN ('queued', 'running')", (job_id,)
    ).fetchone()[0] if job["status"] == "queued" else 0
    return job


def recent_jobs(conn, finished: int = 5) -> list[dict]:
    """Every queued or running job, then the latest `finished` done or failed ones."""
    base = JOB_SELECT
    active = conn.execute(
        base + "WHERE j.status IN ('running', 'queued') "
        "ORDER BY j.status = 'queued', j.id"
    ).fetchall()
    done = conn.execute(
        base + "WHERE j.status IN ('done', 'error') ORDER BY j.updated_at DESC, j.id DESC LIMIT ?",
        (finished,),
    ).fetchall()
    return [dict(r) for r in active] + [dict(r) for r in done]


def jobs_missing_title(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT id, url FROM jobs WHERE title IS NULL AND video_id IS NOT NULL AND status = 'done'"
    ).fetchall()
    return [dict(r) for r in rows]


def clear_finished_jobs(conn) -> None:
    conn.execute("DELETE FROM jobs WHERE status IN ('done', 'error')")
