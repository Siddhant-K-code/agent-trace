#!/usr/bin/env bash
# PR evidence steps for action.yml.
#
#   pr-evidence.sh prepare  writes the evidence packet and cognitive debt files
#   pr-evidence.sh check    writes review.json and review.md, posts one PR
#                           comment, and exits with the check result
#
# Inputs come from environment variables only. Values are passed to
# agent-strace as single arguments and are never evaluated by the shell.
#
#   AGENT_TRACE_DIR          trace directory (default .agent-traces)
#   PR_EVIDENCE_DIR          output directory (default $RUNNER_TEMP/agent-trace-pr-evidence)
#   REVIEW_FAIL_ON           --fail-on value, empty uses config
#   REVIEW_MIN_CONFIDENCE    --min-confidence value, empty uses config
#   REVIEW_COMMITS           --commits range for the check, the session link
#                            and cognitive debt; refs/notes/ai is fetched for
#                            its git-ai notes
#   REVIEW_OTEL_LOGS         --otel-logs Claude Code OTel export (check)
#   REVIEW_AGENT_TRACE_RECORDS
#                            --agent-trace-records file for the check and
#                            cognitive debt
#   REVIEW_NOTE              true (default) to fetch refs/notes/agent-strace and
#                            read the review note when no session is found (check)
#   REVIEW_DISCLOSURE        --disclosure off, report, or check, empty uses config (check)
#   COGNITIVE_DEBT_MODE      false, report, check, or auto (default): auto is false
#                            on pull_request and pull_request_target, else report
#   ARTIFACT_URL             https URL of the uploaded evidence artifact (check)
#   REVIEW_POST_COMMENT      true to post or update the PR comment (check)
#   PR_COMMENT_FAILURE       warning to report a failed post as a warning and
#                            keep the check result; error (default) fails (check)
#   PR_HEAD_REPOSITORY       head repository of the pull request
#   PR_BASE_REPOSITORY       repository running the workflow

set -uo pipefail

mode="${1:-}"
trace_dir="${AGENT_TRACE_DIR:-.agent-traces}"
base_tmp="${RUNNER_TEMP:-${TMPDIR:-/tmp}}"
dir="${PR_EVIDENCE_DIR:-$base_tmp/agent-trace-pr-evidence}"
output_file="${GITHUB_OUTPUT:-/dev/null}"
cognitive_mode="${COGNITIVE_DEBT_MODE:-auto}"
note_mode="${REVIEW_NOTE:-true}"
notes_ref="refs/notes/agent-strace"
git_ai_ref="refs/notes/ai"

packet="$dir/evidence-packet.html"
debt_json="$dir/cognitive-debt.json"
debt_badge="$dir/cognitive-debt-badge.json"
review_json="$dir/review.json"
review_md="$dir/review.md"

emit() {
  case "$2" in
    *$'\n'* | *$'\r'*)
      echo "::warning::Output $1 has a line break and was not set."
      return
      ;;
  esac
  printf '%s=%s\n' "$1" "$2" >> "$output_file"
}

has_sessions() {
  find "$trace_dir" -mindepth 2 -name meta.json -print -quit 2>/dev/null | grep -q .
}

# cognitive-debt reads GitHub reviews of merged pull requests only, so before
# merge it cannot see the review. auto turns it off on a pull request event.
check_cognitive_mode() {
  case "$cognitive_mode" in
    false | report | check) ;;
    auto)
      case "${GITHUB_EVENT_NAME:-}" in
        pull_request | pull_request_target)
          cognitive_mode=false
          echo "Cognitive debt is off on ${GITHUB_EVENT_NAME}: it does not read open pull requests, so it cannot see this review. Run it on the default branch after merge or on a schedule."
          ;;
        *) cognitive_mode=report ;;
      esac
      ;;
    *)
      echo "::error::cognitive-debt must be false, report, check, or auto."
      exit 2
      ;;
  esac
}

# Print the first linked session ID from review JSON on stdin, if it is safe.
first_session() {
  python3 -c '
import json, re, sys
try:
    sid = json.load(sys.stdin)["sessions"][0]["session_id"]
except Exception:
    sys.exit(0)
if isinstance(sid, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,128}", sid):
    print(sid)
'
}

