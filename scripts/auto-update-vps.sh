#!/bin/bash
set -uo pipefail
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"
UV_BIN=$(command -v uv || printf '%s' "$HOME/.local/bin/uv")

if [ -n "${TELEX_VPS_REPO:-}" ]; then
  REPO="$TELEX_VPS_REPO"
elif [ -n "${TGCLI_VPS_REPO:-}" ]; then
  REPO="$TGCLI_VPS_REPO"
elif [ -d "$HOME/apps/telex/.git" ]; then
  REPO="$HOME/apps/telex"
else
  REPO="$HOME/apps/tgcli"
fi
EXTRAS="${TELEX_VPS_EXTRAS:-fast,mcp}"
TG="$HOME/.local/bin/tg"
DEPLOYED="$HOME/.local/state/tgcli/vps-deployed-sha"
LOG="${TGCLI_VPS_UPDATE_LOG:-$HOME/.local/state/tgcli/vps-update.log}"
CACHE_DIR="$HOME/.cache"
LOCK="$CACHE_DIR/tgcli-vps-update.lock"
BAD="$CACHE_DIR/tgcli-vps-update.bad"
read -ra SERVICES <<< "${TELEX_VPS_SERVICES:-tg-serve.service tg-mcp.service}"

mkdir -p "$CACHE_DIR" "$(dirname "$LOG")"

log() { echo "$(date '+%Y-%m-%dT%H:%M:%S%z') $*" >>"$LOG"; }
short() { git -C "$REPO" rev-parse --short "$1"; }

_self_path=$(readlink -f "${BASH_SOURCE[0]}" 2>/dev/null || printf '%s' "${BASH_SOURCE[0]}")
_self_dir=$(cd "$(dirname "$_self_path")" && pwd)
if [ -f "$_self_dir/auto-update-common.sh" ]; then
  source "$_self_dir/auto-update-common.sh"
else
  source "$REPO/scripts/auto-update-common.sh"
fi

link_mcp_bins() {
  local tool_bin="$HOME/.local/share/uv/tools/tgcli/bin"
  if [ -x "$tool_bin/telex-mcp" ]; then
    ln -sf "$tool_bin/telex-mcp" "$HOME/.local/bin/telex-mcp"
    ln -sf "$tool_bin/telex-mcp" "$HOME/.local/bin/tg-mcp"
  fi
}

restart_services() {
  local svc
  for svc in "${SERVICES[@]}"; do
    if systemctl --user is-enabled "$svc" >/dev/null 2>&1 || systemctl --user is-active "$svc" >/dev/null 2>&1; then
      systemctl --user restart "$svc" || return 1
    fi
  done
  sleep 3
}

export_flags() {
  local flags=() extra
  IFS=',' read -ra extra_list <<< "$EXTRAS"
  for extra in "${extra_list[@]}"; do
    [ -n "$extra" ] && flags+=(--extra "$extra")
  done
  printf '%s\n' "${flags[@]}"
}

ship() {
  local sha="$1" prebuilt="${2:-}" tmp shim_bin rc
  local -a extra_flags
  tmp=$(mktemp -d) || return 1
  shim_bin="$prebuilt"
  if [ -z "$shim_bin" ]; then
    shim_bin="$tmp/tg-shim"
    if ! build_native_shim "$sha" "$shim_bin"; then
      rm -rf "$tmp"
      return 1
    fi
  fi
  mapfile -t extra_flags < <(export_flags)
  git -C "$REPO" archive "$sha" pyproject.toml uv.lock .python-version | tar -x -C "$tmp" \
    && (cd "$tmp" && "$UV_BIN" export -q --frozen "${extra_flags[@]}" --no-hashes --no-emit-project --no-dev -o constraints.txt) \
    && "$UV_BIN" tool install -q --no-config --force --compile-bytecode --python "$(cat "$tmp/.python-version")" \
         --constraints "$tmp/constraints.txt" "tgcli[$EXTRAS] @ git+file://$REPO@$sha" \
    && publish_native_shim "$shim_bin" \
    && link_mcp_bins \
    && git -C "$REPO" checkout -q "$sha" \
    && restart_services \
    && echo "$sha" >"$DEPLOYED"
  rc=$?
  rm -rf "$tmp"
  return $rc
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

from=${head:+$(short "$head")}
prebuild_dir=$(mktemp -d)
if ! build_native_shim "$target" "$prebuild_dir/tg-shim"; then
  rm -rf "$prebuild_dir"
  echo "$target" >"$BAD"
  log "update ${from:-none} -> $(short "$target") failed native shim build; marked bad, tg stays on ${from:-unknown}"
  exit 1
fi
if ! ship "$target" "$prebuild_dir/tg-shim"; then
  rm -rf "$prebuild_dir"
  [ -n "$head" ] && ship "$head"
  log "update ${from:-none} -> $(short "$target") failed to install; tg stays on ${from:-unknown}"
  exit 1
fi
rm -rf "$prebuild_dir"
if why=$(smoke); then
  log "updated ${from:-none} -> $(short "$target"), smoke ok"
  exit 0
fi
echo "$target" >"$BAD"
if [ -n "$head" ] && ship "$head" && smoke >/dev/null; then
  log "updated $from -> $(short "$target"), smoke FAILED ($why); rolled back to $from, smoke ok"
else
  log "updated ${from:-none} -> $(short "$target"), smoke FAILED ($why); rollback to ${from:-none} FAILED too"
fi
exit 1
