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
        "summary_source": "description", "key_points": ["Use the right screwdriver."],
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
