"""Select complete Glorp observations from verified publication history."""

from collections import Counter, defaultdict
from functools import cache
import hashlib
import json
import re
import subprocess

REPOSITORY = "wasm-fyi/tracker"
CERTIFICATE = "https://github.com/wasm-fyi/tracker/.github/workflows/glorp.yml@refs/heads/main"
PROTOCOL = "glorp-two-calls-phase-outcomes-v2"
WORKLOAD_TIMEOUT = 45.0
UNPINNED_POLICIES = {"host-package", "registry-pin", "system-safari", "resolution-error", "no-release-asset"}
# These signed runs used the same two-call execution contract before fingerprinting.
LEGACY_COMPATIBLE = {
    "8ca88711c6f5d031ebb2f3c738672f1d11d4803b",
    "3bb47c7aef3e75c00d892b5b961b2421d6309c7a",
    "550523071c9a511aed457d1892c500a7ea1a0125",
}
TIERS = ("1.0", "2.0", "3.0")


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@cache
def registry_build(source, revision, runtime):
    """Hash runtime build inputs without invalidating work on unrelated website edits."""
    return subprocess.check_output([
        "git", "ls-tree", revision, "--", f"engines/{runtime}", "cli/go.mod", "cli/go.sum",
        "scripts/engine-releases.py", "scripts/engine_releases.py", "scripts/prepare-engine.sh",
    ], cwd=source, text=True)


def fingerprint(plan, target, source):
    recipe = registry_build(source, plan["source_revision"], target["runtime"])
    return digest({
        "protocol": PROTOCOL,
        "workload_timeout": WORKLOAD_TIMEOUT,
        "manifest": plan["corpus_manifest_sha256"],
        "selection": plan["selection_sha256"],
        "recipe": recipe,
        "target": {field: target.get(field) for field in ("target", "platform", "runner", "release", "aot_compiler")},
    })


def is_pinned(target):
    release = target.get("release") or {}
    return bool(release.get("version")) and release.get("policy") not in UNPINNED_POLICIES


def matches_release(target, actual):
    if not is_pinned(target):
        return True
    expected = target["release"]["version"].removeprefix("WAMR-").removeprefix("v")
    return bool(re.search(rf"(?<![0-9.]){re.escape(expected)}(?![0-9.])", actual))


def complete(row, tier_sizes):
    if row.get("status") != "reported" or not row.get("runtime_version"):
        return False
    for tier in TIERS:
        counts = row.get("tiers", {}).get(tier, {})
        if (sum(counts.values()) != tier_sizes[tier] or
                any(counts.get(status, 0) for status in ("not-run", "harness-error", "integrity-error"))):
            return False
    return True


def verify(snapshot):
    bundle = snapshot.with_suffix(".sigstore.json")
    if not bundle.is_file():
        return False
    try:
        result = subprocess.run(
            ["gh", "attestation", "verify", str(snapshot), "--repo", REPOSITORY,
             "--cert-identity", CERTIFICATE, "--deny-self-hosted-runners", "--bundle", str(bundle)],
            capture_output=True, text=True, timeout=30,
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def compatible(snapshot, row, plan, target):
    if row.get("fingerprint"):
        return row["fingerprint"] == target["fingerprint"]
    return (
        snapshot.get("tracker_revision") in LEGACY_COMPATIBLE
        and snapshot["selected_count"] == snapshot["corpus_count"] == len(plan["workloads"])
        and all(row.get(key) == target.get(key) for key in ("target", "platform", "runner", "release", "aot_compiler"))
    )


@cache
def ensure_revision(source, revision):
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        return False
    command = ["git", "cat-file", "-e", f"{revision}^{{commit}}"]
    try:
        if subprocess.run(command, cwd=source, capture_output=True, timeout=5).returncode == 0:
            return True
        return subprocess.run(
            ["git", "fetch", "--quiet", "--depth=1", "origin", revision], cwd=source,
            capture_output=True, timeout=30,
        ).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def same_legacy_build(snapshot, plan, target, source):
    old = snapshot.get("source_revision", "")
    current = plan["source_revision"]
    if old == current:
        return True
    return (ensure_revision(source, old) and
            registry_build(source, old, target["runtime"]) == registry_build(source, current, target["runtime"]))



def selections(plan, history, source, verifier=verify):
    if history is None or not history.is_dir():
        return {}
    targets = {target["key"]: target for target in plan["targets"] if target.get("fingerprint")}
    tier_sizes = Counter(item["wasm_version"] for item in plan["workloads"])
    candidates = defaultdict(list)
    captured_versions = defaultdict(set)
    unresolved = set(targets)
    archives = sorted(
        (path for path in (history / "snapshots").glob("*.json")
         if re.fullmatch(r"\d+-\d+", path.stem)),
        key=lambda path: tuple(map(int, path.stem.split("-"))), reverse=True,
    )
    for path in [*archives, history / "latest.json"]:
        if not unresolved or not path.is_file():
            continue
        try:
            snapshot = json.loads(path.read_bytes())
            if (snapshot.get("schema") != 1 or snapshot.get("suite") != "glorp" or
                    snapshot.get("manifest_sha256") != plan["corpus_manifest_sha256"] or
                    snapshot.get("selected_count") != len(plan["workloads"]) or
                    not re.fullmatch(r"\d+", snapshot.get("run_id") or "")):
                continue
            matches = [row for row in snapshot["results"] if row["key"] in unresolved
                       and row.get("runtime_version") not in captured_versions[row["key"]]
                       and complete(row, tier_sizes) and matches_release(targets[row["key"]], row["runtime_version"])
                       and compatible(snapshot, row, plan, targets[row["key"]])]
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
            print(f"Ignoring unusable Glorp history {path.name}: {error}")
            continue
        if not matches:
            continue
        if not verifier(path):
            print(f"Ignoring unverified Glorp history {path.name}")
            continue
        for row in matches:
            key = row["key"]
            if not row.get("fingerprint") and not same_legacy_build(snapshot, plan, targets[key], source):
                continue
            captured_versions[key].add(row["runtime_version"])
            candidates[key].append({
                "run_id": snapshot["run_id"], "run_attempt": snapshot["run_attempt"],
                "runtime_version": row["runtime_version"], "tiers": row["tiers"],
                "failure_phases": row.get("failure_phases", {}),
            })
            if is_pinned(targets[key]):
                unresolved.remove(key)
    return dict(candidates)
