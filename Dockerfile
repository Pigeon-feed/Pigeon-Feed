# syntax=docker/dockerfile:1
ARG PYTHON_VERSION=3.12.3
FROM python:${PYTHON_VERSION}-slim as base

# feed is jobs-only: the OCR/video/OpenGL system libs (tesseract-ocr, ffmpeg, libgl1)
# were only for the insta/twitter media pipeline, which now lives in ../pigeon-news-wip.

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

ARG UID=10001
RUN adduser \
    --disabled-password \
    --gecos "" \
    --home "/nonexistent" \
    --shell "/sbin/nologin" \
    --no-create-home \
    --uid "${UID}" \
    appuser

# Download dependencies as a separate step for caching
RUN --mount=type=cache,target=/root/.cache/pip \
    --mount=type=bind,source=requirements.txt,target=requirements.txt \
    python -m pip install -r requirements.txt


COPY . .

# /app/data holds the SQLite board registry; chown so appuser can write it AND so a fresh
# named volume mounted here inherits appuser ownership (Docker copies the dir's perms on first mount).
RUN mkdir -p /app/temp_files /app/cache /app/data && chown -R appuser:appuser /app

# Embedding model cache. fastembed reads FASTEMBED_CACHE_PATH (see fastembed/common/utils.py)
# -- HF_HOME alone does NOT redirect it, so the 90 MB MiniLM ONNX model was landing in the
# container's ephemeral temp dir and being re-downloaded on every container replacement.
# Kept alongside HF_HOME because huggingface_hub still reads that one.
ENV HF_HOME /app/cache
ENV FASTEMBED_CACHE_PATH /app/cache
# huggingface_hub probes for symlink support by writing to the cache dir, but sets its
# "symlinks work" flag BEFORE the probe finishes. With fastembed's parallel 5-file download
# another thread reads that flag mid-probe and calls os.symlink for real. Observed locally:
# model.onnx/config.json/tokenizer.json linked fine while tokenizer_config.json and
# special_tokens_map.json downloaded as blobs and were never linked, so every load failed with
# "Could not find tokenizer_config.json". This short-circuits the probe (copy, never symlink).
ENV HF_HUB_DISABLE_SYMLINKS 1
ENV METRICS_PORT 9109

USER appuser

# Liveness: the Prometheus /metrics endpoint (started early in main.py) proves the app is
# up. Uses stdlib urllib (no curl in the slim image). start-period covers OCI secret load
# + DB connect before the metrics server binds.
HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:'+os.getenv('METRICS_PORT','9109')+'/metrics', timeout=3)" || exit 1

CMD ["python", "main.py"]