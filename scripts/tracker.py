#!/usr/bin/env python3
"""Plan, run, and collect the wasm.fyi feature suite on native hosts."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import signal
import subprocess

import engine_releases

RUNNERS = {
    "linux/amd64": "ubuntu-24.04",
    "linux/arm64": "ubuntu-24.04-arm",
    "darwin/amd64": "macos-15-intel",
    "darwin/arm64": "macos-15",
}


def read(path):
    return json.loads(path.read_bytes())


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def git_revision(directory):
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=directory, text=True).strip()


def release_lock(targets, source):
    hosts_by_runtime = {}
    for target in targets:
        if target["runner"]:
            hosts_by_runtime.setdefault(target["runtime"], set()).add(target["platform"])

    def lookup(item):
        runtime, hosts = item
        releases = {}
        for host in sorted(hosts):
            try:
                release = engine_releases.resolve(runtime, host, source)
            except (OSError, ValueError, subprocess.SubprocessError, KeyError, TypeError, SyntaxError) as error:
                print(f"{runtime} on {host}: release resolution failed: {error}")
                release = {"policy": "resolution-error", "note": str(error)}
            releases[f"{runtime}:{host}"] = release
        return releases

    with ThreadPoolExecutor(max_workers=8) as pool:
        return {key: release for releases in pool.map(lookup, sorted(hosts_by_runtime.items()))
                for key, release in releases.items()}


def apply_release(args):
    planned = read(args.plan)
    if git_revision(args.source) != planned["source_revision"]:
        raise ValueError("Registry revision does not match the release plan")
    target = next(target for target in planned["targets"] if target["key"] == args.key)
    release = target.get("release")
    if release is None:
        raise ValueError("Target has no release policy in the plan")
    env = engine_releases.apply(target["runtime"], release, args.source)
    with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as output:
        for name, value in env.items():
            if "\n" in value or "\r" in value:
                raise ValueError(f"Invalid environment value for {name}")
            print(f"{name}={value}", file=output)



def plan(args):
    targets = []
    keys = set()
    engines = args.source / "engines"
    for path in sorted(engines.glob("*/manifest.json")):
        engine = read(path)
        for reference in engine["backends"]:
            backend = read(path.parent / reference)
            name = f"{engine['id']}-{backend['id']}"
            platforms = backend.get("platforms", engine.get("platforms", []))
            if not platforms:
                raise ValueError(f"No platforms listed for {name}")
            for host in sorted(platforms):
                if args.backend and args.backend != name:
                    continue
                if args.platform and args.platform != host:
                    continue
                key = f"{name}--{host.replace('/', '-')}"
                if not re.fullmatch(r"[a-z0-9-]+", key) or key in keys:
                    raise ValueError(f"Invalid or repeated target {key}")
                keys.add(key)
                targets.append({
                    "key": key,
                    "target": name,
                    "runtime": engine["id"],
                    "platform": host,
                    "runner": RUNNERS.get(host) if engine.get("enabled", True) else None,
                    "enabled": engine.get("enabled", True),
                })

    matrix = {"include": [target for target in targets if target["runner"]]}
    if not targets or not matrix["include"] or len(matrix["include"]) > 256:
        raise ValueError(f"Invalid selection or GitHub Actions matrix size: {len(matrix['include'])}")

    if args.latest_engines:
        releases = release_lock(targets, args.source.resolve())
        for target in targets:
            key = f"{target['runtime']}:{target['platform']}"
            if target["runner"]:
                target["release"] = releases[key]

    manifest = args.source / "corpora/features/manifest.json"
    suite = read(manifest)
    cases = {}
    for case in suite["tests"]:
        artifact = args.source / "corpora" / case["wasm"]
        digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
        if digest != case["sha256"] or case["id"] in cases:
            raise ValueError(f"Probe integrity check failed: {case['id']}")
        cases[case["id"]] = {field: case[field] for field in ("feature", "title", "sha256")}
    if not cases or len(cases) != suite["count"]:
        raise ValueError("Incorrect case count")

    revision = git_revision(args.source)
    write(args.output, {
        "source_revision": revision,
        "manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
        "scope": "partial" if args.backend or args.platform else "full",
        "cases": cases,
        "targets": targets,
    })
    if "GITHUB_OUTPUT" in os.environ:
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as outputs:
            print("matrix=" + json.dumps(matrix, separators=(",", ":")), file=outputs)
            print("revision=" + revision, file=outputs)
    print(f"{len(targets)} targets, {len(matrix['include'])} jobs, {len(cases)} probes")


def run_command(command, cwd, timeout, stdout, stderr):
    with stdout.open("wb") as out, stderr.open("wb") as err:
        with subprocess.Popen(command, cwd=cwd, stdout=out, stderr=err, start_new_session=True) as task:
            try:
                return task.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(task.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                task.wait()
                raise


def checked_report(path, target, cases):
    reports = read(path)
    if not isinstance(reports, list) or len(reports) != 1:
        raise ValueError("Expected exactly one adapter report")
    report = reports[0]
    if (report["engine"] != target["target"] or report["machine_id"] != target["key"]
            or set(report["cases"]) != set(cases)):
        raise ValueError("Adapter report does not match the planned target and probe IDs")
    counts = Counter(case["status"] for case in report["cases"].values())
    if set(counts) - {"pass", "fail", "unsupported", "error"}:
        raise ValueError("Unknown case status")
    if (report["total"], report["passed"], report["failed"], report["unsupported"]) != (
        len(cases), counts["pass"], counts["fail"] + counts["error"], counts["unsupported"]
    ):
        raise ValueError("Inconsistent adapter report totals")
    return report, dict(counts)


def capture(args):
    planned = read(args.plan)
    target = next(target for target in planned["targets"] if target["key"] == args.key)
    source = args.source.resolve()
    args.output.mkdir(parents=True, exist_ok=True)
    row = {
        **target,
        "source_revision": git_revision(source),
        "host": {
            "system": platform.system(),
            "machine": platform.machine(),
            "release": platform.release(),
            "image": os.getenv("ImageOS"),
            "image_version": os.getenv("ImageVersion"),
        },
        "started_at": utc_now(),
    }
    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(platform.machine(), platform.machine())
    actual_platform = f"{platform.system().lower()}/{arch}"
    if row["source_revision"] != planned["source_revision"] or actual_platform != target["platform"]:
        row.update(status="setup-error", detail=f"Registry revision or native platform mismatch ({actual_platform})")
    elif args.release_failed:
        release = target["release"]
        row.update(status="setup-error", detail=release.get("note", "Selected engine release could not be applied"))
    elif args.setup_failed:
        row.update(status="setup-error", detail="Hosted prerequisite installation failed")
    else:
        captures = [
            ("setup", ["go", "build", "-o", str(args.output.resolve() / "wasmfyi"), "./cmd/wasmfyi"],
             source / "cli", 300),
            ("build", [str(args.output.resolve() / "wasmfyi"), "adapters", "--adapters", str(source / "engines"),
                       "build", target["target"]], source, 690),
            ("probe", [str(args.output.resolve() / "wasmfyi"), "features", "run", "-e", target["target"],
                       "--adapters", str(source / "engines"), "--corpora-dir", str(source / "corpora"),
                       "--machine-id", target["key"], "--no-save", "--json"], source, 180),
        ]
        for phase, command, cwd, seconds in captures:
            try:
                code = run_command(command, cwd, seconds, args.output / f"{phase}.stdout", args.output / f"{phase}.stderr")
            except subprocess.TimeoutExpired:
                row.update(status="timeout", phase=phase, detail=f"Exceeded {seconds}s")
                break
            except OSError as error:
                row.update(status=f"{phase}-error", detail=str(error))
                break
            if code:
                row.update(status=f"{phase}-error", detail=f"Command exited with status {code}")
                break
        else:
            try:
                report, counts = checked_report(args.output / "probe.stdout", target, planned["cases"])
                row.update(status="reported", report=report, counts=counts)
                version = os.getenv("WASMFYI_TRACKER_RUNTIME_VERSION")
                if version:
                    row["runtime_version"] = version
            except (ValueError, TypeError, KeyError, AttributeError) as error:
                row.update(status="probe-error", detail=str(error))
    row["finished_at"] = utc_now()
    write(args.output / "result.json", row)
    print(f"{args.key}: {row['status']} {row.get('detail', row.get('counts', ''))}")


def collect(args):
    planned = read(args.plan)
    results = {}
    paths = list(args.inputs.glob("capture-*/result.json"))
    # download-artifact extracts a single matching artifact directly into the destination.
    root_result = args.inputs / "result.json"
    if root_result.is_file():
        paths.append(root_result)
    for path in paths:
        row = read(path)
        key = row["key"]
        if key in results or (path != root_result and path.parent.name != f"capture-{key}"):
            raise ValueError(f"Capture identity mismatch: {path}")
        if row["source_revision"] != planned["source_revision"] and row["status"] != "setup-error":
            raise ValueError(f"Capture revision mismatch: {path}")
        results[key] = row
    published = []
    for target in planned["targets"]:
        row = results.pop(target["key"], None)
        if row is None:
            row = {**target, "status": "not-run"}
            if not target.get("enabled", True):
                row.update(status="disabled", detail="Disabled in the wasm.fyi registry")
            else:
                row["detail"] = "No capture artifact" if target["runner"] else "No configured native runner"
        if any(row[field] != target[field] for field in target):
            raise ValueError(f"Capture target mismatch: {target['key']}")
        published.append(row)
    if results:
        raise ValueError(f"Unplanned captures: {sorted(results)}")

    summary = dict(Counter(row["status"] for row in published))
    write(args.output, {
        "schema": 1,
        "generated_at": utc_now(),
        "tracker_revision": os.getenv("GITHUB_SHA"),
        "run_id": os.getenv("GITHUB_RUN_ID"),
        "run_attempt": os.getenv("GITHUB_RUN_ATTEMPT"),
        "run_url": args.run_url,
        **{field: planned[field] for field in ("source_revision", "manifest_sha256", "scope", "cases")},
        "summary": summary,
        "results": published,
    })
    print(json.dumps(summary, sort_keys=True))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    planning = commands.add_parser("plan")
    planning.add_argument("--source", type=Path, required=True)
    planning.add_argument("--output", type=Path, required=True)
    planning.add_argument("--backend", default="")
    planning.add_argument("--platform", default="")
    planning.add_argument("--latest-engines", action="store_true")
    planning.set_defaults(func=plan)
    applying = commands.add_parser("apply-release")
    applying.add_argument("--source", type=Path, required=True)
    applying.add_argument("--plan", type=Path, required=True)
    applying.add_argument("--key", required=True)
    applying.set_defaults(func=apply_release)
    capturing = commands.add_parser("capture")
    capturing.add_argument("--source", type=Path, required=True)
    capturing.add_argument("--plan", type=Path, required=True)
    capturing.add_argument("--key", required=True)
    capturing.add_argument("--output", type=Path, required=True)
    capturing.add_argument("--setup-failed", action="store_true")
    capturing.add_argument("--release-failed", action="store_true")
    capturing.set_defaults(func=capture)
    collecting = commands.add_parser("collect")
    collecting.add_argument("--plan", type=Path, required=True)
    collecting.add_argument("--inputs", type=Path, required=True)
    collecting.add_argument("--output", type=Path, required=True)
    collecting.add_argument("--run-url", default=None)
    collecting.set_defaults(func=collect)
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
