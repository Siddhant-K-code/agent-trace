# External evidence fixtures

Synthetic inputs for `tests/test_external_evidence.py`. No real sessions.

- `claude_otel_safety.json`: an OTLP/JSON logs export from Claude Code 2.1.310 with
  `safety_event` records, a rejected `tool_decision` that has no safety event, and a
  prompt string that must never appear in output.
- `claude_otel_no_safety.jsonl`: flat JSON Lines records, one bad line, a reject, and
  no `safety_event`.
- `claude_otel_old_version.jsonl`: Claude Code 2.1.200, before `safety_event`.
- `other_service_otel.json`: another tool's OTel export, so no Claude Code events.
- `copilot_squash_message.txt`: a squash-merge message with `Agent-Logs-Url` lines in
  the body.
- `copilot_coauthor_squash_message.txt`: a squash-merge message whose body has an
  indented Copilot cloud agent `Co-authored-by` line and no `Agent-Logs-Url`, the
  commit shape seen on Siddhant-K-code/agent-trace-demo#3.
- `entire_body_trailer_message.txt`: an `Entire-Checkpoint` line outside the final
  trailer block.
- `claude_squash_message.txt`: a squash-merge message from a Claude Code on the web
  PR, with the same `Claude-Session` link in two body paragraphs and Claude Code
  `Co-Authored-By` lines that name a model and the bare `Claude`.
