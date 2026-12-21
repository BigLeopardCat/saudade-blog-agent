#!/usr/bin/env bash
# Publish one committed snapshot; the service must use current/scripts/serve.sh.
set -euo pipefail
if [[ $# -ne 4 ]]; then
  echo "Usage: $0 REVISION RELEASE_ROOT CONFIG_FILE DATA_DIR" >&2
  exit 2
fi
source_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
revision="$(git -C "$source_dir" rev-parse --verify "$1^{commit}")"
release_root="$(realpath -m -- "$2")"
config_file="$(realpath -e -- "$3")"
data_dir="$(realpath -e -- "$4")"
[[ -f "$config_file" && -d "$data_dir" ]]
mkdir -p "$release_root/releases"
exec 9>"$release_root/deploy.lock"
flock -n 9 || { echo "Another deployment is running" >&2; exit 1; }
release="$release_root/releases/$revision"
if [[ ! -d "$release" ]]; then
  mkdir "$release"
  git -C "$source_dir" archive "$revision" | tar -xf - -C "$release"
fi
[[ -f "$release/uv.lock" && -f "$release/scripts/serve.sh" ]]
printf '%s\n' "$revision" > "$release/REVISION"
ln -sfn -- "$config_file" "$release/.env"
ln -sfn -- "$data_dir" "$release/data"
uv_args=(sync --locked --no-dev --no-editable)
if [[ -n "${DEPLOY_SERVICE_GROUP:-}" ]]; then
  # Permission changes must not affect hard-linked package-cache files.
  uv_args+=(--link-mode copy)
fi
if [[ "${DEPLOY_EMBEDDING_TOKENIZER:-0}" == 1 ]] || \
    grep -Eq '^[[:space:]]*EMBEDDING_PROFILE[[:space:]]*=[[:space:]]*[^#[:space:]]' "$config_file"; then
  uv_args+=(--extra embedding-tokenizer)
fi
(cd "$release" && uv "${uv_args[@]}")
if [[ -n "${DEPLOY_RUNTIME_STATE:-}" ]]; then
  runtime_state="$(realpath -e -- "$DEPLOY_RUNTIME_STATE")"
  for path in logs eval/cache; do
    mkdir -p "$runtime_state/$path" "$(dirname -- "$release/$path")"
    if [[ -e "$release/$path" && ! -L "$release/$path" ]]; then
      echo "Refusing to replace release content: $path" >&2
      exit 1
    fi
    ln -sfn -- "$runtime_state/$path" "$release/$path"
  done
fi
(cd "$release" && SAUDADE_IGNORE_ENV_FILE=1 .venv/bin/python -c 'from agent.main import app; assert app.state.runtime is None')
# Verify single-track PostgreSQL RAG modules import cleanly; no network or model request.
(cd "$release" && SAUDADE_IGNORE_ENV_FILE=1 .venv/bin/python -c 'from agent.v2.rag.store import PostgresChunkStore; from agent.v2.rag.worker import IncrementalRagWorker; assert PostgresChunkStore and IncrementalRagWorker')
if [[ -n "${DEPLOY_SERVICE_GROUP:-}" ]]; then
  chgrp -hR -- "$DEPLOY_SERVICE_GROUP" "$release"
  chmod -R g+rX,g-w,o-rwx -- "$release"
fi
if [[ "${DEPLOY_PREPARE_ONLY:-0}" == 1 ]]; then
  echo "Prepared $revision; current and services unchanged"
  exit 0
fi
previous=""
if [[ -L "$release_root/current" ]]; then
  previous="$(readlink -e -- "$release_root/current")"
fi
activate() {
  ln -sfn -- "$1" "$release_root/current.next"
  mv -Tf -- "$release_root/current.next" "$release_root/current"
}
restart_services() {
  local failed=0
  if [[ "${DEPLOY_SCHEDULER:-0}" == 1 ]]; then
    if [[ -f "$release_root/current/scripts/serve_scheduler.sh" ]]; then
      sudo -n systemctl restart saudade-scheduler || failed=1
    else
      sudo -n systemctl stop saudade-scheduler || failed=1
    fi
  fi
  sudo -n systemctl restart saudade-agent || failed=1
  return "$failed"
}
rollback() {
  if [[ -n "$previous" ]]; then
    activate "$previous"
    restart_services || echo "A service could not restart after rollback" >&2
  fi
  echo "Deployment failed; previous release restored when available" >&2
}
prune_old_releases() {
  local keep="${DEPLOY_KEEP_RELEASES:-3}"
  [[ "$keep" =~ ^[1-9][0-9]*$ ]] || keep=3
  local active_path
  active_path="$(readlink -e -- "$release_root/current" 2>/dev/null || true)"
  local -a ordered=()
  mapfile -t ordered < <(ls -1dt -- "$release_root/releases"/*/ 2>/dev/null || true)
  local kept=0
  for dir in "${ordered[@]}"; do
    dir="${dir%/}"
    if [[ -n "$active_path" && "$dir" == "$active_path" ]]; then
      kept=$((kept + 1))
      continue
    fi
    if (( kept < keep )); then
      kept=$((kept + 1))
      continue
    fi
    chmod -R u+w -- "$dir" 2>/dev/null || true
    rm -rf -- "$dir" || true
  done
}
activate "$release"
if ! restart_services; then
  rollback
  exit 1
fi
port="${AGENT_PORT:-8010}"
for attempt in {1..45}; do
  if curl --noproxy '*' --connect-timeout 2 --max-time 5 -fsS \
      "http://127.0.0.1:$port/ready" >/dev/null 2>&1 &&
      curl --noproxy '*' --connect-timeout 2 --max-time 5 -fsS \
      "http://127.0.0.1:$port/version" | "$release/.venv/bin/python" -c \
      'import json,sys; assert json.load(sys.stdin)["sha"] == sys.argv[1]' "$revision"; then
    if [[ "${DEPLOY_SCHEDULER:-0}" == 1 ]] &&
        ! sudo -n systemctl is-active --quiet saudade-scheduler; then
      rollback
      exit 1
    fi
    prune_old_releases
    echo "Published $revision"
    exit 0
  fi
  sleep 1
done
rollback
exit 1
