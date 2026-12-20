#!/usr/bin/env bash
# Team cognitive debt step for action.yml (cognitive-debt-team: true).
#
# A CI runner has no agent-trace sessions: they stay on the machines that
# recorded them. This step reads what the repository carries instead, for
# the commits on the checked-out branch in the reporting window:
#
#   - the Entire checkpoints their Entire-Checkpoint trailers name, imported
#     into the trace directory as sessions
#   - the git-ai notes in refs/notes/ai
#   - the Agent Trace records file in REVIEW_AGENT_TRACE_RECORDS, if set
#
# Review notes (refs/notes/agent-strace) hold review findings, not file
# writes, so they are not read.
#
# It writes the cognitive debt JSON and Shields badge, grouped by repository,
# and adds the text report to the job summary. It reports: debt never fails
# the step, only a bad input or a failed command does.
#
# Inputs come from environment variables only. Values are passed to
# agent-strace as single arguments and are never evaluated by the shell.
#
#   AGENT_TRACE_DIR          trace directory (default .agent-traces)
#   TEAM_DEBT_DIR            output directory (default
#                            $RUNNER_TEMP/agent-trace-cognitive-debt-team)
#   COGNITIVE_DEBT_WINDOW    reporting window: a duration such as 30d, or an
#                            ISO date (default 30d)
#   REVIEW_FETCH_AGENT_REFS  auto (default), true, or false: false fetches
#                            neither refs/notes/ai nor Entire checkpoints
#   REVIEW_AGENT_TRACE_RECORDS
#                            --agent-trace-records file
#   GITHUB_TOKEN             AGENT_STRACE_GITHUB_TOKEN, to read the reviews of merged
#                            pull requests
#   GITHUB_EVENT_NAME        event that started the workflow

set -euo pipefail

trace_dir="${AGENT_TRACE_DIR:-.agent-traces}"
base_tmp="${RUNNER_TEMP:-${TMPDIR:-/tmp}}"
dir="${TEAM_DEBT_DIR:-$base_tmp/agent-trace-cognitive-debt-team}"
output_file="${GITHUB_OUTPUT:-/dev/null}"
summary_file="${GITHUB_STEP_SUMMARY:-}"
window="${COGNITIVE_DEBT_WINDOW:-30d}"
fetch_mode="${REVIEW_FETCH_AGENT_REFS:-auto}"
git_ai_ref="refs/notes/ai"
entire_prefix="refs/entire/checkpoints/"
entire_v1="refs/heads/entire/checkpoints/v1"
entire_v1_fetched="refs/remotes/origin/entire/checkpoints/v1"
# import --entire refuses a range longer than this, and cognitive-debt reads
# git-ai notes from at most this many commits.
max_commits=500

debt_json="$dir/cognitive-debt-team.json"
debt_badge="$dir/cognitive-debt-team-badge.json"
debt_text="$dir/cognitive-debt-team.txt"

emit() {
  case "$2" in
    *$'\n'* | *$'\r'*)
      echo "::warning::Output $1 has a line break and was not set."
      return
      ;;
  esac
  printf '%s=%s\n' "$1" "$2" >> "$output_file"
}

check_fetch_mode() {
  case "$fetch_mode" in
    auto | true | false) ;;
    *)
      echo "::error::review-fetch-agent-refs must be auto, true, or false."
      exit 2
      ;;
  esac
}

# Run "$@" from a new empty directory. The working directory is the
# repository checkout, and Python puts it first on sys.path for -c, -m and a
# script on stdin, so a module there, such as a pip/ or agent_trace/, would be
# imported in place of the real one. -I would also keep it off, but it
# ignores PYTHONPATH and the user site directory, where pip installs when
# site-packages is not writable.
in_empty_dir() {
  local empty status=0
  empty="$(mktemp -d)" || return 1
  (cd "$empty" && "$@") || status=$?
  rm -rf -- "$empty"
  return "$status"
}

