FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    wget gnupg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
RUN pip install --no-cache-dir psutil

COPY . /app

ENV PYTHONUNBUFFERED=1
ENV DEVELOPMENT_MODE=1

CMD ["python", "tests/manual_tests/benchmark_runner.py"]
