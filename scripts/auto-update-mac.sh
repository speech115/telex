#!/bin/bash
set -uo pipefail
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export TELEX_AUTO_UPDATE=0
UV_BIN=$(command -v uv || printf '%s' "$HOME/.local/bin/uv")

REPO="${TELEX_MAC_REPO:-$HOME/Projects/tools/telex}"
EXTRAS=fast
_self_path=$(readlink -f "${BASH_SOURCE[0]}" 2>/dev/null || printf '%s' "${BASH_SOURCE[0]}")
_self_dir=$(cd "$(dirname "$_self_path")" && pwd)
if [ -f "$_self_dir/auto-update-common.sh" ]; then
  source "$_self_dir/auto-update-common.sh"
else
  source "$REPO/scripts/auto-update-common.sh"
fi

STATE=$(update_state)
mkdir -p -m 700 "$STATE" || exit 1
TG="$HOME/.local/bin/tg"
SKILL="$HOME/.agents/skills/telex/SKILL.md"
DEPLOYED="$STATE/mac-deployed-sha"
LOG="${TELEX_MAC_UPDATE_LOG:-$HOME/Library/Logs/telex-mac-update.log}"
LOCK="$HOME/Library/Caches/telex-mac-update.lock"
BAD="$HOME/Library/Caches/telex-mac-update.bad"
SKIPS="$HOME/Library/Caches/telex-mac-update.skips"
QUIET_WAIT="${TELEX_MAC_UPDATE_QUIET_WAIT:-120}"
MAX_SKIPS="${TELEX_MAC_UPDATE_MAX_SKIPS:-4}"

log() { echo "$(date '+%Y-%m-%dT%H:%M:%S%z') $*" >>"$LOG"; }
short() { git -C "$REPO" rev-parse --short "$1"; }
running_tg() { pgrep -f 'bin/tg( |$)'; }

finish_install() {
  mkdir -p "$(dirname "$SKILL")" \
    && git -C "$REPO" show "$1:SKILL.md" >"$SKILL.tmp" && mv "$SKILL.tmp" "$SKILL" \
    && ln -sfn "$REPO/scripts/auto-update-mac.sh" "$STATE/auto-update"
}

smoke() {
  smoke_core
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

install_target
