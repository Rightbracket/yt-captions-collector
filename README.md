# YT Captions Collector

Paste a YouTube link into a web page; the video goes into a searchable catalog
(title, channel, URL, date, tags, short summary) and its captions are saved as a
readable text file. Everything runs in Docker; nothing is installed on the Mac.

## Start it

```bash
cp .env.example .env      # optional: add ANTHROPIC_API_KEY for real summaries
docker compose up -d --build
open http://localhost:8765
```

Stop with `docker compose down`. Your data stays in `./data`.

## What it does with a link

1. Reads the video's details with [yt-dlp](https://github.com/yt-dlp/yt-dlp).
2. Takes the best caption track: captions written by a person in your language
   first, then YouTube's auto-generated captions, then the video's own language.
3. If a video has no captions at all, downloads the audio and transcribes it with
   Whisper ([faster-whisper](https://github.com/SYSTRAN/faster-whisper), on CPU).
   The model (~500 MB for `small`) downloads into `data/models` the first time.
4. Writes a summary, key points, and tags. With `ANTHROPIC_API_KEY` set, Claude
   writes them from the full transcript. Without it, the summary is the opening
   of the YouTube description and the tags are YouTube's own.
5. Saves `data/transcripts/<Channel>/<date> - <Title> [<id>].txt`, with the
   details and summary at the top and the transcript in timestamped paragraphs.

Playlist and channel links queue every video in them (up to `MAX_PLAYLIST_ITEMS`).
Videos already in the catalog are skipped.

## Following creators

On the **Following** page, paste a channel link, an @handle, or any video from
that creator. The app then:

- collects everything they've already posted (on by default; untick
  "Also collect everything they've already posted" to only collect new uploads),
- checks the channel every 6 hours (`SUBSCRIPTION_CHECK_HOURS`) and collects
  each new upload,
- collects videos and past live streams by default, and Shorts if you tick them.

Links you add by hand always go ahead of followed-channel videos in the queue,
and followed videos are spaced `JOB_DELAY_SECONDS` apart so a large back catalog
doesn't hammer YouTube. A video you delete is not collected again. Each creator
can be checked now, paused, or unfollowed; unfollowing keeps what's already
collected. Click a creator's name to see only their videos.

## The web page

- **Add**: paste one or many links. A queue shows each job as it runs.
- **Search**: full-text over titles, summaries, tags, and transcripts. Click a tag
  to filter.
- **Video page**: key points, the transcript with timestamps that jump to that
  moment on YouTube, and a form to edit the summary, tags, and notes. Your edits
  are kept when a video is re-fetched.
- **Bookmarklet** at the bottom of the main page: drag it to the bookmarks bar
  and click it on any YouTube page to add that video.

## Files in `data/`

| Path | What |
|---|---|
| `transcripts/…/*.txt` | One text file per video |
| `catalog.md` | Readable index of every video, newest first |
| `catalog.json` | The same catalog as JSON |
| `catalog.db` | SQLite database the app runs on |
| `models/` | Whisper model cache |
| `cookies.txt` | Optional: a Netscape cookie file, for age-restricted or members-only videos |

## Settings

All in `.env` (see `.env.example`): port, Claude key and model, caption
languages, Whisper on or off and its model size, and playlist size. Set
`WITH_WHISPER=0` and rebuild for an image without Whisper.

## For LLMs: TOON

The catalog is served read-only in [TOON](https://toonformat.dev) (Token-Oriented
Object Notation, spec 4.4), which carries the same data as JSON in fewer tokens.
Point an LLM or agent at `http://localhost:8765/toon`: that page lists the calls.

```text
GET /toon                     what's here and how to call it
GET /toon/videos?limit=&offset=&tag=
GET /toon/search?q=&tag=&limit=    best matches first, with the matching transcript passage
GET /toon/tags
GET /toon/videos/{id}?transcript=false
```

Lists come back as one table, for example:

```text
videos[2]{id,title,channel,date,duration,tags,summary}:
  aircAruvnKk,But what is a neural network? | Deep learning chapter 1,3Blue1Brown,...
```

Responses use the media type `text/toon; charset=utf-8`.

## JSON API

```text
POST /api/videos        {"url": "..."}  -> {"job_id": n}
GET  /api/jobs
GET  /api/videos?q=&tag=
GET  /api/videos/{id}   (includes the transcript)
```

## When YouTube downloads start failing

YouTube changes often and yt-dlp catches up within days. Rebuild to get the
newest yt-dlp:

```bash
docker compose build --pull --no-cache && docker compose up -d
```

## Tests

```bash
docker compose run --rm --no-deps yt-captions-collector python -m pytest -q tests
```
