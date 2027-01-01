#!/usr/bin/env bash
# PR evidence steps for action.yml.
#
#   pr-evidence.sh prepare  writes the evidence packet and cognitive debt files
#   pr-evidence.sh check    writes review.json, review.md, a JUnit report and a
#                           change record, posts one PR comment, optionally
#                           publishes review.md to the PR's Artifacts tab and
#                           writes the predicate for the change record
#                           attestation, and exits with the check result
#   pr-evidence.sh bundle   copies the attestation bundle next to the change
#                           record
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
#                            its git-ai notes, and the Entire checkpoints its
#                            trailers name. Empty in a merge_group run means
#                            the event's base_sha..head_sha when both commits
#                            are in the clone
#   REVIEW_FETCH_AGENT_REFS  auto (default), true, or false: false fetches neither
#                            refs/notes/ai nor Entire checkpoints
#   REVIEW_OTEL_LOGS         --otel-logs Claude Code OTel export (check)
#   REVIEW_AGENT_TRACE_RECORDS
#                            --agent-trace-records file for the check and
#                            cognitive debt
#   REVIEW_NOTE              true (default) to fetch refs/notes/agent-strace and
#                            read the review note when no session is found (check)
#   REVIEW_DISCLOSURE        --disclosure off, report, or check, empty uses config (check)
#   REVIEW_STRICT_LINKS      true to pass --strict-links, so a session linked by
#                            time, another branch, or an unknown repository is
#                            refused; false (default)
#   REVIEW_CI_CHECKS         true to pass --ci-checks, so the check reads the
#                            check runs and statuses on the head commit; false
#                            (default) (check). The step reads CI once: its
#                            runs share it through AGENT_STRACE_CI_CHECKS_CACHE
#   REVIEW_COVERAGE          --coverage report from the test run (check)
#   REVIEW_APPROVALS         true to pass --approvals with --change-record, so
#                            the record holds the pull request's GitHub
#                            approvals; false (default) (check)
#   COGNITIVE_DEBT_MODE      false, report, check, or auto (default): auto is false
#                            on pull_request, pull_request_target and
#                            merge_group, else report
#   ARTIFACT_URL             https URL of the uploaded evidence artifact (check)
#   REVIEW_POST_COMMENT      true to post or update the PR comment (check)
#   PR_COMMENT_FAILURE       warning to report a failed post as a warning and
#                            keep the check result; error (default) fails (check)
#   PUBLISH_PR_ARTIFACT      true to pass --pr-artifact to the Markdown review,
#                            which publishes it and the session's evidence
#                            packet to the pull request's Artifacts tab tied
#                            to the head commit; false (default). An artifact
#                            that is not published is a warning and never
#                            changes the result (check)
#   REVIEW_ATTEST            true to write change-record.predicate.json, the
#                            predicate the Action's actions/attest step signs
#                            with change-record.json as the subject; false
#                            (default). Forks are skipped (check)
#   ATTEST_BUNDLE            path of the Sigstore bundle actions/attest wrote
#                            (bundle)
#   PR_HEAD_REPOSITORY       head repository of the pull request
#   PR_BASE_REPOSITORY       repository running the workflow
#
# Every python3 call runs with -I. The working directory is the repository
# checkout, and without -I Python imports a json.py or re.py from it in place
# of the standard library's.

set -uo pipefail

mode="${1:-}"
trace_dir="${AGENT_TRACE_DIR:-.agent-traces}"
base_tmp="${RUNNER_TEMP:-${TMPDIR:-/tmp}}"
dir="${PR_EVIDENCE_DIR:-$base_tmp/agent-trace-pr-evidence}"
output_file="${GITHUB_OUTPUT:-/dev/null}"
cognitive_mode="${COGNITIVE_DEBT_MODE:-auto}"
note_mode="${REVIEW_NOTE:-true}"
strict_mode="${REVIEW_STRICT_LINKS:-false}"
ci_mode="${REVIEW_CI_CHECKS:-false}"
approvals_mode="${REVIEW_APPROVALS:-false}"
artifact_mode="${PUBLISH_PR_ARTIFACT:-false}"
attest_mode="${REVIEW_ATTEST:-false}"
fetch_mode="${REVIEW_FETCH_AGENT_REFS:-auto}"
notes_ref="refs/notes/agent-strace"
git_ai_ref="refs/notes/ai"
entire_prefix="refs/entire/checkpoints/"
entire_v1="refs/heads/entire/checkpoints/v1"
entire_v1_fetched="refs/remotes/agent-strace-pr/entire/checkpoints/v1"
entire_max=50
# review --entire refuses a range longer than this.
entire_max_commits=500
entire_list=""
# review-commits without surrounding whitespace, as review reads it.
entire_range=""
fetch_from=""

