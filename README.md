# YT Captions Collector

Paste a YouTube link into a web page; the video goes into a searchable catalog
(title, channel, URL, date, tags, short summary) and its captions are saved as a
readable text file. Everything runs in Docker; nothing is installed on the Mac.

![The catalog page: add box, search and filters, and collected videos with summaries and tags](docs/catalog.png)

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

Playlist links queue every video in them (up to `MAX_PLAYLIST_ITEMS`). Channel links follow
the creator (see below).
Videos already in the catalog are skipped.

## Following creators

Paste a channel link (like `https://www.youtube.com/@3blue1brown`) into the add
box or the bookmarklet, or use the **Following** page, which also takes an
@handle or any video from that creator and lets you choose what to collect.

For each creator you choose how far back to go into their past videos: the last
N days (default: one year), their latest N videos, everything since a date,
everything, or nothing old. New uploads after you follow are always collected.
You also choose videos, past live streams, and Shorts (Shorts are off by
default). Change any of this later with "Edit what's collected": going further
back queues the extra videos, and going less far takes waiting ones back out.

Creators are checked for new uploads every 6 hours by default. Links you add
yourself always go ahead of followed-creator videos in the queue, and
followed-creator videos are spaced a few seconds apart so a big back catalog
doesn't get you blocked by YouTube. A video you delete is not collected again.

Upload dates in YouTube's channel listings are approximate ("3 weeks ago"), so
date limits are exact to about a day for recent videos and to about a month for
videos years old.

## Settings

The **Settings** page controls how the whole app behaves, and changes apply right
away: how often creators are checked and the defaults for new follows, pausing
the queue and the pause between followed videos, caption languages, Whisper on
or off and its model, and Claude summaries (API key, model, effort). The values
in `.env` are the starting point; anything saved on the page wins.

## The web page

- **Catalog**: paste one or many links to add them. Search, filter by creator or
  tag, and sort.
- **Queue**: what's being processed, what's waiting (remove an item, or move it
  to the front), and what failed (retry). Pause and resume the whole queue.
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

## Startup settings in `.env`

All in `.env` (see `.env.example`): port, Claude key and model, caption
languages, Whisper on or off and its model size, and playlist size. Set
`WITH_WHISPER=0` and rebuild for an image without Whisper.

## For LLMs: TOON

The catalog is served read-only in [TOON](https://toonformat.dev) (Token-Oriented
Object Notation, spec 4.4), which carries the same data as JSON in fewer tokens.
Point an LLM or agent at `http://localhost:8765/toon`: that page lists the calls.

```text
GET /toon                     what's here and how to call it
GET /toon/videos              ?creator=&tag=&since=&until=&sort=&limit=&offset=
GET /toon/search?q=...        same filters; best match first, with the matching transcript passage
GET /toon/creators            each creator: video count, newest and oldest upload, followed or not
GET /toon/tags
GET /toon/videos/{id}         ?transcript=false to leave the transcript out
```

`creator` takes a name (or part of one), an @handle, or a channel id. `since` and
`until` are YouTube upload dates (`YYYY-MM-DD`). `sort` is `newest` (the default
for lists), `oldest`, `added`, `title` or `longest`. For example, the latest from
one creator is `/toon/videos?creator=fofty&limit=5`, and recent talk about a
topic is `/toon/search?q=nvidia&since=2026-11-01&sort=newest`.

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

## Contributions

This is shared as is.
Issues and pull requests are turned off, and contributions are not accepted.
You are welcome to fork it and make it your own under the license below.

## License

MIT. See [LICENSE](LICENSE).
