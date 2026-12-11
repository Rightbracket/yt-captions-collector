---
name: yt-captions-collector
description: Use YT Captions Collector's catalog of saved YouTube videos and transcripts. Search it, find a video by title or YouTube ID, list creators and tags, add a video, or follow a creator.
---

# YT Captions Collector

A local web app (default `http://localhost:8765`) that catalogs YouTube videos and
saves their captions as text. Read the catalog through the `/toon` endpoints: they
return [TOON](https://toonformat.dev) (media type `text/toon`), which costs fewer
tokens than JSON. Every `/toon` call is read-only.

Check it's up with `curl -s localhost:8765/healthz` (prints `ok`). If it isn't
running, start it from the repo with `docker compose up -d`. Run nothing on the host
outside Docker.

`GET /toon` lists every call with its parameters. Read it if anything below seems
out of date.

## Find a video by YouTube ID

The ID is the 11 characters after `v=`, `youtu.be/`, `/shorts/`, `/live/` or `/embed/`.

```bash
curl -s 'localhost:8765/toon/videos/abcDEF12345?transcript=false'   # details, summary, key points
curl -s 'localhost:8765/toon/videos/abcDEF12345'                    # plus the transcript
```

The transcript is a list of paragraphs, each starting with a `[mm:ss]` timestamp.
A 404 means the video isn't in the catalog.

## Find a video by title

Search with the title words. A title that contains the exact phrase ranks first,
then titles that contain every word, then everything else by relevance.

```bash
curl -s 'localhost:8765/toon/search?q=sourdough+starter&limit=5'
```

Take the `id` from the top row, then fetch it by ID as above. Every word must
appear somewhere in the video (title, channel, tags, summary or transcript), so
drop words you aren't sure of rather than add more. Matching is by whole word, not
partial word.

## Search the catalog

```bash
curl -s 'localhost:8765/toon/search?q=WORDS'                                  # best match first
curl -s 'localhost:8765/toon/search?q=WORDS&since=2026-11-01&sort=newest'    # recent talk about a topic
curl -s 'localhost:8765/toon/search?q=WORDS&creator=@examplecreator&tag=cooking'
```

Each row has `id, title, channel, date, duration, tags, summary, description` and
`match`, the best-matching transcript passage with matched words in `**bold**`.
Default `limit` is 20 (max 200).

## Browse without a query

```bash
curl -s 'localhost:8765/toon/videos?creator=examplecreator&limit=5'   # latest from one creator
curl -s 'localhost:8765/toon/creators'                                # who's in the catalog, and followed or not
curl -s 'localhost:8765/toon/tags'                                    # every tag with its count
```

`/toon/videos` returns `total`, `offset` and the rows; page with `limit` (default
100, max 1000) and `offset`.

Filters shared by `/toon/videos` and `/toon/search`:

| Param | Meaning |
|---|---|
| `creator` | Name or part of one, `@handle`, or channel ID. Ambiguous or unknown gives a 404 that lists the creators. |
| `tag` | Exact tag, any case. |
| `since`, `until` | YouTube upload dates, `YYYY-MM-DD`, inclusive. |
| `sort` | `newest`, `oldest`, `added` (when collected), `title`, `longest`. Search defaults to best match, lists to `newest`. |

Upload dates from channel listings are approximate for older videos (to about a
month for videos years old).

## Add a video

This changes the catalog, so do it only when asked.

```bash
curl -s -X POST localhost:8765/api/videos -H 'Content-Type: application/json' \
  -d '{"url": "https://www.youtube.com/watch?v=abcDEF12345"}'
```

Returns `{"job_id": n, "existing": null}`, or `{"job_id": null, "existing": {...}}`
when the video is already cataloged (add `"force": true` to fetch it again). Follow
progress with `GET /api/jobs/{job_id}`; `status` goes `queued`, `running`, then
`done` or `error`. A playlist link queues every video in it.

## Follow a creator

Posting a channel link (`https://www.youtube.com/@examplecreator`) to `/api/videos`
follows that creator with the default rules. Their new uploads are collected
automatically, and so is their back catalog: by default the last 365 days of
regular videos and past live streams, no Shorts. Creators are checked every 6
hours by default.

The person changes the back-catalog limit (last N days, latest N videos, since a
date, everything, or nothing old) and the video types per creator on the
**Following** page (`/subscriptions`), and the defaults for every new follow on the
**Settings** page (`/settings`). Point them there rather than changing these
yourself; there is no JSON or TOON API for them.

## Files on disk

Under `data/` in the repo: one text file per video at
`transcripts/<Channel>/<date> - <Title> [<id>].txt` (details and summary on top,
then the timestamped transcript), plus `catalog.md`, `catalog.json` and the SQLite
database `catalog.db`. Prefer the HTTP calls above while the app is running.