packet="$dir/evidence-packet.html"
debt_json="$dir/cognitive-debt.json"
debt_badge="$dir/cognitive-debt-badge.json"
review_json="$dir/review.json"
review_md="$dir/review.md"
review_junit="$dir/review.junit.xml"
change_record="$dir/change-record.json"
attest_predicate="$dir/change-record.predicate.json"
attest_bundle="$dir/change-record.sigstore.json"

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
# merge it cannot see the review. auto turns it off on a pull request event
# and in a merge queue, where the pull request is not merged yet.
check_cognitive_mode() {
  case "$cognitive_mode" in
    false | report | check) ;;
    auto)
      case "${GITHUB_EVENT_NAME:-}" in
        pull_request | pull_request_target | merge_group)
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
  python3 -I -c '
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
# and link mode the check uses, or nothing when no session is linked.
linked_session() {
  local review_args=(--format json --fail-on none)
  if [ -n "${REVIEW_COMMITS:-}" ]; then
    review_args+=(--commits "$REVIEW_COMMITS")
  fi
  if [ "$strict_mode" = "true" ]; then
    review_args+=(--strict-links)
  fi
  agent-strace --trace-dir "$trace_dir" review "${review_args[@]}" 2>/dev/null | first_session
}

# Print "status result" from the cognitive debt block of review JSON.
cognitive_fields() {
  python3 -I -c '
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
  python3 -I -c '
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
  python3 -I -c '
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
  python3 -I -c '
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
  python3 -I -c '
import json, sys
try:
    state = json.load(open(sys.argv[1], encoding="utf-8"))["note"]["state"]
except Exception:
    state = None
sys.exit(0 if state == "used" else 1)
' "$1"
}

# Succeed when review JSON was built from Entire checkpoints.
entire_used() {
  python3 -I -c '
import json, sys
try:
    sessions = json.load(open(sys.argv[1], encoding="utf-8"))["sessions"]
    used = any(item.get("link") == "entire_checkpoint" for item in sessions)
except Exception:
    used = False
sys.exit(0 if used else 1)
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

check_strict_mode() {
  case "$strict_mode" in
    true | false) ;;
    *)
      echo "::error::review-strict-links must be true or false."
      exit 2
      ;;
  esac
}

check_ci_mode() {
  case "$ci_mode" in
    true | false) ;;
    *)
      echo "::error::review-ci-checks must be true or false."
      exit 2
      ;;
  esac
}

check_approvals_mode() {
  case "$approvals_mode" in
    true | false) ;;
    *)
      echo "::error::review-approvals must be true or false."
      exit 2
      ;;
  esac
}

check_artifact_mode() {
  case "$artifact_mode" in
    true | false) ;;
    *)
      echo "::error::publish-pr-artifact must be true or false."
      exit 2
      ;;
  esac
}

check_attest_mode() {
  case "$attest_mode" in
    true | false) ;;
    *)
      echo "::error::review-attest must be true or false."
      exit 2
      ;;
  esac
}

# Succeed when this run can sign the change record. A pull request from a
# fork gets a notice instead, on every event: a pull_request run cannot
# request an OIDC token, and a pull_request_target run that checked out the
# fork's code would run that code before the record is signed, under this
# repository's identity. A pull request whose head repository is unknown, as
# after its fork was deleted, is treated as a fork.
attest_wanted() {
  local head_repo="${PR_HEAD_REPOSITORY:-}"
  [ "$attest_mode" = "true" ] || return 1
  if [ -n "$head_repo" ] && [ "$head_repo" != "${PR_BASE_REPOSITORY:-}" ]; then
    echo "::notice::Skipping the change record attestation for a pull request from a fork."
    return 1
  fi
  if [ -z "$head_repo" ]; then
    case "${GITHUB_EVENT_NAME:-}" in
      pull_request | pull_request_target | pull_request_review | pull_request_review_comment)
        echo "::notice::Skipping the change record attestation because the pull request's head repository is unknown, as after its fork was deleted."
        return 1
        ;;
    esac
  fi
  return 0
}

