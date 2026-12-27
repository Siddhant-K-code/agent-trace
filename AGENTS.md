# AGENTS.md — agent-strace development guide

This file tells AI coding agents how to work with the agent-strace repository.

## Project layout

```
src/agent_trace/    Core library — one module per feature
tests/              One test file per module (test_<module>.py)
ADRs/               Architecture Decision Records — read before adding dependencies
docs/               User-facing documentation (setup, commands, production, integrations, security)
examples/           Usage examples for each integration
pyproject.toml      Package config and optional extras
```

## Constraints

- **Zero runtime dependencies in `src/agent_trace/`.** Use Python stdlib only. If a feature requires a third-party package, it must be an optional extra in `pyproject.toml` under `[project.optional-dependencies]`, imported lazily inside the function with a clear `ImportError` message. See ADR-0003.
- **Never change the `.agent-traces/` storage format** in a way that breaks existing sessions. Adding new fields is fine. Removing or renaming existing fields requires a major version bump and human approval.
- **Every new CLI command must be registered in `cli.py`** following the existing subparser pattern.
- **No new labs commands.** `LABS_GROUPS` in `cli.py` is frozen until `review` use shows up in the real-installs telemetry cohort (see "Labs freeze" in `docs/labs.md`). Add new work to a core command as a flag or subcommand. A new top-level command goes in `HELP_GROUPS` or `PLUMBING_COMMANDS` only with maintainer approval. `tests/test_cli.py` fails when a command joins `LABS_GROUPS`; do not widen its frozen list without maintainer approval. Moving a command out of labs is fine.
- **Every new feature must have tests** in `tests/test_<module>.py`. Run `python -m unittest discover -s tests -v` to verify.
- **Tests never send product telemetry.** `tests/_no_telemetry.py` turns it off in the test process and in every child it spawns, whatever the disclosure state. A test module that runs agent-strace imports it; a child env built from scratch goes through `without_telemetry()`. A test that exercises telemetry mocks `urlopen` or points `AGENT_STRACE_TELEMETRY_HOST` at a local server.
- **OTLP export uses HTTP only** — no gRPC. Payloads are built as OTLP JSON; `otlp_proto.py` converts them to protobuf for `--protocol http/protobuf` with the stdlib only. See ADR-0006.
- **`agent-strace server` stays a single-organization collector on NDJSON files.** Storage backends (databases, object stores), multi-organization hosting and new dashboards are out of scope for this repository. The existing `--dashboard` page, `--auth-key` and `tenant_id` tags stay and are maintained. This keeps the collector small and dependency-free. See ADR-0002, ADR-0003 and ADR-0012.

## Development workflow

```bash
# Install in editable mode
pip install -e .

# Run tests
python -m unittest discover -s tests -v

# Run a single test file
python -m unittest discover -s tests -p 'test_watch.py' -v

# Lint src/ and fuzz/ (the CI lint job; ruff is not a runtime dependency)
python -m pip install --require-hashes -r .github/requirements/lint.txt
ruff check
```

## Adding a new feature

1. Create `src/agent_trace/<feature>.py`
2. Add a `cmd_<feature>` function following the pattern in existing modules
3. Import and register it in `cli.py`
4. Add new `EventType` values to `models.py` if needed
5. Write tests in `tests/test_<feature>.py`
6. Add the command to the appropriate table in `README.md` (one line, linked to docs/)
7. Add full flag reference to `docs/commands.md`
8. If the feature involves production export, update `docs/production.md`
9. If the feature involves a new integration, update `docs/integrations.md`

## Version bumping

