# Secret pattern cases

`secret-patterns.json` holds test cases for the secret patterns in
[`src/agent_trace/redact.py`](../../../src/agent_trace/redact.py), in a form any
language can read. Any other implementation of the same patterns can run the
same cases as agent-strace: a port to another language, a collector that redacts
what it receives, a pre-commit check. `TestSecretPatternFixture` in
[`tests/test_redact.py`](../../test_redact.py) runs every case through the
Python redaction and compares each pattern entry with the code, so the file
cannot drift from it.

Fetch the file at a pinned commit:

```text
https://raw.githubusercontent.com/Siddhant-K-code/agent-trace/<commit>/tests/fixtures/redact/secret-patterns.json
```

`schema` is `agent-strace-secret-patterns/v1`. New cases, patterns and fields
keep v1. Renaming or removing a field, or changing what one means, moves to v2.

## Format

- `patterns`: one entry for each text pattern, in the order the code runs
  them, and one for the `sensitive-key` rule on structured data.
  - `id`: unique. Cases name their pattern by it.
  - `marker`: the kind in `[REDACTED:<marker>]`. Several patterns can share
    one, as the two Stripe key patterns share `stripe-key`.
  - `applies_to`: `text` for a pattern on strings, `data` for the key rule.
  - `order`: where a text pattern runs. Each one runs on the output of the one
    before.
  - `confidence`: `high` or `heuristic`, see below.
  - `logic`: `substitute` (every match becomes the marker), `per-match` (code
    keeps a match or replaces part of it), `scanner` (code walks the text) or
    `key-name`.
  - `description`: what the pattern matches, in words.
  - `python_regex`: the regex the Python code compiles, in Python `re` syntax.
  - `regex_features`: see below.
  - `portability`: notes for a port, where the Python code relies on more than
    a plain regex.
- `text_cases`: `id`, `pattern`, `input`, `output`, `redacted` and an optional
  `note`. `input` and `output` are strings.
- `data_cases`: the same fields, where `input` and `output` are JSON values.
- `sensitive_keys`: the key names that `sensitive-key`, `url-parameter`,
  `header-option` and `env-assignment` use. `normalize` says how a key is
  compared with them, and `name_suffix` how a variable name is.

## Running the cases

```text
for case in text_cases:  redact_text(case.input) == case.output
for case in data_cases:  redact_data(case.input) == case.output
```

Run every pattern on every case, not only the case's own one. A case with
`redacted: false` is text that is not a secret, such as a Stripe publishable
key, a package name with a token prefix, or a key one character short. Every
pattern must keep it. Some redacted cases show how two patterns meet: a GitHub
token in a `?token=` parameter keeps its `github-token` marker. `pattern` names
the pattern a case is about.

The expected result is the whole output string, not match offsets. Offsets
count code points, UTF-16 units or bytes depending on the language. The
patterns also run one after another, so a later pattern's offsets are in text
an earlier one changed. The output string means the same thing everywhere.
Inputs are ASCII, except for the `→` line numbers of one private key case.

## Confidence

The code has no confidence field, so the file sorts the patterns by one rule:

- `high`: a prefix the vendor documents, with a fixed alphabet and a fixed or
  minimum length, or a PEM BEGIN line that names a private key. The match
  alone shows a credential.
- `heuristic`: the match rests on context or on a shape that non-secrets
  share. That covers key names (`sensitive-key`, `url-parameter`,
  `header-option`), variable names (`env-assignment`), URL shapes
  (`connection-string`, `basic-auth`), generic shapes (`jwt`, `bearer-token`,
  `hex-token`, `api-key`, `token`), and the END lines of a key cut before its
  BEGIN line (`private-key-tail`).

## Regex features

`regex_features` lists the lookaheads, lookbehinds, backreferences and
conditionals that a pattern's Python code uses, in `python_regex` or in the
helper regexes around it. The test computes the list from the code. Engines
without lookaround or backreference support, such as RE2 or Go's `regexp`,
need code for these. The file is the reference; this table sums it up:

| Features | Patterns |
|---|---|
| lookbehind | `stripe-key`, `stripe-organization-key`, `stripe-webhook-secret`, `huggingface-token`, `aws-temporary-access-key`, `vault-token`, `slack-rotating-token`, `slack-app-token`, `slack-workflow-token`, `pypi-token`, `openai-project-key`, `private-key-tail`, `basic-auth` |
| lookahead, lookbehind | `google-api-key`, `gitlab-token`, `npm-token`, `docker-token`, `sendgrid-key`, `env-assignment` |
| lookahead | `private-key-block` |
| backreference, lookahead | `url-parameter` |
| backreference, conditional, lookahead, lookbehind | `header-option` |
| none | `anthropic-key`, `openai-key`, `github-token`, `github-fine-grained-token`, `slack-token`, `aws-access-key`, `bearer-token`, `connection-string`, `api-key`, `token`, `jwt`, `hex-token` |

The provider lookbehinds only check the one character before a prefix, and
the lookaheads the one character after a fixed-length token or suffix. A port
can match without them and check those characters in code.

Python syntax differs from other engines in places: `(?P<name>...)` and
`(?P=name)` for named groups, `(?(name)yes|no)` for conditionals, and `\Z` for
the end of the text (`\z` in RE2). Python's `\s` and `\w` match Unicode
characters.

## Fake values

Every value is made up, but some still look like a provider's token. So every
provider prefix in a case, as in `-----\u0042EGIN` or `x\u006fxb-`, spells
one character as a JSON `\u` escape, in kept cases too: a secret scanner's
rules differ from these patterns, and it can flag a near miss that agent-strace
keeps. Any JSON parser reads the escape as the plain character. The test fails
if a `high` pattern matches the raw file, or if a case spells out a prefix that
scanners look for.

## Not covered

- Cost. The Python patterns run in linear time with flat memory on inputs of
  1 MB and more (`TestPatternCost` in `tests/test_redact.py`). Those inputs
  are too large for this file.
- The `policy_sha256` digest of an `agent_trace_authorization` record, which
  agent-strace keeps. It belongs to agent-strace's own record format.
- Secrets the patterns miss. The cases pin only what is redacted, and text
  that is not a secret.

## Changing a pattern

Change the cases with the code. On a regex change, the test prints the new
`python_regex` as a JSON string to paste in. A new pattern needs an entry at
its place in `patterns`, and at least one redacted case and one kept case.
