#!/bin/bash
set -uo pipefail
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"
UV_BIN=$(command -v uv || printf '%s' "$HOME/.local/bin/uv")

REPO="${TELEX_VPS_REPO:-${TGCLI_VPS_REPO:-$HOME/apps/telex}}"
_self_path=$(readlink -f "${BASH_SOURCE[0]}" 2>/dev/null || printf '%s' "${BASH_SOURCE[0]}")
_self_dir=$(cd "$(dirname "$_self_path")" && pwd)
if [ -f "$_self_dir/auto-update-common.sh" ]; then
  source "$_self_dir/auto-update-common.sh"
else
  source "$REPO/scripts/auto-update-common.sh"
fi

STATE=$(update_state)
mkdir -p -m 700 "$STATE" || exit 1
EXTRAS="${TELEX_VPS_EXTRAS:-fast,mcp}"
TG="$HOME/.local/bin/tg"
DEPLOYED="$STATE/vps-deployed-sha"
LOG="${TELEX_VPS_UPDATE_LOG:-$STATE/vps-update.log}"
CACHE_DIR="$HOME/.cache"
LOCK="$CACHE_DIR/telex-vps-update.lock"
BAD="$CACHE_DIR/telex-vps-update.bad"
read -ra SERVICES <<< "${TELEX_VPS_SERVICES:-tg-serve.service tg-mcp.service}"

mkdir -p "$CACHE_DIR" "$(dirname "$LOG")"

log() { echo "$(date '+%Y-%m-%dT%H:%M:%S%z') $*" >>"$LOG"; }
short() { git -C "$REPO" rev-parse --short "$1"; }

restart_services() {
  local svc
  for svc in "${SERVICES[@]}"; do
    if systemctl --user is-enabled "$svc" >/dev/null 2>&1 || systemctl --user is-active "$svc" >/dev/null 2>&1; then
      systemctl --user restart "$svc" || return 1
    fi
  done
  sleep 3
}

finish_install() {
  git -C "$REPO" checkout -q "$1" && restart_services
}

smoke() {
  local svc
  smoke_core || return 1
  for svc in "${SERVICES[@]}"; do
    if systemctl --user is-enabled "$svc" >/dev/null 2>&1; then
      systemctl --user is-active --quiet "$svc" || { echo "$svc not active"; return 1; }
    fi
  done
}

[ "${BASH_SOURCE[0]}" = "$0" ] || return 0

if [ -d "$LOCK" ] && [ -n "$(find "$LOCK" -maxdepth 0 -mmin +60 2>/dev/null)" ]; then rmdir "$LOCK"; fi
mkdir "$LOCK" 2>/dev/null || exit 0
trap 'rmdir "$LOCK"' EXIT

head=$(cat "$DEPLOYED" 2>/dev/null || true)
remote_sha=$(git -C "$REPO" ls-remote --heads origin main 2>/dev/null | awk '{print $1}') || exit 0
[ -n "$remote_sha" ] || exit 0
[ "$head" = "$remote_sha" ] && exit 0
git -C "$REPO" fetch --prune -q origin 2>/dev/null || exit 0
target=$(git -C "$REPO" rev-parse origin/main 2>/dev/null) || exit 0
[ "$head" = "$target" ] && exit 0
skip() { log "skip $(short "$target"): $*"; exit 0; }
[ "$(cat "$BAD" 2>/dev/null || true)" = "$target" ] && skip "failed its smoke test before"

check_ci_green "$target" || skip "checks and test not both green yet"

install_target
