<h1>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset=".github/readme-headers/header-01-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset=".github/readme-headers/header-01-light.svg">
    <img src=".github/readme-headers/header-01-light.svg" alt="wasm.fyi — tracker" width="100%">
  </picture>
</h1>

<p align="center">
  <a href="https://wasm.fyi">website</a> ·
  <a href="https://wasm.fyi/features">features</a> ·
  <a href="https://github.com/wasm-fyi/tracker/actions/workflows/daily.yml">daily runs</a> ·
  <a href="https://github.com/wasm-fyi/tracker/issues">issues</a> ·
  <a href="LICENSE">license</a> ·
  <a href="https://github.com/sponsors/JairusSW">sponsor</a>
</p>

Tracker runs the wasm.fyi WebAssembly feature probes daily across the registered
runtimes, compilers, and interpreters on native Linux and macOS runners.

[**Latest results →**](https://github.com/wasm-fyi/tracker/blob/results/latest.json) · [**Run history →**](https://github.com/wasm-fyi/tracker/actions/workflows/daily.yml)

## Daily checks

Every run pins one [wasm.fyi registry revision](https://github.com/wasm-fyi/wasm.fyi/tree/main/engines)
and verifies the probe binaries against the suite manifest. Each job builds the
selected backend using its registered recipe and runs its registered
configuration. The snapshot records the revision, manifest hash, job platform,
available runtime versions, and individual probe outcomes.

The suite covers selected core proposals such as SIMD, GC, memory64, and
exceptions. Results apply to the specific configuration and cases exercised.
Tracker distinguishes explicit rejection, incorrect results, adapter errors,
build failures, timeouts, registry-disabled targets, and targets with no capture. Full Glorp workload
sweeps and performance measurements have separate workflows.

## Results

A full main-branch run publishes a snapshot and a GitHub artifact attestation
together on the [results branch](https://github.com/wasm-fyi/tracker/tree/results).
The workflow verifies the attestation before pushing. The history retains
versioned snapshots. The linked Actions run retains the plan and capture logs
for its artifact retention period. Filtered runs produce artifacts for debugging.

To verify a downloaded snapshot and its matching bundle:

```sh
gh attestation verify latest.json --repo wasm-fyi/tracker \
  --cert-identity https://github.com/wasm-fyi/tracker/.github/workflows/daily.yml@refs/heads/main \
  --deny-self-hosted-runners --bundle latest.sigstore.json
```

## Run locally

Use a clean checkout of [wasm.fyi](https://github.com/wasm-fyi/wasm.fyi)
and the toolchain required by the selected adapter. This example runs Wazero
on an ARM64 Mac.

```sh
python3 scripts/tracker.py plan --source ../wasm.fyi --output out/plan.json \
  --backend wazero-compiler --platform darwin/arm64
python3 scripts/tracker.py capture --source ../wasm.fyi --plan out/plan.json \
  --key wazero-compiler--darwin-arm64 --output out/captures/capture-wazero-compiler--darwin-arm64
python3 scripts/tracker.py collect --plan out/plan.json --inputs out/captures \
  --output out/snapshot.json
```

To add a runtime or change a backend's build recipe, open an issue or PR in
[wasm-fyi/wasm.fyi](https://github.com/wasm-fyi/wasm.fyi).
