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
  jsc-*:darwin/*)
    if [[ ${TRACKER_ENGINE_POLICY:-} == safari-milestone-archive ]]; then
      dir="$RUNNER_TEMP/safari-jsc"
      mkdir -p "$dir"
      curl -fsSL --retry 3 --max-time 180 "$TRACKER_ENGINE_ASSET" -o "$dir/jsc.zip"
      unzip -qo "$dir/jsc.zip" "Release/jsc" "Release/JavaScriptCore.framework/*" -d "$dir"
      rm "$dir/jsc.zip"
      chmod +x "$dir/Release/jsc"
      cat > "$dir/jsc-wrapper" <<'WRAPPER'
#!/usr/bin/env bash
set -euo pipefail
dir=$(cd "$(dirname "$0")/Release" && pwd)
export DYLD_FRAMEWORK_PATH="$dir" DYLD_LIBRARY_PATH="$dir"
exec "$dir/jsc" "$@"
WRAPPER
      chmod +x "$dir/jsc-wrapper"
      {
        printf 'WASMFYI_JSC=%s\n' "$dir/jsc-wrapper"
        printf 'WASMFYI_JSC_VERSION=Safari %s milestone (%s)\n' "$TRACKER_ENGINE_VERSION" "$TRACKER_ENGINE_ARCHIVE"
      } >> "$GITHUB_ENV"
    fi
    ;;
  jsc-*:linux/*)
    if [[ ${TRACKER_ENGINE_POLICY:-} == webkitgtk-release-archive ]]; then
      dir="$RUNNER_TEMP/webkitgtk"
      mkdir -p "$dir"
      curl -fsSL --retry 3 --max-time 180 "$TRACKER_ENGINE_ASSET" -o "$dir/jsc.zip"
      unzip -qo "$dir/jsc.zip" -d "$dir"
      chmod +x "$dir/bin/jsc"
      cat > "$dir/jsc-wrapper" <<'WRAPPER'
#!/usr/bin/env bash
set -euo pipefail
dir=$(cd "$(dirname "$0")" && pwd)
export LD_LIBRARY_PATH="$dir/lib"
case "$(uname -m)" in
  x86_64) loader="$dir/lib/ld-linux-x86-64.so.2" ;;
  aarch64) loader="$dir/lib/ld-linux-aarch64.so.1" ;;
esac
if [[ -f "$loader" ]]; then
  chmod +x "$loader"
  exec "$loader" "$dir/bin/jsc" "$@"
fi
exec "$dir/bin/jsc" "$@"
WRAPPER
      chmod +x "$dir/jsc-wrapper"
      {
        printf 'WASMFYI_JSC=%s\n' "$dir/jsc-wrapper"
        printf 'WASMFYI_JSC_VERSION=WebKitGTK %s (%s)\n' "$TRACKER_ENGINE_VERSION" "$TRACKER_ENGINE_ARCHIVE"
      } >> "$GITHUB_ENV"
      exit 0
    fi
    package=libjavascriptcoregtk-bin
    install_apt "$package"
    shell=$(dpkg -L "$package" | awk '/\/jsc$/ {print; exit}')
    test -x "$shell"
    {
      printf 'WASMFYI_JSC=%s\n' "$shell"
      printf 'WASMFYI_JSC_VERSION=WebKitGTK %s\n' "$(dpkg-query -W -f='${Version}' "$package")"
    } >> "$GITHUB_ENV"
    ;;
  spidermonkey-*:*)
    bin="$RUNNER_TEMP/tracker-bin"
    mkdir -p "$bin"
    if [[ ${TRACKER_ENGINE_POLICY:-} == firefox-release ]]; then
      dir="$RUNNER_TEMP/jsshell"
      mkdir -p "$dir"
      curl -fsSL --retry 3 --max-time 180 "$TRACKER_ENGINE_ASSET" -o "$dir/jsshell.zip"
      unzip -qo "$dir/jsshell.zip" -d "$dir"
      chmod +x "$dir/js"
      cat > "$bin/js" <<'WRAPPER'
#!/usr/bin/env bash
set -euo pipefail
dir="$(cd "$(dirname "$0")/../jsshell" && pwd)"
export LD_LIBRARY_PATH="$dir" DYLD_LIBRARY_PATH="$dir"
exec "$dir/js" "$@"
WRAPPER
      chmod +x "$bin/js"
      "$bin/js" --version
      printf 'WASMFYI_TRACKER_RUNTIME_VERSION=%s\n' "$TRACKER_ENGINE_VERSION" >> "$GITHUB_ENV"
    else
      if [[ "$host" == linux/* ]]; then
        install_apt libmozjs-115-dev
        shell=/usr/bin/js115
      elif [[ "$host" == darwin/amd64 ]]; then
        HOMEBREW_NO_AUTO_UPDATE=1 brew install spidermonkey@140
        shell="$(brew --prefix spidermonkey@140)/bin/js140"
      else
        HOMEBREW_NO_AUTO_UPDATE=1 brew install spidermonkey
        shell="$(brew --prefix spidermonkey)/bin/js"
      fi
      test -x "$shell"
      ln -s "$shell" "$bin/js"
      printf 'WASMFYI_TRACKER_RUNTIME_VERSION=%s\n' "$("$shell" --version)" >> "$GITHUB_ENV"
    fi
    printf '%s\n' "$bin" >> "$GITHUB_PATH"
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
    GOBIN="$RUNNER_TEMP/tracker-bin" go install "github.com/ncruces/wasm2go@$TRACKER_ENGINE_VERSION"
    printf '%s\n' "$RUNNER_TEMP/tracker-bin" >> "$GITHUB_PATH"
    printf 'WASMFYI_TRACKER_RUNTIME_VERSION=%s\n' "$TRACKER_ENGINE_VERSION" >> "$GITHUB_ENV"
    ;;
  w2c2-*:*)
    revision=${TRACKER_ENGINE_COMMIT:-$TRACKER_ENGINE_VERSION}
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
    install="$RUNNER_TEMP/wabt"
    if [[ "$TRACKER_ENGINE_POLICY" == source-release ]]; then
      git clone --depth 1 --recursive --branch "$TRACKER_ENGINE_VERSION" https://github.com/WebAssembly/wabt "$install"
      cmake -S "$install" -B "$install/build" -DCMAKE_BUILD_TYPE=Release -DBUILD_TESTS=OFF -DBUILD_LIBWASM=OFF
      cmake --build "$install/build" --target wasm2c --parallel 4
      printf '%s\n' "$install/build" >> "$GITHUB_PATH"
      printf 'WASM2C_RT_DIR=%s\n' "$install/wasm2c" >> "$GITHUB_ENV"
      exit 0
    fi
    unpack_release "$TRACKER_ENGINE_ASSET" "$TRACKER_ENGINE_SHA256" "$install"
    bin=$(find "$install" -type f -name wasm2c -print | head -1)
    runtime=$(find "$install" -type f -name wasm-rt-impl.c -print | head -1)
    test -x "$bin"
    test -f "$runtime"
    printf '%s\n' "$(dirname "$bin")" >> "$GITHUB_PATH"
    printf 'WASM2C_RT_DIR=%s\n' "$(dirname "$runtime")" >> "$GITHUB_ENV"
    ;;
  wasmedge-*:linux/*|wasmedge-*:darwin/arm64)
    install="$RUNNER_TEMP/wasmedge"
    unpack_release "$TRACKER_ENGINE_ASSET" "$TRACKER_ENGINE_SHA256" "$install"
    headers=$(find "$install" -type d -path '*/include/wasmedge' -print | head -1)
    test -n "$headers"
    printf 'WASMEDGE_PREFIX=%s\n' "$(dirname "$(dirname "$headers")")" >> "$GITHUB_ENV"
    ;;
  zwasm-*:*)
    zig_version=0.17.1
    runtime_version=$TRACKER_ENGINE_VERSION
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
    install="$RUNNER_TEMP/wavm"
    unpack_release "$TRACKER_ENGINE_ASSET" "$TRACKER_ENGINE_SHA256" "$install"
    test -f "$install/include/WAVM/wavm-c/wavm-c.h"
    {
      printf 'WAVM_INCLUDE=%s\nWAVM_LIB=%s\n' "$install/include" "$install/lib"
      printf 'WASMFYI_TRACKER_RUNTIME_VERSION=%s\n' "$TRACKER_ENGINE_VERSION"
    } >> "$GITHUB_ENV"
    ;;
esac
