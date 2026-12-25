#!/usr/bin/env bash
# Build and import the v2 wheel outside the source checkout and its virtualenv.
set -euo pipefail
project_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)"
artifact_dir="$(mktemp -d)"
trap 'rm -rf -- "$artifact_dir"' EXIT
cd "$project_dir"
python_bin="$(uv python find)"
uv build --out-dir "$artifact_dir"
wheels=("$artifact_dir"/saudade_agent-*.whl)
[[ ${#wheels[@]} -eq 1 && -f "${wheels[0]}" ]]
UV_PROJECT_ENVIRONMENT="$artifact_dir/venv" uv sync --locked --no-dev --no-editable \
  --no-install-project --python "$python_bin"
uv pip install --python "$artifact_dir/venv/bin/python" --no-deps "${wheels[0]}"
cd "$artifact_dir"
SAUDADE_IGNORE_ENV_FILE=1 "$artifact_dir/venv/bin/python" -I - "$project_dir" <<'PY'
import json
import logging.config
import sys
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path

import agent
from agent.main import app
from agent.v2.client import BlogV1Client
from agent.v2.state import Role
from agent.v2.tools import tools_for_role

installed = distribution("saudade-agent")
imported = Path(agent.__file__).resolve()
assert imported == Path(installed.locate_file("agent/__init__.py")).resolve()
assert not imported.is_relative_to(Path(sys.argv[1]).resolve())
assert app.state.v2_runtime is None
assert app.version == installed.version
for name in ("pytest", "ruff", "mypy"):
    try:
        distribution(name)
    except PackageNotFoundError:
        continue
    raise AssertionError(f"Development package leaked into production environment: {name}")
log_config = Path(installed.locate_file("config/logging.json"))
assert log_config.is_file()
logging.config.dictConfig(json.loads(log_config.read_text()))
admin_tools = tools_for_role(Role.ADMIN, client=BlogV1Client(base_url="http://127.0.0.1:3000"))
tool_names = {t.name for t in admin_tools}
assert len(admin_tools) >= 20, f"unexpected admin tool count: {len(admin_tools)}"
assert {"search_articles", "browse_site"}.issubset(tool_names)
print(f"Production-only v2 wheel installation and ASGI import passed ({len(admin_tools)} admin tools)")
PY
