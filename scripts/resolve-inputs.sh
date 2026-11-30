#!/usr/bin/env bash
# First step of action.yml: checks the mode inputs and writes the resolved
# values that later steps read. Values are compared without case, as the
# expressions this step replaced compared them, and an empty value takes the
# default. Any other value fails the step with exit 2 and sets no output.
#
#   RUN_EVAL           auto (default) runs the eval only when EVAL_CONFIG is
#                      a file; true; false
#   EVAL_CONFIG        path from the config input
#   REVIEW             true (default) or false
#   POST_PR_COMMENT    auto (default) posts on pull_request and
#                      pull_request_target events when TOKEN_SET is true;
#                      true; false
#   TOKEN_SET          true when the github-token input is not empty
#   UPLOAD_TRACES      auto (default) uploads when the eval runs; true; false
#   COGNITIVE_DEBT_TEAM
#                      false (default) or true. true runs the team cognitive
#                      debt report instead of the eval, the review and the
#                      PR comment, so it turns those off.
#   GITHUB_EVENT_NAME  event that started the workflow
#
# Outputs run-eval, review, post-pr-comment, upload-traces and team are true
# or false. comment-failure is warning when post-pr-comment is auto, so a
# failed post leaves the result unchanged, else error.

set -uo pipefail

output_file="${GITHUB_OUTPUT:-/dev/null}"

lower() {
  printf '%s' "$1" | tr '[:upper:]' '[:lower:]'
}

run_eval="$(lower "${RUN_EVAL:-auto}")"
review="$(lower "${REVIEW:-true}")"
post="$(lower "${POST_PR_COMMENT:-auto}")"
upload="$(lower "${UPLOAD_TRACES:-auto}")"
team="$(lower "${COGNITIVE_DEBT_TEAM:-false}")"

invalid=0
case "$run_eval" in
  auto | true | false) ;;
  *)
    echo "::error::run-eval must be auto, true, or false."
    invalid=1
    ;;
esac
case "$review" in
  true | false) ;;
  *)
    echo "::error::review must be true or false."
    invalid=1
    ;;
esac
case "$post" in
  auto | true | false) ;;
  *)
    echo "::error::post-pr-comment must be auto, true, or false."
    invalid=1
    ;;
esac
case "$upload" in
  auto | true | false) ;;
  *)
    echo "::error::upload-traces must be auto, true, or false."
    invalid=1
    ;;
esac
case "$team" in
  true | false) ;;
  *)
    echo "::error::cognitive-debt-team must be true or false."
    invalid=1
    ;;
esac
if [ "$invalid" -ne 0 ]; then
  exit 2
fi

if [ "$team" = true ]; then
  if [ "$run_eval" = true ] || [ "$review" = true ] || [ "$post" = true ]; then
    echo "cognitive-debt-team is true, so the eval, the review and the PR comment do not run."
  fi
  run_eval=false
  review=false
  post=false
fi

if [ "$run_eval" = auto ]; then
  if [ -f "${EVAL_CONFIG:-}" ]; then
    run_eval=true
  else
    run_eval=false
    echo "run-eval is auto and the config file was not found, so the eval does not run."
  fi
fi

comment_failure=error
if [ "$post" = auto ]; then
  comment_failure=warning
  post=false
  case "${GITHUB_EVENT_NAME:-}" in
    pull_request | pull_request_target)
      if [ "${TOKEN_SET:-false}" = true ]; then
        post=true
      fi
      ;;
  esac
fi

if [ "$upload" = auto ]; then
  upload="$run_eval"
fi

echo "Resolved: run-eval=$run_eval review=$review post-pr-comment=$post upload-traces=$upload cognitive-debt-team=$team"
{
  echo "run-eval=$run_eval"
  echo "review=$review"
  echo "post-pr-comment=$post"
  echo "comment-failure=$comment_failure"
  echo "upload-traces=$upload"
  echo "team=$team"
} >> "$output_file"
