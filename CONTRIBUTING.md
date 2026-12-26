# Contributing

## Before you start

- Search existing issues and pull requests.
- Open an issue before a large behavior or architecture change.
- Read the relevant ADRs. Runtime code in `src/agent_trace/` must use only the
  Python standard library.
- Keep storage changes backward compatible.

`agent-strace server` stays a single-organization collector that stores
NDJSON files, as described in
[ADR-0002](ADRs/0002-ndjson-file-storage-no-database.md) and
[ADR-0012](ADRs/0012-server-side-event-collector.md). Its existing dashboard,
API key and tenant tags stay and are maintained. Storage backends such as
databases or object stores, multi-organization hosting, and new dashboards are
out of scope for this repository.

## Find something to work on

- [Good first issues](https://github.com/Siddhant-K-code/agent-trace/issues?q=is%3Aissue%20is%3Aopen%20label%3A%22good%20first%20issue%22)
  are small tasks. Each one names the files, tests and docs to change.
- [Help wanted](https://github.com/Siddhant-K-code/agent-trace/issues?q=is%3Aissue%20is%3Aopen%20label%3A%22help%20wanted%22)
  issues are open to outside pull requests and need more knowledge of the
  codebase.
- The [roadmap](https://github.com/users/Siddhant-K-code/projects/2) ranks the
  open features and bugs.

Comment on an issue to claim it before you start, so two people do not work on
the same change. Ask questions on the issue. A draft pull request is fine.

## Development setup

```bash
python -m pip install -e .
python -m unittest discover -s tests -v
```

The `Tests` workflow also lints `src/` and `fuzz/` with
[ruff](https://docs.astral.sh/ruff/), using the rules in `pyproject.toml`. ruff
is not a dependency of agent-strace. To run it locally:

```bash
python -m pip install --require-hashes -r .github/requirements/lint.txt
ruff check
```

VS Code extension changes also require:

```bash
cd vscode-extension
npm ci
npm test
```

## Docs site

The `Docs` workflow builds `docs/` into the
[docs site](https://siddhant-k-code.github.io/agent-trace/) with
[Zensical](https://zensical.org/) and deploys it from `main`. The build is
strict, so a link to a missing page or anchor fails the pull request. Add a new
page to `nav` in `zensical.toml`, and link files outside `docs/` by their
GitHub URL; `tests/test_docs_site.py` checks both. Zensical is not a
dependency of agent-strace. To preview the site locally:

```bash
python -m pip install --require-hashes -r .github/requirements/docs.txt
zensical serve
```

## Fuzzing

`fuzz/` holds [atheris](https://github.com/google/atheris) harnesses for code
that reads untrusted input: the trace store, `validate`, secret redaction and
the shell command parser. atheris is not a dependency of agent-strace. The
`Fuzz` workflow runs each harness weekly and on pull requests that change the
fuzzed code, and the normal test suite replays the seeds in `fuzz/corpus/`
through every harness.

atheris ships wheels for CPython 3.12 to 3.14 on Linux x86_64. Elsewhere, build
it from source with a clang that includes libFuzzer (on macOS, Homebrew's
`llvm`). To run a harness, fuzz a copy of its corpus:

```bash
python -m pip install --require-hashes -r .github/requirements/fuzz.txt
cp -r fuzz/corpus/redact /tmp/redact-corpus
PYTHONPATH=src python fuzz/fuzz_redact.py /tmp/redact-corpus -max_total_time=60
```

The store and `validate` harnesses use `fuzz/corpus/trace`, and
`fuzz_shell_split.py` uses `fuzz/corpus/shell_split`. A failure saves the input
as `crash-<sha1>`. Pass that file instead of a directory to reproduce it. After
the fix, add the input to the corpus so the test suite keeps checking it.

## Pull requests

- Keep changes focused and include tests for behavior changes.
- Update user-facing documentation when commands, configuration, or release
  behavior changes.
- Do not include secrets, generated trace data, or unrelated formatting.
- Confirm the full Python suite passes. Run the extension suite when its files
  or publishing workflow change.

Maintainers handle version changes and releases using
[the release runbook](docs/releases.md).