The version lives in `src/agent_trace/__init__.py`. A release must also sync `plugin.json`, `plugins/agent-strace/plugin.json`, `.claude-plugin/plugin.json`, the plugin versions in `.claude-plugin/marketplace.json`, `plugins/agent-strace-codex/.codex-plugin/plugin.json`, both versions in `.github/plugin/marketplace.json` (`metadata.version` and `plugins[0].version`), both versions in `server.json` (`version` and `packages[0].version`), the `version` input default in `templates/agent-review.yml` (the GitLab CI/CD component), and every `Siddhant-K-code/agent-trace@vX.Y.Z` Action pin and `Siddhant-K-code/agent-trace/vX.Y.Z/` component include URL in `README.md`, `docs/`, and `examples/`. Tests fail until they match. `server.json` may lead `__version__` between releases: it names the first PyPI release that ships the current MCP server, and must never name an older one.

The repo root is a legacy Copilot plugin (`plugin.json` with explicit `agents`, `skills`, `hooks`) and the Claude Code plugin (`.claude-plugin/`, `hooks/hooks.json`). `plugins/agent-strace/` is the Agent Plugins 1.0 copy for marketplaces that require it; its `skills/`, `com.github.copilot/agents/`, and `com.github.copilot/hooks/hooks.json` must match the root `skills/`, `agents/`, and `hooks.json` (tests compare them). `plugins/agent-strace-codex/` is the Codex plugin (`.codex-plugin/plugin.json`, `skills/`, `hooks/hooks.json`), listed in the repo marketplace `.agents/plugins/marketplace.json`; its skill must match the root `skills/` and its `hooks/hooks.json` must equal the default `agent-strace setup --cli codex` hooks (tests compare them). Keep it under 128 files with no binary files and no MCP server, so the codex-marketplace.com scanner accepts it. Do not add `mcp.json`, `.mcp.json`, or `gemini-extension.json` at the root: see `docs/copilot-plugin.md`.

MCP Registry publishing is automatic. The `mcp-registry` job in `.github/workflows/publish.yml` runs after the PyPI upload succeeds, waits until PyPI serves the version, logs in with `mcp-publisher login github-oidc`, and runs `mcp-publisher publish` from the release tag. It fails if `server.json` does not match the tag version and skips if the Registry already has that version. Manual fallback, from the repo root at the release tag: `mcp-publisher login github` (device auth) then `mcp-publisher publish`. Only publish a version whose PyPI package already exists.

- New feature (new command, new flag, new integration): bump minor (`X.Y.Z` → `X.(Y+1).0`)
- Bug fix or small improvement: bump patch (`X.Y.Z` → `X.Y.(Z+1)`)
- Breaking change to CLI or storage format: bump major — check with maintainer first

## docs/ structure

The `docs/` directory contains user-facing documentation. Keep these files current when adding features:

| File | Contents |
|---|---|
| `docs/setup.md` | Full setup for all 3 integration paths, complete JSON configs |
| `docs/commands.md` | Full flag reference for every command |
| `docs/production.md` | Per-backend OTLP setup (Datadog, Honeycomb, Grafana, etc.) |
| `docs/server.md` | Server-side collector setup, Docker, API reference |
| `docs/integrations.md` | Auto-instrumentation for each framework |
| `docs/mcp.md` | `agent-strace mcp` tools and client setup |
| `docs/vscode.md` | VS Code extension docs (setup, commands, settings) |
| `docs/security.md` | Secret redaction, PII anonymization, policy files |

`docs/` is also built into the docs site (`zensical.toml`, `.github/workflows/docs.yml`). A new page needs a `nav` entry in `zensical.toml`. Link files outside `docs/` by their GitHub URL, not `../`, since the site does not publish them. `tests/test_docs_site.py` checks both; the strict build fails on a broken page link or anchor.

## README policy

`README.md` is a landing page, not documentation. It must stay under 300 lines. Detailed content goes in `docs/`. Do not add detailed flag descriptions, long examples, or configuration dumps to `README.md`.

## ADRs to read before making architectural decisions

- ADR-0003: Zero runtime dependencies
- ADR-0006: OTLP over HTTP only, JSON or stdlib protobuf (no gRPC)
- ADR-0001: Flat event stream data model
- ADR-0002: NDJSON file storage (no database)
