#!/usr/bin/env bash
# Stop: run the whole unit suite (about 2s, synthetic, no network) when this branch changes anything
# the tests read: Python, the prompt, the examples or .gitignore. Exit 2 sends Claude back to fix it.
set -u

command -v jq >/dev/null 2>&1 || { echo '{"systemMessage":"Stop checks skipped: install jq (brew install jq)"}'; exit 0; }
active=$(jq -r '.stop_hook_active // false' 2>/dev/null)

# A failure blocks once per turn. The next stop checks again but only warns, so this cannot loop.
# finish shows the user what still fails or was skipped: stderr stays hidden when a hook exits 0.
warning=""
warn() { echo "$1" >&2; warning="$warning${warning:+; }$1"; }
finish() { [ -z "$warning" ] || jq -cn --arg m "Stop checks: $warning" '{systemMessage: $m}'; exit 0; }
fail() {
  { echo "Stop check failed: $1. Last 40 lines:"; printf '%s\n' "$2" | tail -n 40; } >&2
  [ "$active" = true ] || exit 2
  warn "$1 still failing, and Claude stopped anyway. Any later checks did not run"
  finish
}

cd "${CLAUDE_PROJECT_DIR:-$(dirname "$0")/../..}" || exit 0

# Diffing against HEAD alone would skip a change committed before Stop.
if ! base=$(git merge-base HEAD origin/main 2>/dev/null); then
  base=HEAD
  warn "no origin/main merge base, checking uncommitted changes only"
fi
# Changed files that still exist, committed or not, whose path matches the pattern.
changed() {
  { git diff --name-only "$base"; git ls-files --others --exclude-standard; } 2>/dev/null |
    grep -E "$1" | sort -u | while IFS= read -r f; do [ -f "$f" ] && printf '%s\n' "$f"; done
}

py=python3; [ -x .venv/bin/python ] && py=.venv/bin/python
export PYTHONDONTWRITEBYTECODE=1
if [ -n "$(changed '(\.py$|^prompts/|^examples/|^\.gitignore$|^docs/|^README\.md$)')" ]; then
  if "$py" -c 'import yaml' 2>/dev/null; then
    out=$("$py" -m unittest discover -s tests 2>&1) || fail "unit tests" "$out"
  else
    warn "unit tests skipped: create .venv and install requirements.txt (see docs/setup.md)"
  fi
fi
if [ -n "$(changed '\.swift$')" ]; then
  if command -v xcrun >/dev/null 2>&1; then
    out=$(xcrun swiftc -typecheck tools/vision_ocr.swift 2>&1) || fail "swiftc -typecheck" "$out"
  else
    warn "Swift type check skipped: it needs Xcode"
  fi
fi
finish
