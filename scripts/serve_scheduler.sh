#!/usr/bin/env bash
set -euo pipefail
release_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
cd "$release_dir"
export DEPLOY_SHA="$(cat REVISION)"
export PYTHONDONTWRITEBYTECODE=1
exec "$release_dir/.venv/bin/python" -m agent.scheduling.worker