# Print the window start and end as ISO 8601 UTC times on one line. The
# window is read with the parser cognitive-debt uses for --since. Exits 3
# when it is not a time before now.
window_bounds() {
  in_empty_dir python3 - "$window" <<'PY'
import math
import sys
import time
from datetime import datetime, timezone

from agent_trace.cognitive_debt import _parse_date

now = time.time()
try:
    start = _parse_date(sys.argv[1])
    if not math.isfinite(start) or start >= now:
        raise ValueError(sys.argv[1])
    since = datetime.fromtimestamp(max(0, int(start)), timezone.utc)
    until = datetime.fromtimestamp(math.ceil(now), timezone.utc)
except (OverflowError, OSError, TypeError, ValueError):
    sys.exit(3)
print(since.isoformat(), until.isoformat())
PY
}

# Run a read-only git command against a remote: protocol v2, no prompt, and
# at most 120 seconds when timeout exists.
remote_git() {
  local cmd=(git -c protocol.version=2 "$@")
  if command -v timeout > /dev/null 2>&1; then
    cmd=(timeout 120 "${cmd[@]}")
  fi
  GIT_TERMINAL_PROMPT=0 "${cmd[@]}"
}

# Fetch refs/notes/ai from origin. A failed fetch is not an error;
# cognitive-debt then reports that it found no git-ai notes.
fetch_notes() {
  if remote_git fetch --quiet --no-tags origin "+$git_ai_ref:$git_ai_ref" > /dev/null 2>&1; then
    echo "Fetched $git_ai_ref from origin."
  else
    echo "No git-ai notes fetched: origin has no $git_ai_ref, or it could not be read."
  fi
}

# Print the Entire checkpoint IDs that Entire-Checkpoint trailers in the
# range name: valid IDs only, each once.
entire_ids() {
  local id seen=" "
  local legacy_re='^[0123456789abcdef]{12}$'
  local ulid_re='^[01234567][0123456789ABCDEFGHJKMNPQRSTVWXYZ]{25}$'
  while IFS= read -r id; do
    if ! [[ "$id" =~ $legacy_re || "$id" =~ $ulid_re ]]; then
      continue
    fi
    case "$seen" in
      *" $id "*) continue ;;
    esac
    seen="$seen$id "
    echo "$id"
  done < <(git log --max-count="$max_commits" \
    --format='%(trailers:key=Entire-Checkpoint,valueonly)' "$range" -- 2>/dev/null)
}

# Print a refspec for each refs/entire/checkpoints/<shard>/<id> ref in the
# ls-remote listing $2 whose ID is one of the IDs in $1 and whose shard is
# the last two characters of the ID, in any case.
entire_refspecs() {
  awk -v prefix="$entire_prefix" '
    NR == FNR { if ($0 != "") want[$0] = 1; next }
    {
      ref = $2
      if (index(ref, prefix) != 1) next
      n = split(substr(ref, length(prefix) + 1), part, "/")
      if (n != 2 || length(part[1]) != 2 || !(part[2] in want)) next
      if (tolower(part[1]) != tolower(substr(part[2], length(part[2]) - 1))) next
      print "+" ref ":" ref
    }
  ' <(printf '%s\n' "$1") <(printf '%s\n' "$2")
}

# Fetch the Entire checkpoints in $1 from origin: the exact
# refs/entire/checkpoints/<shard>/<id> refs it has for them, and its legacy
# entire/checkpoints/v1 branch when some ID has no such ref. Read-only, never
# shallow, and never fatal.
fetch_entire() {
  local ids="$1" listing specs="" count matched=0 refs=()
  count="$(printf '%s\n' "$ids" | grep -c .)" || count=0
  if ! listing="$(remote_git ls-remote origin "${entire_prefix}*" "$entire_v1" 2>/dev/null)"; then
    echo "No Entire checkpoints fetched: origin could not be read."
    return 0
  fi
  specs="$(entire_refspecs "$ids" "$listing")"
  if [ -n "$specs" ]; then
    while IFS= read -r spec; do
      refs+=("$spec")
    done <<< "$specs"
    matched="$(printf '%s\n' "$specs" | awk -F/ '{ print $NF }' | sort -u | grep -c .)" || matched=0
    if remote_git fetch --quiet --no-tags origin "${refs[@]}" > /dev/null 2>&1; then
      echo "Fetched the Entire checkpoint refs for $matched of $count checkpoints named in the window from origin."
    else
      echo "No Entire checkpoint refs fetched: origin could not be read."
    fi
  fi
  if [ "$matched" -lt "$count" ]; then
    if ! printf '%s\n' "$listing" | awk -v ref="$entire_v1" '$2 == ref { found = 1 } END { exit !found }'; then
      if [ "$matched" -eq 0 ]; then
        echo "No Entire checkpoints fetched: origin has none of the $count named in the window."
      fi
    elif remote_git fetch --quiet --no-tags origin "+$entire_v1:$entire_v1_fetched" > /dev/null 2>&1; then
      echo "Fetched the legacy Entire branch $entire_v1 from origin into $entire_v1_fetched."
    else
      echo "Legacy Entire branch not fetched: origin could not be read."
    fi
  fi
}

