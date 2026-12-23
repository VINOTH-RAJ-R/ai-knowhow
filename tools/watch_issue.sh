#!/usr/bin/env bash
# Keep one GitHub issue in step with the model watcher's report. Used by .github/workflows/watch-models.yml.
#   tools/watch_issue.sh <exit code of watch_models.py> <report file>
# 2 = needs attention: open the issue, or update its description (and comment once) when the list changed.
# 0 = all clear: close the issue. Anything else = the check itself failed: leave the issue alone.
set -euo pipefail
code="$1"; report="$2"
title="Registry needs attention"
# Only ever touch the issue the bot opened, never one a person wrote.
number=$(gh issue list --state open --limit 200 --json number,title,author \
  --jq "[.[] | select(.title == \"$title\" and (.author.login | test(\"github-actions\")))][0].number // empty")

case "$code" in
  2)
    if [ -z "$number" ]; then
      gh issue create --title "$title" --body-file "$report"
    elif grep -q "Could not fetch" "$report"; then
      echo "A vendor page failed to load, so this list is partial. Keeping issue $number as it is."
    elif [ "$(gh issue view "$number" --json body --jq .body | tr -d '\r')" = "$(tr -d '\r' < "$report")" ]; then
      echo "Issue $number is already up to date."
    else
      gh issue edit "$number" --body-file "$report"
      gh issue comment "$number" --body "The list changed. The description above has the current one."
    fi ;;
  0)
    if [ -n "$number" ]; then
      gh issue close "$number" --reason completed --comment "All clear: every model on the vendor pages is in the registry, and no card is retired or out of date."
    else
      echo "All clear, and no open issue."
    fi ;;
  *)
    echo "The watcher could not finish its check (exit code $code). Leaving any issue as it is."
    exit 1 ;;
esac
