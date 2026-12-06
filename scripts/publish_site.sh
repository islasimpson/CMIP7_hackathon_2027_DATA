#!/bin/bash
# Commit and push catalog/ and docs/ if they changed (refreshes the GitHub Pages site).
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
# Several update jobs (one per wishlist) may publish at about the same time, so retry.
for attempt in 1 2 3 4 5 6; do
    if [ $attempt -gt 1 ]; then sleep $((RANDOM % 60 + 30)); fi
    git add catalog docs 2>/dev/null || continue
    if git diff --cached --quiet; then
        echo "catalog/site unchanged; nothing to push"
        exit 0
    fi
    git commit -q -m "Update catalog and site ($(date +%Y-%m-%d))" || continue
    git pull -q --rebase --autostash origin main || { git rebase --abort 2>/dev/null; continue; }
    if git push -q origin main; then
        echo "pushed $(git log --oneline -1)"
        exit 0
    fi
done
echo "publish failed after retries" >&2
exit 1
