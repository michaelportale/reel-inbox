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
#   3. gitleaks finds no secrets. The change cannot excuse itself: .gitleaks.toml and gitleaks:allow comments are
#      ignored, and .gitleaksignore counts only as it was before the change.
#   4. (range mode) No commit author/committer email is on the denylist.
#   5. Every author/committer email is on the allowlist (staged: `git var`; range: every commit).
#      Entries are exact or "*suffix", case-insensitive. Extend with $ALLOWED_COMMIT_EMAILS (newline-separated).
#
# Private vault: in ~/ObsidianHomeBase only, `git config guardrails.privateVault true` skips checks 2, the docs/
# scrap folders and the AGENTS.md cap (personal notes are its content). Checks 3 and 5 and agent tool state still
# apply, and the pre-push hook refuses any remote GitHub does not report as private. Never applies in range mode.
#
# Set REQUIRE_DENYLIST=1 to fail when no denylist is available (CI does this).
set -uo pipefail

mode=${1:-}; base=${2:-}; head=${3:-HEAD}
fail=0
red() { printf '\033[31m%s\033[0m\n' "$*" >&2; }
indent() { sed 's/^/  /' >&2; }
# A check that could not run is a failure, never a pass.
cannot_check() { red "Blocked: $1, so the check could not finish."; exit 1; }

# Read text as bytes: in a UTF-8 locale macOS awk, sed and cut stop at the first byte that is not UTF-8.
# deny_grep keeps the caller's locale, so accented terms still match in upper and lower case.
caller_lc_all=${LC_ALL:-}
export LC_ALL=C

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

private_vault=0
if [ "$mode" != range ] && [ "$(git config --local --type=bool --get guardrails.privateVault 2>/dev/null)" = true ] \
  && [ "$(git rev-parse --show-toplevel 2>/dev/null)" = "$(cd "$HOME/ObsidianHomeBase" 2>/dev/null && pwd -P)" ]; then private_vault=1; fi

# Personal denylist: substring terms in $sub_terms, whole-word ("=term") terms in $word_terms.
work=$(mktemp -d) || cannot_check "no temporary folder"
trap 'rm -rf "$work"' EXIT
sub_terms="$work/sub"; word_terms="$work/word"; files="$work/files"; added="$work/added"
: > "$sub_terms"; : > "$word_terms"
{
  if [ -n "${PERSONAL_DENYLIST:-}" ]; then printf '%s\n' "$PERSONAL_DENYLIST"
  elif [ -f "$HOME/.config/git/personal-denylist" ]; then cat "$HOME/.config/git/personal-denylist"; fi
} | sed 's/[[:space:]]*$//' | grep -vE '^[[:space:]]*(#|$)' | while IFS= read -r t; do
  case "$t" in =?*) printf '%s\n' "${t#=}" >> "$word_terms" ;; *) printf '%s\n' "$t" >> "$sub_terms" ;; esac
done
have_terms=0; { [ -s "$sub_terms" ] || [ -s "$word_terms" ]; } && have_terms=1
# deny_grep: print the stdin lines that contain a denylist term. Fails only if grep itself fails.
deny_grep() {
  local in bad
  in=$(cat)
  bad=$(printf '%s\n' "$in" | LC_ALL=$caller_lc_all grep -axv '.*') # lines that are not valid text in this locale
  { term_grep -iFf "$sub_terms" && term_grep -iwFf "$word_terms"; } | sort -u
}
term_grep() {
  [ -s "$2" ] || return 0
  printf '%s\n' "$in" | LC_ALL=$caller_lc_all grep -a "$1" "$2"
  [ $? -le 1 ] || return 1
  [ -n "$bad" ] || return 0
  printf '%s\n' "$bad" | grep -a "$1" "$2" # macOS grep never matches such a line in a UTF-8 locale
  [ $? -le 1 ]
}
no_denylist() {
  if [ "${REQUIRE_DENYLIST:-0}" = 1 ]; then red "Blocked: no personal denylist available (set the PERSONAL_DENYLIST secret)."; return 1; fi
  return 0
}

