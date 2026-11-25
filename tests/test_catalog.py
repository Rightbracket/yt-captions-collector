import importlib

import pytest


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    from app import config, db, library
    importlib.reload(config)
    db.init()
    return db, library, tmp_path


def _video(**extra):
    video = {
        "id": "abc123", "url": "https://www.youtube.com/watch?v=abc123", "title": "How/To: Fix *Things*",
        "channel": "Some Channel", "channel_url": None, "upload_date": "2024-05-01", "duration": 125,
        "description": "", "youtube_tags": ["a"], "tags": ["repair", "diy"], "summary": "About fixing.",
        "summary_source": "claude", "key_points": ["Use the right screwdriver."],
        "caption_source": "manual", "caption_lang": "en",
        "transcript": "[00:00] Today we fix a hinge.", "word_count": 5,
    }
    video.update(extra)
    return video


def test_save_search_and_write_file(store):
    db, library, root = store
    with db.session() as conn:
        db.save_video(conn, _video())
        library.write(conn, "abc123")
        assert [v["id"] for v in db.list_videos(conn, q="hinge")] == ["abc123"]
        assert db.list_videos(conn, q="nothing-like-this") == []
        assert [v["id"] for v in db.list_videos(conn, tag="DIY")] == ["abc123"]
        video = db.get_video(conn, "abc123")
    path = root / video["transcript_path"]
    assert path.name == "2024-05-01 - HowTo Fix Things [abc123].txt"
    text = path.read_text()
    assert "Key points:\n- Use the right screwdriver." in text
    assert (root / "catalog.json").is_file() and (root / "catalog.md").is_file()


def test_reprocess_keeps_your_edits(store):
    db, library, _ = store
    with db.session() as conn:
        db.save_video(conn, _video())
        db.update_video(conn, "abc123", tags=["mine"], summary="My words", summary_source="manual", notes="n")
        db.save_video(conn, _video(tags=["auto"], summary="New auto summary"))
        video = db.get_video(conn, "abc123")
    assert video["tags"] == ["mine"]
    assert video["summary"] == "My words"
    assert video["notes"] == "n"


def test_search_survives_punctuation(store):
    db, _, _ = store
    with db.session() as conn:
        db.save_video(conn, _video())
        assert db.list_videos(conn, q='fix "hinge') != []


def test_job_keeps_title_after_video_is_removed(store):
    db, _, _ = store
    with db.session() as conn:
        db.save_video(conn, _video())
        job_id = db.add_job(conn, "https://www.youtube.com/watch?v=abc123")
        db.set_job(conn, job_id, status="done", video_id="abc123")  # an older job, no title stored
        db.delete_video(conn, "abc123")
        job = db.recent_jobs(conn)[0]
    assert job["title"] == "How/To: Fix *Things*"
    assert not job["in_catalog"]


def test_title_matches_rank_above_transcript_mentions(store):
    db, _, _ = store
    with db.session() as conn:
        # Many transcript mentions of every word, but not the title.
        noisy = "[00:00] " + " ".join(["the man who calls bs on ai"] * 50)
        db.save_video(conn, _video(id="noisy00000a", title="Something else entirely", transcript=noisy))
        db.save_video(conn, _video(id="target0000a", title="The Man Who Calls BS On AI: They're Lying",
                                   transcript="[00:00] An interview about tech."))
        db.save_video(conn, _video(id="partial000a", title="Calls about AI from a man", transcript=noisy))
        ids = [v["id"] for v in db.list_videos(conn, q="The Man Who Calls BS On AI")]
    assert ids[0] == "target0000a"


def test_summarize_existing_video_keeps_your_tags(store, monkeypatch):
    db, library, _ = store
    from app import settings, summarize, worker
    settings.save({"anthropic_api_key": "sk-ant-test", "summaries_enabled": "1"})
    monkeypatch.setattr(summarize, "_claude", lambda video, transcript: {
        "summary": "AI words.", "key_points": ["One."], "tags": ["ai-tag"], "source": "claude"})
    with db.session() as conn:
        db.save_video(conn, _video(summary=None, summary_source=None, key_points=[]))
        assert db.without_ai_summary(conn)["count"] == 1
        db.queue_summaries(conn, ["abc123"], priority=1)
        db.queue_summaries(conn, ["abc123"], priority=1)  # not queued twice
        job = db.next_job(conn)
        assert conn.execute("SELECT count(*) FROM jobs").fetchone()[0] == 1
    worker.process(job)
    with db.session() as conn:
        video = db.get_video(conn, "abc123")
        assert (video["summary"], video["summary_source"], video["tags"]) == ("AI words.", "claude", ["ai-tag"])
        assert db.without_ai_summary(conn)["count"] == 0
        # Tags you edit survive the next regeneration.
        db.update_video(conn, "abc123", tags=["mine"], tags_edited=1)
        db.queue_summaries(conn, ["abc123"], priority=1)
        job = db.next_job(conn)
    worker.process(job)
    with db.session() as conn:
        assert db.get_video(conn, "abc123")["tags"] == ["mine"]


def test_summary_without_key_fails_clearly(store):
    db, _, _ = store
    from app import summarize
    with pytest.raises(summarize.SummaryError, match="API key"):
        summarize.summarize(_video(), "some transcript", strict=True)
