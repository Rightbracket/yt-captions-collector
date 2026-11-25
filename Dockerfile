# yt-captions-collector: one image with the web app, yt-dlp, and (optionally) Whisper.
FROM python:3.12-slim

# yt-dlp needs a JavaScript runtime to solve YouTube's player challenges.
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DATA_DIR=/data

WORKDIR /srv

COPY requirements.txt requirements-whisper.txt ./
ARG WITH_WHISPER=1
RUN pip install -r requirements.txt \
 && if [ "$WITH_WHISPER" = "1" ]; then pip install -r requirements-whisper.txt; fi

# Rebuild with `docker compose build --pull --no-cache` to pick up a newer yt-dlp
# when YouTube changes something and downloads start failing.
COPY app ./app
COPY tests ./tests
COPY pytest.ini ./

RUN useradd --create-home --uid 1000 collector && mkdir -p /data && chown collector /data
USER collector

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz')"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
