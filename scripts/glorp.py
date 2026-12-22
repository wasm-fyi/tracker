#!/usr/bin/env python3
"""Run pinned Glorp checksums through wasm.fyi's zero-import adapters."""

import argparse
import asyncio
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import signal
import subprocess
import tempfile

import tracker

DEFAULT_BACKENDS = "wago-go,wasmtime-cranelift,wazy-compiler,v8-default,wazero-compiler"
DEFAULT_PLATFORMS = "linux/amd64,linux/arm64"
TIERS = ("1.0", "2.0", "3.0")
OUTCOMES = {
    "pass", "wrong-result", "unsupported", "compile-rejected", "trap", "runtime-error",
    "adapter-exit", "crash", "timeout", "harness-error", "integrity-error",
}
HOST_ARCH = {"x86_64": "amd64", "aarch64": "arm64"}


def plan(args):
    manifest_path = args.corpus / "manifest.json"
    raw = manifest_path.read_bytes()
    manifest = json.loads(raw)
    workloads = manifest["workloads"]
    seen_ids = set()
    for item in workloads:
        expected_prefix = f"v{item['wasm_version'][0]}/workloads/"
        if (item["wasm_version"] not in TIERS or item["id"] in seen_ids or
                not item["wasm"].startswith(expected_prefix) or ".." in Path(item["wasm"]).parts or
                not item["wasm"].endswith("/out.wasm") or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"]) or
                not item["expected"] or not all(re.fullmatch(r"[0-9]+", value) for value in item["expected"])):
            raise ValueError(f"Invalid Glorp manifest entry {item['id']}")
        seen_ids.add(item["id"])
    if manifest["schema"] != 2 or len(workloads) != manifest["count"]:
        raise ValueError("Glorp manifest schema or workload count mismatch")
    if args.smoke:
        workloads = [entry for tier in TIERS for entry in sorted(
            (item for item in workloads if item["wasm_version"] == tier),
            key=lambda item: (item["bytes"], item["id"]),
        )[:3]]
    explicit = bool(args.backend or args.platform)
    args.backend = args.backend or DEFAULT_BACKENDS
    args.platform = args.platform or DEFAULT_PLATFORMS
    args.latest_engines = True
    tracker.plan(args)
    selected = tracker.read(args.output)
    selected.update(
        suite="glorp", scope="partial" if explicit or args.smoke else "full",
        corpus_revision=tracker.git_revision(args.corpus),
        corpus_manifest_sha256=hashlib.sha256(raw).hexdigest(),
        corpus_count=manifest["count"],
        workloads=[{key: item[key] for key in ("id", "wasm", "wasm_version", "sha256", "export", "args", "expected")}
                   for item in workloads],
    )
    del selected["cases"]
    tracker.write(args.output, selected)
    if "GITHUB_OUTPUT" in os.environ:
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as outputs:
            print("corpus_revision=" + selected["corpus_revision"], file=outputs)
    print(f"Selected {len(workloads)} Glorp workloads")


def adapter_command(source, target):
    base = source / "engines" / target["runtime"]
    backend_id = target["target"].removeprefix(target["runtime"] + "-")
    paths = tracker.read(base / "manifest.json")["backends"]
    backend_path = next(base / path for path in paths if tracker.read(base / path)["id"] == backend_id)
    backend = tracker.read(backend_path)
    override = backend_path.parent / "adapter"
    cwd = override if (override / "adapter.json").is_file() else base / "adapter"
    command = backend.get("run") or tracker.read(cwd / "adapter.json")["run"]
    return cwd, [command[0], *backend.get("node_flags", []), *backend.get("shell_flags", []),
                 *command[1:], *backend.get("args", [])]


class AdapterRejected(Exception):
    def __init__(self, response):
        self.response = response


def rejection(phase, response):
    message = str(response.get("error") or response.get("status") or "Adapter rejected request")
    if response.get("status") == "unsupported" or re.search(
        r"not supported|unsupported|not enabled|feature .*disabled|not implemented", message, re.I
    ):
        return "unsupported", message
    if phase == "compile":
        return "compile-rejected", message
    if re.search(r"trap|out of bounds|divide by zero|unreachable|stack overflow", message, re.I):
        return "trap", message
    return "runtime-error", message


async def stderr_tail(reader):
    tail = b""
    while chunk := await reader.read(8192):
        tail = (tail + chunk)[-1500:]
    return tail.decode(errors="replace").strip()