# Write the attestation predicate for change record $1 to $2: the record's
# schema and digest, what it covers, and the gate's result, threshold,
# failing finding names and whether the cognitive debt or disclosure check
# failed it. Each value is checked against its known form, so a record that
# holds anything else gets no predicate. The subject digest
# binds the whole file, so the predicate repeats no session, operator, path
# or finding text: on a public repository the attestation is public.
write_attest_predicate() {
  python3 -I -c '
import json, re, sys
try:
    with open(sys.argv[1], encoding="utf-8") as handle:
        record = json.load(handle)
    if record["schema"] != "agent-strace-change-record/v1":
        raise ValueError("schema")
    digest = record["integrity"]["record_sha256"]
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError("digest")
    change = record.get("change") or {}
    gate = record.get("gate") or {}
    tool = record.get("generated_by") or {}
    threshold = gate.get("threshold") or {}
    if not all(isinstance(part, dict) for part in (change, gate, tool, threshold)):
        raise ValueError("section")
    name = re.compile(r"[a-z_]{1,32}")
    forms = {
        "forge": r"[a-z_-]{1,32}",
        "ci": r"[a-z_-]{1,32}",
        "repository": r"[A-Za-z0-9._-]{1,100}(?:/[A-Za-z0-9._-]{1,100}){1,5}",
        "id": r"[0-9]{1,20}",
        "url": r"https://[!-~]{1,500}",
        "head_sha": r"[0-9a-f]{40}|[0-9a-f]{64}",
        "event": r"[a-z_]{1,64}",
        "pipeline_url": r"https://[!-~]{1,500}",
    }
    def form(value, pattern):
        if value is not None and not (isinstance(value, str) and re.fullmatch(pattern, value)):
            raise ValueError("form")
        return value
    covered = {key: form(change.get(key), pattern) for key, pattern in forms.items()}
    made_by = {
        "tool": form(tool.get("tool"), r"[a-z_-]{1,32}"),
        "version": form(tool.get("version"), r"[0-9A-Za-z.+-]{1,64}"),
    }
    def names(value):
        if not isinstance(value, list) or len(value) > 20 or not all(
            isinstance(item, str) and name.fullmatch(item) for item in value
        ):
            raise ValueError("names")
        return value
    def word(value):
        if value is not None and not (isinstance(value, str) and name.fullmatch(value)):
            raise ValueError("word")
        return value
    def fails(section):
        value = ((gate.get(section) or {}) if section == "disclosure"
                 else ((gate.get("artifacts") or {}).get("cognitive_debt") or {})).get("fails_check")
        if value is not None and not isinstance(value, bool):
            raise ValueError("fails_check")
        return value
    exit_code = gate.get("exit_code")
    if exit_code is not None and (isinstance(exit_code, bool) or not isinstance(exit_code, int)):
        raise ValueError("exit_code")
    checked = {
        "result": word(gate.get("result")),
        "review_result": word(gate.get("review_result")),
        "exit_code": exit_code,
        "failing": names(gate.get("failing")),
        "threshold": {
            "fail_on": names(threshold.get("fail_on")),
            "min_confidence": word(threshold.get("min_confidence")),
            "findings": names(threshold.get("findings")),
        },
        "cognitive_debt_fails": fails("cognitive_debt"),
        "disclosure_fails": fails("disclosure"),
    }
except Exception:
    sys.exit(1)
predicate = {
    "record": {"schema": record["schema"], "record_sha256": digest},
    "change": covered,
    "gate": checked,
    "generated_by": made_by,
}
with open(sys.argv[2], "w", encoding="utf-8") as handle:
    json.dump(predicate, handle, indent=2, sort_keys=True)
    handle.write("\n")
' "$1" "$2"
}

