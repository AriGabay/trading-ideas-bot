#!/usr/bin/env bash
# Builds the page and replaces the gh-pages branch with it. A failed build publishes
# nothing, so the previous page stays up.
set -euo pipefail
cd "$(dirname "$0")"

site=$(mktemp -d)
previous="$site.previous.json"

# The coin list grows over time, and ideas TradingView skips this time may have been read
# last time; carry both over from the last published version.
if git fetch --quiet --depth 1 origin gh-pages 2>/dev/null; then
  git show FETCH_HEAD:seen_coins.json > seen_coins.json || rm -f seen_coins.json
  git show FETCH_HEAD:data.json > "$previous" 2>/dev/null || rm -f "$previous"
fi

# Directions judged from the text are recorded on a working branch between merges.
if [ -n "${VERDICTS_BRANCH:-}" ] && git fetch --quiet --depth 1 origin "$VERDICTS_BRANCH" 2>/dev/null; then
  git show FETCH_HEAD:verdicts.json > "$site.verdicts" && cp "$site.verdicts" verdicts.json
fi

python3 bot.py --build "$site/index.html" --data "$site/data.json" --previous "$previous"
cp seen_coins.json "$site/"
touch "$site/.nojekyll"

# One parentless commit each time, so hourly pages do not pile up in the history.
export GIT_INDEX_FILE="$site.index"
git --work-tree="$site" add --all --force
tree=$(git write-tree)
export GIT_AUTHOR_NAME="github-actions[bot]" GIT_COMMITTER_NAME="github-actions[bot]"
export GIT_AUTHOR_EMAIL="41898282+github-actions[bot]@users.noreply.github.com"
export GIT_COMMITTER_EMAIL="$GIT_AUTHOR_EMAIL"
commit=$(git commit-tree "$tree" -m "Publish dashboard")
git push --quiet --force origin "$commit:refs/heads/gh-pages"
