#!/usr/bin/env bash
# guard.sh: one set of privacy/hygiene checks, run locally (pre-commit) and in CI.
#
#   guard.sh staged                 check what is staged (local pre-commit hook)
#   guard.sh range <base> <head>    check every commit in base..head (CI); base may be "" for "all of head"
#   guard.sh ci-range               print base=/head=/skip= for the CI workflow (reads the env vars below)
#   guard.sh msg <file>             check a commit message (local commit-msg hook)
#
# Checks
#   1. Personal agent files, agent tool state and scrap notes are never committed.
#      Shared agent files are allowed (CLAUDE.md, AGENTS.md, GEMINI.md, docs/plans/ and, at the repo root,
#      .claude/, .cursor/rules/, .agents/skills/, .codex/config.toml, .serena/project.yml and Impeccable's
#      shared config); the root AGENTS.md is capped at AGENTS_MD_MAX_LINES (40).
#   2. Personal denylist terms never appear in added lines or commit messages (values are never printed).
#      Terms come from $PERSONAL_DENYLIST (newline-separated) or ~/.config/git/personal-denylist.
#      A term matches anywhere, case-insensitive; prefix it with "=" to match whole words only
#      (so "=hell" catches "hell" but not "shell").
#   3. gitleaks finds no secrets.
#   4. (range mode) No commit author/committer email is on the denylist.
#   5. Every author/committer email is on the allowlist (staged: `git var`; range: every commit).
#      Entries are exact or "*suffix", case-insensitive. Extend with $ALLOWED_COMMIT_EMAILS (newline-separated).
#
# Set REQUIRE_DENYLIST=1 to fail when no denylist is available (CI does this).
set -uo pipefail

mode=${1:-}; base=${2:-}; head=${3:-HEAD}
fail=0
red() { printf '\033[31m%s\033[0m\n' "$*" >&2; }
indent() { sed 's/^/  /' >&2; }

# ci-range: work out the commit range for the CI workflow.
# Env: EVENT PR_BASE PR_HEAD BEFORE AFTER DEFAULT REF_NAME, plus HEAD_REPO BASE_REPO (owner/name) for pull requests.
# Prints base=<sha or empty> and head=<sha>, or skip=true. An empty base means "check all of head".
# Also prints fork=true for a pull request from another repository (it gets no secrets, so no denylist), else fork=false.
if [ "$mode" = ci-range ]; then
  zero=0000000000000000000000000000000000000000
  fork=false
  if [ "${EVENT:-}" = pull_request ] && [ "${HEAD_REPO:-}" != "${BASE_REPO:-}" ]; then fork=true; fi
  echo "fork=$fork"
  if [ "$fork" = true ]; then echo "Pull request from a fork: the personal denylist will be skipped." >&2; fi
  if [ "${EVENT:-}" = pull_request ]; then
    base=${PR_BASE:-}; head=${PR_HEAD:-}
    if [ -n "$base" ] && [ "$base" = "$head" ]; then echo "skip=true"; echo "No new commits to check." >&2; exit 0; fi
  else
    head=${AFTER:-}; base=${BEFORE:-}
    if [ -n "$base" ] && [ "$base" = "$head" ]; then echo "skip=true"; echo "No new commits to check." >&2; exit 0; fi
    if [ -z "$base" ] || [ "$base" = "$zero" ] || ! git cat-file -e "$base^{commit}" 2>/dev/null; then
      # New branch or rewritten history: check what it adds over the default branch.
      base=$(git merge-base "origin/${DEFAULT:-main}" "$head" 2>/dev/null || true)
      if [ -n "$base" ] && [ "$base" = "$head" ]; then
        if [ "${REF_NAME:-}" = "${DEFAULT:-}" ]; then
          base=""   # first push or force-push to the default branch: check all of it
        else
          echo "skip=true"; echo "No new commits to check." >&2; exit 0
        fi
      fi
    fi
  fi
  echo "base=$base"; echo "head=$head"
  echo "Checking ${base:-<root>}..$head" >&2
  exit 0
fi

