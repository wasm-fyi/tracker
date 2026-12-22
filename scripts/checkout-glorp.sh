#!/usr/bin/env bash
# Fetch the manifest and, on capture hosts, only the numbered tier binaries.
set -euo pipefail
destination=$1
revision=$2
mode=$3
[[ $revision =~ ^[a-f0-9]{40}$ ]]
git init --quiet "$destination"
git -C "$destination" remote add origin https://github.com/wasm-fyi/glorp.git
patterns=('/manifest.json')
if [[ $mode == full ]]; then
  patterns+=('/v1/workloads/**/out.wasm' '/v2/workloads/**/out.wasm' '/v3/workloads/**/out.wasm')
elif [[ $mode == selected ]]; then
  selection=$(jq -er '.workloads[].wasm' "$4")
  while IFS= read -r path; do
    [[ "$path" =~ ^v[123]/workloads/[A-Za-z0-9_./-]+/out\.wasm$ && "$path" != *..* ]]
    patterns+=("/$path")
  done <<< "$selection"
fi
git -C "$destination" sparse-checkout set --no-cone "${patterns[@]}"
git -C "$destination" fetch --no-tags --filter=blob:none --depth=1 origin "$revision"
git -C "$destination" checkout --quiet --detach FETCH_HEAD
