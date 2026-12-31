# Ingestor service: downloads FCC daily/weekly ULS files, parses, diffs,
# and upserts into Postgres, using an APScheduler interval poller.
FROM docker.io/library/python:3.15-slim AS base

WORKDIR /app

RUN apt-get update && apt-get upgrade -y \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip install --no-cache-dir --upgrade pip setuptools wheel

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY *.py ./

RUN chmod -R a+rX /app

RUN useradd --uid 1000 --create-home --shell /usr/sbin/nologin appuser
USER appuser

# No exposed port -- this is a background scheduler process, not a server.
# `--bootstrap` (one-time complete load) and `--run-once` (single daily
# run) are available as alternate entrypoints; see scheduler.py.
CMD ["python", "scheduler.py"]
