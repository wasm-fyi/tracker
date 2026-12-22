#!/usr/bin/env bash
# Keep verified observations addressable even when a newer full snapshot is published.
set -euo pipefail

archive=false
if jq -e '.results | any(.status == "reported" and
    (.tiers | to_entries | all(.value["not-run"] == 0 and
     (.value["harness-error"] // 0) == 0 and (.value["integrity-error"] // 0) == 0)))' glorp.json >/dev/null; then
  archive=true
fi
promote=false
if jq -e '.scope == "full" and .selected_count == .corpus_count and
    (.results | any(.tiers | to_entries | any(.value.pass > 0)))' glorp.json >/dev/null; then
  promote=true
fi
if [[ $archive == false && $promote == false ]]; then exit 0; fi

archive_observation() {
  local directory=$1 snapshot=$2 bundle=$3 run attempt destination
  run=$(jq -r .run_id "$snapshot")
  attempt=$(jq -r .run_attempt "$snapshot")
  [[ $run =~ ^[0-9]+$ && $attempt =~ ^[0-9]+$ ]]
  mkdir -p "$directory/snapshots"
  destination="$directory/snapshots/$run-$attempt"
  if [[ -e "$destination.json" ]]; then
    cmp "$snapshot" "$destination.json"
  else
    cp "$snapshot" "$destination.json"
    cp "$bundle" "$destination.sigstore.json"
  fi
}

gh auth setup-git
remote="$GITHUB_SERVER_URL/$GITHUB_REPOSITORY.git"
for try in 1 2 3; do
  directory="$RUNNER_TEMP/glorp-published-$try"
  git init --quiet --initial-branch=glorp-results "$directory"
  git -C "$directory" remote add origin "$remote"
  if git -C "$directory" ls-remote --exit-code origin refs/heads/glorp-results; then
    git -C "$directory" fetch --quiet --depth=1 origin refs/heads/glorp-results
    git -C "$directory" reset --quiet --hard FETCH_HEAD
  else
    test "$?" -eq 2
  fi

  if [[ $archive == true ]]; then archive_observation "$directory" glorp.json glorp.sigstore.json; fi
  if [[ $promote == true ]]; then
    previous_run=0
    previous_attempt=0
    if [[ -f "$directory/latest.json" ]]; then
      previous_run=$(jq -r .run_id "$directory/latest.json")
      previous_attempt=$(jq -r .run_attempt "$directory/latest.json")
      [[ $previous_run =~ ^[0-9]+$ && $previous_attempt =~ ^[0-9]+$ ]]
    fi
    if (( previous_run < GITHUB_RUN_ID || (previous_run == GITHUB_RUN_ID && previous_attempt < GITHUB_RUN_ATTEMPT) )); then
      if [[ -f "$directory/latest.json" ]] && jq -e '.results | any(.status == "reported")' "$directory/latest.json" >/dev/null; then
        archive_observation "$directory" "$directory/latest.json" "$directory/latest.sigstore.json"
      fi
      cp glorp.json "$directory/latest.json"
      cp glorp.sigstore.json "$directory/latest.sigstore.json"
    fi
  fi

  git -C "$directory" add .
  if git -C "$directory" diff --cached --quiet; then exit 0; fi
  git -C "$directory" -c user.name='github-actions[bot]' \
    -c user.email='41898282+github-actions[bot]@users.noreply.github.com' \
    commit -qm "chore(results): record Glorp run $GITHUB_RUN_ID attempt $GITHUB_RUN_ATTEMPT"
  if git -C "$directory" push origin HEAD:refs/heads/glorp-results; then exit 0; fi
done
exit 1