# Succeed when this run can publish the review to the pull request's
# Artifacts tab. A fork's pull_request token is read-only, and an event with
# no pull request names no head commit to tie the report to; both get a
# notice instead.
artifact_wanted() {
  local head_repo="${PR_HEAD_REPOSITORY:-}"
  [ "$artifact_mode" = "true" ] || return 1
  if [ -n "$head_repo" ] && [ "$head_repo" != "${PR_BASE_REPOSITORY:-}" ]; then
    echo "::notice::Skipping the PR artifact for a fork because pull_request tokens are read-only."
    return 1
  fi
  case "${GITHUB_EVENT_NAME:-}" in
    pull_request | pull_request_target | pull_request_review | pull_request_review_comment)
      return 0
      ;;
  esac
  echo "::notice::publish-pr-artifact is true, but a ${GITHUB_EVENT_NAME:-non-GitHub} run names no pull request head commit, so the review is not published to the Artifacts tab."
  return 1
}

# Print the URL at the end of the first line in file $1 that starts with $2,
# if it is an https URL.
artifact_url() {
  local line url
  line="$(grep -m 1 "^$2" "$1" 2>/dev/null)"
  url="${line##*: }"
  case "$url" in
    https://*) printf '%s' "$url" ;;
  esac
}

# Report what review --pr-artifact did, from the stderr it wrote to $1, with
# $2 the exit status of the review. Sets the pr-artifact-url and
# pr-artifact-packet-url outputs for what it published. An artifact that was
# not published is a warning or a notice and never changes the result.
report_artifact() {
  local url
  url="$(artifact_url "$1" 'review: published the evidence packet to the Artifacts tab')"
  if [ -n "$url" ]; then
    emit pr-artifact-packet-url "$url"
  fi
  if grep -q '^review: could not publish the evidence packet to the Artifacts tab' "$1" 2>/dev/null; then
    echo "::warning::The evidence packet was not published to the pull request's Artifacts tab."
  fi
  if grep -q '^review: published the review to the Artifacts tab' "$1" 2>/dev/null; then
    url="$(artifact_url "$1" 'review: published the review to the Artifacts tab')"
    if [ -n "$url" ]; then
      emit pr-artifact-url "$url"
    fi
    return 0
  fi
  if grep -q '^review: did not publish the review to the Artifacts tab' "$1" 2>/dev/null; then
    echo "::notice::The pull request's head moved on after this run started, so the review of the older commit was not published to the Artifacts tab. The run for the newer commit publishes its own."
  elif [ "$2" -gt 1 ]; then
    echo "::warning::The review ended in error, so it was not published to the pull request's Artifacts tab."
  else
    echo "::warning::The review was not published to the pull request's Artifacts tab. Pull request artifacts are in public preview: give the job pull-requests: write, or set publish-pr-artifact to false."
  fi
}

