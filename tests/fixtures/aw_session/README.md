# aw_session fixtures

The import and export tests use these gh-aw Unified Agent Session files
(`usage/aw_session.jsonl`, file-format version 1). No real runs.

- `claude_engine.jsonl`: synthetic Claude-engine run. Tool calls that succeed, fail
  (`success: false`), report no outcome, never complete, and complete with no call;
  firewall usage with a repeated `requestId`; an untimed message; an `otel.span`; an
  unknown record type; one `session.result` snapshot.
- `codex_engine.jsonl`: synthetic Codex-engine run. OpenAI usage whose input includes
  cached tokens, a failed request with no usage, detection-phase usage, two
  `session.result` snapshots, and a nonzero agent exit.
- `pi_interleaved.jsonl`: copied from github/gh-aw (MIT, see `LICENSE-gh-aw`). Two
  interleaved Pi sub-agents with their requests and proxy usage.
- `uas-external-producer.jsonl`: gh-aw v1.4.15's external-recorder example
  (MIT, see `LICENSE-gh-aw`). One inclusive usage report and a failed tool call
  with a recorded error. Exercised by `tests/test_aw_session_export.py`.
- `session-checkpoint-vectors.json`: copied from github/gh-aw (MIT, see `LICENSE-gh-aw`).
  The fixed `session.checkpoint` test vectors of specification section 3.5.2.

To compare the original and exported token grades offline, set `GH_AW_BIN`
to the [gh-aw v1.4.15](https://github.com/github/gh-aw/releases/tag/v1.4.15)
executable and run `python -m unittest tests.test_aw_session_export.TestRoundTrip`.
Without that binary, the fixture and counter tests still run.
