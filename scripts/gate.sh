#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

static_only=false
case "${1:-}" in
  "") ;;
  --static) static_only=true ;;
  *) echo "usage: scripts/gate.sh [--static]" >&2; exit 2 ;;
esac

run() {
  echo "==> $*"
  "$@"
}

run env -u UV_FROZEN UV_CONFIG_FILE=/dev/null uv lock --check
venv_bin="$(uv run --frozen python -c 'import pathlib, sys; print(pathlib.Path(sys.executable).parent)')"

log_dir="$(mktemp -d)"
trap 'rm -rf "$log_dir"' EXIT

static_names=()
static_cmds=()
static_pids=()

spawn_static() {
  local name="$1"
  shift
  static_names+=("$name")
  static_cmds+=("$*")
  "$@" >"$log_dir/$name.log" 2>&1 &
  static_pids+=("$!")
}

spawn_static ruff_check "$venv_bin/ruff" check .
spawn_static ruff_format "$venv_bin/ruff" format --check .
spawn_static check_bans "$venv_bin/python" scripts/check-bans.py
spawn_static check_comments "$venv_bin/python" scripts/check-comments.py
spawn_static ty_check "$venv_bin/ty" check

failed=0
for i in "${!static_pids[@]}"; do
  name="${static_names[$i]}"
  echo "==> ${static_cmds[$i]}"
  if ! wait "${static_pids[$i]}"; then
    failed=1
  fi
  cat "$log_dir/$name.log"
done
if [ "$failed" -ne 0 ]; then
  exit 1
fi

if $static_only; then
  echo "gate: static checks passed"
  exit 0
fi
run env TGCLI_READONLY=1 TGCLI_ACCOUNT=gate-isolation "$venv_bin/pytest" -q -n auto --dist worksteal --ignore=tests/live
run "$venv_bin/pytest" -q tests/live

echo "gate: all checks passed"