# msg: check a commit message file (comment lines and anything below the scissors line are ignored).
if [ "$mode" = msg ]; then
  file=${2:-}
  [ -f "$file" ] || { echo "usage: guard.sh msg <commit-message-file>" >&2; exit 2; }
  [ "$private_vault" = 1 ] && exit 0
  [ "$have_terms" = 1 ] || { no_denylist; exit $?; }
  hits=$(sed '/^# -\{24\} >8 -\{24\}$/,$d' "$file" | sed '/^#/d' | deny_grep) || cannot_check "the commit message could not be read"
  if [ -n "$hits" ]; then
    red "Blocked: the commit message contains a personal-denylist term (not shown)."
    echo "  Reword it: git commit -e -F .git/COMMIT_EDITMSG" >&2
    exit 1
  fi
  exit 0
fi

# $files: changed paths, one per line, unquoted. $added: the diff. Both are read once, up front, so a git
# error stops the run instead of looking like an empty change.
case "$mode" in
  staged)
    paths()     { git diff --cached -z --name-only --diff-filter=ACMR; }
    diffs()     { git -c core.quotePath=false diff --cached -U0 --no-color --diff-filter=ACMR; }
    agents_md() { git show :AGENTS.md 2>/dev/null; }
    ;;
  range)
    for r in ${base:+"$base"} "$head"; do
      git rev-parse -q --verify "$r^{commit}" >/dev/null || cannot_check "commit $r is not in this clone"
    done
    if [ -n "$base" ]; then rev="$base..$head"; else rev="$head"; fi
    # git log shows no diff for merges by default. remerge shows only what the merge itself changed, compared
    # with redoing it. It skips merges of three or more parents, so those are compared with each parent.
    merges=--diff-merges=remerge
    octopus=$(git rev-list --min-parents=3 --max-count=1 "$rev") || cannot_check "git could not list the commits"
    history() {
      git -c core.quotePath=false log --format= --diff-filter=ACMR "$merges" "$@" "$rev" || return 1
      [ -z "$octopus" ] || git -c core.quotePath=false log --format= --diff-filter=ACMR --min-parents=3 --diff-merges=separate "$@" "$rev"
    }
    paths()     { history -z --name-only; }
    diffs()     { history -p -U0 --no-color; }
    agents_md() { git show "$head:AGENTS.md" 2>/dev/null; }
    ;;
  *) echo "usage: guard.sh staged | guard.sh range <base> <head> | guard.sh ci-range | guard.sh msg <file>" >&2; exit 2 ;;
esac
# A .gitattributes rule such as "* -diff" hides a file from every check below, so read attributes from an empty tree.
if GIT_ATTR_SOURCE=no-such-tree git check-attr diff x >/dev/null 2>&1; then cannot_check "Git is older than 2.41"; fi
GIT_ATTR_SOURCE=$(git hash-object -t tree /dev/null) || cannot_check "git could not name the empty tree"
export GIT_ATTR_SOURCE
paths | tr '\n\000' '?\n' | sed '/^$/d' | sort -u > "$files" || cannot_check "git could not list the changed files"
diffs > "$added" || cannot_check "git could not read the changes"

# 1) Agent files and working notes. A path is blocked if it matches agent_re and not allow_re,
#    or if it matches always_re (personal or machine state, which wins over allow_re).
agent_re='(^|/)(\.cursorrules|\.windsurfrules|NEXT_STEPS\.md|STABILIZATION_CHECKPOINT\.md)$|(^|/)\.(claude|codex|cursor|serena|impeccable|superpowers|agents|taste-skill|playwright-cli)/|(^|/)docs/(superpowers|specs?|ideation|reviews?|handoffs?|notes|scratch|drafts)/'
# Tool folders are judged by contents: config a teammate's tool reads is allowed at the repo root,
# anything a tool generates per run (cache, sessions, screenshots) stays blocked.
allow_re='^\.claude/|^\.cursor/rules/|^\.agents/skills/|^\.codex/config\.toml$|^\.serena/(project\.yml|\.gitignore)$|^\.impeccable/(config\.json$|design\.json$|surfaces/|live/config\.json$|critique/ignore\.md$)'
always_re='(^|/)CLAUDE\.local\.md$|^\.claude/(settings\.local\.json$|launch\.json$|worktrees/)|./\.(claude|codex|cursor|serena|impeccable|superpowers|agents|taste-skill|playwright-cli)/|(^|/)\.work/'
[ "$private_vault" = 1 ] && allow_re="$allow_re|^docs/"
agent_hits=$({ grep -E "$agent_re" "$files" | grep -vE "$allow_re"; grep -E "$always_re" "$files"; } | sort -u)
if [ -n "$agent_hits" ]; then
  red "Blocked: personal agent files, agent tool state or scrap notes (keep them local, in .work/):"
  printf '%s\n' "$agent_hits" | indent
  [ "$mode" = staged ] && echo "  Untrack without deleting: git rm --cached <path>" >&2
  fail=1