# Run cognitive-debt once for the window, writing the text, JSON and badge
# reports from that one run, adding --commits $1 and --agent-trace-records $2
# when they are not empty. One run keeps the three reports in agreement and
# makes each GitHub review lookup once.
run_cognitive_debt() {
  local cmd=(agent-strace --trace-dir "$trace_dir" cognitive-debt --since "$since" --until "$until"
    --by repository --format text --output "$debt_text"
    --json-output "$debt_json" --badge-output "$debt_badge")
  if [ -n "$1" ]; then
    cmd+=(--commits "$1")
  fi
  if [ -n "$2" ]; then
    cmd+=(--agent-trace-records "$2")
  fi
  # The token goes through the environment, never the command line.
  if [ -n "${GITHUB_TOKEN:-}" ]; then
    AGENT_STRACE_GITHUB_TOKEN="$GITHUB_TOKEN" "${cmd[@]}" > /dev/null
  else
    "${cmd[@]}" > /dev/null
  fi
}

# Run cognitive-debt with the sources in debt_commits and debt_records that
# can be read. cognitive-debt exits 1 when either cannot be read, so retry
# without one, then without both, and name the source left out only once a
# retry works.
cognitive_debt() {
  if run_cognitive_debt "$debt_commits" "$debt_records"; then
    return 0
  fi
  if [ -z "$debt_commits$debt_records" ]; then
    return 1
  fi
  if [ -n "$debt_commits" ] && [ -n "$debt_records" ]; then
    if run_cognitive_debt "$debt_commits" ""; then
      debt_records=""
      echo "::notice::Cognitive debt leaves out review-agent-trace-records, which could not be read."
      return 0
    fi
    if run_cognitive_debt "" "$debt_records"; then
      debt_commits=""
      echo "::notice::Cognitive debt leaves out the git-ai notes for the window's commits, which could not be read."
      return 0
    fi
  fi
  if run_cognitive_debt "" ""; then
    local left_out="the git-ai notes for the window's commits and review-agent-trace-records"
    if [ -z "$debt_records" ]; then
      left_out="the git-ai notes for the window's commits"
    elif [ -z "$debt_commits" ]; then
      left_out="review-agent-trace-records"
    fi
    debt_commits=""
    debt_records=""
    echo "::notice::Cognitive debt leaves out $left_out, which could not be read."
    return 0
  fi
  return 1
}

# Print the top-level status of the cognitive debt JSON $1, or nothing.
debt_status() {
  # -I: the working directory is the checkout. Only the standard library is used.
  python3 -I -c '
import json, sys
try:
    status = json.load(open(sys.argv[1], encoding="utf-8")).get("status")
except Exception:
    status = ""
if isinstance(status, str) and status.replace("_", "").isalnum():
    print(status)
' "$1"
}

