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
from urllib.request import urlopen

import glorp_history
import tracker

TIERS = ("1.0", "2.0", "3.0")
OUTCOMES = {
    "pass", "wrong-result", "unsupported", "compile-rejected", "validation-failure", "compile-failure",
    "instantiation-failure", "trap", "runtime-error", "runtime-resource-error", "adapter-exit",
    "crash", "timeout", "harness-error", "integrity-error",
}
HOST_ARCH = {"x86_64": "amd64", "aarch64": "arm64"}


def select_wamrc(targets):
    wamrc_hosts = {"linux/amd64": "x86_64-ubuntu-22.04", "darwin/amd64": "x86_64-macos-15-intel"}
    assets_by_version = {}
    for target in targets:
        if target["target"] != "wamr-aot" or not target["runner"]:
            continue
        host = wamrc_hosts.get(target["platform"])
        version = target["release"].get("version", "")
        if not host or not re.fullmatch(r"WAMR-[0-9]+\.[0-9]+\.[0-9]+", version):
            continue
        if version not in assets_by_version:
            query = f"repos/bytecodealliance/wasm-micro-runtime/releases/tags/{version}"
            try:
                data = subprocess.check_output(["gh", "api", query], text=True, stderr=subprocess.STDOUT, timeout=20)
                assets_by_version[version] = json.loads(data)["assets"]
            except (subprocess.SubprocessError, OSError, ValueError, KeyError) as error:
                print(f"Could not resolve wamrc for {version}: {error}", flush=True)
                assets_by_version[version] = []
        name = f"wamrc-{version.removeprefix('WAMR-')}-{host}.tar.gz"
        asset = next((item for item in assets_by_version[version] if item["name"] == name), None)
        if asset and re.fullmatch(r"sha256:[0-9a-f]{64}", asset.get("digest") or ""):
            target["aot_compiler"] = {"url": asset["browser_download_url"], "sha256": asset["digest"][7:]}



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
    args.latest_engines = True
    tracker.plan(args, export_outputs=False)
    selected = tracker.read(args.output)
    selected["targets"] = [target for target in selected["targets"] if target["enabled"]]
    select_wamrc(selected["targets"])
    selected.update(
        suite="glorp", scope="partial" if explicit or args.smoke else "full",
        corpus_revision=tracker.git_revision(args.corpus),
        corpus_manifest_sha256=hashlib.sha256(raw).hexdigest(),
        corpus_count=manifest["count"],
        workloads=[{key: item[key] for key in ("id", "wasm", "wasm_version", "sha256", "export", "args", "expected")}
                   for item in workloads],
    )
    del selected["cases"]
    selected["selection_sha256"] = glorp_history.digest(selected["workloads"])
    for target in selected["targets"]:
        if target["runner"]:
            target["fingerprint"] = glorp_history.fingerprint(selected, target, args.source)
    candidates = glorp_history.selections(selected, args.history, args.source)
    selected["reuse_candidates"] = candidates
    selected["reused_targets"] = {
        target["key"]: candidates[target["key"]][0]
        for target in selected["targets"] if target["key"] in candidates and glorp_history.is_pinned(target)
    }
    captures = [{field: target[field] for field in ("key", "target", "platform", "runner")}
                for target in selected["targets"] if target["runner"] and target["key"] not in selected["reused_targets"]]
    tracker.write(args.output, selected)
    if "GITHUB_OUTPUT" in os.environ:
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as outputs:
            print("matrix=" + json.dumps({"include": captures}, separators=(",", ":")), file=outputs)
            print("has_capture=" + ("true" if captures else "false"), file=outputs)
            print("revision=" + selected["source_revision"], file=outputs)
            print("corpus_revision=" + selected["corpus_revision"], file=outputs)
    print(f"Selected {len(workloads)} Glorp workloads, {len(captures)} capture jobs, "
          f"{len(selected['reused_targets'])} completed results reused")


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
    if phase in ("compile", "aot-compile"):
        if re.search(r"invalid|validation|malformed|opcode|parse error|decode", message, re.I):
            return "validation-failure", message
        return "compile-failure", message
    if phase == "instantiate":
        return "instantiation-failure", message
    if re.search(r"trap|out of bounds|divide by zero|unreachable|stack overflow", message, re.I):
        return "trap", message
    return "runtime-error", message


async def stderr_tail(reader):
    tail = b""
    while chunk := await reader.read(8192):
        tail = (tail + chunk)[-1500:]
    return tail.decode(errors="replace").strip()


