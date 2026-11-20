#!/bin/sh
# Runs the automated test suite against a throwaway SQLite database (no network or Postgres needed).
set -e
cd "$(dirname "$0")/.."
DATABASE_URL="sqlite:///$(mktemp -d)/test.db" python -m pytest -q tests "$@"