# Personal denylist: substring terms in $sub_terms, whole-word ("=term") terms in $word_terms.
sub_terms=$(mktemp); word_terms=$(mktemp); trap 'rm -f "$sub_terms" "$word_terms"' EXIT
{
  if [ -n "${PERSONAL_DENYLIST:-}" ]; then printf '%s\n' "$PERSONAL_DENYLIST"
  elif [ -f "$HOME/.config/git/personal-denylist" ]; then cat "$HOME/.config/git/personal-denylist"; fi
} | sed 's/[[:space:]]*$//' | grep -vE '^[[:space:]]*(#|$)' | while IFS= read -r t; do
  case "$t" in =?*) printf '%s\n' "${t#=}" >> "$word_terms" ;; *) printf '%s\n' "$t" >> "$sub_terms" ;; esac
done
have_terms=0; { [ -s "$sub_terms" ] || [ -s "$word_terms" ]; } && have_terms=1
# deny_grep: print the stdin lines that contain a denylist term.
deny_grep() {
  local in
  in=$(cat)
  { [ -s "$sub_terms" ] && printf '%s\n' "$in" | grep -iFf "$sub_terms"
    [ -s "$word_terms" ] && printf '%s\n' "$in" | grep -iwFf "$word_terms"; } | sort -u
  return 0
}
no_denylist() {
  if [ "${REQUIRE_DENYLIST:-0}" = 1 ]; then red "Blocked: no personal denylist available (set the PERSONAL_DENYLIST secret)."; return 1; fi
  return 0
}

# msg: check a commit message file (comment lines and anything below the scissors line are ignored).
if [ "$mode" = msg ]; then
  file=${2:-}
  [ -f "$file" ] || { echo "usage: guard.sh msg <commit-message-file>" >&2; exit 2; }
  [ "$have_terms" = 1 ] || { no_denylist; exit $?; }
  if [ -n "$(sed '/^# -\{24\} >8 -\{24\}$/,$d' "$file" | grep -v '^#' | deny_grep)" ]; then
    red "Blocked: the commit message contains a personal-denylist term (not shown)."
    echo "  Reword it: git commit -e -F .git/COMMIT_EDITMSG" >&2
    exit 1
  fi
  exit 0
fi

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
  *) echo "usage: guard.sh staged | guard.sh range <base> <head> | guard.sh ci-range | guard.sh msg <file>" >&2; exit 2 ;;
esac

# 1) Agent files and working notes. A path is blocked if it matches agent_re and not allow_re,
#    or if it matches always_re (personal or machine state, which wins over allow_re).
agent_re='(^|/)(\.cursorrules|\.windsurfrules|NEXT_STEPS\.md|STABILIZATION_CHECKPOINT\.md)$|(^|/)\.(claude|codex|cursor|serena|impeccable|superpowers|agents|taste-skill|playwright-cli)/|(^|/)docs/(superpowers|specs?|ideation|reviews?|handoffs?|notes|scratch|drafts)/'
# Tool folders are judged by contents: config a teammate's tool reads is allowed at the repo root,
# anything a tool generates per run (cache, sessions, screenshots) stays blocked.
allow_re='^\.claude/|^\.cursor/rules/|^\.agents/skills/|^\.codex/config\.toml$|^\.serena/(project\.yml|\.gitignore)$|^\.impeccable/(config\.json$|design\.json$|surfaces/|live/config\.json$|critique/ignore\.md$)'
always_re='(^|/)CLAUDE\.local\.md$|^\.claude/(settings\.local\.json$|launch\.json$|worktrees/)|./\.(claude|codex|cursor|serena|impeccable|superpowers|agents|taste-skill|playwright-cli)/|(^|/)\.work/'
agent_hits=$({ changed_files | grep -E "$agent_re" | grep -vE "$allow_re"; changed_files | grep -E "$always_re"; } | sort -u)
if [ -n "$agent_hits" ]; then
  red "Blocked: personal agent files, agent tool state or scrap notes (keep them local, in .work/):"
  printf '%s\n' "$agent_hits" | indent
  [ "$mode" = staged ] && echo "  Untrack without deleting: git rm --cached <path>" >&2
  fail=1
