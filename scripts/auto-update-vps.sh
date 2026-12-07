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

install_native_shim() {
  local src tmpbin
  command -v cc >/dev/null 2>&1 || return 0
  git -C "$REPO" cat-file -e "$1:shim/tg_fast.c" 2>/dev/null || return 0
  src=$(mktemp) || return 0
  tmpbin="$HOME/.local/bin/.tg.shim.$$"
  if git -C "$REPO" show "$1:shim/tg_fast.c" >"$src" \
    && cc -O2 -std=c11 -Wall -Wextra -Werror -x c "$src" -o "$tmpbin" -lm; then
    ln -sf "$HOME/.local/share/uv/tools/tgcli/bin/tg" "$HOME/.local/bin/tg-py"
    mv -f "$tmpbin" "$TG"
    ln -sf "$TG" "$HOME/.local/bin/tg-fast"
    ln -sf "$TG" "$HOME/.local/bin/telex"
  else
    rm -f "$tmpbin"
  fi
  rm -f "$src"
}

link_mcp_bins() {
  local tool_bin="$HOME/.local/share/uv/tools/tgcli/bin"
  if [ -x "$tool_bin/telex-mcp" ]; then
    ln -sf "$tool_bin/telex-mcp" "$HOME/.local/bin/telex-mcp"
    ln -sf "$tool_bin/telex-mcp" "$HOME/.local/bin/tg-mcp"
  fi
}

check_ci_green() {
  local sha="$1" json
  if command -v gh >/dev/null 2>&1 && gh auth status >/dev/null 2>&1; then
    json=$(gh api "repos/speech115/telex/commits/$sha/check-runs" 2>/dev/null) || return 1
  else
    json=$(curl -fsSL -H "Accept: application/vnd.github+json" \
      "https://api.github.com/repos/speech115/telex/commits/$sha/check-runs" 2>/dev/null) || return 1
  fi
  printf '%s' "$json" | jq -er '
    [.check_runs[]
      | select(.name=="checks" or .name=="test")
      | select(.status=="completed" and .conclusion=="success")
      | .name] | unique | length == 2' >/dev/null 2>&1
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
  local sha="$1" tmp rc
  local -a extra_flags
  tmp=$(mktemp -d) || return 1
  mapfile -t extra_flags < <(export_flags)
  git -C "$REPO" archive "$sha" pyproject.toml uv.lock .python-version | tar -x -C "$tmp" \
    && (cd "$tmp" && "$UV_BIN" export -q --frozen "${extra_flags[@]}" --no-hashes --no-emit-project --no-dev -o constraints.txt) \
    && "$UV_BIN" tool install -q --no-config --force --compile-bytecode --python "$(cat "$tmp/.python-version")" \
         --constraints "$tmp/constraints.txt" "tgcli[$EXTRAS] @ git+file://$REPO@$sha" \
    && install_native_shim "$sha" \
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
  "$TG" --version >/dev/null || { echo "tg --version failed"; return 1; }
  TGCLI_READONLY=1 "$TG" --json doctor 2>/dev/null | jq -e '
    .runtime.aes == "cryptg" and
    ([.accounts[] | (.checks, (.roles // [])[].checks) | to_entries[]
      | select(.key != "lock_free" and .key != "authorized" and (.value | type) == "boolean") | .value] | all)' >/dev/null \
    || { echo "tg doctor checks failed"; return 1; }
  TGCLI_READONLY=1 "$TG" --json clone status >/dev/null 2>&1 || { echo "tg clone status failed"; return 1; }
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
if ! ship "$target"; then
  [ -n "$head" ] && ship "$head"
  log "update ${from:-none} -> $(short "$target") failed to install; tg stays on ${from:-unknown}"
  exit 1
fi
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
