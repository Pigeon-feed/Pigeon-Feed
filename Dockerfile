# syntax=docker/dockerfile:1
ARG PYTHON_VERSION=3.12.3
FROM python:${PYTHON_VERSION}-slim as base

# 1. Install System Dependencies
# Tesseract, FFmpeg, OpenGL (for OpenCV), and git (sometimes needed for specific pip packages)
RUN apt-get update && apt-get install -y \
    tesseract-ocr \
    ffmpeg \
    libgl1 \
    && rm -rf /var/lib/apt/lists/*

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

RUN mkdir -p /app/temp_files /app/cache && chown -R appuser:appuser /app

ENV HF_HOME /app/cache

USER appuser

# for production
CMD ["python", "main.py", "--mode", "prod"]
# for development
# CMD ["python", "main.py", "--mode", "dev"]
