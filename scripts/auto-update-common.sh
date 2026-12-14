#!/bin/bash

install_native_shim() {
  local sha="$1" cc_bin="${CC:-cc}" src tmpbin
  command -v "$cc_bin" >/dev/null 2>&1 || return 0
  git -C "$REPO" cat-file -e "$sha:shim/tg_fast.c" 2>/dev/null || return 0
  src=$(mktemp "${TMPDIR:-/tmp}/tg-fast-src.XXXXXX") || return 1
  tmpbin="$HOME/.local/bin/.tg.shim.$$"
  if git -C "$REPO" show "$sha:shim/tg_fast.c" >"$src" \
    && "$cc_bin" -O2 -std=c11 -Wall -Wextra -Werror -x c "$src" -o "$tmpbin" -lm; then
    ln -sf "$HOME/.local/share/uv/tools/tgcli/bin/tg" "$HOME/.local/bin/tg-py"
    mv -f "$tmpbin" "$TG"
    ln -sf "$TG" "$HOME/.local/bin/tg-fast"
    ln -sf "$TG" "$HOME/.local/bin/telex"
    rm -f "$src"
    return 0
  fi
  rm -f "$tmpbin" "$src"
  return 1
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

smoke_core() {
  "$TG" --version >/dev/null || { echo "tg --version failed"; return 1; }
  TGCLI_READONLY=1 "$TG" --json doctor 2>/dev/null | jq -e '
    .runtime.aes == "cryptg" and
    ([.accounts[] | (.checks, (.roles // [])[].checks) | to_entries[]
      | select(.key != "lock_free" and .key != "authorized" and (.value | type) == "boolean") | .value] | all)' >/dev/null \
    || { echo "tg doctor checks failed"; return 1; }
  TGCLI_READONLY=1 "$TG" --json clone status >/dev/null 2>&1 || { echo "tg clone status failed"; return 1; }
}
