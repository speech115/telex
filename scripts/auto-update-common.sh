#!/bin/bash

build_native_shim() {
  local sha="$1" outbin="$2" src
  local -a cc_cmd
  read -ra cc_cmd <<< "${CC:-cc}"
  [ "${#cc_cmd[@]}" -gt 0 ] || return 0
  command -v "${cc_cmd[0]}" >/dev/null 2>&1 || return 0
  git -C "$REPO" cat-file -e "$sha:shim/tg_fast.c" 2>/dev/null || return 0
  src=$(mktemp "${TMPDIR:-/tmp}/tg-fast-src.XXXXXX") || return 1
  if git -C "$REPO" show "$sha:shim/tg_fast.c" >"$src" \
    && "${cc_cmd[@]}" -O2 -std=c11 -Wall -Wextra -x c "$src" -o "$outbin" -lm; then
    rm -f "$src"
    return 0
  fi
  rm -f "$outbin" "$src"
  return 1
}

publish_native_shim() {
  local prebuilt="$1" staged
  [ -x "$prebuilt" ] || return 0
  mkdir -p "$HOME/.local/bin"
  staged="$HOME/.local/bin/.tg.shim.$$"
  cp -f "$prebuilt" "$staged" && chmod 0755 "$staged" || { rm -f "$staged"; return 1; }
  ln -sf "$HOME/.local/share/uv/tools/tgcli/bin/tg" "$HOME/.local/bin/tg-py"
  mv -f "$staged" "$TG"
  ln -sf "$TG" "$HOME/.local/bin/tg-fast"
  ln -sf "$TG" "$HOME/.local/bin/telex"
}

install_native_shim() {
  local sha="$1" tmpbin rc
  tmpbin=$(mktemp "${TMPDIR:-/tmp}/tg-fast-bin.XXXXXX") || return 1
  rm -f "$tmpbin"
  build_native_shim "$sha" "$tmpbin" && publish_native_shim "$tmpbin"
  rc=$?
  rm -f "$tmpbin"
  return $rc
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
  local clone_json
  clone_json=$(TGCLI_READONLY=1 "$TG" --json --timeout 30 clone status 2>/dev/null) && return 0
  printf '%s' "$clone_json" | jq -e '.error.message | startswith("clone host ")' >/dev/null 2>&1 \
    || { echo "tg clone status failed"; return 1; }
}
