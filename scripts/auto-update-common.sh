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
  local entry
  entry=$(readlink "$TG") || return 1
  ln -sf "$entry" "$HOME/.local/bin/tg-py" || return 1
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
  TELEX_READONLY=1 "$TG" --json doctor 2>/dev/null | jq -e '
    .runtime.aes == "cryptg" and
    ([.accounts[] | (.checks, (.roles // [])[].checks) | to_entries[]
      | select(.key != "lock_free" and .key != "authorized" and (.value | type) == "boolean") | .value] | all)' >/dev/null \
    || { echo "tg doctor checks failed"; return 1; }
  local clone_json
  clone_json=$(TELEX_READONLY=1 "$TG" --json --timeout 30 clone status 2>/dev/null) && return 0
  printf '%s' "$clone_json" | jq -e '.error.message | startswith("clone host ")' >/dev/null 2>&1 \
    || { echo "tg clone status failed"; return 1; }
}

update_state() {
  local root="$HOME/.local/state/telex"
  if [ ! -d "$root" ] && [ -d "$HOME/.local/state/tgcli" ]; then
    root="$HOME/.local/state/tgcli"
  fi
  printf '%s\n' "$root"
}

ship() (
  local sha="$1" shim_bin="${2:-}" tmp package extra
  local -a extras flags
  tmp=$(mktemp -d) || return 1
  trap 'rm -rf "$tmp"' EXIT
  if [ -z "$shim_bin" ]; then
    shim_bin="$tmp/tg-shim"
    build_native_shim "$sha" "$shim_bin" || return 1
  fi
  git -C "$REPO" archive "$sha" pyproject.toml uv.lock .python-version | tar -x -C "$tmp" || return 1
  package=$(awk -F'"' '/^name = "/ {print $2; exit}' "$tmp/pyproject.toml")
  [ -n "$package" ] || return 1
  IFS=',' read -ra extras <<< "$EXTRAS"
  flags=()
  for extra in "${extras[@]}"; do
    [ -n "$extra" ] && flags+=(--extra "$extra")
  done
  (cd "$tmp" && "$UV_BIN" export -q --frozen "${flags[@]}" --no-hashes --no-emit-project --no-dev -o constraints.txt) \
    && "$UV_BIN" tool install -q --no-config --force --compile-bytecode --python "$(cat "$tmp/.python-version")" \
         --constraints "$tmp/constraints.txt" "$package[$EXTRAS] @ git+file://$REPO@$sha" \
    && publish_native_shim "$shim_bin" \
    && finish_install "$sha" \
    && echo "$sha" >"$DEPLOYED"
)

install_target() {
  local from prebuild_dir why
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
}
