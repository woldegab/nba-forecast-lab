#!/bin/zsh
# Refreshes career stats from your Mac, then pushes them so the site redeploys.
# stats.nba.com blocks cloud servers (GitHub Actions, Render), so this runs at home.
# Daily player game logs now come from ESPN in the GitHub "Daily forecasts" workflow;
# this script only does career stats:
#   Mondays, the first run, or with --careers: career stats for this season's players (10-20 min).
# Careers go to backend/data/careers.sqlite3, a different file from the one GitHub updates,
# so the two jobs never collide in git.
set -euo pipefail
cd "${0:A:h}/.."
PY=backend/.venv/bin/python
CAREERS=backend/data/careers.sqlite3

month=$(date +%m); year=$(date +%Y)
if (( 10#$month >= 10 )); then start=$year; else start=$((year - 1)); fi
season="$start-$(printf %02d $(( (start + 1) % 100 )))"

if [[ "${1:-}" != "--careers" && "$(date +%u)" != 1 && -f "$CAREERS" ]]; then
  echo "=== $(date '+%Y-%m-%d %H:%M') nothing to do (careers refresh on Mondays)"
  exit 0
fi

echo "=== $(date '+%Y-%m-%d %H:%M') refreshing $season careers"
git pull --rebase --autostash
$PY backend/import_careers.py --season "$season" --database "$CAREERS"

git pull --rebase --autostash   # pick up GitHub's daily commits made during the long run
git add "$CAREERS"
if git diff --cached --quiet; then
  echo "No changes."
else
  git commit -m "Career stats for $(date +%Y-%m-%d)"
  git push
fi