# Print the ID of the session review links, with the review-commits range
# the check uses, or nothing when no session is linked.
linked_session() {
  local review_args=(--format json --fail-on none)
  if [ -n "${REVIEW_COMMITS:-}" ]; then
    review_args+=(--commits "$REVIEW_COMMITS")
  fi
  agent-strace --trace-dir "$trace_dir" review "${review_args[@]}" 2>/dev/null | first_session
}

# Print "status result" from the cognitive debt block of review JSON.
cognitive_fields() {
  python3 -c '
import json, sys
try:
    block = json.load(open(sys.argv[1], encoding="utf-8"))["artifacts"]["cognitive_debt"]
except Exception:
    block = {}
status = block.get("status") if isinstance(block.get("status"), str) else ""
result = block.get("result") if block.get("result") in ("pass", "fail", "unavailable") else "unavailable"
print(status or "-", result)
' "$1"
}

# Succeed when the external evidence block of review JSON shows agent
# involvement. external_evidence.py sets shows_agent: a present, unpushed, or
# inconclusive signal counts unless it only reports an unreadable or empty
# commit range or a file that could not be read.
external_shows_agent() {
  python3 -c '
import json, sys
try:
    shows = json.load(open(sys.argv[1], encoding="utf-8"))["external"]["shows_agent"]
except Exception:
    shows = False
sys.exit(0 if shows is True else 1)
' "$1"
}

# Succeed when the disclosure check in review JSON fails. An agent
# Signed-off-by fails it with no session and no external signal.
disclosure_fails() {
  python3 -c '
import json, sys
try:
    fails = json.load(open(sys.argv[1], encoding="utf-8"))["disclosure"]["fails_check"]
except Exception:
    fails = False
sys.exit(0 if fails is True else 1)
' "$1"
}

# Print the evidence field of review JSON: linked, weak, or none.
review_evidence() {
  python3 -c '
import json, sys
try:
    value = json.load(open(sys.argv[1], encoding="utf-8"))["evidence"]
except Exception:
    value = ""
print(value if value in ("linked", "weak", "none") else "")
' "$1"
}

# Succeed when review JSON was built from a review note.
note_used() {
  python3 -c '
import json, sys
try:
    state = json.load(open(sys.argv[1], encoding="utf-8"))["note"]["state"]
except Exception:
    state = None
sys.exit(0 if state == "used" else 1)
' "$1"
}

check_note_mode() {
  case "$note_mode" in
    true | false) ;;
    *)
      echo "::error::review-note must be true or false."
      exit 2
      ;;
  esac
}

