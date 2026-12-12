#!/bin/sh
# The checks of AGENTS.md "Before you commit", in one script. CI runs it; run it locally before every commit.
# Needs python3, bun, git and archon on PATH. Exits non-zero on the first failing check.
set -eu
root=$(cd "$(dirname "$0")/.." && pwd)
cd "$root"

echo "== action pins"
# Every action in .github/workflows is pinned to a full commit SHA (a tag can move).
unpinned=$(grep -hnE '^[[:space:]]*(-[[:space:]]+)?uses:' .github/workflows/*.yml | grep -vE 'uses:[[:space:]]*[^@[:space:]]+@[0-9a-f]{40}([[:space:]]|$)' || true)
[ -z "$unpinned" ] || { printf 'not pinned to a commit SHA:\n%s\n' "$unpinned"; exit 1; }

echo "== unit tests"
# Split by test method over one worker per CPU; same tests as `python3 -m unittest discover -s tests`.
python3 tools/run_tests.py

echo "== workflows"
# A workflow is a folder <name> with <name>/<name>.yaml. archon validate reads it from a pack copy, so this
# script does not depend on a --dev link.
copy=$(mktemp -d)
trap 'rm -rf "$copy"' EXIT
git -C "$copy" init -q
mkdir -p "$copy/.archon/workflows/rcf"
cp -R archon-plugin.json how-it-works.md .shared docs profiles "$copy/.archon/workflows/rcf/"
[ -d .pack ] && cp -R .pack "$copy/.archon/workflows/rcf/"
workflows=""
for f in */*.yaml; do
  w=${f%%/*}
  [ "$f" = "$w/$w.yaml" ] || continue
  cp -R "$w" "$copy/.archon/workflows/rcf/"
  workflows="$workflows $w"
done
# The refresh pack is its own pack (a binding names only its own pack's entrypoints): a second pack folder.
mkdir -p "$copy/.archon/workflows/rcf-refresh"
cp -R packs/radio-cps-refresh/. "$copy/.archon/workflows/rcf-refresh/"
for f in packs/*/*/*.yaml; do
  w=$(basename "$f" .yaml)
  [ "$f" = "${f%/*}/$w.yaml" ] && [ "$(basename "${f%/*}")" = "$w" ] || continue
  workflows="$workflows $w"
done
[ -n "$workflows" ] || { echo "no workflows found"; exit 1; }
for w in $workflows; do
  archon --cwd "$copy" validate workflows "$w"
done

echo "== pack maps and metric views"
# Archon's own check of each pack's how-it-works.md (groups against the stages of the pack's flow) and metric-views.json.
for p in rcf rcf-refresh; do
  archon --cwd "$copy" pack graph "$p" --json | python3 -c '
import json, sys
d = json.load(sys.stdin)
doc, views = d.get("document"), d.get("metricViews")
problems = []
if not doc: problems.append("no document")
else: problems += doc.get("problems", [])
if not d.get("groups"): problems.append("no groups")
if not views: problems.append("no metric views")
else:
    if views.get("problem"): problems.append(views["problem"])
    if not views.get("cards"): problems.append("no cards")
if problems:
    print(sys.argv[1] + ": " + "; ".join(str(x) for x in problems)); sys.exit(1)
' "$p"
done

echo "== dry-run fixtures"
out=$(archon --cwd "$copy" workflow test 2>&1) || { printf '%s\n' "$out"; exit 1; }
printf '%s\n' "$out" | grep -E '✘|passed, [0-9]+ failed' || true
summary=$(printf '%s\n' "$out" | grep -E '^[0-9]+ passed, [0-9]+ failed' | tail -n 1)
case "$summary" in
  *" passed, 0 failed") [ "${summary%% *}" -gt 0 ] || { echo "no fixture passed"; exit 1; } ;;
  *) printf '%s\n' "$out"; echo "dry-run fixtures failed or not found"; exit 1 ;;
esac
echo "== all checks passed"