# Append the text report in $1 to the job summary in a code fence longer
# than any run of backticks in the report, so the report cannot end it.
write_summary() {
  local longest fence='```'
  [ -n "$summary_file" ] || return 0
  longest="$(awk '{
      line = $0
      while (match(line, /`+/)) {
        if (RLENGTH > longest) longest = RLENGTH
        line = substr(line, RSTART + RLENGTH)
      }
    } END { print longest + 0 }' "$1")"
  while [ "${#fence}" -le "$longest" ]; do
    fence="$fence\`"
  done
  {
    echo "## Cognitive debt: team view"
    echo
    echo "Window: $since to $until. Commits on the checked-out branch: $commit_count."
    echo
    echo "$fence"
    printf '%s\n' "$(cat "$1")"
    echo "$fence"
  } >> "$summary_file"
}

check_fetch_mode
case "${GITHUB_EVENT_NAME:-}" in
  pull_request | pull_request_target | merge_group)
    echo "::warning::cognitive-debt-team reads the reviews of merged pull requests, so on ${GITHUB_EVENT_NAME} it cannot see this pull request's review. Run it on schedule or workflow_dispatch."
    ;;
esac

if ! git rev-parse --is-inside-work-tree > /dev/null 2>&1; then
  echo "::error::cognitive-debt-team needs the repository: run actions/checkout with fetch-depth: 0 first."
  exit 2
fi
if ! git rev-parse -q --verify HEAD > /dev/null 2>&1; then
  echo "::error::cognitive-debt-team found no commit checked out."
  exit 2
fi
if [ "$(git rev-parse --is-shallow-repository)" = "true" ]; then
  echo "::error::cognitive-debt-team needs the full history, and this clone is shallow. Set fetch-depth: 0 on actions/checkout."
  exit 2
fi

status=0
bounds="$(window_bounds)" || status=$?
if [ "$status" -eq 3 ]; then
  echo "::error::cognitive-debt-window must be a duration such as 30d, or an ISO date before now."
  exit 2
elif [ "$status" -ne 0 ]; then
  echo "::error::cognitive-debt-window could not be read: python3 could not run agent_trace."
  exit 2
fi
since="${bounds% *}"
until="${bounds#* }"

# The window's commits: those after the newest first-parent commit made
# before the window starts, so commits merged in the window count too.
base="$(git rev-list -1 --first-parent --before="$since" HEAD --)"
if [ -n "$base" ]; then
  range="$base..HEAD"
else
  range="HEAD"
fi
commit_count="$(git rev-list --count --max-count=$((max_commits + 1)) "$range" --)"
if [ "$commit_count" -gt "$max_commits" ]; then
  commit_count="more than $max_commits"
fi
echo "Window: $since to $until; commits $range ($commit_count)."

mkdir -p "$dir"
rm -f "$debt_json" "$debt_badge" "$debt_text"
emit artifacts-dir "$dir"

if [ "$commit_count" = "0" ]; then
  echo "No commits on the checked-out branch in the window; nothing to fetch or import."
elif [ "$commit_count" = "more than $max_commits" ]; then
  echo "::notice::The window has more than $max_commits commits on this branch, so Entire checkpoints are not fetched or imported, and git-ai notes are read from $max_commits commits only. Shorten cognitive-debt-window."
  if [ "$fetch_mode" != "false" ]; then
    fetch_notes
  fi
else
  if [ "$fetch_mode" != "false" ]; then
    fetch_notes
  fi
  ids="$(entire_ids)"
  if [ -z "$ids" ]; then
    echo "No Entire-Checkpoint trailers in the window's commits; nothing to import."
  else
    if [ "$fetch_mode" != "false" ]; then
      fetch_entire "$ids"
    fi
    import_status=0
    agent-strace --trace-dir "$trace_dir" import --entire --commits "$range" || import_status=$?
    if [ "$import_status" -ne 0 ]; then
      echo "::notice::Not every Entire checkpoint named in the window was imported; the report counts the sessions that were."
    fi
  fi
fi

debt_commits="$range"
debt_records="${REVIEW_AGENT_TRACE_RECORDS:-}"
if ! cognitive_debt; then
  rm -f "$debt_json" "$debt_badge" "$debt_text"
  echo "::error::The team cognitive debt report was not generated."
  exit 1
fi
emit cognitive-debt-json-path "$debt_json"
emit cognitive-debt-status "$(debt_status "$debt_json")"
emit cognitive-debt-badge-path "$debt_badge"
write_summary "$debt_text"
