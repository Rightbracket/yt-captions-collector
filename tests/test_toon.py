import importlib

import pytest
from toon_format import decode

from tests.test_catalog import _video


@pytest.fixture()
def llm(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    from app import config, db, llm
    importlib.reload(config)
    db.init()
    with db.session() as conn:
        db.save_video(conn, _video())
        db.save_video(conn, _video(id="zzz999", title="Other, with: punctuation", tags=[],
                                   transcript="[00:00] Nothing about doors."))
    return llm


def body(response):
    assert response.media_type.startswith("text/toon")
    return response.body.decode()


def test_video_list_is_a_table(llm):
    text = body(llm.videos())
    assert "videos[2]{id,title,channel,date,duration,tags,summary,description}:" in text
    data = decode(text)
    assert data["total"] == 2
    assert {v["id"] for v in data["videos"]} == {"abc123", "zzz999"}
    assert next(v for v in data["videos"] if v["id"] == "zzz999")["title"] == "Other, with: punctuation"


def test_search_returns_matching_passage(llm):
    data = decode(body(llm.search(q="hinge")))
    assert [v["id"] for v in data["videos"]] == ["abc123"]
    assert "**hinge**" in data["videos"][0]["match"]


def test_one_video_with_transcript(llm):
    data = decode(body(llm.video("abc123")))
    assert data["tags"] == ["repair", "diy"]
    assert data["key_points"] == ["Use the right screwdriver."]
    assert data["transcript"] == ["[00:00] Today we fix a hinge."]
    assert "transcript" not in decode(body(llm.video("abc123", transcript=False)))


def test_tags_and_missing_video(llm):
    assert decode(body(llm.tags()))["tags"][0] == {"tag": "diy", "videos": 1}
    with pytest.raises(Exception):
        llm.video("nope")


def test_filter_by_creator_date_and_sort(llm):
    from app import db
    with db.session() as conn:
        db.save_video(conn, _video(id="new0000000a", title="Newer one", channel="Other Channel",
                                   channel_url="https://www.youtube.com/channel/UCother", upload_date="2026-11-20"))
        db.update_video(conn, "abc123", channel_url="https://www.youtube.com/channel/UCsome")
    data = decode(body(llm.videos(limit=1)))
    assert data["videos"][0]["id"] == "new0000000a"  # newest upload first
    data = decode(body(llm.videos(creator="some channel")))
    assert [v["id"] for v in data["videos"]] == ["abc123"]
    data = decode(body(llm.videos(since="2026-01-01")))
    assert [v["id"] for v in data["videos"]] == ["new0000000a"]
    data = decode(body(llm.search(q="hinge", creator="other")))  # both say "hinge"; one is Other's
    assert [v["id"] for v in data["videos"]] == ["new0000000a"]
    creators = decode(body(llm.creators()))["creators"]
    assert {c["name"] for c in creators} == {"Some Channel", "Other Channel"}
    with pytest.raises(Exception, match="No creator"):
        llm.videos(creator="nobody")
    with pytest.raises(Exception, match="sort must be"):
        llm.videos(sort="random")
