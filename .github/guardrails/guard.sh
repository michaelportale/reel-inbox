#!/usr/bin/env bash
# guard.sh: one set of privacy/hygiene checks, run locally (pre-commit) and in CI.
#
#   guard.sh staged                 check what is staged (local pre-commit hook)
#   guard.sh range <base> <head>    check every commit in base..head (CI); base may be "" for "all of head"
#
# Checks
#   1. Agent rule files and working notes (plans, specs, handoffs...) are never committed.
#      Exception: one root AGENTS.md, at most AGENTS_MD_MAX_LINES (40) lines.
#   2. Personal denylist terms never appear in added lines (values are never printed).
#      Terms come from $PERSONAL_DENYLIST (newline-separated) or ~/.config/git/personal-denylist.
#   3. gitleaks finds no secrets.
#   4. (range mode) No commit author/committer email is on the denylist.
#
# Set REQUIRE_DENYLIST=1 to fail when no denylist is available (CI does this).
set -uo pipefail

mode=${1:-}; base=${2:-}; head=${3:-HEAD}
fail=0
red() { printf '\033[31m%s\033[0m\n' "$*" >&2; }
indent() { sed 's/^/  /' >&2; }

case "$mode" in
  staged)
    changed_files() { git diff --cached --name-only --diff-filter=ACMR; }
    added_lines()   { git diff --cached -U0 --no-color --diff-filter=ACMR; }
    agents_md()     { git show :AGENTS.md 2>/dev/null; }
    ;;
  range)
    if [ -n "$base" ]; then rev="$base..$head"; else rev="$head"; fi
    changed_files() { git log --format= --name-only --diff-filter=ACMR "$rev" | sort -u | sed '/^$/d'; }
    added_lines()   { git log -p -U0 --no-color --format= --diff-filter=ACMR "$rev"; }
    agents_md()     { git show "$head:AGENTS.md" 2>/dev/null; }
    ;;
  *) echo "usage: guard.sh staged | guard.sh range <base> <head>" >&2; exit 2 ;;
esac

# 1) Agent files and working notes.
agent_re='/AGENTS\.md$|(^|/)(CLAUDE\.md|CLAUDE\.local\.md|GEMINI\.md|\.cursorrules|\.windsurfrules|copilot-instructions\.md|NEXT_STEPS\.md|PRD\.md|STABILIZATION_CHECKPOINT\.md|HANDOFF[^/]*\.md|[^/]*handoff[^/]*\.md)$|(^|/)\.(claude|codex|cursor|serena|impeccable|superpowers|agents|taste-skill|playwright-cli|work)/|(^|/)docs/(superpowers|plans?|specs?|ideation|reviews?|handoffs?|notes|scratch|drafts)/'
agent_hits=$(changed_files | grep -E "$agent_re" || true)
if [ -n "$agent_hits" ]; then
  red "Blocked: agent rule files / working notes (keep them local, in .work/):"
  printf '%s\n' "$agent_hits" | indent
  [ "$mode" = staged ] && echo "  Untrack without deleting: git rm --cached <path>" >&2
  fail=1
fi
max=${AGENTS_MD_MAX_LINES:-40}
if changed_files | grep -qx 'AGENTS.md'; then
  n=$(agents_md | wc -l | tr -d ' ')
  if [ "$n" -gt "$max" ]; then
    red "Blocked: AGENTS.md is $n lines (max $max). Rules only; plans and notes go in .work/."
    fail=1
  fi
fi

# 2) Personal denylist.
terms=$(mktemp); trap 'rm -f "$terms"' EXIT
if [ -n "${PERSONAL_DENYLIST:-}" ]; then
  printf '%s\n' "$PERSONAL_DENYLIST" | grep -vE '^\s*(#|$)' > "$terms" || true
elif [ -f "$HOME/.config/git/personal-denylist" ]; then
  grep -vE '^\s*(#|$)' "$HOME/.config/git/personal-denylist" > "$terms" || true
fi
if [ -s "$terms" ]; then
  pii_hits=$(added_lines | awk '/^\+\+\+ /{f=substr($0,7);next} /^\+/{print f "\t" substr($0,2)}' \
             | grep -iFf "$terms" | cut -f1 | sort -u || true)
  if [ -n "$pii_hits" ]; then
    red "Blocked: personal information (denylist) in:"
    printf '%s\n' "$pii_hits" | indent
    fail=1
  fi
  # 4) Commit identities (range mode only).
  if [ "$mode" = range ]; then
    id_hits=$(git log --format='%h %ae%n%h %ce' "$rev" | grep -iFf "$terms" | cut -d' ' -f1 | sort -u | tr '\n' ' ' || true)
    if [ -n "$id_hits" ]; then
      red "Blocked: a personal email is the author/committer of commit(s): $id_hits"
      echo "  Use your GitHub noreply address (git config user.email)." >&2
      fail=1
    fi
  fi
elif [ "${REQUIRE_DENYLIST:-0}" = 1 ]; then
  red "Blocked: no personal denylist available (set the PERSONAL_DENYLIST secret)."
  fail=1
fi

# 3) Secrets.
if command -v gitleaks >/dev/null 2>&1; then
  if [ "$mode" = staged ]; then
    gitleaks git --staged --redact --no-banner --log-level error . >&2 || { red "Blocked: gitleaks found a possible secret."; fail=1; }
  else
    gitleaks git --redact --no-banner --log-level error --log-opts="$rev" . >&2 || { red "Blocked: gitleaks found a possible secret."; fail=1; }
  fi
else
  red "Blocked: gitleaks not installed."
  fail=1
fi

[ "$fail" -eq 0 ] && echo "guard: ok ($mode)" >&2
exit "$fail"