# In a merge_group run with review-commits empty, set REVIEW_COMMITS to the
# commits the merge group adds: base_sha..head_sha from the event payload,
# when both commits are in the clone. $1 is "notice" to report a range that
# cannot be read as a workflow notice.
merge_group_commits() {
  local range prefix=""
  [ -z "${REVIEW_COMMITS:-}" ] && [ "${GITHUB_EVENT_NAME:-}" = "merge_group" ] || return 0
  [ "${1:-}" = "notice" ] && prefix="::notice::"
  range="$(python3 -I -c '
import json, re, sys
try:
    group = json.load(open(sys.argv[1], encoding="utf-8"))["merge_group"]
    base, head = group["base_sha"], group["head_sha"]
except Exception:
    sys.exit(0)
sha = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
if isinstance(base, str) and isinstance(head, str) and sha.fullmatch(base) and sha.fullmatch(head):
    print(base + ".." + head)
' "${GITHUB_EVENT_PATH:-}" 2>/dev/null)"
  if [ -z "$range" ]; then
    echo "${prefix}review-commits is empty and the merge_group event names no base and head commit, so no commit range is read."
    return 0
  fi
  if ! git cat-file -e "${range%%..*}^{commit}" 2>/dev/null \
    || ! git cat-file -e "${range##*..}^{commit}" 2>/dev/null; then
    echo "${prefix}review-commits is empty and the merge group's commits are not in this clone, so no commit range is read. Check out with fetch-depth: 0."
    return 0
  fi
  REVIEW_COMMITS="$range"
  echo "review-commits is empty; reading the merge group's commits $range."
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

# Succeed when agent evidence refs are fetched for review-commits.
fetch_agent_refs() {
  [ "$fetch_mode" != "false" ] && [ -n "${REVIEW_COMMITS:-}" ]
}

# Set fetch_from to the repository the pull request head came from: the fork
# for a fork pull request, else origin. When the head repository name is not
# valid, warn that the $1 is not fetched, clear fetch_from, and fail.
fetch_source() {
  local head_repo server
  head_repo="${PR_HEAD_REPOSITORY:-}"
  fetch_from=origin
  if [ -n "$head_repo" ] && [ "$head_repo" != "${PR_BASE_REPOSITORY:-}" ]; then
    server="${GITHUB_SERVER_URL:-https://github.com}"
    if ! [[ "$head_repo" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || [[ "/$head_repo/" == */./* || "/$head_repo/" == */../* ]] \
      || ! [[ "$server" =~ ^https://[A-Za-z0-9.:-]+$ ]]; then
      echo "::warning::Not fetching the $1: the head repository name is not valid."
      fetch_from=""
      return 1
    fi
    fetch_from="$server/$head_repo.git"
  fi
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

# Fetch the exact refspecs $2... (the $1) from the repository the pull
# request head came from, without tags and never shallow. Fails when the
# source is not valid or the fetch fails; neither is an error for the job.
fetch_refs() {
  local what="$1"
  shift
  fetch_source "$what" || return 1
  remote_git fetch --quiet --no-tags "$fetch_from" "$@" > /dev/null 2>&1
}

# Fetch a notes ref ($1, described as $2). A failed fetch is not an error;
# the reader then reports that it found none.
fetch_notes() {
  local ref="$1" what="$2"
  if fetch_refs "$what" "+$ref:$ref"; then
    echo "Fetched $ref from $fetch_from."
  elif [ -n "$fetch_from" ]; then
    echo "No $what fetched: $fetch_from has no $ref, or it could not be read."
  fi
}

# Print the Entire checkpoint IDs that Entire-Checkpoint trailers in
# review-commits name: valid IDs only, each once, at most entire_max.
entire_ids() {
  local id seen=" " count=0
  local legacy_re='^[0123456789abcdef]{12}$'
  local ulid_re='^[01234567][0123456789ABCDEFGHJKMNPQRSTVWXYZ]{25}$'
  # A range git log reads as a revision, never as an option.
  case "$entire_range" in
    "" | -* | *[!A-Za-z0-9._/~^@{}+-]*) return 0 ;;
  esac
  [ "${#entire_range}" -le 256 ] || return 0
  while IFS= read -r id; do
    if ! [[ "$id" =~ $legacy_re || "$id" =~ $ulid_re ]]; then
      continue
    fi
    case "$seen" in
      *" $id "*) continue ;;
    esac
    seen="$seen$id "
    echo "$id"
    count=$((count + 1))
    if [ "$count" -ge "$entire_max" ]; then
      break
    fi
  done < <(git log --max-count=500 --format='%(trailers:key=Entire-Checkpoint,valueonly)' \
    "$entire_range" -- 2>/dev/null)
}

# Succeed when review-commits has at most entire_max_commits commits.
entire_range_fits() {
  local count
  count="$(git rev-list --count --max-count=$((entire_max_commits + 1)) "$entire_range" -- 2>/dev/null)" \
    || return 1
  [ "$count" -le "$entire_max_commits" ]
}

# Print the legacy Entire branches in this clone: the local one, then
# remote-tracking ones.
entire_v1_heads() {
  local ref
  if git rev-parse -q --verify "$entire_v1" > /dev/null 2>&1; then
    echo "$entire_v1"
  fi
  git for-each-ref --format='%(refname)' refs/remotes/ 2>/dev/null | while IFS= read -r ref; do
    case "$ref" in
      refs/remotes/*/entire/checkpoints/v1) echo "$ref" ;;
    esac
  done
}

# Succeed when checkpoint $1 can be read in this clone, as review --entire
# looks for it: its ref with the shard as written, lower or upper case, then
# its directory on a legacy branch.
entire_local() {
  local id="$1" shard spelling head
  shard="${id:$((${#id} - 2))}"
  for spelling in "$shard" "$(printf '%s' "$shard" | tr 'A-Z' 'a-z')" "$(printf '%s' "$shard" | tr 'a-z' 'A-Z')"; do
    if git cat-file -e "$entire_prefix$spelling/$id:metadata.json" 2>/dev/null; then
      return 0
    fi
  done
  while IFS= read -r head; do
    if [ -n "$head" ] && git cat-file -e "$head:${id:0:2}/${id:2}/metadata.json" 2>/dev/null; then
      return 0
    fi
  done <<< "$(entire_v1_heads)"
  return 1
}

# Succeed when any checkpoint in entire_list can be read in this clone.
entire_ready() {
  local id
  while IFS= read -r id; do
    if [ -n "$id" ] && entire_local "$id"; then
      return 0
    fi
  done <<< "$entire_list"
  return 1
}

# Fetch the Entire checkpoints in entire_list that this clone lacks from the
# repository the pull request head came from: the exact
# refs/entire/checkpoints/<shard>/<id> refs it has for them, else its legacy
# entire/checkpoints/v1 branch into entire_v1_fetched. Read-only, never
# shallow, and never fatal.
fetch_entire() {
  local id missing="" count=0 listing line ref rest shard rid want found=0 refs=()
  while IFS= read -r id; do
    if [ -n "$id" ] && ! entire_local "$id"; then
      missing="$missing $id"
      count=$((count + 1))
    fi
  done <<< "$entire_list"
  if [ "$count" -eq 0 ]; then
    echo "Entire checkpoints named in review-commits are already in this clone; not fetching them."
    return 0
  fi
  fetch_source "Entire checkpoints" || return 0
  if ! listing="$(remote_git ls-remote "$fetch_from" "${entire_prefix}*" "$entire_v1" 2>/dev/null)"; then
    echo "No Entire checkpoints fetched: $fetch_from could not be read."
    return 0
  fi
  while IFS= read -r line; do
    ref="${line#*$'\t'}"
    case "$ref" in
      "$entire_v1") found=1; continue ;;
      "$entire_prefix"*) ;;
      *) continue ;;
    esac
    rest="${ref#"$entire_prefix"}"
    shard="${rest%%/*}"
    rid="${rest#*/}"
    for want in $missing; do
      if [ "$rid" = "$want" ] && [ "${#shard}" -eq 2 ] \
        && [ "$(printf '%s' "$shard" | tr 'A-Z' 'a-z')" = "$(printf '%s' "${want:$((${#want} - 2))}" | tr 'A-Z' 'a-z')" ]; then
        refs+=("+$ref:$ref")
        break
      fi
    done
  done <<< "$listing"
  if [ "${#refs[@]}" -gt 0 ]; then
    if remote_git fetch --quiet --no-tags "$fetch_from" "${refs[@]}" > /dev/null 2>&1; then
      echo "Fetched ${#refs[@]} of $count Entire checkpoint refs named in review-commits from $fetch_from."
    else
      echo "No Entire checkpoints fetched: $fetch_from could not be read."
    fi
  elif [ "$found" -eq 1 ]; then
    if remote_git fetch --quiet --no-tags "$fetch_from" "+$entire_v1:$entire_v1_fetched" > /dev/null 2>&1; then
      echo "Fetched the legacy Entire branch $entire_v1 from $fetch_from into $entire_v1_fetched."
    else
      echo "No Entire checkpoints fetched: $fetch_from could not be read."
    fi
  else
    echo "No Entire checkpoints fetched: $fetch_from has none of the $count named in review-commits."
  fi
}

fetch_note() {
  fetch_notes "$notes_ref" "review note"
}

# Set entire_list to the Entire checkpoints review-commits names, and fetch
# the ones this clone lacks unless review-fetch-agent-refs is false.
entire_setup() {
  entire_list=""
  entire_range="${REVIEW_COMMITS:-}"
  entire_range="${entire_range#"${entire_range%%[![:space:]]*}"}"
  entire_range="${entire_range%"${entire_range##*[![:space:]]}"}"
  [ -n "$entire_range" ] || return 0
  entire_list="$(entire_ids)"
  if [ -n "$entire_list" ] && ! entire_range_fits; then
    echo "::notice::review-commits has more than $entire_max_commits commits, so Entire checkpoints are not fetched or read."
    entire_list=""
  fi
  if fetch_agent_refs && [ -n "$entire_list" ]; then
    fetch_entire
  fi
}

# Succeed when the check reviews Entire checkpoints instead of the sessions
# in trace-dir: a named checkpoint is in this clone and review --entire reads
# it, since no session there is linked by name, branch or changed files.
entire_reviewed() {
  [ -n "$entire_list" ] && entire_ready || return 1
  entire_used <(agent-strace --trace-dir "$trace_dir" review --format json --fail-on none \
    --commits "$REVIEW_COMMITS" --entire 2>/dev/null)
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
  check_strict_mode
  check_fetch_mode
  merge_group_commits
  mkdir -p "$dir" || exit 2
  rm -f "$packet" "$debt_json" "$debt_badge" "$review_json" "$review_md" \
    "$review_junit" "$change_record"
  emit artifacts-dir "$dir"
  if fetch_agent_refs; then
    fetch_notes "$git_ai_ref" "git-ai notes"
  fi

  if ! has_sessions; then
    echo "::notice::No agent-trace sessions found; no evidence packet or cognitive debt report."
    emit session-id ""
    return 0
  fi

  sid="$(linked_session)"
  if [ -n "$sid" ]; then
    # Resolve the evidence the check reads first, so the packet and cognitive
    # debt never cover a session the check does not review.
    entire_setup
    if entire_reviewed; then
      echo "::notice::The check reviews the Entire checkpoints named in review-commits, not session $sid; no evidence packet or cognitive debt report."
      emit session-id ""
      return 0
    fi
  fi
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
  check_strict_mode
  check_ci_mode
  check_approvals_mode
  check_artifact_mode
  check_attest_mode
  check_fetch_mode
  merge_group_commits notice
  mkdir -p "$dir" || exit 2

  args=()
  if [ -n "${REVIEW_FAIL_ON:-}" ]; then
    args+=(--fail-on "$REVIEW_FAIL_ON")
  fi
  if [ -n "${REVIEW_MIN_CONFIDENCE:-}" ]; then
    args+=(--min-confidence "$REVIEW_MIN_CONFIDENCE")
  fi
  if [ -n "${REVIEW_COMMITS:-}" ]; then
    if fetch_agent_refs && ! git rev-parse -q --verify "$git_ai_ref" > /dev/null 2>&1; then
      fetch_notes "$git_ai_ref" "git-ai notes"
    fi
    entire_setup
    args+=(--commits "$REVIEW_COMMITS")
  elif [ "$fetch_mode" = "true" ]; then
    echo "::notice::review-fetch-agent-refs is true but review-commits is empty, so there are no commits to look up agent evidence refs for."
  fi
  if [ -n "${REVIEW_OTEL_LOGS:-}" ]; then
    args+=(--otel-logs "$REVIEW_OTEL_LOGS")
  fi
  if [ -n "${REVIEW_AGENT_TRACE_RECORDS:-}" ]; then
    args+=(--agent-trace-records "$REVIEW_AGENT_TRACE_RECORDS")
  fi
  if [ -n "${REVIEW_COVERAGE:-}" ]; then
    args+=(--coverage "$REVIEW_COVERAGE")
  fi
  # Evidence order: linked agent-trace sessions, then Entire checkpoints
  # (review --entire skips them when a session is linked), then the review
  # note. A checkpoint in the clone may still yield no session (a skipped
  # kind, bad metadata), so the note is fetched and passed too; review reads
  # it only when no Entire session was read.
  if [ -n "$entire_list" ] && entire_ready; then
    args+=(--entire)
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
  if [ "$strict_mode" = "true" ]; then
    args+=(--strict-links)
  fi
  ci_cache=""
  if [ "$ci_mode" = "true" ]; then
    args+=(--ci-checks)
    # The review runs and the PR comment below share one CI read, so they
    # agree. The file is new for each step: CI can change between steps.
    ci_cache="$base_tmp/agent-trace-ci-checks-$$.json"
    rm -f "$ci_cache"
    export AGENT_STRACE_CI_CHECKS_CACHE="$ci_cache"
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

  # The JSON run alone writes the gate files, so they hold the same review.
  # A run that exits 2 writes neither, so nothing is left from an earlier run.
  rm -f "$review_junit" "$change_record" "$attest_predicate" "$attest_bundle"
  gate_args=(--junit "$review_junit" --change-record "$change_record")
  # --approvals needs --change-record, so only this run reads the approvals.
  if [ "$approvals_mode" = "true" ]; then
    gate_args+=(--approvals)
  fi
  status=0
  agent-strace --trace-dir "$trace_dir" review --format json "${args[@]}" \
    "${gate_args[@]}" > "$review_json" || status=$?
  if artifact_wanted; then
    # The Markdown run publishes the same Markdown it writes to review.md.
    artifact_log="$base_tmp/agent-trace-pr-artifact-$$.log"
    rm -f "$artifact_log"
    agent-strace --trace-dir "$trace_dir" review --format markdown "${args[@]}" \
      --pr-artifact > "$review_md" 2> "$artifact_log" || true
    if [ -s "$artifact_log" ]; then
      cat "$artifact_log" >&2
    fi
    report_artifact "$artifact_log" "$status"
    rm -f "$artifact_log"
  else
    agent-strace --trace-dir "$trace_dir" review --format markdown "${args[@]}" > "$review_md" || true
  fi

  # The Action's actions/attest step signs the record with this predicate.
  # A predicate that cannot be written fails the step at the end, like a
  # failed attestation, but changes neither review-result nor the comment.
  attest_failed=false
  if [ "$attest_mode" = "true" ] && [ ! -s "$change_record" ]; then
    echo "::notice::review-attest is true, but the review wrote no change record, so nothing is attested."
  elif [ -s "$change_record" ] && attest_wanted; then
    if ! write_attest_predicate "$change_record" "$attest_predicate"; then
      rm -f "$attest_predicate"
      echo "::error::The change record could not be read or holds an unexpected value, so it is not attested."
      attest_failed=true
    fi
  fi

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
  if [ -s "$review_junit" ]; then
    emit review-junit-path "$review_junit"
  fi
  if [ -s "$change_record" ]; then
    emit change-record-path "$change_record"
    if [ -s "$attest_predicate" ]; then
      emit attest-predicate-path "$attest_predicate"
    fi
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
    elif ! has_sessions && ! entire_used "$review_json" && ! note_used "$review_json" \
      && ! external_shows_agent "$review_json" && ! disclosure_fails "$review_json"; then
      echo "::notice::No agent-trace sessions found and no external signal shows agent involvement; skipping PR comment."
    elif [ "$status" -le 1 ]; then
      if ! has_sessions && entire_used "$review_json"; then
        echo "::notice::No agent-trace sessions found; posting the PR comment from the Entire checkpoints named in this pull request's commits."
      elif ! has_sessions && note_used "$review_json"; then
        echo "::notice::No agent-trace sessions found; posting the PR comment from the review note the author published."
      elif ! has_sessions && external_shows_agent "$review_json"; then
        echo "::notice::No agent-trace sessions found; posting the PR comment because external evidence shows agent involvement."
      elif ! has_sessions; then
        echo "::notice::No agent-trace sessions found; posting the PR comment because the disclosure check failed."
      fi
      approval_record=""
      if [ "$approvals_mode" = "true" ] && [ -s "$change_record" ]; then
        approval_record="$change_record"
      fi
      post_status=0
      post_out="$(AGENT_STRACE_APPROVAL_RECORD="$approval_record" \
        agent-strace --trace-dir "$trace_dir" pr-comment --review "${args[@]}")" || post_status=$?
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

  if [ -n "$ci_cache" ]; then
    rm -f "$ci_cache"
  fi
  if [ "$status" -eq 0 ]; then
    emit passed true
  else
    emit passed false
  fi
  if [ "$status" -eq 0 ] && [ "$attest_failed" = "true" ]; then
    exit 2
  fi
  exit "$status"
}

# Copy the Sigstore bundle actions/attest wrote next to the change record, so
# the review artifact holds both and the record can be verified with
# gh attestation verify --bundle after GitHub no longer serves the attestation.
bundle() {
  local source="${ATTEST_BUNDLE:-}"
  if [ -z "$source" ] || [ ! -s "$source" ]; then
    echo "::warning::actions/attest named no bundle file, so the review artifact has no change-record.sigstore.json."
    return 0
  fi
  mkdir -p "$dir" || exit 2
  if cp "$source" "$attest_bundle"; then
    emit change-record-bundle-path "$attest_bundle"
  else
    echo "::warning::The attestation bundle could not be copied next to the change record."
  fi
}

case "$mode" in
  prepare) prepare ;;
  check) check ;;
  bundle) bundle ;;
  *)
    echo "usage: pr-evidence.sh prepare|check|bundle" >&2
    exit 2
    ;;
esac
