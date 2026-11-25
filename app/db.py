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
    summary_source  TEXT,                      -- 'claude' | 'manual' (NULL: none yet)
    key_points      TEXT NOT NULL DEFAULT '[]',-- JSON list
    caption_source  TEXT,                      -- 'manual' | 'auto' | 'auto-translated' | 'whisper' | 'none'
    caption_lang    TEXT,
    transcript      TEXT,
    word_count      INTEGER NOT NULL DEFAULT 0,
    transcript_path TEXT,                      -- relative to DATA_DIR
    notes           TEXT NOT NULL DEFAULT '',
    tags_edited     INTEGER NOT NULL DEFAULT 0,-- 1: you changed the tags; keep them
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

CREATE TABLE IF NOT EXISTS subscriptions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id      TEXT NOT NULL UNIQUE,          -- UC...
    name            TEXT NOT NULL,
    handle          TEXT,                          -- @name, when the channel has one
    include_videos  INTEGER NOT NULL DEFAULT 1,
    include_streams INTEGER NOT NULL DEFAULT 1,    -- past live streams
    include_shorts  INTEGER NOT NULL DEFAULT 0,
    backfill        INTEGER NOT NULL DEFAULT 1,    -- legacy, replaced by back_mode
    back_mode       TEXT NOT NULL DEFAULT 'days',  -- days | count | since | all | none
    back_days       INTEGER NOT NULL DEFAULT 365,
    back_count      INTEGER NOT NULL DEFAULT 50,
    back_since      TEXT,                          -- YYYY-MM-DD
    needs_full      INTEGER NOT NULL DEFAULT 1,    -- list whole channel on next check
    active          INTEGER NOT NULL DEFAULT 1,
    status          TEXT NOT NULL DEFAULT 'new',   -- new | checking | ok | error
    message         TEXT NOT NULL DEFAULT '',
    last_checked    TEXT,
    created_at      TEXT NOT NULL
);

