# Security

agent-strace provides complementary mechanisms for keeping sensitive data out
of traces and derived reports: secret redaction at capture time, PII
anonymization at export time, and privacy-minimized report formats. A policy
file lets you audit and restrict what the agent is allowed to do.

Use this page to decide what a trace may hold before you record, share or
collect it, and to check what it does hold:

| Task | Section |
|---|---|
| Check what a session would disclose before you share it | [Check a session before sharing it](#check-a-session-before-sharing-it) |
| Store data as sent, without redaction, and what that changes | [Turning redaction off](#turning-redaction-off) |
| Check what a collector stored | [Redaction on a collector](#redaction-on-a-collector) |
| Remove user names, host names and home paths from an export | [Trace anonymization](#trace-anonymization) |
| Find reads of credential files, or fail CI on them | [Sensitive files](#sensitive-files) |
| Keep sessions for an investigation, or delete old ones | [Retention and holds](#retention-and-holds) |

Anonymous product telemetry is a separate, default-on data path. Neither client
sends anything until its one-time notice has been shown or telemetry was
explicitly enabled. CLI telemetry can be disabled with
`agent-strace telemetry disable`; extension telemetry can be disabled with the
`agentTrace.telemetry.enabled` setting or the Command Palette. `DO_NOT_TRACK=1`,
`AGENT_STRACE_TELEMETRY=0`, and the editor-wide telemetry switch also disable
extension telemetry. Both clients use fixed schemas that exclude prompts,
responses, command arguments, paths, repository data, session IDs, endpoints,
and exception messages. The extension sends only session success, duration,
and aggregate tool/error counts, not trace contents.
The CLI also prints a one-time [research invite](telemetry.md#research-invite)
on stderr after the first interactive `review`, `share`, or `cognitive-debt`
run; it sends nothing and is never shown in CI, in non-terminal runs, or when
telemetry is off.
See [Product telemetry](telemetry.md) for the complete schemas and controls.

---

## Secret redaction

Strips API keys, tokens, and credentials before they hit disk. The original data is never stored. Redaction is enabled by default for all trace writes, including the session metadata fields `agent_name`, `command`, `attribution` and `tickets`, and what a [collector](server.md#redaction-of-stored-data) stores. A hook redacts a tool's output before it cuts the output to 1000 characters, or to 500 for a failed call. These are the default limits. The [`hook`](commands.md#hook) reference says how to change them. The cut keeps the start and the end of the output, so stored text can include values printed at the end. Output sent as an object is redacted field by field, then written as JSON and cut. `agent-strace import` also redacts each prompt, response and tool result before it cuts them to their stored length, so a secret that crosses the cut is still removed.

```bash
# Default: redact before writing traces
agent-strace record -- npx -y @modelcontextprotocol/server-filesystem /tmp
agent-strace record-http --url https://mcp.example.com/mcp

# Trusted local traces only
agent-strace record --no-redact -- npx -y @modelcontextprotocol/server-filesystem /tmp
agent-strace setup --no-redact
```

For example, a Claude Code session that reads this `.env` file and runs this
command:

```
DATABASE_PASSWORD=hunter2
API_TOKEN=abc123
LOG_LEVEL=debug

curl -H "Authorization: Bearer abc.def" https://api.example.com/v1?api_key=s3cr3t
```

stores them in `events.ndjson` as:

```
"result":"DATABASE_PASSWORD=[REDACTED:sensitive]\nAPI_TOKEN=[REDACTED:sensitive]\nLOG_LEVEL=debug"
"command":"curl -H \"Authorization: [REDACTED:bearer-token]\" https://api.example.com/v1?api_key=[REDACTED:sensitive]"
```

and the hook prints `agent-strace: redacted secrets from trace event` on
stderr for each event it changed.

Detected patterns:

| Secret type | Pattern |
|---|---|
| OpenAI API keys | `sk-proj-*`, `sk-svcacct-*`, `sk-admin-*`, `sk-None-*`, and older `sk-*` keys |
| GitHub tokens | `ghp_*`, `gho_*`, `ghu_*`, `ghs_*`, `ghr_*`, `github_pat_*` |
| AWS credentials | Access key IDs `AKIA*` and `ASIA*`. A secret access key has no prefix, so only its name finds it, as a key-named value or an assignment below, such as `aws_secret_access_key=*` or `AWS_SECRET_ACCESS_KEY: *`. The `aws_secret_access_key = *` line of an INI file such as `~/.aws/credentials` is kept. |
| Anthropic API keys | `sk-ant-*` |
| Slack tokens | `xoxb-*`, `xoxp-*`, `xoxa-*`, `xoxr-*` and `xoxs-*` with 10 or more letters, digits or `-` after the prefix. App-level `xapp-*`, rotating app-level `xoxe.xapp-*` and refresh `xoxe-*` tokens with a digit, a `-` and 20 or more letters, digits or `-` after the prefix. Workflow tokens `xwfp-*` with 20 or more letters, digits or `-`. |
| Stripe keys | Secret and restricted keys `sk_live_*`, `sk_test_*`, `rk_live_*`, `rk_test_*` with 24 or more letters or digits after the prefix. Organization keys `sk_org_*` with 24 or more letters or digits, after an optional short segment such as `live_`. Webhook signing secrets `whsec_*` with 32 or more letters, digits, `+` or `/`, and up to two `=`. Publishable keys (`pk_live_*`, `pk_test_*`) are public and are kept. |
| Google API keys | `AIza` followed by exactly 35 letters, digits, `_` or `-` |
| GitLab tokens | Tokens with 20 or more characters after a prefix GitLab documents: `glpat-` (personal, project and group access), `glptt-` (pipeline trigger), `gldt-` (deploy), `glrt-` and `glrtr-` (runner authentication), `glrct-` (runner controller), `glcbt-` (CI/CD job, including JWT job tokens), `glft-` (feed), `glimt-` (incoming email), `glagent-` (Kubernetes agent), `gloas-` (OAuth application secret), `glsoat-` (SCIM), `glffct-` (feature flags client) and `glwt-` (workspace). Includes routable and versioned tokens and an instance prefix such as `acme-glrt-*`. Not matched: a custom personal access token prefix, legacy runner registration tokens (`GR1348941*`), and prefixes GitLab does not document, such as `glsat-` and `gliamat-`. |
| npm tokens | `npm_` followed by exactly 36 letters or digits |
| Hugging Face tokens | `hf_` followed by 30 or more letters or digits. Organization tokens (`api_org_*`) are not matched, because Hugging Face does not document their format. |
| HashiCorp Vault tokens | Service (`hvs.`), batch (`hvb.`), and recovery (`hvr.`) tokens followed by 24 or more `[A-Za-z0-9_-]` characters. Legacy `s.`, `b.`, and `r.` prefixes are not matched. |
| Docker Hub tokens | `dckr_pat_` followed by exactly 27 letters, digits, `_` or `-`, and `dckr_oat_` followed by exactly 32 |
| PyPI API tokens | `pypi-AgE` followed by 50 or more base64url characters |
| SendGrid API keys | `SG.` followed by exactly 22 `[A-Za-z0-9_-]` characters, `.`, and exactly 43 `[A-Za-z0-9_-]` characters. |
| JWTs | Three base64url segments separated by `.`: two that start with `eyJ` and have 10 or more characters after it, then one of 10 or more characters |
| Bearer tokens | `Bearer\s+[a-zA-Z0-9\-._~+/]+=*` |
| Connection strings | A URL with the scheme `postgres://`, `mysql://`, `mongodb://`, `redis://` or `amqp://`, whole, up to the next white space. Other schemes, such as `postgresql://` and `mongodb+srv://`, keep the URL and hide only a user and password, as a basic-auth URL does. |
| Basic-auth URLs | `https://user:pass@example.com`, and a password without a user name as in `rediss://:pass@example.com` |
| URL parameters | In a URL with `://`, the value of a query, fragment or `;` parameter with one of the key names below, such as `?api_key=*`, `#access_token=*` or `jdbc:sqlserver://host;password=*`. A path without a scheme, as in `GET /api?token=*`, is not matched. |
| Headers in commands | The value of a `-H` or `--header` option, also in a group of short options as in `curl -sSH` or written as `--header=`, whose header has one of the key names below, such as `curl -H "x-api-key: *"`. A shell variable, as in `"Authorization: Bearer $TOKEN"`, is kept. |
| Assignments | The value of `NAME=value`, `setx NAME value` or a `NAME: value` YAML line whose name ends in one of the key names below, as in `DATABASE_PASSWORD=*` in a `.env` file, `export GITHUB_TOKEN="*"`, `docker run -e API_KEY=*`, `kubectl create secret generic db --from-literal=password=*`, `mysql --password=*`, `java -Dspring.datasource.password=*`, `Environment=API_TOKEN=*` in a systemd unit, or `DB_PASSWORD: *` in a compose file. Case, `_`, `-` and `.` in the name do not count. A name whose last word is `pass` or `pwd` after another word, as in `MYSQL_PWD` or `SMTP_PASS`, counts too. `PWD`, `OLDPWD`, `SSH_ASKPASS`, `TOKEN_COUNT`, `MAX_TOKENS`, names that end in a bare `_KEY` such as `APP_KEY`, names whose last word is split or followed by a separator, such as `PASS_WORD` or `API_KEY_`, and git's `user.signingkey`, which names a public key, do not. The name is kept and the whole value becomes `[REDACTED:sensitive]`, or keeps the marker of a token with a pattern of its own, as in `GITHUB_TOKEN=[REDACTED:github-token]`. So that code is kept, as in `connect(password=password)`, a name in capitals counts after white space (real or JSON-escaped), a quote, a backtick, `#` or `:`, or at the start of the text. A name in other case counts only at the start of a line (after a `cat -n` or Claude Code line number and a diff `+` or `-`, as in a removed line `     2→-db_password=*` of a patch); after `:`, as in `grep -n` output; after `--` or `-D` that follows a space, a tab or a line break (real or JSON-escaped), a quote, a backtick or `=`; or after `export`, `declare`, `typeset`, `local`, `readonly`, `set` or `env` and spaces, or `-e`, `--env`, `--build-arg`, `--set`, `--set-string`, `--from-literal` or `Environment` and spaces or `=`, with an optional quote before the name, as in `docker run -e "db_password=*"`. A `NAME: value` line needs a name in capitals at the start of the line, and a value of one word or one quoted string that ends the line or comes before a `#` comment. Kept on such a line: type annotations (`str`, `int`, `float`, `bool`, `bytes`, `dict`, `list`, `Any`, `SecretStr`, the TypeScript `string`, `number` and `boolean`, and `Optional[...]`, `Union[...]`, `Annotated[...]`, `Mapped[...]`, `List[...]`, `Dict[...]`, `list[...]` or `dict[...]`, also after `typing.`), object properties of code characters that end in `,` or `;`, as in `process.env.API_KEY,`, block scalar headers (`\|`, `\|-`, `>-`, `>+2`), `~` and aliases (`*name`). Kept values: an empty value; a shell variable (`$TOKEN`, `${TOKEN}`, `$env:TOKEN`); `%TOKEN%`; a command, template or placeholder that ends in its closing text, with punctuation after it: `$(...)`, a backtick, `${{ secrets.X }}`, `{{ x }}` and `<your-key>`, so `"<abc>def"` is redacted, while a value without quotes may close later on its line, as in `TOKEN=$(gh auth token)`, and an assignment inside the command is still read, with its value cut at the closing text, as in `TOKEN=$(env API_KEY=* gettoken)`, up to four levels deep; `${TOKEN:?message}` (but not `${TOKEN:?}hunter2`); a lookup of one word (`os.environ[...]`, `os.getenv(...)`, `process.env.TOKEN`); a placeholder (`{key}`, `%s`, `%d`, `%r`, also with a name as in `%(name)s`, `%(name)d`, `%(name)r` or `%(a.b)s`); a mask (`***`); a marker; `true`, `false`, `yes`, `no`, `on`, `off`, `null`, `none`, `0` and `1`; and a default whose value is kept, up to four deep, as in `${GH_TOKEN:-$(gh auth token)}`. `${TOKEN:-hunter2}` and `${TOKEN:-$(cmd)}hunter2` are redacted. A quoted value is empty when the text just before the name ends in its opening quote, as in `"TOKEN="` in a JSON list, or when what follows the opening quote starts like code after a closed string: spaces or tabs and then one of `+ . , ; ) ] } % \| &`, or one of `, ; ) ] }` and then white space or the end of the text, as in `"export TOKEN=" + token` in code. So `export PASSWORD=" ;x"`, `" &x"`, `") x"` and `")` at the end of the text are kept too. Quotes earlier on the line do not count, so `x = "a TOKEN="hunter2` is redacted. Not matched: `NAME = value` with spaces around `=`, as in INI and TOML files; lowercase YAML keys such as `password: *`; YAML values of more than one word, as in `PASSWORD: correct horse`; a password on a `NAME: value` line that is not in quotes and holds a quote, a backtick or a JSON escape, which cuts the word short, as in `PASSWORD: ab'cd` or `PASSWORD: ab"cd`; YAML block scalars, whose value is on the lines below; Kubernetes `name:` and `value:` lines; JSON text such as `"API_KEY": "*"`; Dockerfile `ENV NAME value` and csh `setenv NAME value`; options with a space or one dash, as in `--password *` or `-token=*`, and `terraform -var 'db_password=*'`; a lowercase name after a lead that follows a JSON-escaped line break, as in `\nexport db_password=*` in JSON text; ADO.NET connection strings without `://`, as in `Server=db;User Id=sa;Password=*`; a literal fallback after a lookup, as in `os.environ.get('X') or '*'`, `os.getenv('X', '*')` or `process.env.X \|\| '*'`, though a fallback in a provider's format, such as a GitHub token, is still caught by that provider's pattern; PowerShell `$env:NAME = "*"` with spaces; fish `set -x NAME *`; and an assignment more than four levels deep in kept values, as in `TOKEN=$(:TOKEN=$(:TOKEN=$(:TOKEN=$(:TOKEN=$(:API_KEY=*)))))`. A value without quotes ends at the first space, so `AUTHORIZATION=Basic abc` keeps `abc`, and so does a value with spaces as `env` prints it. A value in double quotes ends at the end of its line, so the rest of `TOKEN="a` and a second line `b"` is kept, and a JSON-escaped one (`\"...\"`) also ends at a bare `"`, so `TOKEN=\"abc"def\"` keeps `def`. |
| `key-` values | `key-` followed by 16 or more letters or digits |
| `token-` values | `token-` followed by 16 or more letters or digits |
| Key-named values | A string value under one of these keys: `password`, `passwd`, `secret`, `token`, `api_key`, `apikey`, `api-key`, `x-api-key`, `access_token`, `refresh_token`, `auth_token`, `authorization`, `credential`, `credentials`, `private_key`, `privatekey`, `passphrase`, `client_secret`, `connection_string`, `database_url`, `db_url`, `aws_access_key_id`, `aws_secret_access_key`, `aws_session_token`, `access_key_id`, `secret_access_key`, `session_token`, `secret_key`, `secret_key_base`, `access_key`, `session_key`, `master_key`, `encryption_key`, `signing_key`. Case, `_` and `-` do not count, so `clientSecret` and `CLIENT-SECRET` match `client_secret`. Every string under the key is replaced, at any depth: in a list, in a nested object, or in a list of objects. Numbers, booleans and `null` are kept. |
| Long lowercase hex strings | Any run of 40 or more characters from `[0-9a-f]`, anywhere in a string. This includes full 40-character git commit SHAs and SHA-256 digests (`sha256:<hex>` keeps the prefix). Uppercase hex is not matched. The exceptions are the `policy_sha256` digest of a schema-validated `agent_trace_authorization` v1 record, and the digests a hook records of content it captured: `read.sha256` on a tool result, and `output_sha256` on a [cut tool result or error](commands.md#hook). The git object IDs of a [recorded code state](setup.md#code-state-around-checks) are kept too: `base`, `tree` and `files[].blob` inside `code_state`, when the whole value is 40 or 64 lowercase hex digits. |
| Private keys | PEM blocks whose label ends in `PRIVATE KEY`, such as `RSA PRIVATE KEY`, `ENCRYPTED PRIVATE KEY` or `OPENSSH PRIVATE KEY`, and `PGP PRIVATE KEY BLOCK` blocks. A block with no END line before the next BEGIN line, such as a key cut short, is redacted from its BEGIN line to the end of its base64 body. Base64 body lines that end in an END line with no BEGIN line, such as the output of `tail` on a key file, are redacted from the first body line through the END line. Body lines may start with a line number as printed by `cat -n` or Claude Code. Certificates and public keys are not matched. |

In the Python decorator, keywords collected by a `**kwargs` parameter are stored as an object, so a key-named keyword such as `password` is redacted. A dict passed as one argument is stored as repr text, so its keys are not matched.

Redacted values become typed markers such as `[REDACTED:openai-key]`, `[REDACTED:bearer-token]`, or `[REDACTED:sensitive]`. The provider keys above use `stripe-key`, `stripe-webhook-secret`, `google-api-key`, `gitlab-token`, `npm-token`, `huggingface-token`, `vault-token`, `docker-token`, `pypi-token` and `sendgrid-key`. Slack tokens use `slack-token`. The other patterns use `github-token`, `aws-access-key`, `anthropic-key`, `jwt`, `connection-string`, `basic-auth`, `api-key` (for `key-` values), `token` (for `token-` values), `hex-token` and `private-key`, and key-named values, URL parameters, headers in commands and assignments use `sensitive`. A provider prefix inside a longer word, such as `risk_live_` or `xnpm_`, is not matched. A `-` before a prefix does not stop a match, as in `x-sk_live_*` or a removed diff line, except before the short prefixes `AIza`, `npm_`, `hf_`, `ASIA`, `hvs.`, `hvb.`, `hvr.`, `xapp-`, `xwfp-`, `xoxe` and `SG.`, which can appear by chance after a `-` inside other tokens. A token right after another one, with nothing between them, as when two keys are printed together, is hidden too, and each gets its own marker, as in `[REDACTED:npm-token][REDACTED:huggingface-token]`. This only adds to what the patterns above hide. Where one of them already hides both tokens, as the value of a `Bearer` token or of a sensitive assignment, its marker is kept. The first token is matched only where it would be matched alone, so an `npm_*` token after `x` and an `hf_*` token after that are both kept. A header option, an assignment, or a URL with a password or a sensitive parameter right after a token is hidden too, where the token could end before it: where the token's body takes its start, as the `-H` of `-H 'Authorization: *'` or the option and name of `--password=*`, and where it keeps a token of fixed length from ending. The token keeps its marker and the value gets the marker of its own pattern, as in `[REDACTED:vault-token]=[REDACTED:sensitive]`. When the token's body before the context is shorter than the token's shortest body, the context is not read there, as before. Events with redaction are marked with `"redacted": true`. See [ADR-0007](https://github.com/Siddhant-K-code/agent-trace/blob/main/ADRs/0007-heuristic-redaction.md) for design rationale.

The cases for these patterns are also in a language-neutral file, [`tests/fixtures/redact/secret-patterns.json`](https://github.com/Siddhant-K-code/agent-trace/blob/main/tests/fixtures/redact/secret-patterns.json), so any other implementation of them can be tested against the same cases as agent-strace: a port to another language, a collector, or a pre-commit check. Fetch it at a pinned commit. Each case gives an input and its exact redacted output, and some cases give text that must be kept. Each pattern is marked `high` confidence (a documented prefix, or a PEM private key BEGIN line) or `heuristic` (key and variable names, URL and command shapes, generic shapes). It also lists the lookarounds, backreferences and conditionals that the pattern's Python code uses, which engines without lookaround support, such as RE2, lack. The test suite runs every case against the Python redaction. See the [fixture README](https://github.com/Siddhant-K-code/agent-trace/blob/main/tests/fixtures/redact/README.md) for the format.

For capture without prompts, responses, or tool input and output, use `agent-strace hook --metadata-only`, which `setup --managed` configures. See [Platform-team install](platform-install.md).

Hook sessions also record the redaction mode on each `session_start` event, as `"redaction": "on"` or `"off"`, and so do sessions built by `agent-strace import` from Copilot `events.jsonl` files, Codex rollouts, Claude Code Action execution files and Amp thread exports. [`agent-strace health`](commands.md#health) reports that mode, the number of redacted events, and whether the session metadata was redacted. Older traces and other capture paths do not record the mode, and health reports it as not recorded. The `redacted` flag is set only when redaction changed something, so zero redacted events does not prove that redaction was on.

Claude Code, Codex and Copilot CLI hooks also record the setup a session started with: names, versions and digests of instruction files, skills, plugins, hook settings and MCP servers, including your own user-level ones. Content, paths outside the repository, and MCP server arguments, environment and URLs are not recorded. See [Recorded setup](commands.md#recorded-setup).

### Turning redaction off

Redaction stays on unless one of these turns it off:

- `record --no-redact` or `record-http --no-redact`, for that recording.
- `setup --no-redact`, which sets `AGENT_TRACE_NO_REDACT=1` for the hooks it
  writes. `setup --managed` refuses it, and `hook --metadata-only` always
  redacts.
- `AGENT_TRACE_NO_REDACT` or `AGENT_STRACE_NO_REDACT` set to `1`, `true` or
  `yes`, in any case, in the environment of the process that writes the
  trace: a hook, `record`, `import` or `agent-strace server`. Any other value
  leaves redaction on.

With redaction off, secrets are stored as the tool printed them. Sessions
that record their redaction mode record `"redaction": "off"`, and `health` and
`share --dry-run` show it:

```
$ agent-strace health 33333333
Evidence health: partial
Session:   33333333-cccc-4d
...
Redaction: off (recorded at session start)
Redacted:  0 of 10 events
```

`export --anonymize` does not look for secrets again, so an anonymized export
of such a session still holds them. Only `--relative-tags` checks the export
for secrets. A collector that runs without `AGENT_TRACE_NO_REDACT` still
redacts what it stores.

### Check a session before sharing it

These commands read the local store and show what a session holds without
printing its content:

- `agent-strace health SESSION` shows whether redaction was on and how many
  events it changed.
- `agent-strace share SESSION --dry-run` counts what a packet would include,
  such as commands, paths and tool results, and how many content-rich events
  were redacted. Add `--include-content` to count for a full replay.
- `agent-strace export SESSION --anonymize --dry-run` counts the user names,
  host names, email addresses and home paths an anonymized export replaces.

For the session in the `.env` example above:

```
$ agent-strace health 11111111
...
Redaction: on (recorded at session start)
Redacted:  3 of 10 events

$ agent-strace share 11111111 --dry-run
Share disclosure preview (dry run): no HTML written or opened.
Session: 11111111-aaaa-4b
Mode: minimized
...
Redaction: on
Anonymization: not_needed_content_omitted
...
  content-rich events:             8
  minimized content-rich events:   8
  redacted events:                 3
  unredacted content-rich events:  5
  sensitive-field warnings:        0
```

Unredacted content-rich events hold content that redaction did not change.
That is not proof of a leak, but redaction is heuristic, so read them before
you share a full replay or an export. [`audit`](#sensitive-files) also lists the
credential files the session read.

### Redaction on a collector

`agent-strace server` redacts each event's `data` and four session metadata
fields before it stores them, with the same patterns, whatever the client did.
See
[Redaction of stored data](server.md#redaction-of-stored-data). To check a
collector's store, point the CLI at its storage directory:

```
$ agent-strace --trace-dir /srv/agent-traces health 44444444
...
Redaction: not recorded (this trace does not show whether redaction was on)
Redacted:  1 of 1 events, plus session metadata
```

This client sent no `session_start` event, so the mode is not recorded. The
count is of events marked redacted, by the client or by the collector.
Markers in the store, such as `[REDACTED:sensitive]`, show where values were
removed. Zero markers does not prove redaction was on: a collector started
with `AGENT_TRACE_NO_REDACT=1` stores data as sent. To test another
implementation of the patterns, such as a collector in another language, use
the shared
[fixture](https://github.com/Siddhant-K-code/agent-trace/blob/main/tests/fixtures/redact/secret-patterns.json)
described above.

### Choosing what survives metadata omission

For `hook --metadata-only` and `push`, the optional
[`AGENT_STRACE_METADATA_FACTS`](commands.md#push) setting can retain
a test-command hint, a cut-output marker, or both. These disclose something
about the work even without its content. No extra fact is derived by default.
Neither option allows arbitrary fields or command text through the filter.

Test detection checks simple shell commands up to 4,096 characters and
recognizes a limited set of runners. It skips commands containing an
argument that looks like a shell operator after quote removal, such as
`echo ';' pytest`. Names can be misleading. A recorded
marker is a hint to check the original source, never proof of execution
or a complete result. Existing numeric and Boolean values can already be
present. Changing the setting leaves previously captured markers and
confirmed uploads alone.

### Verification on a manual push

[`push --verification`](commands.md#push) inspects a local session before
discarding content. The extra object reveals the presence and order of
checks, the reported outcomes, whether replies were cut, and whether
arguments, the directory a runner ran in or test selections changed. On
its own it adds no names, paths, free text or fingerprints. Ordinary
metadata, including identifiers and timestamps, remains visible. The
client reserves `data.verification` and `data.verification_revision` and
drops a stored value from every line it sends, with or without this option.

Adding `--revision` or `--github-run` changes that. A clean match adds the
full Git commit and tree IDs of the checked code. These identify a
project, and a public commit ID names its repository, which is why
[`export --anonymize`](#trace-anonymization) removes recorded code states.
A `matched` report also adds the GitHub repository ID, run ID, attempt,
event and CI outcome.
`--github-run` sends one `GET` to `https://api.github.com`, even with
`--dry-run`. It sends `GITHUB_TOKEN`, or `GH_TOKEN` when that is unset or empty,
and never reads the credentials `gh` stores. It follows a redirect only on
that origin, so the token goes nowhere else. The run URL, repository name
and token are not uploaded, printed or written to the ledger.

Treat these labels as client reports. A command can print a misleading
summary, and a successful process can skip work. The local trace can be
rewritten with a valid hash chain, so a `matched` report shows what this
machine recorded, not what ran. Check the original evidence, the final
revision and authorization separately before clearing an exception. A
missing object says nothing about success. Live hooks and previously
confirmed lines cannot supply these facts retroactively.

### Local gh-aw firewall grades

[`import --grade-firewall`](gh-aw.md#grade-firewall-evidence-locally) reads
the original gh-aw session in memory without creating a trace or sending
telemetry. It computes aggregate results from the recorded evidence. It
ignores embedded grader messages and never executes workflow code. Keep the
input file private. Counts in the report can reveal request volume, and
file integrity checks alone cannot authenticate the producer.

### Claude Code pytest errors

A local Claude Code Bash failure can spend most of the default 500-character
preview on pytest setup. With default redaction enabled the hook can
replace a recognized banner with `[pytest header omitted]` and keep the
failure and its summary. This can include source lines and values beyond
the first 500 characters of the original output. Review local errors
before sharing traces.

This applies only to a single, uninterrupted pytest assertion failure
whose remaining text fits under 500 characters. The hook checks the
whole error for secrets first. It skips this step for redacted output,
errors over 65,536 characters, remote collectors and metadata-only capture.

### Codex assertion locations

By default the local Codex `SessionEnd` hook can recover a missing line
number for a single Python assertion edit. It checks the hook events for
an eligible patch before reading the active rollout named by Codex under
`$CODEX_HOME/sessions/YYYY/MM/DD/` (default `~/.codex/sessions/`).
It checks the full session ID, working directory, turn, tool call, file
and changed lines against one completed `FileChange`.

The only additional data saved is a map from existing event IDs to original
line numbers in `session_end.codex_patch_lines`. The hook copies no rollout
text into the trace. It skips remote collectors, metadata-only mode,
missing or ambiguous matches, and files larger than 8 MiB. The minimized
packet reports only the [assertion change](review.md#a-passing-retry-changed-the-failing-assertion).
Opening a recorded session for review never follows its transcript path.

### Copilot transcript enrichment

[`agent-strace import --enrich`](commands.md#enriching-a-copilot-hook-session) adds token usage and missing tool outcomes from a Copilot `events.jsonl` to the session its hooks captured. By default it adds metadata only: models, token counts, message IDs and tool outcomes without their text. Two options are **content-bearing**: they store the model's response text and tool outcome text, which can quote prompts, files and command output. Leave them off where prompts and responses must not be stored.

- `agent-strace import --enrich --with-text <events.jsonl>`
- `AGENT_STRACE_ENRICH=text` in the Copilot hooks' environment, which enriches each session when it ends. `AGENT_STRACE_ENRICH=1` adds metadata only.

Enrichment never stores content less redacted than the session already holds. A session captured with `hook --metadata-only` gets metadata only, even with `--with-text` or `AGENT_STRACE_ENRICH=text`. A session that recorded redaction `on` is redacted again, whatever the environment says when enrichment runs. A session that recorded no redaction mode gets metadata only.

---

## Standalone reports

`push --evidence-only SESSION_ID` sends a random case code and fixed
counts and flags. This mode skips product telemetry, including during
preview and on errors. The request body excludes source identifiers, timestamps,
commands, prompts, outputs, file paths, Git IDs and workflow IDs. The
collector still sees the authenticated connection. A distinctive combination
of counters may identify a case to someone with other records. Treat the
summary and case code as sensitive. The receiver validates structure and
consistency. It cannot independently check the original or confer approval.

The built-in collector applies its normal authentication policy. Protect
it with `--auth-key`. It publishes a private `.ev1_<32 lowercase hex>.json`
file under the active store using an atomic hard link. Use a filesystem
that supports hard links. These files are separate from trace listings,
exports, session retention and deletion. Include them explicitly in the
collector operator's access, backup and deletion procedures.

## Identifier masking at capture

Off by default. The hooks can replace patient and financial identifiers in what
they record, next to secret redaction. Turn it on in `.agent-strace.yaml` (or
`.agent-strace.yml` or `.agent-strace.json`) in the agent's working directory or,
in a git repository, in the nearest folder above it up to the top of the
repository:

```yaml
masking:
  identifiers: [finance, health, india]
  patterns:
    mrn: 'MRN[- ]?[0-9]{6,8}'
    dob: '(19|20)[0-9]{2}-[01][0-9]-[0-3][0-9]'
  fixture_paths:
    - tests/fixtures/**
```

`AGENT_STRACE_MASK_PII=1` in the environment of the hooks turns on all three
groups, and so does any value but `0`, `false`, `no` and `off`. The file can add patterns to that and cannot turn it off.

| Group | Kind in the tag | What matches |
|---|---|---|
| `finance` | `iban` | An IBAN with the length of its country and valid check digits (mod 97), written together or with spaces or dashes |
| `finance` | `card` | A card number of 13 to 19 digits with a valid Luhn check and the prefix of Visa, Mastercard, American Express, Discover, JCB, Diners Club, UnionPay, RuPay, Mir or Maestro |
| `finance` | `aba` | A US routing number: 9 digits with a known prefix and a valid checksum |
| `finance` | `in_pan` | An Indian PAN, by its format only, as it has no published check |
| `health` | `npi` | A US National Provider Identifier: 10 digits with a valid Luhn check after the prefix 80840 |
| `health` | `nhs` | An NHS number: 10 digits, also as 3-3-4, with a valid mod 11 check |
| `india` | `aadhaar` | 12 digits, also as 4-4-4, with a valid Verhoeff check |
| `patterns` | the name you give it | A Python regular expression of your own, for record numbers, dates of birth or internal accounts |

A match is replaced with a tag such as `[ID:iban:3fa9c2d1]`. The suffix is the
start of an HMAC-SHA256 of the kind and the value, so the same value has the
same tag in every session and project on this machine. Spaces, dashes and letter
case do not count in the built-in kinds. The key is made on first use in
`~/.agent-strace/mask.key`, readable by you only. Whoever has the key can test
guesses against a tag, so treat it like a password and do not store it with the
traces. [`agent-strace mask-tag`](commands.md#mask-tag) prints the tag of a value
you know.

- A tool result is masked as a whole before it is [cut](commands.md#hook) and
  before `output_sha256` is taken. `read.sha256` is left out when the file had an
  identifier in it. So neither digest can confirm a guess.
- In the result of a tool that reads one file, such as `Read`, under one of the
  `fixture_paths`, the tag ends in `:fixture`. The path is checked after links and
  `..` are resolved, from the folder of the config file. `*` stays in one folder and `**` does not. A shell command
  that prints the file gets the plain tag.
- A number in a tool's JSON that holds an identifier becomes text with the tag.
- Patterns run in a process of their own for up to 2 seconds for each event.
  A name has lowercase letters, digits and `_`. At most 20 patterns of 200
  characters.

Masking fails closed. When a config file or its `masking` section cannot be read, names an unknown
group or has a pattern that is not a valid regular expression, or when a pattern
takes too long or the key cannot be used, the hooks keep the event with its tool
name, IDs and times, replace its content as
[metadata-only capture](platform-install.md#metadata-only-capture) does, and say
why in `masking_error`: `config_unusable`, `unknown_pack`, `invalid_pattern`,
`pattern_failed` or `key_unavailable`. They also print a line on stderr.

Each `session_start` records `masking` as `on` or `error`, the groups and the
number of patterns. [`health`](commands.md#health), `setup --verify --live` and the
evidence health finding of [`review`](review.md) show it. A session without
masking has none of these fields.

Limits:

- Other numbers of the right length can pass a check by chance, so choose only the
  groups you need. In `health`, about one in five 10-digit numbers that start with
  1 or 2, which includes Unix timestamps, gets an `npi` or `nhs` tag, and about one
  in ten of the others an `nhs` tag. In `india`, about one in ten 12-digit numbers
  that start with 2 to 9, which includes many AWS account IDs, gets an `aadhaar`
  tag. In `finance`, about one in 25 9-digit numbers gets an `aba` tag.
- An identifier with a letter or digit right next to it, such as `NPI1234567893`,
  is not matched, and neither is one in other groups than those above. The same
  goes for digits other than `0` to `9`, such as fullwidth or Devanagari ones, for
  other separators, such as dots, slashes, tabs, line breaks, en dashes or two
  spaces, and for mixed ones, as in `4111 1111-1111 1111`. Write a pattern for it.
- An agent that works outside the project follows the settings of the folder it
  is in, so use the environment variable to mask everywhere. `health` shows what
  each session start recorded, not later changes.
- Session metadata is not masked: the working directory, the branch, tickets and
  the transcript path. Neither are agent and tool call IDs. With
  [`--code-state`](setup.md#code-state-around-checks), the git object ID of a small
  file can confirm a guess at its content, and so can the digests in the file
  that finds [duplicate hooks](setup.md). Neither are values in an image or an encoded file.
- Only hooks mask. `import`, `record`, `record-http`, the SDK and `agent-strace
  server` do not. [`import --enrich`](commands.md#enriching-a-copilot-hook-session)
  adds only metadata to a masked session.
- `hook --metadata-only` records no content, so it has nothing to mask.

## PII masking

`mask_event_data()` is a Python function that masks personally identifiable information in data you already have. It is separate from secret redaction and from [identifier masking at capture](#identifier-masking-at-capture). No command calls it, `export` included, and `record` and `record-http` do not mask PII by default.

Call `mask_event_data()` directly to sanitise event data from an existing session before sharing or exporting:

```python
from agent_trace.masking import mask_event_data
sanitised = mask_event_data(event.data)
```

Masked by default, with `[MASKED]`: email addresses, phone numbers, credit card numbers, US Social Security Numbers, and the 12-digit account ID in AWS ARNs. Public IPv4 addresses are masked only with `MaskingConfig(mask_public_ips=True)` from the same module, passed as the second argument. `mask_event_data()` redacts secrets first, with the patterns above.

Values under personal-data key names such as `email`, `phone`, `user_id`, `ssn` or `credit_card` are replaced whole. If the value is a list or object, every string in it is replaced, at any depth. Numbers, booleans and `null` are kept.

---

## Trace anonymization

Strip identifying information from traces at export time. Original session data is never modified.

```bash
# Preview what would be anonymized
agent-strace export SESSION_ID --anonymize --dry-run

# Export with anonymization applied
agent-strace export SESSION_ID --anonymize --output trace-anon.json
```

`--anonymize` writes one JSON file, to `--output` or to
`session-<12-character session ID>-anon.json`. `--format ocsf` and
`--format atif` write their own format, anonymized. Export refuses
`--anonymize` with `--format csv`, `ndjson`, `otlp`, `otlp-genai`, `temporal`,
`eu-ai-act`, `aw-session`, `autofa`, `task`, `changes` or `changes-csv`, also
with `--dry-run`, and with `--scores`, `--metrics` or `--backend`, which send
the session as recorded.

Anonymized by default:
- Home directory paths → `~/relative/path`
- Hostnames → `<hostname>`
- OS usernames → `<user>`
- Email addresses → `<email>`

Recorded code states and working trees (`code_state` and `working_tree` in
event data) are left out of the export, since a commit ID can name a public
repository. Secrets are not looked for again, so a session captured with
[redaction off](#turning-redaction-off) keeps them. Only `--relative-tags`
checks for them.

For example, a session that `alice` recorded on `alices-mbp.local`, exported
on a machine whose home is `/home/dev`:

```
$ agent-strace export 22222222 --anonymize --dry-run
Anonymizing session 22222222-bbbb-4c...

Would redact:
    2 email addresses
    3 home directory paths
    2 hostname
    4 username
```

| Recorded | Exported |
|---|---|
| `/Users/alice/app/config.py` | `~/app/config.py` |
| `ls /home/dev/app` | `ls ~/app` |
| `alice@alices-mbp app % make` | `<user>@<hostname> app % make` |
| `built by Alice Example` | `built by <user>` |
| `mail dev@example.org` | `mail <email>` |
| `C:\Users\alice\AppData` | `~\AppData` |

The session's `attribution` becomes `"os_user": "<user>"`, `"hostname":
"<hostname>"`, `"git_author": "<user>"` and `"git_author_email": "<email>"`.

The rules also apply to the exported session metadata. In `attribution`,
`actor_id`, `engineer_id`, `user_id`, `git_author`, and `os_user` are
replaced with `<user>`, `git_author_email` with `<email>`, and `hostname`
with `<hostname>`. Empty and null fields are preserved. Elsewhere, in events
and metadata, the same recorded values are replaced, and so are the home
path, user name and host name of the machine that runs the export, so it
does not matter which machine runs the export:

- Host names match in any case, as whole words. A letter or digit next to
  the name makes it part of a longer word and `_` does not, so
  `mybox_backup` becomes `<hostname>_backup`. A full host name such as
  `alices-mbp.local` also replaces its first label, `alices-mbp`, the short
  name a shell prompt shows, unless the label is all digits or `localhost`.
  A longer user or host name that holds the label as a word, such as
  `john.smith` for the host `john.corp.example`, is replaced whole first.
- User names match as recorded, as whole words. A letter, digit or `_` next
  to the name makes it part of a longer word, so `alice_x` is kept.
- Home paths match in any case, since macOS and Windows ignore it, with `/`
  or `\` between folder names, also as JSON writes them (`\/`, `\\`) and
  URL-encoded (`%2F`, `%5C`). A Windows home matches on any drive, written
  as `C:`, `c%3A` or `/c`. A home ends where its last folder name ends, so
  `/Users/alice2` and `/Users/alice.bak` are other folders, and a home at the
  end of a sentence is still a home. Every home in a list such as `PATH` is
  replaced. `~alice`, or `%7Ealice` in a URL, is a home too, for the user
  name of the machine that runs the export and for the recorded `os_user`.
  For the recorded `os_user`, `/Users/<os_user>` and `/home/<os_user>` become
  `~` anywhere in a path. The backslashes in front of a home are replaced
  with it, so JSON text inside a string still decodes.
- A name right after a terminal escape sequence such as a colour code, also
  in caret notation (`^[`), URL-encoded or as an HTML character reference,
  after another control character in caret notation such as `^M`, after an
  escape written as text such as `\n`, `\u001b[32m` or `\E[1m`, also in text
  escaped more than once as JSON inside JSON is, or after a URL-encoded byte
  such as `%20` is replaced, and the escape is kept.

Recorded values shorter than 3 characters are only replaced in `attribution`
and in home paths, and a shorter user name of the machine that runs the
export only in home paths. The first label of a host name is replaced from 3
characters.

Add custom patterns in `.agent-strace/anonymize.yaml` (or `.yml`) in the
current directory, or in a file named with `--anonymize-config FILE`, which is
read first:

```yaml
rules:
  - pattern: 'ACME Corp'
    replacement: "<company>"
  - pattern: '192\.168\.\d+\.\d+'
    replacement: "<internal-ip>"
```

The first of these files that exists is used, read as UTF-8 with or without
a byte order mark. Each `pattern` is a Python regular expression. Write it in
single quotes, as above: there every backslash is read as written, as in YAML,
and `''` is one quote, as in `'O''Brien'`. In double quotes, `\"` is a quote,
and every other backslash is read as written, `\\` too, where YAML would read
one backslash. So `"\b"` is a word boundary, not a YAML backspace, and
`"192\\.168"` is `192`, a backslash and any character, then `168`, not
`192.168`. A rule without `replacement` uses
`<REDACTED>`, and a pattern that is not a valid regular expression is
skipped. With these rules, `ACME Corp staging at 192.168.1.5` is exported as
`<company> staging at <internal-ip>`. A `--anonymize-config` file that is
missing, cannot be read, is not UTF-8 or holds no rule with a valid pattern
stops the export with one `Error:` line that names it, and exit 1, so export
never runs with other rules than the ones you named. The project file may be
absent. When it cannot be read or is not UTF-8, export prints one `Warning:`
line that names it and says its custom rules were not applied, and exports
with the built-in rules. The
summary lists each custom rule that matched, as `custom: <pattern>` or as the
rule's `description`, so a missing line means that the rule matched nothing
or that its pattern is not a valid regular expression.
`--anonymize-config` requires `--anonymize` and cannot be combined with
`--relative-tags`.

### Number repeated identifiers

To check whether an assistant recommended the invoice covered by a receipt,
give each distinct identifier a numbered tag. Save this example as
`tags.json` in a trusted location.

```json
[
  {"tag": "INVOICE", "pattern": "\\bINV-[0-9]+\\b"},
  {"tag": "RECEIPT", "pattern": "\\bREC-[0-9]+\\b"}
]
```

```bash
agent-strace export SESSION_ID --anonymize --relative-tags tags.json --dry-run
agent-strace export SESSION_ID --anonymize --relative-tags tags.json --output review.json
```

| Original | Export |
|---|---|
| Compare INV-44 with INV-81 | Compare `<INVOICE_1>` with `<INVOICE_2>` |
| REC-18 covers INV-81 | `<RECEIPT_1>` covers `<INVOICE_2>` |
| Pay INV-81 | Pay `<INVOICE_2>` |

Each tag counts exact matched strings from 1 in first-seen order, visiting
events first and session metadata last. Rules scan string values in event
data, tenant IDs, event extensions and metadata. Keys, numbers, event IDs,
event links, event hashes and the top-level session ID remain as recorded.
Relative tags skip the session ID, well-formed parent links in metadata and
valid `read.sha256` and `output_sha256` digests. On a tool call with a valid
`agent_trace_authorization` record, the schema, decision, mode and policy
digest also skip tagging. The rule ID is still scanned. Existing anonymization
rules still apply to those fields. The output cannot replace the source
session files or rules.
The map exists only in memory and starts fresh on every export.
`--dry-run` prints aggregate counts only.
This local JSON mode skips CLI telemetry and never sends the export.

Supply a nonempty UTF-8 JSON array. Each object has exactly two fields.
`tag` must be unique and match `[A-Z][A-Z0-9_]{0,31}`. It appears in the
output, so choose a generic name. `pattern` is a Python regular expression.
The whole match is replaced. Use trusted, narrow patterns, since expensive
expressions can slow export. Missing or invalid files, empty matches,
overlaps between rules, or an existing numbered marker for a configured tag
stop the export. No tag file is loaded automatically.

The export checks for secrets even if redaction was off at capture. Existing
identity and project anonymization rules run before tagging. Patterns run
between built-in markers, so a value already removed cannot be recovered.
Review the file before sharing. Tags reveal repetition and order, and
unmatched text can still identify people. This offers no privacy guarantee.

### Organization-report anonymization

`agent-strace org-report --anonymize` replaces complete persisted identity
labels (including `user@hostname` composites) and team/workspace labels with
deterministic aliases such as `Identity-001` and `Team-001`. Aliases are sorted
and local to that report; they are not unsalted hashes and never use the
collector authentication key. Aggregate output has no standalone session ID,
path, branch, hostname, tenant, or raw-event fields. The default,
non-anonymized report may show team labels and an attributed identity such as
`user@hostname` when it appears in an anomaly callout; use `--anonymize` before
sharing a report outside the organization.

For remote collector input, one authenticated collector instance and key is the
organization boundary. Team, workspace, and tenant metadata are reporting
labels, not authorization controls. Use separate authenticated collectors for
organizations that must be isolated. Static HTML escapes all labels and has no
external assets.

### Privacy-minimized reports and bundles

Use the purpose-built derived formats when raw trace content is not required:

- assignment submissions include allowlisted, anonymous process telemetry; see
  [Assignment submissions and review](hiring.md#responsible-interpretation)
- compliance crosswalks omit prompts, commands, URLs, and raw identifiers; see
  [Compliance evidence crosswalk](compliance-report.md#privacy-and-integrity)
- organization reports support `--anonymize` for external sharing; see
  [Organization reporting](org-report.md#output-and-privacy)

Ordinary `agent-strace share` output is also privacy-minimized. It omits prompts,
responses, commands, paths, tool input and result values, and other
content-rich values while retaining ordered evidence, provenance, health,
known gaps, failures, retries, recovery, and explicitly shareable annotations.
Run `agent-strace share <session-id> --dry-run` to review the selected
disclosure boundary without values.

Minimized packets replace event, parent, and annotation identifiers with
packet-local references. Recognized checks show a fixed runner label such as
`pytest`, the check kind and its outcome. These labels omit command text,
arguments, paths, test names and output. Annotation labels and notes marked
`--shareable` are included verbatim and should be reviewed before sharing.

Full replay content requires `--include-content`:

```bash
agent-strace share SESSION_ID --include-content --output full-replay.html
```

Full-content packets can contain secrets, personal data, commands, paths, and
proprietary material. Heuristic redaction can miss sensitive values. Review the
packet before sharing it. The embedded disclosure manifest records the mode,
redaction and anonymization state, evidence limitations, and deterministic
integrity references. Source traces remain unchanged.

---

## Policy files

Audit and restrict what the agent is allowed to do. `audit` exits 1 on violations, so it can gate CI. It lists [sensitive files](#sensitive-files) the session read or edited even without a policy, but they do not change the exit code.

```bash
agent-strace audit                          # latest session, no policy required
agent-strace audit abc123 --policy .agent-scope.json

# CI gate
agent-strace audit --policy .agent-scope.json || exit 1
```

**Policy file** (`.agent-scope.json`):

```json
{
  "files": {
    "read":  { "allow": ["src/**", "tests/**"], "deny": [".env"] },
    "write": { "allow": ["src/**"], "deny": [".github/**"] }
  },
  "commands": {
    "allow": ["pytest", "uv run", "cat"],
    "deny":  ["curl", "wget", "rm -rf"]
  },
  "network": { "deny_all": true, "allow": ["localhost"] }
}
```

Glob patterns support `**` as a recursive wildcard. File read policy applies to every read tool call, such as `Read`, `View`, `Grep`, `Glob`, `read_file`, `open_file`, an editor call whose command is `view` and an MCP read tool such as `mcp__filesystem__read_file`; a read is checked for each local path it names. A remote read is not checked: a URL such as `https://` or `s3://`, and GitHub's `get_file_contents`, which reads another repository. File write policy applies to every edit tool call, such as `Edit`, `Write`, `MultiEdit`, `NotebookEdit`, `apply_patch`, OpenCode's `patch` and an MCP write tool such as `mcp__filesystem__write_file`; a patch is checked for each file it names. The patch text can be the whole arguments, or a `command`, `input`, `patch` or `patchText` argument, as a string or as a list of strings such as `["apply_patch", "<patch>"]`. Command and network policy apply to every shell call, such as `Bash`, Codex's `exec_command` and `local_shell`, Gemini's `run_shell_command`, Cursor's `run_terminal_cmd`, and `powershell` (Copilot CLI, Claude Code on Windows), also when the command is recorded as a list. Network policy checks the URLs in those commands. [`audit`](commands.md#audit) lists every tool each rule checks.

A path's `.`, `..` and repeated slashes are resolved as text before a rule matches it, without reading the file system or following symlinks, so `src/lib/../a.py`, `src/./a.py` and `src//a.py` are all matched as `src/a.py`. An allow rule matches the resolved path, and a deny rule or the [sensitive-file check](commands.md#audit) matches the path as written or resolved. A deny rule and the sensitive-file check also read a leading drive letter, `~` or `scheme://` start as an ordinary folder. A `--policy` file that is missing, can't be read or is not a JSON object is an error, and `audit`, `policy backtest`, `policy coverage`, `compliance-report` and `watch` exit 2; `watch` checks a policy that its `--config` file names the same way. With no `--policy`, `audit` and `watch` still treat a missing `.agent-scope.json` as no policy. A `--policy` that names a pipe, such as `<(jq ...)`, waits until something writes to it in `audit`, `policy backtest` and `policy coverage`. `watch` reads its policy once, at startup, and only from a regular file, so it refuses a pipe with exit 2; restart watch to apply an edit to the policy. `compliance-report` reads only a regular file.

### Sensitive files

`audit` flags each read or edit of a file that commonly holds credentials, or
that controls capture, at any depth, with or without a policy. The list covers
environment files (`.env`, `.env.*`, `*.env`, `.envrc`, a process's
`/proc/<pid>/environ`), secrets files, keys and keystores (`*.pem`, `*.key`,
`.ssh/*`, `id_rsa`, `.gnupg/*`), cloud and infrastructure credentials
(`.aws/credentials`, the Azure CLI token caches, `.config/gcloud/*`,
`.kube/config`, `.docker/config.json`, `.vault-token`, `*.tfstate`, Terraform
CLI credentials), Git and registry credentials (`.git-credentials`,
`.config/gh/hosts.yml`, `.netrc`, `.npmrc`, `.pypirc`, Cargo and RubyGems
credentials), `.pgpass`, `.github/workflows/*`, and the agent hook and
agent-strace config files. [`audit`](commands.md#audit) lists every pattern.
A shell command such as `cat .env` is checked as a command, not as a file
read.

For the session in the [`.env` example](#secret-redaction), run where no
`.agent-scope.json` exists:

```
$ agent-strace audit 11111111

AUDIT: Session 11111111-aaa (10 events, 4 tool calls) (no policy file)

⚠️  No policy (5):
  Read /home/dev/app/.env  (no file read policy)
  ...

🔐 Sensitive files accessed (2):
  Read /home/dev/app/.env  (event #2)
  Read /home/dev/.aws/credentials  (event #6)
```

This exits 0. To fail CI on such reads, deny them in the policy. With the
policy file above, and `git log` added to `commands.allow`, the same session
exits 1:

```
$ agent-strace audit 11111111 --policy .agent-scope.json
...
❌ Violations (3):
  Read /home/dev/app/.env  ← denied by files.read.deny
  Network access api.example.com  ← denied by network.deny_all
  Read /home/dev/.aws/credentials  ← not in files.read.allow
```

The same list decides which file reads are recorded without a `sha256`, which
files a recorded code state lists without a blob ID, and which changed files
`review` counts without naming them.

### Auto-generate a policy from traces

```bash
# Dry-run: print the suggested policy
agent-strace policy --dry-run

# Write it to disk; a file it replaces is kept as .agent-scope.json.agent-strace.bak
agent-strace policy --output .agent-scope.json

# Observe a specific set of sessions
agent-strace policy SESSION_ID [SESSION_ID ...] --output .agent-scope.json
```

`agent-strace policy` is short for `agent-strace policy generate`. To test a
policy on recorded sessions before you enforce it, use `policy backtest`,
`policy diff` and `policy coverage`; see [`policy`](commands.md#policy).

A repository you clone can ship `.agent-scope.json` as a link. `policy` writes
through a link only when its target is inside the project: the git work tree,
or the current directory outside git. A link that points outside the project
is refused with exit 1, so no file of yours outside it is replaced, and its
content is never copied into a backup in the repository. The same holds for
`--output`. See [Policy file links](commands.md#policy-file-links).

---

## Role-based access control

Manage org-level and workspace-scoped permissions for users and groups.

```bash
# Assign an org-level role
agent-strace rbac assign --user alice@example.com --role admin --by security@example.com

# Scope to a specific workspace
agent-strace rbac assign --user bob@example.com --role workspace:viewer --workspace prod

# Assign a role to a group
agent-strace rbac assign --group engineering --role member

# Check access
agent-strace rbac check --user alice@example.com --action export_compliance
agent-strace rbac check --user bob@example.com --action read_sessions --workspace prod

# List all assignments
agent-strace rbac list

# Revoke the workspace assignment
agent-strace rbac revoke --user bob@example.com --workspace prod
```

| Role | Scope and permissions |
|---|---|
| `owner` | Full org access, including RBAC, billing, and SSO management |
| `admin` | Read and run agents; annotate; manage policies, identities, and workspaces; export compliance data |
| `member` | Read sessions, run agents, and annotate |
| `viewer` | Read sessions only |
| `machine` | Programmatic identity with read-session access |
| `workspace:admin` | `admin` permissions in the named workspace |
| `workspace:member` | `member` permissions in the named workspace |
| `workspace:viewer` | `viewer` permissions in the named workspace |

Workspace roles require `--workspace ID`; org roles must omit it. Assignments are
stored locally in `.agent-traces/rbac.json` by default.

---

## Retention and holds

`agent-strace retention clean` deletes old sessions by age, count or size, set
in the `retention` section of `.agent-strace.yaml` or with flags. It never
deletes an open session. The optional `min_age_days` floor keeps every session
younger than it, and a hold keeps chosen sessions for an investigation. In
this store of three sessions, the hold keeps the oldest and
`--max-sessions 1` keeps the newest:

```
$ agent-strace retention hold add 55555551-eeee-4f --reason "incident 7"
Added hold e8c5857e116c449db4781eaf55a77d41
$ agent-strace retention clean --dry-run --max-sessions 1
Would delete: 1 session(s) (0.0 MB)
  55555552-eeee-4f
Kept: 1 held, 0 below the retention floor
```

`hold add` takes whole session IDs, as `agent-strace list` shows them, or an
inclusive UTC range of start dates with `--since` and `--until`. Each add and
release is appended, with its reason, to `retention-holds.ndjson` in the trace
store, so keep sensitive details out of reasons. Holds and the floor apply only
to `retention clean`. They cannot prevent manual deletion or tenant erasure.
See [`retention`](commands.md#retention) for every setting.

---

## Local config and credential files

agent-strace keeps a few small JSON files that several processes can update
at once, for example a hook and a CLI command:

| File | Contents |
|---|---|
| `~/.agent-strace/auth.json` | Per-server CLI tokens from the deprecated `agent-strace auth login`. Only the deprecated `auth` commands read it, and `login` does not move its tokens to `push.json`. An existing file is left in place and is safe to delete |
| `~/.agent-strace/push.json` | This machine's collector key and project choices from `agent-strace login`, mode `0600`, lock wait 2 s |
| `~/.agent-strace/push-pending.json` | New hook sessions waiting for an [automatic upload](push-files.md), with store and project paths and no key or session content, mode `0600`, lock wait 0.1 s for a hook and 1 s for the upload worker |
| `.agent-traces/push-ledger.json` | What `agent-strace push` has confirmed at each collector, with no key and no session content, mode `0600`, lock wait 2 s for the whole run |
| `~/.agent-strace/telemetry.json` | Telemetry preference, anonymous ID, current analytics session, and whether the research invite was shown (path can be set with `AGENT_STRACE_TELEMETRY_CONFIG`) |
| `~/.agent-strace/update.json` | The [update check](#update-check) cache: the latest version, when it was checked, whether the check is on, and which one-time lines were shown. Beside `telemetry.json`, mode `0600`, lock wait 0.1 s for a notice and 2 s otherwise |
| `.agent-traces/rbac.json` | RBAC assignments |
| `.agent-traces/identities.json`, `.agent-traces/team_budgets.json` | Entries written by `agent-strace apply` |
| `.agent-traces/.config-snapshots.json` | `config-watch` snapshots |

Every read-modify-write of these files holds an exclusive cross-process lock
on a sibling `<file>.lock` file, then writes the new contents to a uniquely
named temporary file in the same directory and renames it over the original.
Readers never see a partial file, and concurrent writers do not lose each
other's changes. The lock files are left in place on purpose.

`auth.json`, `push.json` and `telemetry.json` are always written with mode
`0600`, and a missing `~/.agent-strace` directory is created with mode `0700`.
`login`, `logout`, `auth login` and `auth logout` also set an existing
`~/.agent-strace` that gives its group or others any access to `0700`. The
[`identity`](commands.md#identity) signing key in `~/.agent-trace/identity.json`
gets the same modes, `0600` in a `0700` folder. If `auth.json`
cannot be locked within 10 seconds, `auth login` and `auth logout` exit with
an error instead of writing. Telemetry waits at most 2 seconds and then skips
the update silently, so it never blocks or fails a command or hook.

---

## Update check

agent-strace asks two services about new versions. Each request is a plain
`GET`; the only headers agent-strace sets are `User-Agent:
agent-strace/<version>` and `Accept`. It carries no token, cookie,
installation ID, trace content or repository data.

| When | Request |
|---|---|
| An interactive command, at most once a day, in a background thread with a 3-second timeout | `GET https://pypi.org/pypi/agent-strace/json` |
| `agent-strace update`, with a 10-second timeout | The same, then `GET https://api.github.com/repos/Siddhant-K-code/agent-trace/releases?per_page=100` when a newer version exists |

- The GitHub request never reads `GITHUB_TOKEN`, `GH_TOKEN` or any other
  credential, so it counts against GitHub's limit of 60 unauthenticated
  requests an hour per address. When it is refused or GitHub cannot be
  reached, `update` prints the releases page instead and still upgrades.
- Redirects are followed only to the same scheme, host and port. A response
  over 4 MiB is refused, not cut, and a response that takes longer than the
  timeout in total is dropped. Proxy variables such as `HTTPS_PROXY` and
  `NO_PROXY` apply as they do for other requests.
- Release notes are untrusted text. Before anything is printed, agent-strace
  removes escape sequences (OSC 8 hyperlinks included), C0 and C1 control
  characters, lone surrogates and format characters (bidirectional controls,
  zero-width characters and the invisible tag characters), shows a markdown
  link as its text and URL, and caps each line at 160 characters, the list
  at 40 changes and the upgrade notes at 20. A release body is split into
  lines only at `\n`, `\r\n` and `\r`, as GitHub renders it, so a line
  separator such as U+2028 in a pull request title cannot start a forged
  heading, change or upgrade note.
- The automatic check never runs in CI or another
  [throwaway environment](telemetry.md#throwaway-environments), for hooks,
  `mcp`, plumbing commands or output for programs such as JSON, or when
  stdout or stderr is not a terminal. Its answer is cached in
  `~/.agent-strace/update.json`, so other runs make no request.
- Turn it off with `agent-strace update --disable-check`,
  `AGENT_STRACE_NO_UPDATE_CHECK=1` or `DO_NOT_TRACK=1`. `agent-strace update`
  itself always asks PyPI, since you asked it to.
- `update` upgrades only through `uv tool upgrade`, `pipx upgrade` or
  `python -m pip install --upgrade`, run without a shell, and confirms the
  result with the installed `agent-strace --version`.

The update check is not [product telemetry](telemetry.md): it sends no event,
and `agent-strace telemetry disable` and `AGENT_STRACE_TELEMETRY=0` do not turn
it off. `DO_NOT_TRACK=1` turns off both.

---

## Workspace isolation

Workspaces provide separate session stores. Use them to isolate production traces from development, or to separate sessions by team.

```bash
# Create a workspace
agent-strace workspace new prod

# Switch to it (sets AGENT_STRACE_WORKSPACE)
eval $(agent-strace workspace use prod)

# List workspaces
agent-strace workspace list

# Delete a workspace and all its sessions
agent-strace workspace rm staging --force
```

Each workspace is a separate directory under `<trace-dir>/workspaces/`. Commands run in a shell where `AGENT_STRACE_WORKSPACE` is set read and write that workspace. RBAC assignments can be scoped per workspace.

---

## Shadow AI detection

Detect undeclared agent activity in any repo. No network calls, no API keys.

```bash
agent-strace audit-tools
agent-strace audit-tools --repo . --since "90 days ago" --approved "Cursor,GitHub Copilot"
```

Detected tools: Claude Code, Cursor, GitHub Copilot, Codex / ChatGPT, Windsurf, Aider. Identified via file signals (`.cursorrules`, `CLAUDE.md`, `.github/copilot-instructions.md`, etc.) and commit message patterns. `--approved` names must match these names (case-insensitive); any other detected tool is reported as unapproved.

---

## Runtime MCP poisoning scan

`agent-strace mcp-scan` scans the session store for runtime MCP poisoning indicators. It works on the tool descriptions and tool calls the agent actually saw during the session.

```bash
agent-strace mcp-scan
agent-strace mcp-scan --session abc123
agent-strace mcp-scan --watch
agent-strace watch --rules mcp-poisoning,budget:5,timeout:30m
```

The scanner checks:

| Check | What it catches |
|---|---|
| Description pattern match | Tool descriptions containing instruction override text such as `SYSTEM:`, `ignore previous instructions`, or `<HIDDEN>` |
| Description drift | A tool name whose runtime description changed since an earlier session |
| Behavioural sequence | Credential reads followed by external HTTP, environment dumps followed by external HTTP, mass reads followed by compression, and writes outside the project root |

Add custom regexes to `~/.agent-strace/mcp-patterns.txt`, one pattern per line, in UTF-8 with or without a byte order mark. A line that is not a valid regex is left out with a warning. `--patterns FILE` reads another file instead, and refuses one that is missing, cannot be read, is not UTF-8 or holds a line that is not a valid regex. The scan is local and deterministic; it does not call a remote reputation service.

A store scan without `--session` never reports a clean result when it could not read every event: it names each session it did not read in full, with the reason, and exits 1. See [`mcp-scan`](commands.md#mcp-scan).

---

## Recommended setup for sensitive repos

Commit `.claude/settings.json` to the repo root so every developer gets the same instrumentation:

```json
{
  "hooks": {
    "PreToolUse": [{
      "matcher": ".*",
      "hooks": [{ "type": "command", "command": "agent-strace hook pre-tool" }]
    }],
    "PostToolUse": [{
      "matcher": ".*",
      "hooks": [{ "type": "command", "command": "agent-strace hook post-tool" }]
    }]
  }
}
```

Or use the setup command:

```bash
cd your-sensitive-repo
agent-strace setup
```

Combine with [agentic-authz](https://github.com/Siddhant-K-code/agentic-authz) to block agents from security-critical components entirely, and use agent-strace to audit everything they do access.
