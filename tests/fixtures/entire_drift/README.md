# Entire drift check fixtures

Synthetic inputs for `scripts/entire_drift_check.py`. No real sessions.

- `claude-code-transcript.jsonl`: a Claude Code native transcript of one short
  session that reads `textkit.py`, adds a `word_count` helper and its test with
  three `Edit` calls, and runs the tests with `Bash`. `__REPO__` and
  `__SESSION_ID__` are replaced with the temporary repository path and session
  id before Entire reads the file. The script applies the same edits to the
  repository, so the files Entire records match the transcript.