-- Every video a subscription has queued (or found already collected), so a
-- video you delete from the catalog is not collected again on the next check.
CREATE TABLE IF NOT EXISTS subscription_seen (
    subscription_id INTEGER NOT NULL REFERENCES subscriptions(id) ON DELETE CASCADE,
    video_id        TEXT NOT NULL,
    published       INTEGER,                       -- approximate upload time (unix)
    PRIMARY KEY (subscription_id, video_id)
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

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


def _add_column(conn, table: str, column: str, decl: str) -> bool:
    columns = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
    if column in columns:
        return False
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    return True


def _migrate_subscriptions(conn) -> None:
    """Bring subscriptions made by earlier versions up to date."""
    if _add_column(conn, "subscriptions", "back_mode", "TEXT NOT NULL DEFAULT 'days'"):
        # Earlier versions had only "back catalog: yes/no".
        conn.execute("UPDATE subscriptions SET back_mode = CASE backfill WHEN 1 THEN 'all' ELSE 'none' END")
    _add_column(conn, "subscriptions", "back_days", "INTEGER NOT NULL DEFAULT 365")
    _add_column(conn, "subscriptions", "back_count", "INTEGER NOT NULL DEFAULT 50")
    _add_column(conn, "subscriptions", "back_since", "TEXT")
    _add_column(conn, "subscriptions", "needs_full", "INTEGER NOT NULL DEFAULT 0")
    _add_column(conn, "subscription_seen", "published", "INTEGER")


def _migrate_videos_and_jobs(conn) -> None:
    _add_column(conn, "videos", "tags_edited", "INTEGER NOT NULL DEFAULT 0")
    # 'fetch': collect a link. 'summarize': write the AI summary for a video already collected.
    _add_column(conn, "jobs", "kind", "TEXT NOT NULL DEFAULT 'fetch'")
    # Earlier versions copied the start of the YouTube description into the
    # summary. The description has its own field, so the summary now holds
    # only AI-written or hand-written text.
    conn.execute(
        "UPDATE videos SET summary = NULL, summary_source = NULL WHERE summary_source = 'description'"
    )


def init() -> None:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    with session() as conn:
        conn.executescript(SCHEMA)
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(jobs)")}
        if "title" not in columns:  # databases made before jobs kept their title
            conn.execute("ALTER TABLE jobs ADD COLUMN title TEXT")
        if "priority" not in columns:  # 0: added by you, 1: from a subscription
            conn.execute("ALTER TABLE jobs ADD COLUMN priority INTEGER NOT NULL DEFAULT 0")
        _migrate_subscriptions(conn)
        _migrate_videos_and_jobs(conn)
        conn.execute(
            "UPDATE subscriptions SET status='new', message='restarted' WHERE status='checking'"
        )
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
        record["tags_edited"] = existing["tags_edited"]
        if existing["tags_edited"]:
            record["tags"] = existing["tags"]
        keep = existing.get("summary_source") == "manual" or (
            existing.get("summary_source") == "claude" and record.get("summary_source") != "claude"
        )
        if keep:  # never replace your own summary, or an AI one with nothing
            record["summary"] = existing["summary"]
            record["summary_source"] = existing["summary_source"]
            record["key_points"] = existing["key_points"]
            if not existing["tags_edited"]:
                record["tags"] = existing["tags"]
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


# Column weights for ranking: video_id, title, channel, tags, summary, transcript.
BM25_WEIGHTS = "0.0, 10.0, 5.0, 5.0, 3.0, 1.0"


def _fts_query(text: str) -> str:
    # Quote each word so punctuation in the search box can't break FTS syntax.
    words = [w.replace('"', "") for w in text.split()]
    return " ".join(f'"{w}"' for w in words if w)


MATCH_START, MATCH_END = "\x02", "\x03"

SORTS = {
    "added": ("Recently added", "v.added_at DESC"),
    "newest": ("Newest on YouTube", "v.upload_date DESC, v.added_at DESC"),
    "oldest": ("Oldest on YouTube", "v.upload_date ASC, v.added_at DESC"),
    "title": ("Title", "lower(v.title)"),
    "longest": ("Longest", "v.duration DESC"),
}


def list_videos(conn, q: str = "", tag: str = "", channel_id: str = "", sort: str = "",
                since: str = "", until: str = "") -> list[dict]:
    """Videos newest first, or by relevance when searching.

    A search also returns `snippet`: the best-matching stretch of the transcript,
    with each matched word between MATCH_START and MATCH_END.
    """
    sql = (
        "SELECT v.*, snippet(videos_fts, 5, char(2), char(3), ' … ', 32) AS snippet FROM videos v"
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
    if channel_id:
        where.append("v.channel_url = ?")
        params.append(channel_url(channel_id))
    if since:  # YouTube upload date, YYYY-MM-DD, inclusive
        where.append("v.upload_date >= ?")
        params.append(since)
    if until:
        where.append("v.upload_date <= ?")
        params.append(until)
    if where:
        sql += " WHERE " + " AND ".join(where)
    if sort in SORTS:
        sql += " ORDER BY " + SORTS[sort][1]
    else:  # best match when searching, otherwise newest added
        if q.strip():
            # Best match: the exact phrase in the title first, then every word in
            # the title, then relevance with title hits weighted far above
            # transcript hits (a long transcript mentions almost everything).
            phrase = " ".join(q.lower().split())
            words = [w for w in phrase.split() if w]
            sql += (
                " ORDER BY instr(lower(v.title), ?) = 0, "
                + "(" + " + ".join("(instr(lower(v.title), ?) = 0)" for _ in words) + "), "
                + f"bm25(videos_fts, {BM25_WEIGHTS}), v.added_at DESC"
            )
            params += [phrase, *words]
        else:
            sql += " ORDER BY v.added_at DESC"
    return [video_dict(r) for r in conn.execute(sql, params).fetchall()]


def creators(conn) -> list[dict]:
    """Every channel in the catalog with its video count and date range."""
    rows = conn.execute(
        "SELECT v.channel, v.channel_url, count(*) AS n, max(v.upload_date) AS latest, "
        "min(v.upload_date) AS earliest, s.handle, s.id IS NOT NULL AS followed "
        "FROM videos v LEFT JOIN subscriptions s "
        "  ON v.channel_url = 'https://www.youtube.com/channel/' || s.channel_id "
        "WHERE v.channel_url LIKE '%/channel/%' GROUP BY v.channel_url ORDER BY lower(v.channel)"
    ).fetchall()
    return [{"name": r["channel"], "id": r["channel_url"].rsplit("/", 1)[1], "n": r["n"],
             "latest": r["latest"], "earliest": r["earliest"], "handle": r["handle"],
             "followed": bool(r["followed"])} for r in rows]


def all_tags(conn) -> list[tuple[str, int]]:
    rows = conn.execute(
        "SELECT value AS tag, count(*) AS n FROM videos, json_each(videos.tags) "
        "GROUP BY lower(value) ORDER BY n DESC, tag"
    ).fetchall()
    return [(r["tag"], r["n"]) for r in rows]


# --- jobs -------------------------------------------------------------------

def add_job(conn, url: str, priority: int = 0, title: str | None = None, kind: str = "fetch",
            video_id: str | None = None) -> int:
    stamp = now()
    cur = conn.execute(
        "INSERT INTO jobs (url, priority, title, kind, video_id, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (url, priority, title, kind, video_id, stamp, stamp),
    )
    return cur.lastrowid


def queue_summaries(conn, video_ids: list[str], priority: int) -> int:
    """Queue AI summaries for videos already in the catalog, skipping ones already waiting."""
    pending = {r["video_id"] for r in conn.execute(
        "SELECT video_id FROM jobs WHERE kind = 'summarize' AND status IN ('queued', 'running')")}
    count = 0
    for vid in video_ids:
        if vid in pending:
            continue
        video = get_video(conn, vid)
        if video:
            add_job(conn, video["url"], priority=priority, title=video["title"], kind="summarize", video_id=vid)
            count += 1
    return count


def without_ai_summary(conn) -> dict:
    """Videos with a transcript but no AI or hand-written summary, and their size."""
    row = conn.execute(
        "SELECT count(*) AS n, coalesce(sum(word_count), 0) AS words FROM videos "
        "WHERE summary_source IS NULL AND word_count > 0"
    ).fetchone()
    ids = [r["id"] for r in conn.execute(
        "SELECT id FROM videos WHERE summary_source IS NULL AND word_count > 0 ORDER BY added_at DESC")]
    return {"count": row["n"], "words": row["words"], "ids": ids}


def job_pending(conn, url: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM jobs WHERE url = ? AND status IN ('queued', 'running')", (url,)
    ).fetchone() is not None


def next_job(conn) -> dict | None:
    # Links you add go ahead of videos collected from subscriptions.
    row = conn.execute(
        "SELECT * FROM jobs WHERE status='queued' ORDER BY priority, id LIMIT 1"
    ).fetchone()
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
        "SELECT count(*) FROM jobs WHERE status = 'running' OR (status = 'queued' AND "
        "(priority < ? OR (priority = ? AND id < ?)))",
        (job["priority"], job["priority"], job_id),
    ).fetchone()[0] if job["status"] == "queued" else 0
    return job


def recent_jobs(conn, finished: int = 5, waiting: int = 10) -> list[dict]:
    """Running and the next `waiting` queued jobs, then the latest `finished` done or failed ones."""
    base = JOB_SELECT
    active = conn.execute(
        base + "WHERE j.status IN ('running', 'queued') "
        "ORDER BY j.status = 'queued', j.priority, j.id LIMIT ?",
        (waiting,),
    ).fetchall()
    done = conn.execute(
        base + "WHERE j.status IN ('done', 'error') ORDER BY j.updated_at DESC, j.id DESC LIMIT ?",
        (finished,),
    ).fetchall()
    return [dict(r) for r in active] + [dict(r) for r in done]


def queued_count(conn) -> int:
    return conn.execute("SELECT count(*) FROM jobs WHERE status = 'queued'").fetchone()[0]


def jobs_missing_title(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT id, url FROM jobs WHERE title IS NULL AND video_id IS NOT NULL AND status = 'done'"
    ).fetchall()
    return [dict(r) for r in rows]


def queue_view(conn, waiting_limit: int = 100) -> dict:
    """Everything the Queue page shows."""
    def rows(where: str, order: str, limit: int | None = None, params=()):
        sql = JOB_SELECT + f"WHERE {where} ORDER BY {order}" + (f" LIMIT {int(limit)}" if limit else "")
        return [dict(r) for r in conn.execute(sql, params)]

    counts = {r["status"]: r["n"] for r in conn.execute("SELECT status, count(*) AS n FROM jobs GROUP BY status")}
    return {
        "running": rows("j.status = 'running'", "j.id"),
        "waiting": rows("j.status = 'queued'", "j.priority, j.id", waiting_limit),
        "failed": rows("j.status = 'error'", "j.updated_at DESC"),
        "finished": rows("j.status = 'done'", "j.updated_at DESC, j.id DESC", 20),
        "counts": counts,
    }


def remove_job(conn, job_id: int) -> None:
    conn.execute("DELETE FROM jobs WHERE id = ? AND status != 'running'", (job_id,))


def bump_job(conn, job_id: int) -> None:
    """Move a waiting job to the front of the queue."""
    conn.execute("UPDATE jobs SET priority = -1, updated_at = ? WHERE id = ? AND status = 'queued'",
                 (now(), job_id))


def clear_waiting(conn) -> int:
    return conn.execute("DELETE FROM jobs WHERE status = 'queued'").rowcount


def clear_failed(conn) -> int:
    return conn.execute("DELETE FROM jobs WHERE status = 'error'").rowcount


def clear_finished_jobs(conn) -> None:
    conn.execute("DELETE FROM jobs WHERE status IN ('done', 'error')")


# --- subscriptions ----------------------------------------------------------

SUB_FIELDS = ("include_videos", "include_streams", "include_shorts",
              "back_mode", "back_days", "back_count", "back_since")


def channel_url(channel_id: str) -> str:
    return f"https://www.youtube.com/channel/{channel_id}"


def add_subscription(conn, channel_id: str, name: str, handle: str | None, rules: dict) -> tuple[int, bool]:
    """Follow a channel with the given rules. Returns (id, created)."""
    existing = conn.execute("SELECT id FROM subscriptions WHERE channel_id = ?", (channel_id,)).fetchone()
    if existing:
        return existing["id"], False
    values = {k: rules[k] for k in SUB_FIELDS}
    columns = ["channel_id", "name", "handle", "created_at", *values]
    cur = conn.execute(
        f"INSERT INTO subscriptions ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
        [channel_id, name, handle, now(), *values.values()],
    )
    return cur.lastrowid, True


def get_subscription(conn, sub_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM subscriptions WHERE id = ?", (sub_id,)).fetchone()
    return dict(row) if row else None


def list_subscriptions(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT s.*, "
        "(SELECT count(*) FROM videos v WHERE v.channel_url = "
        "  'https://www.youtube.com/channel/' || s.channel_id) AS collected, "
        "(SELECT count(*) FROM jobs j JOIN subscription_seen ss ON ss.subscription_id = s.id "
        "  AND j.url = 'https://www.youtube.com/watch?v=' || ss.video_id "
        "  WHERE j.status IN ('queued', 'running')) AS waiting "
        "FROM subscriptions s ORDER BY lower(s.name)"
    ).fetchall()
    return [dict(r) for r in rows]


def update_subscription(conn, sub_id: int, **fields) -> None:
    conn.execute(
        f"UPDATE subscriptions SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?",
        [*fields.values(), sub_id],
    )


def _watch(video_id_sql: str) -> str:
    return f"'https://www.youtube.com/watch?v=' || {video_id_sql}"


def drop_waiting(conn, sub_id: int, video_ids: list[str]) -> int:
    """Take videos of this subscription out of the queue (if not started) and forget them."""
    dropped = 0
    for vid in video_ids:
        removed = conn.execute(
            "DELETE FROM jobs WHERE status = 'queued' AND priority = 1 AND url = ?",
            (f"https://www.youtube.com/watch?v={vid}",),
        ).rowcount
        if removed:  # only forget videos we took back; collected ones stay remembered
            conn.execute("DELETE FROM subscription_seen WHERE subscription_id = ? AND video_id = ?",
                         (sub_id, vid))
            dropped += 1
    return dropped


def delete_subscription(conn, sub_id: int) -> None:
    """Stop following a channel. Videos already collected stay; queued ones are dropped."""
    conn.execute(
        "DELETE FROM jobs WHERE status = 'queued' AND priority = 1 AND url IN ("
        f"  SELECT {_watch('video_id')} FROM subscription_seen WHERE subscription_id = ?)",
        (sub_id,),
    )
    conn.execute("DELETE FROM subscription_seen WHERE subscription_id = ?", (sub_id,))
    conn.execute("DELETE FROM subscriptions WHERE id = ?", (sub_id,))


def seen(conn, sub_id: int) -> dict[str, int | None]:
    rows = conn.execute(
        "SELECT video_id, published FROM subscription_seen WHERE subscription_id = ?", (sub_id,)
    )
    return {r["video_id"]: r["published"] for r in rows}


def mark_seen(conn, sub_id: int, videos) -> None:
    """videos: iterable of (video_id, published)."""
    conn.executemany(
        "INSERT INTO subscription_seen (subscription_id, video_id, published) VALUES (?, ?, ?) "
        "ON CONFLICT(subscription_id, video_id) DO UPDATE SET published = excluded.published",
        [(sub_id, vid, published) for vid, published in videos],
    )


def subscriptions_due(conn, older_than: str) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM subscriptions WHERE active = 1 AND status != 'checking' "
        "AND (last_checked IS NULL OR last_checked < ? OR status = 'new') ORDER BY id",
        (older_than,),
    ).fetchall()
    return [dict(r) for r in rows]
