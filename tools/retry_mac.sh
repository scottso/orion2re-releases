#!/bin/bash
# Starts jobs again that never got a GitHub Mac runner. GitHub cancels such a job after about 15 minutes with "The job was not acquired by
# Runner of type hosted"; nothing of it has run. Any other failure, a rejected approval and a cancel by hand are left alone.
#
# Looks at the newest run of each workflow and title (a dry run has its own title) from the last two days, and starts the failed jobs of
# those runs again, at most MAX_ATTEMPTS attempts in all. Then it follows them until none waits for a runner, for at most ROUNDS rounds.
# A sign job that is started again needs a new approval.
#
# Environment: GITHUB_REPOSITORY, GH_TOKEN (actions: write). Optional: WORKFLOWS, MAX_ATTEMPTS, ROUNDS, PAUSE (seconds), SINCE (ISO time).
set -euo pipefail
: "${GITHUB_REPOSITORY:?}"
WORKFLOWS=${WORKFLOWS:-release.yml} MAX_ATTEMPTS=${MAX_ATTEMPTS:-8} ROUNDS=${ROUNDS:-60} PAUSE=${PAUSE:-300}
export SINCE=${SINCE:-$(date -u -d '2 days ago' +%Y-%m-%dT%H:%M:%SZ)}

# no_runner <run> <attempt>: did a job of that attempt get no runner?
no_runner() {
  local j
  for j in $(gh api "repos/$GITHUB_REPOSITORY/actions/runs/$1/attempts/$2/jobs?per_page=100" --jq '.jobs[] | select(.conclusion == "cancelled" or .conclusion == "failure") | .id'); do
    if gh api "repos/$GITHUB_REPOSITORY/check-runs/$j/annotations" --jq '.[].message' | grep -q 'not acquired by Runner'; then return 0; fi
  done
  return 1
}

for ((round = 1; round <= ROUNDS; round++)); do
  follow=false
  for w in $WORKFLOWS; do
    runs=$(gh api "repos/$GITHUB_REPOSITORY/actions/workflows/$w/runs?per_page=50" \
      --jq '[.workflow_runs[] | select(.created_at >= env.SINCE)] | group_by(.display_title)[] | max_by(.created_at) | "\(.id) \(.run_attempt) \(.status) \(.conclusion // "-")"')
    while read -r id attempt status conclusion; do
      [ -n "$id" ] || continue
      case "$status" in
        completed)
          case "$conclusion" in failure|cancelled) ;; *) continue;; esac
          no_runner "$id" "$attempt" || continue
          if [ "$attempt" -ge "$MAX_ATTEMPTS" ]; then echo "::warning::$w run $id got no Mac runner in $attempt attempts; not tried again. By hand: gh run rerun $id -R $GITHUB_REPOSITORY --failed"; continue; fi
          echo "$w run $id: no Mac runner in attempt $attempt, starting it again"
          gh api -X POST "repos/$GITHUB_REPOSITORY/actions/runs/$id/rerun-failed-jobs" --silent
          follow=true;;
        waiting) ;;                                         # for an approval, which can take days
        *) [ "$attempt" = 1 ] || follow=true;;              # started again, not finished (the end of a first attempt starts this workflow)
      esac
    done <<<"$runs"
  done
  $follow || { echo "nothing to start again"; exit 0; }
  [ "$round" = "$ROUNDS" ] || sleep "$PAUSE"
done
echo "stopped following; the next scheduled run goes on"