# Fetch a notes ref ($1, described as $2) from the repository the pull
# request head came from: the fork for a fork pull request, else origin. A
# failed fetch is not an error; the reader then reports that it found none.
fetch_notes() {
  local ref="$1" what="$2" source head_repo server
  head_repo="${PR_HEAD_REPOSITORY:-}"
  source=origin
  if [ -n "$head_repo" ] && [ "$head_repo" != "${PR_BASE_REPOSITORY:-}" ]; then
    server="${GITHUB_SERVER_URL:-https://github.com}"
    if ! [[ "$head_repo" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || [[ "/$head_repo/" == */./* || "/$head_repo/" == */../* ]] \
      || ! [[ "$server" =~ ^https://[A-Za-z0-9.:-]+$ ]]; then
      echo "::warning::Not fetching the $what: the head repository name is not valid."
      return 0
    fi
    source="$server/$head_repo.git"
  fi
  local fetch=(git -c protocol.version=2 fetch --quiet --no-tags "$source" "+$ref:$ref")
  if command -v timeout > /dev/null 2>&1; then
    fetch=(timeout 120 "${fetch[@]}")
  fi
  if GIT_TERMINAL_PROMPT=0 "${fetch[@]}" > /dev/null 2>&1; then
    echo "Fetched $ref from $source."
  else
    echo "No $what fetched: $source has no $ref, or it could not be read."
  fi
}

fetch_note() {
  fetch_notes "$notes_ref" "review note"
}

# Run cognitive-debt for the session in format $1 to file $2, adding
# --commits $3 and --agent-trace-records $4 when they are not empty.
run_cognitive_debt() {
  local cmd=(agent-strace --trace-dir "$trace_dir" cognitive-debt --session "$sid" --format "$1" --output "$2")
  if [ -n "$3" ]; then
    cmd+=(--commits "$3")
  fi
  if [ -n "$4" ]; then
    cmd+=(--agent-trace-records "$4")
  fi
  "${cmd[@]}" > /dev/null
}

# Run cognitive-debt for the session, in format $1 to file $2, with the
# sources in debt_commits and debt_records that can be read. cognitive-debt
# exits 1 when either cannot be read, so retry without one, then without
# both, and name the input left out only once a retry works. A source left
# out is cleared, so the badge run uses the same sources as the JSON run.
cognitive_debt() {
  local format="$1" output="$2"
  if run_cognitive_debt "$format" "$output" "$debt_commits" "$debt_records"; then
    return 0
  fi
  if [ -z "$debt_commits$debt_records" ]; then
    return 1
  fi
  if [ -n "$debt_commits" ] && [ -n "$debt_records" ]; then
    if run_cognitive_debt "$format" "$output" "$debt_commits" ""; then
      debt_records=""
      echo "::notice::Cognitive debt leaves out review-agent-trace-records, which could not be read."
      return 0
    fi
    if run_cognitive_debt "$format" "$output" "" "$debt_records"; then
      debt_commits=""
      echo "::notice::Cognitive debt leaves out the git-ai notes for review-commits, which could not be read."
      return 0
    fi
  fi
  if run_cognitive_debt "$format" "$output" "" ""; then
    local left_out="the git-ai notes for review-commits and review-agent-trace-records"
    if [ -z "$debt_records" ]; then
      left_out="the git-ai notes for review-commits"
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

prepare() {
  check_cognitive_mode
  mkdir -p "$dir" || exit 2
  rm -f "$packet" "$debt_json" "$debt_badge" "$review_json" "$review_md"
  emit artifacts-dir "$dir"
  if [ -n "${REVIEW_COMMITS:-}" ]; then
    fetch_notes "$git_ai_ref" "git-ai notes"
  fi

  if ! has_sessions; then
    echo "::notice::No agent-trace sessions found; no evidence packet or cognitive debt report."
    emit session-id ""
    return 0
  fi

  sid="$(linked_session)"
  emit session-id "$sid"
  if [ -z "$sid" ]; then
    echo "::notice::No linked session; no evidence packet or cognitive debt report."
    return 0
  fi

  if agent-strace --trace-dir "$trace_dir" share "$sid" --output "$packet" > /dev/null && [ -s "$packet" ]; then
    emit evidence-packet-path "$packet"
  else
    rm -f "$packet"
    echo "::notice::Evidence packet was not generated."
  fi

  if [ "$cognitive_mode" != "false" ]; then
    debt_commits="${REVIEW_COMMITS:-}"
    debt_records="${REVIEW_AGENT_TRACE_RECORDS:-}"
    if cognitive_debt json "$debt_json"; then
      emit cognitive-debt-json-path "$debt_json"
    else
      rm -f "$debt_json"
      echo "::notice::Cognitive debt report was not generated."
    fi
    if cognitive_debt badge "$debt_badge"; then
      emit cognitive-debt-badge-path "$debt_badge"
    else
      rm -f "$debt_badge"
    fi
  fi
  return 0
}

check() {
  check_cognitive_mode
  check_note_mode
  mkdir -p "$dir" || exit 2

  args=()
  if [ -n "${REVIEW_FAIL_ON:-}" ]; then
    args+=(--fail-on "$REVIEW_FAIL_ON")
  fi
  if [ -n "${REVIEW_MIN_CONFIDENCE:-}" ]; then
    args+=(--min-confidence "$REVIEW_MIN_CONFIDENCE")
  fi
  if [ -n "${REVIEW_COMMITS:-}" ]; then
    if ! git rev-parse -q --verify "$git_ai_ref" > /dev/null 2>&1; then
      fetch_notes "$git_ai_ref" "git-ai notes"
    fi
    args+=(--commits "$REVIEW_COMMITS")
  fi
  if [ -n "${REVIEW_OTEL_LOGS:-}" ]; then
    args+=(--otel-logs "$REVIEW_OTEL_LOGS")
  fi
  if [ -n "${REVIEW_AGENT_TRACE_RECORDS:-}" ]; then
    args+=(--agent-trace-records "$REVIEW_AGENT_TRACE_RECORDS")
  fi
  # Sessions that wrote none of the PR's files are not linked, so a trace
  # directory with sessions can still need the note.
  if [ "$note_mode" = "true" ] && { ! has_sessions || [ -z "$(linked_session)" ]; }; then
    fetch_note
    args+=(--from-note)
  fi
  if [ -n "${REVIEW_DISCLOSURE:-}" ]; then
    args+=(--disclosure "$REVIEW_DISCLOSURE")
  fi
  args+=(--evidence-packet "$packet")
  if [ "$cognitive_mode" != "false" ]; then
    args+=(--cognitive-debt "$debt_json" --cognitive-debt-mode "$cognitive_mode")
  fi
  url="${ARTIFACT_URL:-}"
  case "$url" in
    https://*) args+=(--artifact-url "$url") ;;
    "") ;;
    *) echo "::warning::Ignoring an artifact URL that is not https." ;;
  esac

  status=0
  agent-strace --trace-dir "$trace_dir" review --format json "${args[@]}" > "$review_json" || status=$?
  agent-strace --trace-dir "$trace_dir" review --format markdown "${args[@]}" > "$review_md" || true

  case "$status" in
    0) result=pass ;;
    1) result=fail ;;
    *) result=error ;;
  esac
  emit review-result "$result"
  emit evidence "$(review_evidence "$review_json")"
  emit artifacts-dir "$dir"
  if [ -s "$review_json" ]; then
    emit review-json-path "$review_json"
  fi
  if [ -s "$review_md" ]; then
    emit review-markdown-path "$review_md"
    if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
      cat "$review_md" >> "$GITHUB_STEP_SUMMARY"
    fi
  fi
  if [ "$cognitive_mode" != "false" ]; then
    read -r debt_status debt_result < <(cognitive_fields "$review_json")
    [ "$debt_status" = "-" ] && debt_status=""
    emit cognitive-debt-status "$debt_status"
    emit cognitive-debt-result "$debt_result"
  fi

  if [ "${REVIEW_POST_COMMENT:-false}" = "true" ]; then
    head_repo="${PR_HEAD_REPOSITORY:-}"
    if [ -n "$head_repo" ] && [ "$head_repo" != "${PR_BASE_REPOSITORY:-}" ]; then
      echo "::notice::Skipping PR comment for a fork because pull_request tokens are read-only."
    elif ! has_sessions && ! note_used "$review_json" && ! external_shows_agent "$review_json" \
      && ! disclosure_fails "$review_json"; then
      echo "::notice::No agent-trace sessions found and no external signal shows agent involvement; skipping PR comment."
    elif [ "$status" -le 1 ]; then
      if ! has_sessions && note_used "$review_json"; then
        echo "::notice::No agent-trace sessions found; posting the PR comment from the review note the author published."
      elif ! has_sessions && external_shows_agent "$review_json"; then
        echo "::notice::No agent-trace sessions found; posting the PR comment because external evidence shows agent involvement."
      elif ! has_sessions; then
        echo "::notice::No agent-trace sessions found; posting the PR comment because the disclosure check failed."
      fi
      post_status=0
      post_out="$(agent-strace --trace-dir "$trace_dir" pr-comment --review "${args[@]}")" || post_status=$?
      if [ -n "$post_out" ]; then
        printf '%s\n' "$post_out"
      fi
      # pr-comment exits 1 both when posting fails and when it posts a failing
      # review, so its success line tells the two apart.
      if [ "$post_status" -ne 0 ] \
        && ! printf '%s\n' "$post_out" | grep -qE '^(Created|Updated) agent-trace comment on '; then
        if [ "${PR_COMMENT_FAILURE:-error}" = "warning" ]; then
          echo "::warning::The PR comment was not posted. Give the job pull-requests: write, or set post-pr-comment to false."
        else
          echo "::error::The PR comment was not posted."
          status=$post_status
        fi
      fi
    fi
  fi

  if [ "$status" -eq 0 ]; then
    emit passed true
  else
    emit passed false
  fi
  exit "$status"
}

case "$mode" in
  prepare) prepare ;;
  check) check ;;
  *)
    echo "usage: pr-evidence.sh prepare|check" >&2
    exit 2
    ;;
esac
