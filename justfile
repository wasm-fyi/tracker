# Resolve and record the upstream versions for every scheduled engine/platform pair.
update-adapters source="../wasm.fyi" output="out/latest-plan.json":
    python3 scripts/tracker.py plan --source "{{source}}" --output "{{output}}" --latest-engines
