#!/bin/bash
set -uo pipefail
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export TGCLI_AUTO_UPDATE=0
UV_BIN=$(command -v uv || printf '%s' "$HOME/.local/bin/uv")

if [ -n "${TELEX_MAC_REPO:-}" ]; then
  REPO="$TELEX_MAC_REPO"
elif [ -d "$HOME/Projects/tools/telex/.git" ]; then
  REPO="$HOME/Projects/tools/telex"
else
  REPO="$HOME/Projects/tools/tgcli"
fi
TG="$HOME/.local/bin/tg"
SKILL="$HOME/.agents/skills/tgcli/SKILL.md"
DEPLOYED="$HOME/.local/state/tgcli/mac-deployed-sha"
LOG="${TGCLI_MAC_UPDATE_LOG:-$HOME/Library/Logs/tgcli-mac-update.log}"
LOCK="$HOME/Library/Caches/tgcli-mac-update.lock"
BAD="$HOME/Library/Caches/tgcli-mac-update.bad"
SKIPS="$HOME/Library/Caches/tgcli-mac-update.skips"
QUIET_WAIT="${TGCLI_MAC_UPDATE_QUIET_WAIT:-120}"
MAX_SKIPS="${TGCLI_MAC_UPDATE_MAX_SKIPS:-4}"

log() { echo "$(date '+%Y-%m-%dT%H:%M:%S%z') $*" >>"$LOG"; }
short() { git -C "$REPO" rev-parse --short "$1"; }
running_tg() { pgrep -f 'bin/tg( |$)'; }

install_native_shim() {
  local src tmpbin
  command -v cc >/dev/null 2>&1 || return 0
  git -C "$REPO" cat-file -e "$1:shim/tg_fast.c" 2>/dev/null || return 0
  src=$(mktemp -t tg-fast-src) || return 0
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

ship() {
  local tmp rc
  tmp=$(mktemp -d) || return 1
  git -C "$REPO" archive "$1" pyproject.toml uv.lock .python-version | tar -x -C "$tmp" \
    && (cd "$tmp" && "$UV_BIN" export -q --frozen --extra fast --no-hashes --no-emit-project --no-dev -o constraints.txt) \
    && "$UV_BIN" tool install -q --no-config --force --compile-bytecode --python "$(cat "$tmp/.python-version")" \
         --constraints "$tmp/constraints.txt" "tgcli[fast] @ git+file://$REPO@$1" \
    && install_native_shim "$1" \
    && git -C "$REPO" show "$1:SKILL.md" >"$SKILL.tmp" && mv "$SKILL.tmp" "$SKILL" \
    && ln -sfn "$REPO/scripts/auto-update-mac.sh" "$(dirname "$DEPLOYED")/auto-update" \
    && echo "$1" >"$DEPLOYED"
  rc=$?
  rm -rf "$tmp"
  return $rc
}

smoke() {
  "$TG" --version >/dev/null || { echo "tg --version failed"; return 1; }
  TGCLI_READONLY=1 "$TG" --json doctor 2>/dev/null | jq -e '
    .runtime.aes == "cryptg" and
    ([.accounts[] | (.checks, (.roles // [])[].checks) | to_entries[]
      | select(.key != "lock_free" and .key != "authorized" and (.value | type) == "boolean") | .value] | all)' >/dev/null \
    || { echo "tg doctor checks failed"; return 1; }
  TGCLI_READONLY=1 "$TG" --json clone status >/dev/null 2>&1 || { echo "tg clone status failed"; return 1; }
}

prune_gone_branches() {
  local worktree_branches
  worktree_branches=$(git -C "$REPO" worktree list --porcelain | awk '/^branch refs\/heads\//{sub("^branch refs/heads/", ""); print}')
  git -C "$REPO" for-each-ref --format='%(refname:short)|%(upstream:track)' refs/heads | while IFS='|' read -r branch track; do
    [ "$branch" = "main" ] && continue
    [[ "$track" == *"[gone]"* ]] || continue
    if printf '%s\n' "$worktree_branches" | grep -qxF "$branch"; then
      continue
    fi
    git -C "$REPO" branch -D "$branch" >/dev/null 2>&1 && log "pruned gone local branch $branch"
  done
  git -C "$REPO" worktree prune 2>/dev/null || true
}

check_ci_green() {
  local sha="$1" json=""
  if command -v gh >/dev/null 2>&1 && gh auth status >/dev/null 2>&1; then
    json=$(gh api "repos/speech115/telex/commits/$sha/check-runs" 2>/dev/null) || json=""
  fi
  if [ -z "$json" ]; then
    json=$(curl -fsSL -H "Accept: application/vnd.github+json" \
      "https://api.github.com/repos/speech115/telex/commits/$sha/check-runs" 2>/dev/null) || return 1
  fi
  printf '%s' "$json" | jq -er '
    [.check_runs[]
      | select(.name=="checks" or .name=="test")
      | select(.status=="completed" and .conclusion=="success")
      | .name] | unique | length == 2' >/dev/null 2>&1
}

[ "${BASH_SOURCE[0]}" = "$0" ] || return 0

if [ -d "$LOCK" ] && [ -n "$(find "$LOCK" -maxdepth 0 -mmin +60 2>/dev/null)" ]; then rmdir "$LOCK"; fi
mkdir "$LOCK" 2>/dev/null || exit 0
trap 'rmdir "$LOCK"' EXIT

ln -sfn "$REPO/scripts/auto-update-mac.sh" "$(dirname "$DEPLOYED")/auto-update" 2>/dev/null || true

head=$(cat "$DEPLOYED" 2>/dev/null || true)
remote_sha=$(git -C "$REPO" ls-remote --heads origin main 2>/dev/null | awk '{print $1}') || exit 0
[ -n "$remote_sha" ] || exit 0
if [ "$head" = "$remote_sha" ] && [ "$(git -C "$REPO" rev-parse main 2>/dev/null || true)" = "$remote_sha" ]; then
  rm -f "$SKIPS"
  exit 0
fi

git -C "$REPO" fetch --prune -q origin 2>/dev/null || exit 0
if [ "$(git -C "$REPO" branch --show-current)" = main ]; then
  git -c core.hooksPath=/dev/null -C "$REPO" merge -q --ff-only origin/main 2>/dev/null || true
fi
prune_gone_branches
target=$(git -C "$REPO" rev-parse origin/main 2>/dev/null) || exit 0
[ "$head" = "$target" ] && { rm -f "$SKIPS"; exit 0; }
skip() { log "skip $(short "$target"): $*"; exit 0; }
[ "$(cat "$BAD" 2>/dev/null || true)" = "$target" ] && skip "failed its smoke test before"

check_ci_green "$target" || skip "checks and test not both green yet"

waited=0
while running_tg >/dev/null && [ "$waited" -lt "$QUIET_WAIT" ]; do sleep 2; waited=$((waited + 2)); done
if busy=$(running_tg | wc -l | tr -d ' ') && [ "$busy" -gt 0 ]; then
  skips=$(( $(cat "$SKIPS" 2>/dev/null || echo 0) + 1 ))
  if [ "$skips" -le "$MAX_SKIPS" ]; then
    echo "$skips" >"$SKIPS"
    skip "$busy tg process(es) still running after ${QUIET_WAIT}s (busy run $skips of $MAX_SKIPS)"
  fi
  log "tg busy for $skips runs in a row; updating $(short "$target") while $busy tg process(es) run"
fi
rm -f "$SKIPS"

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
