#!/usr/bin/env bash
# Repo-specific part of the Stitch PR pipeline (jellyfin-scim-bridge).
#   ci.sh setup  nothing to install (stdlib only; the runner has python3)
#   ci.sh check  the merge gate; exit 0 = pass. Writes $RUNNER_TEMP/stitch-ci.md
# Gate: this repo's own CI on the PR head ($HEAD_SHA), not a rebuild here.
#   - REQUIRED check must exist and succeed (ci.yml `test` job: unittest on Python 3.13).
#   - Every other check on that commit must not fail (ci.yml `image` is skipped on PRs).
#   - The stitch-pr workflow's own jobs are ignored.
set -uo pipefail
out="${RUNNER_TEMP:-/tmp}/stitch-ci.md"
REQUIRED="test"
OWN_JOBS='^(plan|gate-main|process.*)$'
WAIT_MINUTES=60

case "${1:-}" in
setup)
  python3 --version
  ;;
check)
  sha="${HEAD_SHA:-$(git rev-parse HEAD)}"
  deadline=$(( $(date +%s) + WAIT_MINUTES * 60 ))
  while :; do
    runs=$(gh api "repos/$GITHUB_REPOSITORY/commits/$sha/check-runs?per_page=100" |
      jq --arg own "$OWN_JOBS" '[.check_runs[] | select(.name | test($own) | not) | {name, status, conclusion, html_url}]') || runs='[]'
    have_required=$(jq --arg r "$REQUIRED" 'any(.[]; .name == $r)' <<<"$runs")
    pending=$(jq '[.[] | select(.status != "completed")] | length' <<<"$runs")
    if [ "$have_required" = true ] && [ "$pending" = 0 ]; then break; fi
    if [ "$(date +%s)" -ge "$deadline" ]; then break; fi
    sleep 30
  done

  rc=0
  {
    echo "### Gate: jellyfin-scim-bridge checks on \`${sha:0:7}\`"
    if [ "$have_required" != true ]; then
      echo "- **FAIL**: required check \`$REQUIRED\` never appeared (is ci.yml still running unittest on pull_request?)"; rc=1
    fi
    if [ "$pending" != 0 ]; then
      echo "- **FAIL**: $pending check(s) still running after ${WAIT_MINUTES} min"; rc=1
    fi
    jq -r '.[] | "- \(.name): \(.conclusion // .status)"' <<<"$runs"
    bad=$(jq '[.[] | select(.status == "completed" and (.conclusion | IN("success", "skipped", "neutral") | not))] | length' <<<"$runs")
    if [ "$bad" != 0 ]; then
      echo; echo "Failed checks:"
      jq -r '.[] | select(.status == "completed" and (.conclusion | IN("success", "skipped", "neutral") | not)) | "- [\(.name)](\(.html_url))"' <<<"$runs"
      rc=1
    fi
    if [ "$rc" = 0 ]; then
      jq -e --arg r "$REQUIRED" 'any(.[]; .name == $r and .conclusion == "success")' <<<"$runs" >/dev/null || { echo "- **FAIL**: \`$REQUIRED\` did not succeed"; rc=1; }
    fi
  } >"$out"
  cat "$out"
  exit $rc
  ;;
*)
  echo "usage: $0 setup|check" >&2; exit 2
  ;;
esac
