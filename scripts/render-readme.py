#!/usr/bin/env python3
"""Render the Tracker README from the latest published full snapshot."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
import re

REPOSITORY = "https://github.com/wasm-fyi/tracker"
MARKER = "<!-- tracker:latest-results -->"
PROBE_LABELS = [
    ("pass", "Passed"),
    ("unsupported", "Rejected"),
    ("fail", "Failed"),
    ("error", "Probe errors"),
]
NO_REPORT_LABELS = {
    "setup-error": "setup errors",
    "build-error": "build errors",
    "probe-error": "probe harness errors",
    "timeout": "timeouts",
    "disabled": "registry-disabled",
    "not-run": "no capture",
}


def reason_list(counts):
    return ", ".join(f"{counts[key]} {label}" for key, label in NO_REPORT_LABELS.items() if counts[key]) or "—"


def summary_table(runs):
    lines = [
        "| Runtime | Reports / targets | " + " | ".join(label for _, label in PROBE_LABELS) + " | No report |",
        "| --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    by_runtime = defaultdict(list)
    for run in runs:
        # Older full snapshots predate the explicit runtime ID on planned targets.
        runtime = run.get("runtime") or run.get("report", {}).get("adapter") or run["target"].split("-", 1)[0]
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", runtime):
            raise ValueError(f"Invalid runtime ID: {runtime!r}")
        by_runtime[runtime].append(run)

    for name, records in [("**Total**", runs), *sorted(by_runtime.items())]:
        states = Counter(record["status"] for record in records)
        unknown = states.keys() - (NO_REPORT_LABELS.keys() | {"reported"})
        if unknown:
            raise ValueError(f"Unknown target statuses: {sorted(unknown)}")
        outcomes = Counter()
        for record in records:
            if record["status"] == "reported":
                outcomes.update(record["counts"])
        counts = " | ".join(f"{outcomes[key]:,}" for key, _ in PROBE_LABELS)
        lines.append(f"| {name} | {states['reported']} / {len(records)} | {counts} | {reason_list(states)} |")
    return "\n".join(lines)


def results_section(snapshot, revision):
    if snapshot is None:
        return (
            "The first full snapshot is pending. "
            f"[Follow the daily runs]({REPOSITORY}/actions/workflows/daily.yml)."
        )
    if snapshot["schema"] != 1 or snapshot["scope"] != "full" or not snapshot["results"]:
        raise ValueError("Expected a published full schema 1 snapshot")
    run_id = snapshot["run_id"]
    source = snapshot["source_revision"]
    if not re.fullmatch(r"[0-9]+", run_id) or any(
        not re.fullmatch(r"[0-9a-f]{40}", value) for value in (source, revision)
    ):
        raise ValueError("Invalid run ID or commit SHA")
    generated = datetime.fromisoformat(snapshot["generated_at"]).astimezone(timezone.utc)
    published = f"{REPOSITORY}/blob/{revision}"
    cases = len(snapshot["cases"])
    platforms = len({run["platform"] for run in snapshot["results"]})
    return (
        f"**{generated:%Y-%m-%d %H:%M UTC}** · {cases} feature probes · {platforms} platforms\n\n"
        f"[Actions run and logs]({REPOSITORY}/actions/runs/{run_id}) · "
        f"[Snapshot]({published}/latest.json) · [Attestation]({published}/latest.sigstore.json) · "
        f"[Registry `{source[:8]}`](https://github.com/wasm-fyi/wasm.fyi/tree/{source})\n\n"
        f"{summary_table(snapshot['results'])}\n\n"
        "Reports and targets count backend–platform combinations. Passed, rejected, "
        "failed, and probe errors count individual probes. No report counts targets "
        "without per-probe outcomes."
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--template", type=Path, default=Path(".github/README.template.md"))
    parser.add_argument("--output", type=Path, default=Path("README.md"))
    parser.add_argument("--snapshot", type=Path)
    parser.add_argument("--revision", default="")
    args = parser.parse_args()
    template = args.template.read_text(encoding="utf-8")
    if template.count(MARKER) != 1:
        raise ValueError("Expected one latest-results marker in the README template")
    snapshot = json.loads(args.snapshot.read_bytes()) if args.snapshot else None
    args.output.write_text(template.replace(MARKER, results_section(snapshot, args.revision)), encoding="utf-8")


if __name__ == "__main__":
    main()