fi
max=${AGENTS_MD_MAX_LINES:-40}
if grep -qx 'AGENTS.md' <<<"$(changed_files)"; then
  n=$(agents_md | wc -l | tr -d ' ')
  if [ "$n" -gt "$max" ]; then
    red "Blocked: AGENTS.md is $n lines (max $max). Rules only; scrap goes in .work/, plans in docs/plans/."
    fail=1
  fi
fi

# 2) Personal denylist.
if [ "$have_terms" = 1 ]; then
  pii_hits=$(added_lines | awk '/^\+\+\+ /{f=substr($0,7);next} /^\+/{print f "\t" substr($0,2)}' \
             | deny_grep | cut -f1 | sort -u)
  if [ -n "$pii_hits" ]; then
    red "Blocked: personal information (denylist) in:"
    printf '%s\n' "$pii_hits" | indent
    fail=1
  fi
  if [ "$mode" = range ]; then
    # Commit messages (the local commit-msg hook checks them before they exist; this covers CI).
    msg_hits=$(git log --format='%h%x09%B%x1e' "$rev" \
               | awk 'BEGIN{RS="\036"} {sub(/^\n+/, ""); n=index($0, "\t"); h=substr($0, 1, n-1); m=substr($0, n+1); k=split(m, L, "\n"); for (i=1; i<=k; i++) print h "\t" L[i]}' \
               | deny_grep | cut -f1 | sort -u | tr '\n' ' ')
    if [ -n "$msg_hits" ]; then
      red "Blocked: a commit message contains a personal-denylist term (not shown): $msg_hits"
      echo "  Reword before pushing: git rebase -i <base> and mark them 'reword'." >&2
      fail=1
    fi
  fi
  # 4) Commit identities (range mode only).
  if [ "$mode" = range ] && [ -s "$sub_terms" ]; then
    id_hits=$(git log --format='%h %ae%n%h %ce' "$rev" | grep -iFf "$sub_terms" | cut -d' ' -f1 | sort -u | tr '\n' ' ' || true)
    if [ -n "$id_hits" ]; then
      red "Blocked: a personal email is the author/committer of commit(s): $id_hits"
      echo "  Use your GitHub noreply address (git config user.email)." >&2
      fail=1
    fi
  fi
else
  no_denylist || fail=1
fi

# 5) Commit identity allowlist. These addresses are public in every commit, so they live here.
fix_email=172083893+michaelportale@users.noreply.github.com
allowed="$fix_email
michaelportale@users.noreply.github.com
noreply@github.com
noreply@anthropic.com
*[bot]@users.noreply.github.com
${ALLOWED_COMMIT_EMAILS:-}"
lower() { printf '%s' "$1" | tr '[:upper:]' '[:lower:]'; }
email_allowed() {
  local e p suffix
  e=$(lower "$1")
  [ -n "$e" ] || return 1
  while IFS= read -r p; do
    p=$(lower "$(printf '%s' "$p" | tr -d '[:space:]')")
    [ -n "$p" ] || continue
    case "$p" in
      \**) suffix=${p#\*}; [ "${e%"$suffix"}" != "$e" ] && return 0 ;;  # literal suffix, no globbing
      *) [ "$e" = "$p" ] && return 0 ;;
    esac
  done <<EOF_ALLOWED
$allowed
EOF_ALLOWED
  return 1
}
if [ "$mode" = staged ]; then
  ids=""
  for v in GIT_AUTHOR_IDENT GIT_COMMITTER_IDENT; do
    e=$(git var "$v" 2>/dev/null | sed -n 's/.*<\([^>]*\)>.*/\1/p')
    ids="$ids${ids:+
}staged ${e:-<none>}"
  done
else
  ids=$(git log --format='%h %ae%n%h %ce' "$rev")
fi
bad_ids=$(printf '%s\n' "$ids" | sort -u | while read -r h e; do
  [ -n "$h" ] || continue
  email_allowed "${e#<none>}" || echo "$h ${e}"
done)
if [ -n "$bad_ids" ]; then
  red "Blocked: commit identity not on the allowlist (author/committer email):"
  printf '%s\n' "$bad_ids" | indent
  echo "  Fix: git config user.email $fix_email" >&2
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
