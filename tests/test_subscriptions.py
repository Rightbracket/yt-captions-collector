import importlib
import time

import pytest

DAY = 86400
NOW = time.time()


@pytest.fixture()
def subs(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    from app import config, db, subscriptions, worker
    importlib.reload(config)
    db.init()
    monkeypatch.setattr(worker, "wake", lambda: None)
    # Newest first, like YouTube: one video a month for two years.
    channel = {
        "videos": [(f"v{i:02d}", f"Video {i}", int(NOW - i * 30 * DAY)) for i in range(1, 25)],
        "streams": [],
        "shorts": [("s1", "Short", int(NOW - DAY))],
    }
    monkeypatch.setattr(subscriptions, "list_tab", lambda cid, tab, limit: list(channel[tab]))
    return db, subscriptions, channel


def _follow(db, subscriptions, **rules):
    with db.session() as conn:
        sub_id, _ = db.add_subscription(conn, "UCx", "Someone", "@someone",
                                        subscriptions.clean_rules(rules))
    return sub_id


def _queued(db):
    with db.session() as conn:
        return sorted(r["url"][-3:] for r in conn.execute("SELECT url FROM jobs WHERE status='queued'"))


def _edit(db, sub_id, subscriptions, **rules):
    with db.session() as conn:
        sub = db.get_subscription(conn, sub_id)
        db.update_subscription(conn, sub_id, **subscriptions.clean_rules(rules, base=sub), needs_full=1)


def test_default_is_one_year_without_shorts(subs):
    db, subscriptions, _ = subs
    sub_id = _follow(db, subscriptions)  # defaults
    subscriptions.check(sub_id)
    assert _queued(db) == [f"v{i:02d}" for i in range(1, 13)]  # 12 months back


def test_new_uploads_are_always_collected(subs):
    db, subscriptions, channel = subs
    sub_id = _follow(db, subscriptions, back_mode="none")
    subscriptions.check(sub_id)
    assert _queued(db) == []
    channel["videos"].insert(0, ("v00", "Brand new", int(NOW)))
    subscriptions.check(sub_id)
    assert _queued(db) == ["v00"]


def test_latest_n_videos(subs):
    db, subscriptions, _ = subs
    sub_id = _follow(db, subscriptions, back_mode="count", back_count="3")
    subscriptions.check(sub_id)
    assert _queued(db) == ["v01", "v02", "v03"]


def test_widening_queues_more_and_narrowing_takes_back(subs):
    db, subscriptions, _ = subs
    sub_id = _follow(db, subscriptions, back_mode="count", back_count="3")
    subscriptions.check(sub_id)
    _edit(db, sub_id, subscriptions, back_mode="all")
    subscriptions.check(sub_id)
    assert len(_queued(db)) == 24
    _edit(db, sub_id, subscriptions, back_mode="days", back_days="65")
    subscriptions.check(sub_id)
    assert _queued(db) == ["v01", "v02"]


def test_deleted_video_is_not_collected_again(subs):
    db, subscriptions, _ = subs
    sub_id = _follow(db, subscriptions, back_mode="count", back_count="2")
    subscriptions.check(sub_id)
    with db.session() as conn:
        conn.execute("DELETE FROM jobs")  # as if processed, then removed from the catalog
    subscriptions.check(sub_id)
    assert _queued(db) == []


def test_rules_are_validated(subs):
    _, subscriptions, _ = subs
    with pytest.raises(ValueError):
        subscriptions.clean_rules({"back_mode": "since", "back_since": ""})
    with pytest.raises(ValueError):
        subscriptions.clean_rules({"include_videos": "0", "include_streams": "0", "include_shorts": "0"})
    assert subscriptions.describe(subscriptions.clean_rules({})) == "the last year"


def test_your_links_go_first_and_unfollow_drops_waiting(subs):
    db, subscriptions, _ = subs
    sub_id = _follow(db, subscriptions)
    subscriptions.check(sub_id)
    with db.session() as conn:
        db.add_job(conn, "https://www.youtube.com/watch?v=mine")
        assert db.next_job(conn)["url"].endswith("mine")
        db.delete_subscription(conn, sub_id)
    assert _queued(db) == []


def test_settings_override_defaults(subs):
    from app import settings
    settings.save({"default_back_mode": "count", "default_back_count": "7", "check_hours": "0.5"})
    assert settings.get("default_back_count") == 7
    assert settings.get("check_hours") == 0.5
    settings.save({"anthropic_api_key": ""})  # blank keeps whatever is there
    assert settings.get("anthropic_api_key") == ""
    settings.save({"anthropic_api_key": "sk-ant-test-1234"})
    assert settings.masked(settings.get("anthropic_api_key")) == "…1234"
