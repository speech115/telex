#!/bin/sh
# Telex for macOS and Linux:
#   curl -fsSL https://raw.githubusercontent.com/speech115/telex/main/install.sh | sh
# The same line updates it. Nothing here needs root.
set -eu

say() { printf '%s\n' "$*"; }

main() {
  case "$(uname -s)" in
    Darwin | Linux) ;;
    *) say "This script is for macOS and Linux. For Windows: https://github.com/speech115/telex#install"; exit 1 ;;
  esac
  before=$PATH
  PATH="$HOME/.local/bin:$PATH"
  export PATH

  if ! command -v uv >/dev/null 2>&1; then
    say "Installing uv, which brings the Python that Telex needs..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
  fi

  repo=https://github.com/speech115/telex
  source=${TELEX_SOURCE:-}
  if [ -z "$source" ]; then
    tag=$(curl -fsSLI -o /dev/null -w '%{url_effective}' "$repo/releases/latest")
    source="$repo/archive/refs/tags/${tag##*/}.tar.gz"
  fi
  say "Installing Telex..."
  uv tool install --quiet --force --python 3.12 "telex @ $source"
  # With the PATH of the person: uv adds its folder to the shell profile only when it is not there already.
  PATH=$before "$(command -v uv)" tool update-shell >/dev/null 2>&1 || true
  telex="$(uv tool dir --bin)/telex"
  "$telex" --version

  [ -z "${TELEX_NO_SETUP:-}" ] || return 0
  if [ -f "${TELEX_CONFIG:-$HOME/.config/telex.toml}" ]; then
    "$telex" skill
    "$telex" start
  elif (: </dev/tty) 2>/dev/null; then
    "$telex" setup </dev/tty
  else
    "$telex" setup
  fi
}

main
