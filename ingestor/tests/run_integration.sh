#!/bin/bash
set -e

echo "=== Cleaning up any previous test resources ==="
podman pod rm -f fcculs-itest 2>/dev/null || true

echo "=== Creating pod ==="
podman pod create --name fcculs-itest -p 15433:5432

echo "=== Starting Postgres ==="
podman run -d --pod fcculs-itest --name fcculs-itest-pg \
  -e POSTGRES_PASSWORD=test -e POSTGRES_DB=fcculs_test \
  docker.io/library/postgres:16-alpine

echo "=== Waiting for Postgres to be ready ==="
for i in $(seq 1 30); do
  if podman exec fcculs-itest-pg pg_isready -U postgres >/dev/null 2>&1; then
    echo "Postgres ready after ${i}s"
    break
  fi
  sleep 1
done

echo "=== Applying migrations ==="
podman cp /tmp/db_migrations fcculs-itest-pg:/tmp/db_migrations
podman exec fcculs-itest-pg psql -U postgres -d fcculs_test -c "CREATE EXTENSION IF NOT EXISTS pg_trgm;"
for migration in $(ls /tmp/db_migrations/*.sql | sort); do
  name=$(basename "$migration")
  echo "--- applying $name"
  podman exec fcculs-itest-pg psql -U postgres -d fcculs_test -v ON_ERROR_STOP=1 \
    -f "/tmp/db_migrations/$name"
done

echo "=== Running ingestor unit + integration tests in python:3.15-slim ==="
podman run --rm --pod fcculs-itest \
  -v /tmp/ingestor_full:/app:Z \
  -e DATABASE_URL=postgresql://postgres:test@localhost:5432/fcculs_test \
  docker.io/library/python:3.15-slim \
  bash -c "pip install --quiet -r /app/requirements.txt && cd /app && python3 -m pytest tests/test_parser.py tests/test_differ.py tests/test_scheduler.py tests/test_index_scraper.py -v && python3 tests/integration_test.py"

echo "=== Cleaning up ==="
podman pod rm -f fcculs-itest

echo "=== DONE ==="
