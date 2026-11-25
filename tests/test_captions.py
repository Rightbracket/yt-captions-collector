import json

from app import captions


def test_json3_parsing_skips_empty_events():
    raw = json.dumps({"events": [
        {"tStartMs": 0, "segs": [{"utf8": "Hello"}, {"utf8": " world"}]},
        {"tStartMs": 1500, "aAppend": 1, "segs": [{"utf8": "\n"}]},
        {"tStartMs": 2000, "segs": [{"utf8": "again."}]},
        {"tStartMs": 3000},
    ]})
    assert captions.parse_json3(raw) == [(0.0, "Hello world"), (2.0, "again.")]


def test_vtt_drops_rolling_duplicates():
    raw = """WEBVTT

00:00:00.000 --> 00:00:02.000 align:start position:0%
<c>first</c><00:00:01.000><c> line</c>

00:00:02.000 --> 00:00:04.000
first line
second line

00:00:04.000 --> 00:00:06.000
second line
third &amp; last
"""
    assert captions.parse_vtt(raw) == [
        (0.0, "first line"), (2.0, "second line"), (4.0, "third & last"),
    ]


def test_paragraphs_break_on_sentences_after_target():
    segs = [(float(t), f"word{t}.") for t in range(0, 100, 10)]
    text = captions.paragraphs(segs, target=30, limit=60)
    paras = text.split("\n\n")
    assert paras[0].startswith("[00:00] word0.")
    assert paras[1].startswith("[00:30] ")
    assert captions.strip_timestamps(text).startswith("word0.")


def test_timestamp_formats():
    assert captions.timestamp(65) == "01:05"
    assert captions.timestamp(3725) == "1:02:05"


def test_pick_track_prefers_manual_then_original_auto():
    info = {
        "language": "en",
        "subtitles": {"live_chat": [{"ext": "json"}]},
        "automatic_captions": {"de": [{"ext": "json3", "url": "x"}], "en": [{"ext": "json3", "url": "y"}]},
    }
    assert captions.pick_track(info, ["en"])[:2] == ("auto", "en")

    info["subtitles"]["en-US"] = [{"ext": "vtt", "url": "z"}]
    assert captions.pick_track(info, ["en"])[:2] == ("manual", "en-US")


def test_pick_track_foreign_video():
    info = {
        "language": "de",
        "subtitles": {},
        "automatic_captions": {"de-orig": [{"ext": "json3", "url": "a"}], "en": [{"ext": "json3", "url": "b"}]},
    }
    assert captions.pick_track(info, ["en"])[:2] == ("auto", "de")
    assert captions.pick_track({"subtitles": {}, "automatic_captions": {}}, ["en"]) is None


def test_pick_format_order():
    assert captions.pick_format([{"ext": "vtt", "url": "v"}, {"ext": "json3", "url": "j"}])["ext"] == "json3"
    assert captions.pick_format([{"ext": "srt"}]) is None


def test_channel_urls_are_recognized():
    from app import youtube
    for url in ("https://www.youtube.com/@examplecreator", "https://www.youtube.com/@examplecreator/videos",
                "https://youtube.com/channel/UCYO_jab_esuFRV4b17AJtAw", "https://www.youtube.com/c/Name/",
                "https://m.youtube.com/@someone?si=abc"):
        assert youtube.is_channel_url(url), url
    for url in ("https://www.youtube.com/watch?v=jNQXAC9IVRw", "https://www.youtube.com/playlist?list=PL1",
                "https://www.youtube.com/@examplecreator/playlists"):
        assert not youtube.is_channel_url(url), url


def test_playlist_skips_channel_tabs():
    from app import youtube
    info = {"entries": [
        {"id": "UCYO_jab_esuFRV4b17AJtAw", "title": "X - Videos"},  # a tab, no url key
        {"id": "jNQXAC9IVRw", "ie_key": "Youtube"},
    ]}
    assert youtube.playlist_urls(info) == ["https://www.youtube.com/watch?v=jNQXAC9IVRw"]