async def audit(cwd, command, corpus, item, timeout, *, wamrc=None, wamr_fast_jit=False):
    process = None
    stderr = None
    phase = "launch"
    result = {}
    try:
        async def launch_request():
            nonlocal process, stderr, phase
            env = {**os.environ, "TMPDIR": scratch}
            program = corpus / item["wasm"] if item else None
            if program and wamrc:
                phase = "aot-compile"
                artifact = Path(scratch) / "program.aot"
                compiler = await asyncio.create_subprocess_exec(
                    str(wamrc), "--target=x86_64", "--opt-level=3", "--bounds-checks=1",
                    "-o", str(artifact), str(program), env=env, start_new_session=True,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
                try:
                    stdout, diagnostics = await compiler.communicate()
                finally:
                    if compiler.returncode is None:
                        try:
                            os.killpg(compiler.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        await compiler.wait()
                if compiler.returncode < 0:
                    result.update(status="crash", signal=-compiler.returncode)
                    return
                if compiler.returncode:
                    raise AdapterRejected({"error": (diagnostics or stdout).decode(errors="replace")[-1500:]})
                program = artifact
            process = await asyncio.create_subprocess_exec(
                *command, cwd=cwd, env=env, start_new_session=True,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            stderr = asyncio.create_task(stderr_tail(process.stderr))

            async def request(op, **fields):
                nonlocal phase
                phase = op
                # Some adapters match compact JSON fields directly.
                request_line = json.dumps({"op": op, **fields}, separators=(",", ":"))
                process.stdin.write(request_line.encode() + b"\n")
                await process.stdin.drain()
                reply = await process.stdout.readline()
                while wamr_fast_jit and re.match(rb"^\[[\d:]+ - [a-fA-F0-9]+\]: ", reply):
                    if b"allocate memory failed" in reply.lower():
                        result["resource_error"] = reply.decode(errors="replace").strip()[:1500]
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
            compiled = await request("compile", path=str(program))
            instance = await request("instantiate", module_id=compiled["module_id"], imports="none")
            observed = []
            result["observed"] = observed
            for call in (1, 2):
                result["call_index"] = call
                response = await request("call", instance_id=instance["instance_id"], export=item["export"],
                                         args=item["args"], samples=1, warmup=0, repeat=1, iters=1)
                values = response["results"]
                if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
                    raise ValueError("Adapter returned non-string checksum values")
                observed.append(values)
            result.update(status="pass" if observed == [item["expected"]] * 2 else "wrong-result")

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
    if result.get("resource_error") and result["status"] in ("pass", "wrong-result", "runtime-error", "adapter-exit"):
        result["status"] = "runtime-resource-error"
    return {**result, "phase": phase}


async def workloads(cwd, command, args, plan, output, wamrc):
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
                    result = await audit(cwd, command, args.corpus, item, args.timeout, wamrc=wamrc,
                                         wamr_fast_jit=args.key.startswith("wamr-fast-jit--"))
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


def backend_unavailable(target):
    if target["target"] == "wasmer-llvm":
        return "The registered Wasmer adapter does not implement LLVM and would select Cranelift"
    if target["target"] == "wamr-fast-jit" and not target["platform"].endswith("/amd64"):
        return "This WAMR release's Fast JIT backend requires x86-64"
    if target["target"] == "wamr-aot" and "aot_compiler" not in target:
        return "No verified upstream wamrc release asset is available for this host"
    return None


def install_wamrc(asset, output):
    directory = output / "wamrc"
    directory.mkdir()
    archive = directory / "release.tar.gz"
    with urlopen(asset["url"], timeout=60) as response:
        archive.write_bytes(response.read())
    if hashlib.sha256(archive.read_bytes()).hexdigest() != asset["sha256"]:
        raise ValueError("wamrc release archive failed its SHA-256 check")
    subprocess.run(["tar", "-xf", str(archive), "-C", str(directory)], check=True, timeout=30)
    archive.unlink()
    candidates = list(directory.rglob("wamrc"))
    compiler = next(path for path in candidates if path.is_file() and os.access(path, os.X_OK))
    version = subprocess.check_output([str(compiler), "--version"], text=True, timeout=15).strip()
    return compiler, version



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
    elif unavailable := backend_unavailable(target):
        row.update(status="backend-unavailable", detail=unavailable)
    elif args.setup_failed:
        row.update(status="setup-error", detail=target["release"].get("note", "Engine release setup failed"))
    else:
        wamrc = None
        try:
            if target["target"] == "wamr-fast-jit":
                build_file = args.source / "engines/wamr/adapter/build.sh"
                text, count = re.subn(r"^FAST_JIT=0$", "FAST_JIT=1", build_file.read_text(), flags=re.MULTILINE)
                if count != 1:
                    raise ValueError("Could not enable Fast JIT in the registered WAMR build")
                build_file.write_text(text)
            elif target["target"] == "wamr-aot":
                wamrc, row["wamrc_version"] = install_wamrc(target["aot_compiler"], output)
        except (OSError, ValueError, subprocess.SubprocessError, StopIteration) as error:
            row.update(status="setup-error", detail=f"Backend prerequisite failed: {error}", finished_at=tracker.utc_now())
            tracker.write(output / "capture.json", row)
            return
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
                reusable = (
                    args.timeout == glorp_history.WORKLOAD_TIMEOUT and
                    any(candidate["runtime_version"] == row["runtime_version"]
                        for candidate in planned.get("reuse_candidates", {}).get(target["key"], []))
                )
                if reusable:
                    row["status"] = "reused"
                else:
                    tracker.write(output / "capture.json", row)
                    row["status"] = asyncio.run(workloads(cwd, command, args, planned, output, wamrc))
    row["finished_at"] = tracker.utc_now()
    tracker.write(output / "capture.json", row)
    print(f"{args.key}: {row['status']}")


def valid_checksums(outcome, observed, expected):
    if outcome not in ("pass", "wrong-result"):
        return True
    if (not isinstance(observed, list) or len(observed) != 2 or
            any(not isinstance(sample, list) or any(not isinstance(value, str) for value in sample)
                for sample in observed)):
        return False
    return (outcome == "pass") == (observed == [expected] * 2)



def reused_row(row, observation):
    return {**row, "status": "reused", "runtime_version": observation["runtime_version"],
            "tiers": observation["tiers"], "failure_phases": observation["failure_phases"],
            "reused_from": {field: observation[field] for field in ("run_id", "run_attempt")}}



def collect(args):
    planned = tracker.read(args.plan)
    expected = {item["id"]: item for item in planned["workloads"]}
    tier_size = Counter(item["wasm_version"] for item in expected.values())
    rows = []
    for target in planned["targets"]:
        if target["key"] in planned.get("reused_targets", {}):
            rows.append(reused_row(target, planned["reused_targets"][target["key"]]))
            continue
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

        if row["status"] == "reused":
            observation = next((candidate for candidate in planned.get("reuse_candidates", {}).get(target["key"], [])
                                if candidate["runtime_version"] == row["runtime_version"]), None)
            if observation is None:
                raise ValueError(f"Glorp capture reused an unplanned observation: {target['key']}")
            rows.append(reused_row(row, observation))
            continue

        counts = {tier: Counter({"not-run": tier_size[tier]}) for tier in TIERS}
        failure_phases = Counter()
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
                            not valid_checksums(outcome, result.get("observed"), item["expected"])):
                        raise ValueError(f"Invalid Glorp result for {result['id']}")
                    seen.add(result["id"])
                    counts[tier][outcome] += 1
                    counts[tier]["not-run"] -= 1
                    if outcome != "pass":
                        failure_phases[result.get("phase", "integrity")] += 1
        if row["status"] == "reported" and len(seen) != len(expected):
            raise ValueError(f"Reported Glorp capture is incomplete: {target['key']}")
        row["tiers"] = counts
        row["failure_phases"] = failure_phases
        rows.append(row)

    tracker.write(args.output, {
        "schema": 1, "suite": "glorp", "scope": planned["scope"],
        "generated_at": tracker.utc_now(), "tracker_revision": os.getenv("GITHUB_SHA"),
        "run_id": os.getenv("GITHUB_RUN_ID"), "run_attempt": os.getenv("GITHUB_RUN_ATTEMPT"),
        "source_revision": planned["source_revision"], "corpus_revision": planned["corpus_revision"],
        "manifest_sha256": planned["corpus_manifest_sha256"], "corpus_count": planned["corpus_count"],
        "selection_sha256": planned.get("selection_sha256"),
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
    planner.add_argument("--history", type=Path)
    planner.set_defaults(func=plan)
    runner = commands.add_parser("capture")
    runner.add_argument("--source", type=Path, required=True)
    runner.add_argument("--corpus", type=Path, required=True)
    runner.add_argument("--plan", type=Path, required=True)
    runner.add_argument("--key", required=True)
    runner.add_argument("--output", type=Path, required=True)
    runner.add_argument("--setup-failed", action="store_true")
    runner.add_argument("--jobs", type=int, choices=range(1, 17), default=4)
    runner.add_argument("--timeout", type=float, default=glorp_history.WORKLOAD_TIMEOUT)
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
