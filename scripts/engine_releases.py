"""Resolve upstream versions centrally and apply them to disposable adapters."""

from functools import cache
import json
import re
import shutil
import subprocess
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from xml.etree import ElementTree

GO_MODULES = {
    "wago": "github.com/wago-org/wago",
    "wasm2go": "github.com/ncruces/wasm2go",
    "wazero": "github.com/tetratelabs/wazero",
    "wazy": "github.com/samyfodil/wazy",
}
CRATES = {
    "submilli": "submilli-wasm",
    "wasmer": "wasmer",
    "wasmi": "wasmi",
    "wasmtime": "wasmtime",
}
GITHUB = {
    "cleverwasm": "cleverlang/clever-wasm",
    "libwasm": "LadybirdBrowser/ladybird",
    "w2c2": "turbolent/w2c2",
    "wamr": "bytecodealliance/wasm-micro-runtime",
    "wasm2c": "WebAssembly/wabt",
    "wasm3": "wasm3/wasm3",
    "wasmedge": "WasmEdge/WasmEdge",
    "wavm": "WAVM/WAVM",
    "wizard": "titzer/wizard-engine",
    "zwasm": "zwasm/zwasm",
}
ASSET_FORMATS = {
    "wasm2c": ("wabt-{tag}-{arch}.tar.gz", {
        "linux/amd64": "linux-x64", "linux/arm64": "linux-arm64", "darwin/arm64": "macos-arm64",
    }),
    "wasmedge": ("WasmEdge-{tag}-{arch}.tar.gz", {
        "linux/amd64": "ubuntu20.04_x86_64", "linux/arm64": "ubuntu20.04_aarch64", "darwin/arm64": "darwin_arm64",
    }),
    "wavm": ("wavm-{tagflat}-{arch}.tar.gz", {
        "linux/amd64": "linux-x64", "darwin/amd64": "macos-x64", "darwin/arm64": "macos-arm64",
    }),
}
V8_PLATFORMS = {
    "darwin/amd64": "mac64", "darwin/arm64": "mac-arm64",
    "linux/amd64": "linux64", "linux/arm64": "linux-arm64",
}
FIREFOX_PLATFORMS = {
    "darwin/amd64": "mac", "darwin/arm64": "mac",
    "linux/amd64": "linux-x86_64", "linux/arm64": "linux-aarch64",
}
REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9./@+_-]*")
VERSION_TAG = re.compile(r"(?:WAMR-|v)?(\d+)\.(\d+)\.(\d+)")


@cache
def fetch(url):
    with urlopen(Request(url, headers={"User-Agent": "wasm-fyi-tracker"}), timeout=12) as result:
        return result.read()


def fetch_json(url):
    return json.loads(fetch(url))


@cache
def available(url):
    try:
        with urlopen(Request(url, method="HEAD", headers={"User-Agent": "wasm-fyi-tracker"}), timeout=12):
            return True
    except HTTPError as error:
        if error.code == 404:
            return False
        raise


@cache
def git_refs(repository):
    return subprocess.check_output(
        ["git", "ls-remote", "--symref", repository, "HEAD", "refs/tags/*"],
        text=True, timeout=25,
    ).splitlines()


def version_record(policy, version, upstream, **extra):
    if not REF.fullmatch(version) or ".." in version:
        raise ValueError(f"Unexpected upstream version: {version!r}")
    return {"policy": policy, "version": version, "upstream": upstream, **extra}


