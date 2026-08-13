# syntax=docker/dockerfile:1
ARG PYTHON_VERSION=3.12.3
FROM python:${PYTHON_VERSION}-slim as base

# feed is jobs-only: the OCR/video/OpenGL system libs (tesseract-ocr, ffmpeg, libgl1)
# were only for the insta/twitter media pipeline, which now lives in ../pigeon-news-wip.

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

# Cap glibc's per-thread malloc arenas.
#
# THE PROBLEM THIS SOLVES. The box is VM.Standard.E2.1.Micro: 957 MB of RAM, 2 GB of swap and
# 2 logical CPUs (1 OCPU, hyperthreaded — confirmed x86_64 from the host). Measured over the
# 13 days Grafana retains: 1.1-1.5 GB of swap in use, and the machine paging CONTINUOUSLY --
# 40 pages/second read back from disk and 30 major faults/second, all day. That is why an ATS
# tick takes 9 s at the median and 56 s at p99 while the CPU sits 97% idle. It is not
# computing, it is waiting on disk.
#
# It is NOT a leak. The feed's resident memory is flat (240-385 MB) and its swap use plateaus
# and resets on restart. What grows is the ADDRESS SPACE: 1.3 GB after a restart, settling at
# ~2.1 GB after a few days, of which only ~300 MB stays resident and the rest lives in swap.
#
# WHY 2. glibc gives each thread its own malloc arena so threads do not contend on one lock,
# up to `8 x logical CPUs` = 16 here, each reserving 64 MB -- 1,024 MB of address space, on a
# 957 MB box. This process is unusually good at filling them: it builds a FRESH ThreadPool
# every tick (~5,600 thread creations a day for ATS alone), so new threads keep claiming new
# arenas until all 16 exist, then it stops. That matches both the shape and the size of the
# growth exactly. Capping at 2 bounds this at 128 MB instead of 1,024 MB.
#
# WHAT IT COSTS. ~20 threads share 2 arenas instead of 16, so there is more lock contention
# inside malloc. That matters for a CPU-bound program allocating hard in parallel; this one is
# I/O-bound (2.7% CPU, threads parked on sockets), so it should not be measurable.
#
# HOW TO CHECK IT WORKED, within a day of deploying:
#   process_virtual_memory_bytes{job="feed"}   should settle ~1.2-1.4 GB, not ~2.1 GB
#   node_memory_SwapTotal_bytes - node_memory_SwapFree_bytes   should fall by roughly 1 GB
#   rate(node_vmstat_pgmajfault[5m])           should drop toward zero from ~30/s
# If none of those move, the arena theory is wrong and the next suspect is the ONNX runtime's
# own arenas -- revert by deleting this line.
ENV MALLOC_ARENA_MAX=2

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