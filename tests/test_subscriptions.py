import importlib

import pytest


@pytest.fixture()
def subs(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    from app import config, db, subscriptions, worker
    importlib.reload(config)
    db.init()
    monkeypatch.setattr(worker, "wake", lambda: None)
    channel = {"videos": [("v3", "Third"), ("v2", "Second"), ("v1", "First")], "streams": [], "shorts": [("s1", "Short")]}
    monkeypatch.setattr(subscriptions, "list_tab", lambda cid, tab, limit: list(channel[tab]))
    return db, subscriptions, channel


def _follow(db, backfill):
    with db.session() as conn:
        return db.add_subscription(conn, "UCx", "Someone", "@someone", include_videos=True,
                                   include_streams=True, include_shorts=False, backfill=backfill)


def _queued(db):
    with db.session() as conn:
        return [r["url"][-2:] for r in conn.execute("SELECT url FROM jobs WHERE status='queued' ORDER BY id")]


def test_back_catalog_then_only_new_uploads(subs):
    db, subscriptions, channel = subs
    sub_id = _follow(db, backfill=True)
    subscriptions.check(sub_id)
    assert _queued(db) == ["v1", "v2", "v3"]  # oldest first, no Shorts

    channel["videos"].insert(0, ("v4", "Fourth"))
    subscriptions.check(sub_id)
    assert _queued(db) == ["v1", "v2", "v3", "v4"]


def test_without_back_catalog_only_new_uploads(subs):
    db, subscriptions, channel = subs
    sub_id = _follow(db, backfill=False)
    subscriptions.check(sub_id)
    assert _queued(db) == []
    channel["videos"].insert(0, ("v4", "Fourth"))
    subscriptions.check(sub_id)
    assert _queued(db) == ["v4"]


def test_deleted_video_is_not_collected_again(subs):
    db, subscriptions, _ = subs
    sub_id = _follow(db, backfill=True)
    subscriptions.check(sub_id)
    with db.session() as conn:
        conn.execute("DELETE FROM jobs")  # as if processed, then removed from the catalog
    subscriptions.check(sub_id)
    assert _queued(db) == []


def test_your_links_go_first_and_unfollow_drops_waiting(subs):
    db, subscriptions, _ = subs
    sub_id = _follow(db, backfill=True)
    subscriptions.check(sub_id)
    with db.session() as conn:
        db.add_job(conn, "https://www.youtube.com/watch?v=mine")
        assert db.next_job(conn)["url"].endswith("mine")
        db.delete_subscription(conn, sub_id)
    assert _queued(db) == []
