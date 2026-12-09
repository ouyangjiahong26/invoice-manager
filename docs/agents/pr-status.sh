#!/usr/bin/env bash
# Wait for the bot review and the dispatched CI checks on a PR's current head.
#
# The review is matched by commit_id, not by time: the GitHub API returns UTC
# while local `date` uses the local zone, so comparing the two misses fresh
# reviews. The checks mode follows the workflow_dispatch ci.yml run that
# review-gate creates after approval, then reads the ten commit statuses that
# report-checks writes when the run finishes.
#
# Usage: pr-status.sh <PR number> [review|checks|all] [interval seconds] [timeout seconds]
set -u

pr=${1:-}
mode=${2:-all}
interval=${3:-20}
timeout_s=${4:-1800}
bot=${BOT_LOGIN:-cislunarspace-bot}
repo=${GH_REPO:-$(gh repo view --json nameWithOwner --jq .nameWithOwner)}
bot_review="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/ci/bot-review.sh"
required=(lint check test)

if [[ ! "$pr" =~ ^[0-9]+$ ]]; then
  echo "Usage: $0 <PR number> [review|checks|all] [interval seconds] [timeout seconds]" >&2
  exit 2
fi
case "$mode" in
  review|checks|all) ;;
  *) echo "mode must be review, checks, or all" >&2; exit 2 ;;
esac

deadline=$(( $(date +%s) + timeout_s ))

head_sha() {
  gh pr view "$pr" --json headRefOid --jq .headRefOid
}

# Which bot review counts is decided by ci/bot-review.sh, the same script the
# CI gates read.
review_field() {
  bash "$bot_review" --repo "$repo" --bot "$bot" --pr "$pr" --head "$head" "$@"
}

wait_review() {
  local head state new_head
  head=$(head_sha) || { echo "Failed to read the PR head" >&2; exit 1; }
  while :; do
    new_head=$(head_sha) || { echo "Failed to read the PR head" >&2; exit 1; }
    if [ "$new_head" != "$head" ]; then
      head=$new_head
      echo "head changed to $head, waiting for a review on the new head" >&2
    fi
    state=$(review_field) || { echo "Failed to read reviews" >&2; exit 1; }
    case "$state" in
      APPROVED)
        if [ "$(head_sha)" != "$head" ]; then
          echo "head changed after the review, waiting for the new head" >&2
          continue
        fi
        echo "head=$head review=APPROVED"
        return 0 ;;
      CHANGES_REQUESTED)
        echo "head=$head review=CHANGES_REQUESTED"
        review_field --body
        return 1 ;;
      COMMENTED)
        echo "head=$head review=COMMENTED"
        review_field --body
        return 1 ;;
    esac
    if [ "$(date +%s)" -ge "$deadline" ]; then
      echo "Timed out waiting for a review: head=$head last state=${state:-none}" >&2
      exit 124
    fi
    sleep "$interval"
  done
}

ci_run_for_head() {
  gh run list --workflow=ci.yml --limit 50 \
    --json databaseId,event,headSha,createdAt \
    --jq "map(select(.event == \"workflow_dispatch\" and .headSha == \"$1\")) | sort_by(.createdAt) | last | .databaseId // empty"
}

wait_checks() {
  local head run status conclusion info payload missing failed ctx st new_head completed
  head=$(head_sha) || { echo "Failed to read the PR head" >&2; exit 1; }
  while :; do
    run=""
    while [ -z "$run" ]; do
      new_head=$(head_sha) || { echo "Failed to read the PR head" >&2; exit 1; }
      if [ "$new_head" != "$head" ]; then
        head=$new_head
        echo "head changed to $head, waiting for its ci.yml run" >&2
      fi
      run=$(ci_run_for_head "$head") || { echo "Failed to list ci.yml runs" >&2; exit 1; }
      [ -n "$run" ] && break
      if [ "$(date +%s)" -ge "$deadline" ]; then
        echo "Timed out waiting for a dispatched ci.yml run: head=$head" >&2
        exit 124
      fi
      sleep "$interval"
    done
    echo "head=$head run=$run" >&2
    completed=""
    while :; do
      new_head=$(head_sha) || { echo "Failed to read the PR head" >&2; exit 1; }
      if [ "$new_head" != "$head" ]; then
        echo "head changed to $new_head, restarting" >&2
        head=$new_head
        break
      fi
      info=$(gh run view "$run" --json status,conclusion --jq '[.status, .conclusion] | @tsv') \
        || { echo "Failed to read the CI run" >&2; exit 1; }
      status=${info%%$'\t'*}
      conclusion=${info#*$'\t'}
      if [ "$status" = "completed" ]; then
        completed=1
        break
      fi
      if [ "$(date +%s)" -ge "$deadline" ]; then
        echo "Timed out waiting for the CI run: run=$run status=$status" >&2
        exit 124
      fi
      sleep "$interval"
    done
    [ -n "$completed" ] || continue
    if [ "$conclusion" != "success" ]; then
      echo "CI run did not succeed: run=$run conclusion=$conclusion" >&2
      return 1
    fi
    while :; do
      new_head=$(head_sha) || { echo "Failed to read the PR head" >&2; exit 1; }
      if [ "$new_head" != "$head" ]; then
        echo "head changed to $new_head, restarting" >&2
        head=$new_head
        continue 2
      fi
      # 本仓库的检查由 Actions 写 check runs，不写 commit status。
      payload=$(gh api "repos/$repo/commits/$head/check-runs?per_page=100" \
        --jq '[.check_runs[] | {key: .name, value: (if .status != "completed" then "pending" elif .conclusion == "success" then "success" else .conclusion end)}] | from_entries') \
        || { echo "Failed to read check runs" >&2; exit 1; }
      missing=""
      failed=""
      for ctx in "${required[@]}"; do
        st=$(jq -r --arg c "$ctx" '.[$c] // ""' <<<"$payload")
        case "$st" in
          success) ;;
          ""|pending) missing+=" $ctx" ;;
          *) failed+=" $ctx=$st" ;;
        esac
      done
      if [ -z "$missing" ] && [ -z "$failed" ]; then
        echo "head=$head checks=success"
        return 0
      fi
      if [ -n "$failed" ]; then
        echo "Commit status failed:$failed" >&2
        return 1
      fi
      if [ "$(date +%s)" -ge "$deadline" ]; then
        echo "Timed out waiting for commit statuses: run=$run missing$missing" >&2
        exit 124
      fi
      sleep "$interval"
    done
  done
}

case "$mode" in
  review) wait_review ;;
  checks) wait_checks ;;
  all) wait_review && wait_checks ;;
esac