async def audit(cwd, command, corpus, item, timeout):
    process = None
    stderr = None
    phase = "launch"
    result = {}
    try:
        async def launch_request():
            nonlocal process, stderr, phase
            env = {**os.environ, "TMPDIR": scratch}
            process = await asyncio.create_subprocess_exec(
                *command, cwd=cwd, env=env, start_new_session=True,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            stderr = asyncio.create_task(stderr_tail(process.stderr))

            async def request(op, **fields):
                nonlocal phase
                phase = op
                process.stdin.write(json.dumps({"op": op, **fields}).encode() + b"\n")
                await process.stdin.drain()
                reply = await process.stdout.readline()
                if not reply:
                    raise EOFError("Adapter closed its output")
                response = json.loads(reply)
                if not isinstance(response.get("ok"), bool):
                    raise ValueError("Adapter response has no Boolean ok field")
                if not response["ok"]:
                    raise AdapterRejected(response)
                return response

            if item is None:
                info = await request("info")
                result.update(status="pass", info=info)
                return
            compiled = await request("compile", path=str(corpus / item["wasm"]))
            instance = await request("instantiate", module_id=compiled["module_id"], imports="none")
            observed = []
            for _ in range(2):
                response = await request("call", instance_id=instance["instance_id"], export=item["export"],
                                         args=item["args"], samples=1, warmup=0, repeat=1, iters=1)
                values = response["results"]
                if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
                    raise ValueError("Adapter returned non-string checksum values")
                observed.append(values)
            result.update(status="pass" if observed == [item["expected"]] * 2 else "wrong-result",
                          observed=observed)

        with tempfile.TemporaryDirectory(prefix="glorp-workload-") as scratch:
            try:
                await asyncio.wait_for(launch_request(), timeout)
            except asyncio.TimeoutError:
                result.update(status="timeout")
            except AdapterRejected as error:
                status, message = rejection(phase, error.response)
                result.update(status=status, detail=message[:1500])
            except (EOFError, BrokenPipeError, ConnectionResetError):
                result.update(status="adapter-exit")
            except (OSError, ValueError, KeyError, AttributeError) as error:
                result.update(status="harness-error", detail=str(error)[:1500])
            finally:
                if process:
                    if process.returncode is None and result.get("status") != "timeout":
                        try:
                            process.stdin.write(b'{"op":"quit"}\n')
                            process.stdin.close()
                            await asyncio.wait_for(process.wait(), 0.5)
                        except (asyncio.TimeoutError, BrokenPipeError, ConnectionResetError):
                            pass
                    code = process.returncode
                    if code is None:
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        await process.wait()
                    elif code < 0 and result.get("status") != "timeout":
                        result.update(status="crash", signal=-code)
                    elif code and result.get("status") == "pass":
                        result.update(status="adapter-exit", exit_code=code)
                    if stderr:
                        try:
                            diagnostics = await asyncio.wait_for(stderr, 1)
                            if diagnostics and result.get("status") != "pass":
                                result["stderr"] = diagnostics
                        except asyncio.TimeoutError:
                            pass
    except OSError as error:
        result.update(status="harness-error", detail=str(error)[:1500])
    return {**result, "phase": phase}


async def workloads(cwd, command, args, plan, output):
    pending = iter(plan["workloads"])
    count = 0
    with (output / "workloads.jsonl").open("w", encoding="utf-8", buffering=1) as journal:
        async def worker():
            nonlocal count
            for item in pending:
                try:
                    digest = hashlib.sha256((args.corpus / item["wasm"]).read_bytes()).hexdigest()
                    if digest != item["sha256"]:
                        raise ValueError("Input SHA-256 does not match the Glorp manifest")
                    result = await audit(cwd, command, args.corpus, item, args.timeout)
                except (OSError, ValueError) as error:
                    result = {"status": "integrity-error", "detail": str(error)}
                print(json.dumps({**result, "id": item["id"], "tier": item["wasm_version"],
                                  "sha256": item["sha256"], "expected": item["expected"]}), file=journal)
                count += 1
                if count % 500 == 0:
                    print(f"{args.key}: {count} workloads recorded", flush=True)

        try:
            await asyncio.wait_for(asyncio.gather(*(worker() for _ in range(args.jobs))), args.budget)
        except asyncio.TimeoutError:
            return "budget-exhausted"
    return "reported"


def capture(args):
    args.source = args.source.resolve()
    args.corpus = args.corpus.resolve()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    planned = tracker.read(args.plan)
    target = next(target for target in planned["targets"] if target["key"] == args.key)
    actual_platform = f"{platform.system().lower()}/{HOST_ARCH.get(platform.machine(), platform.machine())}"
    row = {**target, "host": platform.platform(), "image_version": os.getenv("ImageVersion"),
           "started_at": tracker.utc_now()}
    source_ok = tracker.git_revision(args.source) == planned["source_revision"]
    if not source_ok or actual_platform != target["platform"]:
        row.update(status="setup-error", detail="Registry revision or platform differs from plan")
    elif (tracker.git_revision(args.corpus) != planned["corpus_revision"] or
          hashlib.sha256((args.corpus / "manifest.json").read_bytes()).hexdigest() != planned["corpus_manifest_sha256"]):
        row.update(status="setup-error", detail="Glorp corpus identity differs from plan")
    elif args.setup_failed:
        row.update(status="setup-error", detail=target["release"].get("note", "Engine release setup failed"))
    else:
        cli = str(output / "wasmfyi")
        build = [
            ("setup", ["go", "build", "-o", cli, "./cmd/wasmfyi"], args.source / "cli", 300),
            ("build", [cli, "adapters", "--adapters", str(args.source / "engines"),
                       "build", target["target"]], args.source, 690),
        ]
        for phase, command, cwd, timeout in build:
            try:
                code = tracker.run_command(command, cwd, timeout, output / f"{phase}.stdout", output / f"{phase}.stderr")
            except subprocess.TimeoutExpired:
                row.update(status="timeout", detail=f"{phase} exceeded {timeout}s")
                break
            except OSError as error:
                row.update(status=f"{phase}-error", detail=str(error))
                break
            if code:
                row.update(status=f"{phase}-error", detail=f"Command exited with status {code}")
                break
        else:
            cwd, command = adapter_command(args.source, target)
            info = asyncio.run(audit(cwd, command, args.corpus, None, min(args.timeout, 20)))
            row.update(adapter_probe=info, command=command)
            if info["status"] != "pass":
                row.update(status="probe-error", detail="Adapter startup probe failed")
            else:
                row.update(status="interrupted",
                           runtime_version=os.getenv("WASMFYI_TRACKER_RUNTIME_VERSION") or info["info"].get("version"))
                tracker.write(output / "capture.json", row)
                row["status"] = asyncio.run(workloads(cwd, command, args, planned, output))
    row["finished_at"] = tracker.utc_now()
    tracker.write(output / "capture.json", row)
    print(f"{args.key}: {row['status']}")


def collect(args):
    planned = tracker.read(args.plan)
    expected = {item["id"]: item for item in planned["workloads"]}
    tier_size = Counter(item["wasm_version"] for item in expected.values())
    rows = []
    for target in planned["targets"]:
        directory = args.inputs / f"glorp-{target['key']}"
        # download-artifact places the files directly in the destination for a single match.
        if (args.inputs / "capture.json").exists():
            directory = args.inputs
        path = directory / "capture.json"
        if path.is_file():
            row = tracker.read(path)
            if any(row[field] != target[field] for field in target):
                raise ValueError(f"Glorp capture identity mismatch: {target['key']}")
        else:
            row = {**target, "status": "no-capture"}

        counts = {tier: Counter({"not-run": tier_size[tier]}) for tier in TIERS}
        journal = directory / "workloads.jsonl"
        seen = set()
        if journal.is_file():
            with journal.open(encoding="utf-8") as stream:
                for line in stream:
                    result = json.loads(line)
                    item = expected[result["id"]]
                    tier = result["tier"]
                    outcome = result["status"]
                    if (result["id"] in seen or result["sha256"] != item["sha256"] or
                            tier != item["wasm_version"] or result["expected"] != item["expected"] or
                            outcome not in OUTCOMES or
                            (outcome in ("pass", "wrong-result") and
                             (outcome == "pass") != (result.get("observed") == [item["expected"]] * 2))):
                        raise ValueError(f"Invalid Glorp result for {result['id']}")
                    seen.add(result["id"])
                    counts[tier][outcome] += 1
                    counts[tier]["not-run"] -= 1
        if row["status"] == "reported" and len(seen) != len(expected):
            raise ValueError(f"Reported Glorp capture is incomplete: {target['key']}")
        row["tiers"] = counts
        rows.append(row)

    tracker.write(args.output, {
        "schema": 1, "suite": "glorp", "scope": planned["scope"],
        "generated_at": tracker.utc_now(), "tracker_revision": os.getenv("GITHUB_SHA"),
        "run_id": os.getenv("GITHUB_RUN_ID"), "run_attempt": os.getenv("GITHUB_RUN_ATTEMPT"),
        "source_revision": planned["source_revision"], "corpus_revision": planned["corpus_revision"],
        "manifest_sha256": planned["corpus_manifest_sha256"], "corpus_count": planned["corpus_count"],
        "selected_count": len(expected), "status_counts": dict(Counter(row["status"] for row in rows)),
        "results": rows,
    })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    planner = commands.add_parser("plan")
    planner.add_argument("--source", type=Path, required=True)
    planner.add_argument("--corpus", type=Path, required=True)
    planner.add_argument("--output", type=Path, required=True)
    planner.add_argument("--backend", default="")
    planner.add_argument("--platform", default="")
    planner.add_argument("--smoke", action="store_true")
    planner.set_defaults(func=plan)
    runner = commands.add_parser("capture")
    runner.add_argument("--source", type=Path, required=True)
    runner.add_argument("--corpus", type=Path, required=True)
    runner.add_argument("--plan", type=Path, required=True)
    runner.add_argument("--key", required=True)
    runner.add_argument("--output", type=Path, required=True)
    runner.add_argument("--setup-failed", action="store_true")
    runner.add_argument("--jobs", type=int, choices=range(1, 17), default=4)
    runner.add_argument("--timeout", type=float, default=45)
    runner.add_argument("--budget", type=float, default=7200)
    runner.set_defaults(func=capture)
    collector = commands.add_parser("collect")
    collector.add_argument("--plan", type=Path, required=True)
    collector.add_argument("--inputs", type=Path, required=True)
    collector.add_argument("--output", type=Path, required=True)
    collector.set_defaults(func=collect)
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