fi
max=${AGENTS_MD_MAX_LINES:-40}
if [ "$private_vault" = 0 ] && grep -qx 'AGENTS.md' "$files"; then
  n=$(agents_md | wc -l | tr -d ' ')
  if [ "$n" -gt "$max" ]; then
    red "Blocked: AGENTS.md is $n lines (max $max). Rules only; scrap goes in .work/, plans in docs/plans/."
    fail=1
  fi
fi

# 2) Personal denylist.
if [ "$private_vault" = 1 ]; then
  echo "guard: private vault, personal denylist skipped" >&2
elif [ "$have_terms" = 1 ]; then
  pii_hits=$(awk '/^\+\+\+ /{f=substr($0,7);next} /^\+/{print f "\t" substr($0,2)}' "$added" \
             | deny_grep | cut -f1 | sort -u) || cannot_check "the added lines could not be read"
  if [ -n "$pii_hits" ]; then
    red "Blocked: personal information (denylist) in:"
    printf '%s\n' "$pii_hits" | indent
    fail=1
  fi
  if [ "$mode" = range ]; then
    # Commit messages (the local commit-msg hook checks them before they exist; this covers CI).
    msg_hits=$(git log --format='%h%x09%B%x1e' "$rev" \
               | awk 'BEGIN{RS="\036"} {sub(/^\n+/, ""); n=index($0, "\t"); h=substr($0, 1, n-1); m=substr($0, n+1); k=split(m, L, "\n"); for (i=1; i<=k; i++) print h "\t" L[i]}' \
               | deny_grep | cut -f1 | sort -u | tr '\n' ' ') || cannot_check "the commit messages could not be read"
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
  ids=$(git log --format='%h %ae%n%h %ce' "$rev") || cannot_check "git could not list the commit emails"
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
  # gitleaks reads its settings from the folder it scans, so scan from one that holds only the trusted ignore file.
  mkdir "$work/scan" || cannot_check "no temporary folder"
  git_dir=$(git rev-parse --absolute-git-dir) || cannot_check "git could not find the repository"
  index=${GIT_INDEX_FILE:-}
  case "$index" in ''|/*) ;; *) index="$PWD/$index" ;; esac
  if [ "$mode" = staged ]; then before=HEAD; else before=$base; fi
  [ -z "$before" ] || git show "$before:.gitleaksignore" > "$work/scan/.gitleaksignore" 2>/dev/null
  leaks() {
    (
      cd "$work/scan" || exit 1
      unset GITLEAKS_CONFIG GITLEAKS_CONFIG_TOML
      export GIT_DIR="$git_dir"
      [ -z "$index" ] || export GIT_INDEX_FILE="$index"
      gitleaks git --redact --no-banner --log-level error --ignore-gitleaks-allow "$@" . >&2
    ) && return
    red "Blocked: gitleaks found a possible secret."
    echo "  If it is not a real one, first add <file>:<rule>:<line> to .gitleaksignore in a separate, reviewed change." >&2
    fail=1
  }
  if [ "$mode" = staged ]; then
    leaks --staged
  else
    leaks --log-opts="$merges $rev"
    [ -z "$octopus" ] || leaks --log-opts="--min-parents=3 --diff-merges=separate $rev"
  fi
else
  red "Blocked: gitleaks not installed."
  fail=1
fi

[ "$fail" -eq 0 ] && echo "guard: ok ($mode)" >&2
exit "$fail"
