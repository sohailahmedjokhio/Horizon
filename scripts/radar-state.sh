#!/usr/bin/env bash
# Keep the Innovation Radar's memory on its own branch, checked out at data/radar.
# Usage: radar-state.sh restore | save "commit message"
set -euo pipefail

BRANCH="${RADAR_STATE_BRANCH:-radar-data}"
DIR="${RADAR_STATE_DIR:-data/radar}"

restore() {
  local status=0
  # Exit code 2 means "no such branch". Anything else is a real failure: starting
  # with an empty memory would repeat old projects and could send a second email.
  git ls-remote --exit-code --heads origin "refs/heads/$BRANCH" >/dev/null || status=$?
  case "$status" in
    0)
      git fetch --depth=1 origin "+refs/heads/$BRANCH:refs/remotes/origin/$BRANCH"
      git worktree add -B "$BRANCH" "$DIR" "origin/$BRANCH"
      ;;
    2)
      echo "No $BRANCH branch yet; starting with an empty memory."
      git worktree add --orphan -b "$BRANCH" "$DIR"
      ;;
    *)
      echo "Could not reach the repository to restore state." >&2
      exit "$status"
      ;;
  esac
}

save() {
  cd "$DIR"
  git add -A
  if git diff --cached --quiet; then
    echo "Radar state is unchanged."
    return 0
  fi
  git -c user.name="github-actions[bot]" \
    -c user.email="41898282+github-actions[bot]@users.noreply.github.com" \
    commit --quiet -m "$1"
  local attempt
  for attempt in 1 2 3 4; do
    if git push --quiet origin "HEAD:refs/heads/$BRANCH"; then
      echo "Radar state saved."
      return 0
    fi
    echo "Push failed (attempt $attempt/4)." >&2
    sleep $((attempt * 5))
  done
  return 1
}

case "${1:-}" in
  restore) restore ;;
  save) save "${2:?commit message required}" ;;
  *) echo "Usage: $0 restore | save MESSAGE" >&2; exit 2 ;;
esac
