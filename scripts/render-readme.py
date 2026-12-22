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
GLORP_MARKER = "<!-- tracker:glorp-results -->"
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


def glorp_section(snapshot, revision):
    workflow = f"{REPOSITORY}/actions/workflows/glorp.yml"
    if snapshot is None:
        return f"The first full Glorp snapshot is pending. [Follow the Glorp runs]({workflow})."
    if (snapshot["schema"] != 1 or snapshot["suite"] != "glorp" or snapshot["scope"] != "full" or
            not snapshot["results"] or snapshot["selected_count"] != snapshot["corpus_count"]):
        raise ValueError("Expected a published full Glorp snapshot")
    run_id = snapshot["run_id"]
    corpus_revision = snapshot["corpus_revision"]
    if not re.fullmatch(r"[0-9]+", run_id) or any(
        not re.fullmatch(r"[0-9a-f]{40}", value) for value in (corpus_revision, revision)
    ):
        raise ValueError("Invalid Glorp run ID or commit SHA")
    timestamp = datetime.fromisoformat(snapshot["generated_at"]).astimezone(timezone.utc)
    published = f"{REPOSITORY}/blob/{revision}"
    reused = sum(row["status"] == "reused" for row in snapshot["results"])
    header = (f"**{timestamp:%Y-%m-%d %H:%M UTC}** · {snapshot['corpus_count']:,} workloads per target · "
              f"{len(snapshot['results'])} backend–platform targets")
    if reused:
        header += f" · {reused} reused"
    lines = [
        header,
        "",
        f"[Corpus `{corpus_revision[:8]}`](https://github.com/wasm-fyi/glorp/tree/{corpus_revision}) · "
        f"[Run and per-workload records]({REPOSITORY}/actions/runs/{run_id}) · "
        f"[Snapshot]({published}/latest.json) · [Attestation]({published}/latest.sigstore.json)",
        "",
        "| Backend | Platform | Wasm 1.0 passed | Wasm 2.0 passed | Wasm 3.0 passed | Unsupported | Compile / validation | Instantiate | Wrong checksum | Traps | Crashes / exits | Timeouts | Other errors | Not run |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in snapshot["results"]:
        if not re.fullmatch(r"[a-z0-9-]+", row["target"]) or not re.fullmatch(r"[a-z0-9]+/[a-z0-9]+", row["platform"]):
            raise ValueError("Invalid Glorp target identity")
        tiers = [row["tiers"][tier] for tier in ("1.0", "2.0", "3.0")]
        passed = " | ".join(f"{tier.get('pass', 0):,} / {sum(tier.values()):,}" for tier in tiers)
        totals = Counter()
        for tier in tiers:
            totals.update(tier)
        keys = (
            ("unsupported",),
            ("compile-rejected", "compile-failure", "validation-failure"),
            ("instantiation-failure",),
            ("wrong-result",),
            ("trap",),
            ("crash", "adapter-exit"),
            ("timeout",),
        )
        categories = [sum(totals[key] for key in group) for group in keys]
        unrun = totals["not-run"]
        other = sum(totals.values()) - totals["pass"] - sum(categories) - unrun
        failures = " | ".join(f"{value:,}" for value in [*categories, other])
        not_run = f"{unrun:,}"
        if unrun and row["status"] != "reported":
            not_run += f" ({row['status'].replace('-', ' ')})"
        lines.append(f"| {row['target']} | {row['platform']} | {passed} | {failures} | {not_run} |")
    lines.extend(["", "The snapshot includes the failure stage by target and the run artifacts contain per-workload diagnostics."])
    if reused:
        origins = sorted({row["reused_from"]["run_id"] for row in snapshot["results"] if row["status"] == "reused"})
        if not all(re.fullmatch(r"[0-9]+", origin) for origin in origins):
            raise ValueError("Invalid reused Glorp run ID")
        links = ", ".join(f"[{origin}]({REPOSITORY}/actions/runs/{origin})" for origin in origins)
        lines.extend(["", f"Original runs for reused results · {links}."])
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--template", type=Path, default=Path(".github/README.template.md"))
    parser.add_argument("--output", type=Path, default=Path("README.md"))
    parser.add_argument("--snapshot", type=Path)
    parser.add_argument("--revision", default="")
    parser.add_argument("--glorp-snapshot", type=Path)
    parser.add_argument("--glorp-revision", default="")
    args = parser.parse_args()
    template = args.template.read_text(encoding="utf-8")
    if template.count(MARKER) != 1 or template.count(GLORP_MARKER) != 1:
        raise ValueError("Expected one marker for each results section in the README template")
    snapshot = json.loads(args.snapshot.read_bytes()) if args.snapshot else None
    glorp = json.loads(args.glorp_snapshot.read_bytes()) if args.glorp_snapshot else None
    rendered = template.replace(MARKER, results_section(snapshot, args.revision))
    rendered = rendered.replace(GLORP_MARKER, glorp_section(glorp, args.glorp_revision))
    args.output.write_text(rendered, encoding="utf-8")


if __name__ == "__main__":
    main()
