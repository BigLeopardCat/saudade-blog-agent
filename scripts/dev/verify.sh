#!/usr/bin/env bash
# Unified deterministic local verification entry for saudade-blog-agent.
# Usage:
#   ./scripts/dev/verify.sh          # default: lint + typecheck + offline tests
#   ./scripts/dev/verify.sh --quick  # same as default
#   ./scripts/dev/verify.sh --full   # adds package smoke check
set -euo pipefail

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)"
cd "$repo_root"

mode="${1:---quick}"
case "$mode" in
  --quick|--full) ;;
  -h|--help)
    sed -n '2,6p' "$0"
    exit 0
    ;;
  *)
    echo "Unknown option: $mode (expected --quick or --full)" >&2
    exit 2
    ;;
esac

export SAUDADE_IGNORE_ENV_FILE=1

echo "==> [1/3] Ruff strict lint (CI parity: C901<=12, PLR0915<=50)"
uv run --frozen ruff check \
  --select E,F,I,W,B,UP,SIM,ASYNC,C901,PLR0915 \
  --config 'lint.mccabe.max-complexity=12' \
  --config 'lint.pylint.max-statements=50' \
  agent/version.py agent/v2 agent/scheduling mcp_servers eval/v2 tests/v2 \
  scripts/ops/harvest_badcases.py scripts/ops/trace_to_eval.py

echo "==> [2/3] Mypy strict typecheck (CI parity)"
uv run --frozen mypy --strict --explicit-package-bases \
  --ignore-missing-imports \
  agent/version.py agent/v2 agent/scheduling mcp_servers eval/v2 \
  scripts/ops/harvest_badcases.py scripts/ops/trace_to_eval.py

echo "==> [3/3] Offline pytest (no network, no prod .env)"
uv run --frozen pytest -q tests/v2 tests/test_docs_links.py

if [[ "$mode" == "--full" ]]; then
  echo "==> [extra] Package smoke"
  ./scripts/dev/package_smoke.sh
fi

# Advisory check for sibling host widget pin drift when both repos are side-by-side.
host_lock="$repo_root/../Saudade-Blog/frontend/widget.lock.json"
if [[ -f "$host_lock" ]]; then
  local_tree="$(git rev-parse HEAD:frontend/public/live2d-widgets 2>/dev/null || true)"
  pin_tree="$(python3 -c '
import json, sys
data = json.load(open(sys.argv[1], encoding="utf-8"))
print((data.get("trees") or {}).get("frontend/public/live2d-widgets", ""))
' "$host_lock" 2>/dev/null || true)"
  if [[ -n "$local_tree" && -n "$pin_tree" && "$local_tree" != "$pin_tree" ]]; then
    echo "WARN: live2d-widgets tree ($local_tree) differs from host widget.lock.json ($pin_tree)." >&2
    echo "      Sync widget.lock.json and run npm run fetch:widget -- --check in Saudade-Blog when adopting widget changes." >&2
  fi
fi

echo "PASS: saudade-blog-agent verification ($mode) succeeded."
