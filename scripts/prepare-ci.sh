#!/usr/bin/env bash
# Hosted prerequisites for registry adapters that expect an external shell or SDK.
set -euo pipefail

unpack_release() {
  local url=$1 digest=$2 destination=$3 archive
  archive=$(mktemp "$RUNNER_TEMP/tracker-release.XXXXXXXX")
  curl --fail --silent --show-error --location --retry 3 --max-time 160 "$url" -o "$archive"
  printf '%s  %s\n' "$digest" "$archive" | shasum -a 256 -c
  mkdir -p "$destination"
  tar -xzf "$archive" -C "$destination"
  rm "$archive"
}

install_apt() {
  sudo apt-get update -qq
  sudo apt-get install -y --no-install-recommends "$@"
}

target=$1
host=$2
case "$target:$host" in
  jsc-*:linux/*)
    package=libjavascriptcoregtk-4.0-bin
    install_apt "$package"
    shell=$(dpkg -L "$package" | awk '/\/jsc$/ {print; exit}')
    test -x "$shell"
    {
      printf 'WASMFYI_JSC=%s\n' "$shell"
      printf 'WASMFYI_JSC_VERSION=WebKitGTK %s\n' "$(dpkg-query -W -f='${Version}' "$package")"
    } >> "$GITHUB_ENV"
    ;;
  spidermonkey-*:linux/*|spidermonkey-*:darwin/amd64)
    if [[ "$host" == linux/* ]]; then
      install_apt libmozjs-115-dev
      shell=/usr/bin/js115
    else
      HOMEBREW_NO_AUTO_UPDATE=1 brew install spidermonkey@140
      shell="$(brew --prefix spidermonkey@140)/bin/js140"
    fi
    test -x "$shell"
    mkdir -p "$RUNNER_TEMP/tracker-bin"
    ln -s "$shell" "$RUNNER_TEMP/tracker-bin/js"
    printf '%s\n' "$RUNNER_TEMP/tracker-bin" >> "$GITHUB_PATH"
    printf 'WASMFYI_TRACKER_RUNTIME_VERSION=%s\n' "$("$shell" --version)" >> "$GITHUB_ENV"
    ;;
  spidermonkey-*:darwin/arm64)
    HOMEBREW_NO_AUTO_UPDATE=1 brew install spidermonkey
    bin="$(brew --prefix spidermonkey)/bin"
    printf '%s\n' "$bin" >> "$GITHUB_PATH"
    printf 'WASMFYI_TRACKER_RUNTIME_VERSION=%s\n' "$("$bin/js" --version)" >> "$GITHUB_ENV"
    ;;
  wago-tinygo:*)
    version=0.45.0
    case "$host" in
      darwin/amd64) digest=75b73c69374a6a71b2e21dedd5d244bb3a8c2fd680c3df2fa5c2576319501979 ;;
      darwin/arm64) digest=3feb25a3f5c0a9f95351724bd587611ff80fba29a6e26100d777ff8fe5c513a7 ;;
      linux/amd64) digest=a8557e525b8b125b02ca52b6ece5ec3bd9bda8e6d9a04321a3b3a9c5c82bc8a8 ;;
      linux/arm64) digest=20884c786bd891a6dc7f195d9fd71ddf2a9554039a039d9d5b986667cfb81576 ;;
    esac
    unpack_release "https://github.com/tinygo-org/tinygo/releases/download/v$version/tinygo$version.${host/\//-}.tar.gz" \
      "$digest" "$RUNNER_TEMP"
    "$RUNNER_TEMP/tinygo/bin/tinygo" version
    printf '%s\n' "$RUNNER_TEMP/tinygo/bin" >> "$GITHUB_PATH"
    ;;
esac