@cache
def github_authenticated():
    return shutil.which("gh") and subprocess.run(
        ["gh", "auth", "status", "--hostname", "github.com"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
    ).returncode == 0


def github_json(endpoint):
    if not github_authenticated():
        return fetch_json(f"https://api.github.com/{endpoint}")
    result = subprocess.run(["gh", "api", endpoint], capture_output=True, text=True, timeout=25)
    if result.returncode:
        message = result.stderr.strip()
        if "(HTTP 404)" in message:
            raise HTTPError(endpoint, 404, "Not Found", {}, None)
        raise ValueError(message)
    return json.loads(result.stdout)


@cache
def github_version(repository):
    api = f"repos/{repository}/releases"
    upstream = f"https://github.com/{repository}"
    try:
        release = github_json(api + "/latest")
        policy = "release"
    except HTTPError as error:
        if error.code != 404:
            raise
        releases = [release for release in github_json(api + "?per_page=20") if not release["draft"]]
        release = max(releases, key=lambda item: item["published_at"], default=None)
        policy = "prerelease" if release and release["prerelease"] else "release"
    if release:
        return version_record(policy, release["tag_name"], release["html_url"]), release["assets"]

    refs = git_refs(upstream + ".git")
    tags = {}
    for ref in refs:
        if "\trefs/tags/" in ref:
            revision, tag = ref.split("\trefs/tags/", 1)
            tags[tag] = revision
    candidates = [tag for tag in tags if VERSION_TAG.fullmatch(tag)]
    if candidates:
        tag = max(candidates, key=lambda item: tuple(map(int, VERSION_TAG.fullmatch(item).groups())))
        commit = tags.get(tag + "^{}", tags[tag])
        return version_record("version-tag", tag, f"{upstream}/tree/{commit}", commit=commit), []
    commit = next(ref.split()[0] for ref in refs if ref.endswith("\tHEAD") and not ref.startswith("ref:"))
    return version_record("default-branch", commit, f"{upstream}/tree/{commit}", commit=commit), []


@cache
def webkit_release(source, option):
    output = subprocess.check_output(
        ["python3", str(source / "scripts/sync-jsc-releases.py"), option], timeout=30,
    )
    return json.loads(output)


def resolve(runtime, host, source):
    if runtime in GO_MODULES:
        url = f"https://proxy.golang.org/{GO_MODULES[runtime]}/@latest"
        return version_record("go-module", fetch_json(url)["Version"], url)
    if runtime in CRATES:
        crate = CRATES[runtime]
        url = f"https://crates.io/api/v1/crates/{crate}"
        return version_record("crate-stable", fetch_json(url)["crate"]["max_stable_version"], url)
    if runtime == "chasm":
        url = "https://repo.maven.apache.org/maven2/io/github/charlietap/chasm/chasm-jvm/maven-metadata.xml"
        version = ElementTree.fromstring(fetch(url)).findtext("versioning/release")
        return version_record("maven-release", version, url)
    if runtime == "v8":
        url = f"https://storage.googleapis.com/chromium-v8/official/canary/v8-{V8_PLATFORMS[host]}-rel-latest.json"
        return version_record("v8-canary", fetch_json(url)["version"], url)
    if runtime == "spidermonkey":
        url = "https://product-details.mozilla.org/1.0/firefox_versions.json"
        version = fetch_json(url)["LATEST_FIREFOX_VERSION"]
        asset = f"https://archive.mozilla.org/pub/firefox/releases/{version}/jsshell/jsshell-{FIREFOX_PLATFORMS[host]}.zip"
        if not available(asset):
            return version_record("host-package", version, url, note="Firefox release shell unavailable for this host")
        return version_record("firefox-release", version, url, asset=asset)
    if runtime == "jsc":
        if host.startswith("darwin/"):
            upstream = "https://developer.apple.com/documentation/safari-release-notes"
            stable = [item for item in webkit_release(source, "--list")
                      if re.fullmatch(r"Safari \d+(?:\.\d+)+", item["release"])]
            if stable:
                pinned = max(stable, key=lambda item: item["date"])
                archive = pinned["archive"]
                asset = ("https://s3-us-west-2.amazonaws.com/minified-archives.webkit.org/"
                         f"mac-sequoia-x86_64-arm64-release/{archive}.zip")
                if available(asset):
                    return version_record("safari-milestone-archive", pinned["release"].split()[-1], upstream,
                                          asset=asset, archive=archive)
            return {"policy": "system-safari", "upstream": upstream,
                    "note": "No verified Safari milestone archive available"}
        releases = webkit_release(source, "--check")
        stable = releases["upstream_webkitgtk_stable"]
        pinned = releases["latest_pinned"]
        if not stable["date"]:
            raise ValueError(f"WebKitGTK release lookup failed: {stable['version']}")
        arch = {"linux/amd64": "x86_64", "linux/arm64": "aarch64"}[host]
        asset = f"https://webkitgtk.org/jsc-built-products/{arch}/release/{pinned['archive']}.zip"
        if stable["date"] == pinned["date"] and stable["version"] in pinned["release"] and available(asset):
            return version_record("webkitgtk-release-archive", stable["version"], "https://webkitgtk.org/releases/",
                                  asset=asset, archive=pinned["archive"])
        return version_record("host-package", stable["version"], "https://webkitgtk.org/releases/",
                              note="No verified archive mapping for this stable WebKitGTK release and host")
    if runtime in GITHUB:
        release, assets = github_version(GITHUB[runtime])
        if runtime in ASSET_FORMATS:
            pattern, platforms = ASSET_FORMATS[runtime]
            if host not in platforms:
                policy = "source-release" if runtime == "wasm2c" else "no-release-asset"
                return {**release, "policy": policy}
            tag = release["version"]
            name = pattern.format(tag=tag, tagflat=tag.replace("/", "-"), arch=platforms[host])
            asset = next((asset for asset in assets if asset["name"] == name), None)
            if asset and re.fullmatch(r"sha256:[0-9a-f]{64}", asset.get("digest") or ""):
                return {**release, "asset": asset["browser_download_url"], "sha256": asset["digest"][7:]}
            return {**release, "policy": "no-release-asset", "note": f"No verifiable release asset named {name}"}
        return release
    return {"policy": "registry-pin", "note": "No upstream release policy registered"}


def replace_one(path, pattern, replacement):
    current = path.read_text(encoding="utf-8")
    updated, count = re.subn(pattern, replacement, current, flags=re.MULTILINE)
    if count != 1:
        raise ValueError(f"{path} does not have exactly one matching version pin")
    path.write_text(updated, encoding="utf-8")


def apply(runtime, release, source):
    """Return build environment overrides; update package pins in the runner checkout."""
    policy = release["policy"]
    if policy in ("resolution-error", "no-release-asset"):
        raise ValueError(release.get("note", "No verified upstream release archive for this host"))
    if policy in ("system-safari", "registry-pin"):
        return {}
    version = release["version"]
    if not REF.fullmatch(version) or ".." in version:
        raise ValueError(f"Unexpected release version: {version!r}")
    env = {"TRACKER_ENGINE_VERSION": version, "TRACKER_ENGINE_POLICY": policy}
    for field, name in (("asset", "TRACKER_ENGINE_ASSET"), ("sha256", "TRACKER_ENGINE_SHA256"),
                        ("archive", "TRACKER_ENGINE_ARCHIVE"), ("commit", "TRACKER_ENGINE_COMMIT")):
        if field in release:
            env[name] = release[field]

    adapter = source / "engines" / runtime / "adapter"
    if runtime == "wago":
        env["WASMFYI_WAGO_REF"] = version
    elif runtime in ("wazero", "wazy"):
        subprocess.run(["go", "mod", "edit", f"-require={GO_MODULES[runtime]}@{version}"], cwd=adapter, check=True)
    elif runtime in CRATES:
        crate = CRATES[runtime]
        replace_one(adapter / "Cargo.toml", rf'^(\s*{re.escape(crate)}\s*=\s*(?:\{{[^}}]*?version\s*=\s*)?")[^"]+(")',
                    lambda match: f'{match[1]}={version}{match[2]}')
        replace_one(adapter / "src/main.rs", r'("version"\s*:\s*")[^"]+(")',
                    lambda match: f'{match[1]}{version}{match[2]}')
    elif runtime in ("chasm", "wamr"):
        var = "VER" if runtime == "chasm" else "WAMR_VER"
        replace_one(adapter / "build.sh", rf'^{var}="[^"]+"', f'{var}="{version.removeprefix("WAMR-")}"')
        env["WASMFYI_TRACKER_RUNTIME_VERSION"] = version
    elif runtime == "wasm3":
        path = adapter / "build.sh"
        text, count = re.subn(r"(?<=wasm3-)0\.\d+\.\d+|(?<=/refs/tags/v)0\.\d+\.\d+",
                              version.removeprefix("v"), path.read_text(encoding="utf-8"))
        if count != 4:
            raise ValueError("Could not locate wasm3 source pins")
        path.write_text(text, encoding="utf-8")
        env["WASMFYI_TRACKER_RUNTIME_VERSION"] = version
    elif runtime == "libwasm":
        env["WASMFYI_LIBWASM_REF"] = version
    elif runtime == "cleverwasm":
        env["CLEVER_WASM_REF"] = version
    elif runtime == "v8":
        env["WASMFYI_V8_VERSION"] = version
        path = adapter / "build.sh"
        if 'V8_OS="linux-arm64"' not in path.read_text(encoding="utf-8"):
            replace_one(path, r'^  Linux:x86_64\)  V8_OS="linux64" ;;$',
                        '  Linux:x86_64)  V8_OS="linux64" ;;\n  Linux:aarch64) V8_OS="linux-arm64" ;;')
    elif runtime == "wizard":
        path = adapter / "build.sh"
        replace_one(path, r"  git clone --depth 1 https://github\.com/titzer/wizard-engine \.src/wizard-engine$",
                    "  git init .src/wizard-engine\n"
                    '  git -C .src/wizard-engine fetch --depth 1 https://github.com/titzer/wizard-engine "$TRACKER_ENGINE_VERSION"\n'
                    "  git -C .src/wizard-engine checkout --detach FETCH_HEAD")
        env["WASMFYI_TRACKER_RUNTIME_VERSION"] = version
    return env
