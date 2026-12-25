#!/usr/bin/env bash
set -euo pipefail
release_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
cd "$release_dir"
export DEPLOY_SHA="$(cat REVISION)"
export PYTHONDONTWRITEBYTECODE=1
exec "$release_dir/.venv/bin/python" -m uvicorn agent.main:app \
  --host 127.0.0.1 --port "${AGENT_PORT:-8010}" \
  --workers "${AGENT_WORKERS:-1}" \
  --log-config "$release_dir/config/logging.json" \
  --timeout-worker-healthcheck "${AGENT_WORKER_HEALTHCHECK_SECONDS:-30}" --no-access-log
