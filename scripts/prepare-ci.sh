#!/usr/bin/env bash
# Hosted prerequisites for registry adapters that expect an external shell or SDK.
set -euo pipefail

unpack_release() {
  local url=$1 digest=$2 destination=$3 archive
  archive=$(mktemp "$RUNNER_TEMP/tracker-release.XXXXXXXX")
  curl --fail --silent --show-error --location --retry 3 --max-time 160 "$url" -o "$archive"
  printf '%s  %s\n' "$digest" "$archive" | shasum -a 256 -c
  mkdir -p "$destination"
  tar -xf "$archive" -C "$destination"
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
    package=libjavascriptcoregtk-bin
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
  wasm2go-*:*)
    mkdir -p "$RUNNER_TEMP/tracker-bin"
    GOBIN="$RUNNER_TEMP/tracker-bin" go install github.com/ncruces/wasm2go@v0.5.0
    printf '%s\n' "$RUNNER_TEMP/tracker-bin" >> "$GITHUB_PATH"
    ;;
  w2c2-*:*)
    revision=b0df88f5f877aed16eae32b1699c55cd0b4d2027
    source_dir="$RUNNER_TEMP/w2c2-src"
    git init "$source_dir"
    git -C "$source_dir" fetch --depth 1 https://github.com/turbolent/w2c2.git "$revision"
    git -C "$source_dir" checkout --detach FETCH_HEAD
    cmake -S "$source_dir" -B "$source_dir/build" -DCMAKE_BUILD_TYPE=Release
    cmake --build "$source_dir/build" --target w2c2 --parallel 4
    printf 'W2C2_INCLUDE_DIR=%s\nWASMFYI_TRACKER_RUNTIME_VERSION=%s\n' "$source_dir/w2c2" "$revision" >> "$GITHUB_ENV"
    printf '%s\n' "$source_dir/build/w2c2" >> "$GITHUB_PATH"
    ;;
  wasm2c-*:*)
    version=1.0.42
    install="$RUNNER_TEMP/wabt"
    case "$host" in
      linux/amd64) asset=linux-x64; digest=84895407a6bbb80e918f33b16b2fb2206021c150b6bc9ff6f761263a745ab131 ;;
      linux/arm64) asset=linux-arm64; digest=a7632c1cc66f70886441842ecf5a2ffa91a98c79e026059458451234ad013ea8 ;;
      darwin/arm64) asset=macos-arm64; digest=3f654779b436c628db3ca4323c51538815f5fbc887a6d5f3bb1c18d36281e240 ;;
      darwin/amd64)
        git clone --depth 1 --recursive --branch "$version" https://github.com/WebAssembly/wabt "$install"
        cmake -S "$install" -B "$install/build" -DCMAKE_BUILD_TYPE=Release -DBUILD_TESTS=OFF -DBUILD_LIBWASM=OFF
        cmake --build "$install/build" --target wasm2c --parallel 4
        printf '%s\n' "$install/build" >> "$GITHUB_PATH"
        printf 'WASM2C_RT_DIR=%s\n' "$install/wasm2c" >> "$GITHUB_ENV"
        exit 0
        ;;
    esac
    unpack_release "https://github.com/WebAssembly/wabt/releases/download/${version}/wabt-${version}-${asset}.tar.gz" "$digest" "$install"
    bin=$(find "$install" -type f -name wasm2c -print | head -1)
    runtime=$(find "$install" -type f -name wasm-rt-impl.c -print | head -1)
    test -x "$bin"
    test -f "$runtime"
    printf '%s\n' "$(dirname "$bin")" >> "$GITHUB_PATH"
    printf 'WASM2C_RT_DIR=%s\n' "$(dirname "$runtime")" >> "$GITHUB_ENV"
    ;;
  wasmedge-*:linux/*|wasmedge-*:darwin/arm64)
    version=0.19.0
    install="$RUNNER_TEMP/wasmedge"
    case "$host" in
      linux/amd64) asset=ubuntu20.04_x86_64; digest=ab3c7bb23df495a49c74f6824916eaf2b07a3cea54f035bc9ed18463fa690eb9 ;;
      linux/arm64) asset=ubuntu20.04_aarch64; digest=8c3b2334b98e5e210147791212f17ff65c75ec0b51208f219a22337919397424 ;;
      darwin/arm64) asset=darwin_arm64; digest=ff468efd15ce4851f597a9c28c58bdcfddf328afdda1f975ab1d2d06ce81d168 ;;
    esac
    unpack_release "https://github.com/WasmEdge/WasmEdge/releases/download/${version}/WasmEdge-${version}-${asset}.tar.gz" "$digest" "$install"
    headers=$(find "$install" -type d -path '*/include/wasmedge' -print | head -1)
    test -n "$headers"
    printf 'WASMEDGE_PREFIX=%s\n' "$(dirname "$(dirname "$headers")")" >> "$GITHUB_ENV"
    ;;
  zwasm-*:*)
    zig_version=0.17.1
    runtime_version=v2.12.2
    case "$host" in
      darwin/amd64) asset=x86_64-macos; digest=9af07b20319fbd0c92ee46ad23e81d6a782b1aaea2cfb8dcbff35f1d2c7ddbb7 ;;
      darwin/arm64) asset=aarch64-macos; digest=75f1bc7a1e9852f17ec9a0c1895f767c4ec56d46bc8a834920eece1d0359dd8d ;;
      linux/amd64) asset=x86_64-linux; digest=3581863e3cbcfd0fce0efc682ce7e9e93da96668a977791d356a26d2a7e9b17a ;;
      linux/arm64) asset=aarch64-linux; digest=a1546d5646eb184437918d6635ca6b762a0e889eac09cef720ee7a1ed3fe7795 ;;
    esac
    zig_dir="zig-$asset-$zig_version"
    unpack_release "https://ziglang.org/download/$zig_version/$zig_dir.tar.xz" "$digest" "$RUNNER_TEMP"
    src="$RUNNER_TEMP/zwasm"
    git clone --depth 1 --branch "$runtime_version" https://github.com/zwasm/zwasm.git "$src"
    (cd "$src" && "$RUNNER_TEMP/$zig_dir/zig" build static-lib -Doptimize=ReleaseFast -Dcompiler-rt=true)
    printf 'ZWASM_SRC=%s\nWASMFYI_TRACKER_RUNTIME_VERSION=%s@%s\n'       "$src" "$runtime_version" "$(git -C "$src" rev-parse --short HEAD)" >> "$GITHUB_ENV"
    ;;
  wavm-*:darwin/*|wavm-*:linux/amd64)
    date=2026-04-05
    install="$RUNNER_TEMP/wavm"
    case "$host" in
      linux/amd64) asset=linux-x64; digest=08dca3e7ff14d48084a94dc9ecc7238c6c2d49ca78d81dec070b1049a1296f8d ;;
      darwin/amd64) asset=macos-x64; digest=431e61973b76decee45af46562a7969d137db80d17f55e2080a7aae58162ce6a ;;
      darwin/arm64) asset=macos-arm64; digest=282a2ced65ffcce9a7e15bf7c1f4160fa7e49d439ab6c4efd5fafda2c37d2c86 ;;
    esac
    unpack_release "https://github.com/WAVM/WAVM/releases/download/nightly/$date/wavm-nightly-$date-$asset.tar.gz" "$digest" "$install"
    test -f "$install/include/WAVM/wavm-c/wavm-c.h"
    {
      printf 'WAVM_INCLUDE=%s\nWAVM_LIB=%s\n' "$install/include" "$install/lib"
      printf 'WASMFYI_TRACKER_RUNTIME_VERSION=nightly/%s\n' "$date"
    } >> "$GITHUB_ENV"
    ;;
esac
