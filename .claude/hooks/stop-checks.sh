#!/usr/bin/env bash
# Stop: run the whole unit suite (about 2s, synthetic, no network) when this branch changes anything
# the tests read: Python, the prompt, the examples or .gitignore. Exit 2 sends Claude back to fix it.
set -u

command -v jq >/dev/null 2>&1 || { echo "stop checks skipped: install jq (brew install jq)" >&2; exit 0; }
[ "$(jq -r '.stop_hook_active // false' 2>/dev/null)" = "true" ] && exit 0

cd "${CLAUDE_PROJECT_DIR:-$(dirname "$0")/../..}" || exit 0

# Diffing against HEAD alone would skip a change committed before Stop.
if ! base=$(git merge-base HEAD origin/main 2>/dev/null); then
  base=HEAD
  echo "stop checks: no origin/main merge base, checking uncommitted changes only" >&2
fi
# Changed files that still exist, committed or not, whose path matches the pattern.
changed() {
  { git diff --name-only "$base"; git ls-files --others --exclude-standard; } 2>/dev/null |
    grep -E "$1" | sort -u | while IFS= read -r f; do [ -f "$f" ] && printf '%s\n' "$f"; done
}
fail() { { echo "Stop check failed: $1. Last 40 lines:"; printf '%s\n' "$2" | tail -n 40; } >&2; exit 2; }

py=python3; [ -x .venv/bin/python ] && py=.venv/bin/python
export PYTHONDONTWRITEBYTECODE=1
if [ -n "$(changed '(\.py$|^prompts/|^examples/|^\.gitignore$|^docs/|^README\.md$)')" ]; then
  if "$py" -c 'import yaml' 2>/dev/null; then
    out=$("$py" -m unittest discover -s tests 2>&1) || fail "unit tests" "$out"
  else
    echo "unit tests skipped: create .venv and install requirements.txt (see docs/setup.md)" >&2
  fi
fi
if [ -n "$(changed '\.swift$')" ] && command -v xcrun >/dev/null 2>&1; then
  out=$(xcrun swiftc -typecheck tools/vision_ocr.swift 2>&1) || fail "swiftc -typecheck" "$out"
fi
exit 0
