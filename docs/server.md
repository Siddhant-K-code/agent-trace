# Server-side event collector

Run a central collector so agents in containers, CI, and serverless functions can send traces over the network — no local disk required.

One collector serves one organization and stores its traces as NDJSON files, with no database. See [ADR-0012](https://github.com/Siddhant-K-code/agent-trace/blob/main/ADRs/0012-server-side-event-collector.md) for design rationale.

Sessions reach it in two ways: hooks stream each event as it happens ([Quick start](#quick-start)), or `push` uploads sessions the hooks saved locally ([Upload saved sessions with push](#upload-saved-sessions-with-push)). Any program can serve the same [collector wire contract](collector-contract.md). To send spans to an observability backend such as Datadog or Honeycomb instead, see [OTLP export](production.md).

---

## Local or remote collector

Clients talk to every `agent-strace server` the same way. Moving from a collector on the same machine to one you run on another host changes only the endpoint and the key:

```bash
# Collector on the same machine
export AGENT_STRACE_ENDPOINT=http://localhost:4317

# Collector you run on another host, started with --auth-key
export AGENT_STRACE_ENDPOINT=https://collector.example.com
export AGENT_STRACE_AUTH_KEY=ast_<your-key>
```

Replace `collector.example.com` with a hostname you control. The server speaks plain HTTP, so put a TLS-terminating reverse proxy in front of it for an `https://` endpoint. See [Authentication](#authentication) for the key.

---

## Quick start

```bash
# Start the collector
agent-strace server --port 4317 --storage ./traces

# On each agent machine, before the agent starts
export AGENT_STRACE_ENDPOINT=http://collector:4317
```

Only two producers read `AGENT_STRACE_ENDPOINT`:

- The `agent-strace hook` commands that agent CLI hooks run (Claude Code, Codex, Gemini CLI, Cursor, GitHub Copilot CLI, OpenCode and Amp; see [CLI hooks setup](setup.md#option-1-cli-hooks-recommended)). They send events and session metadata to the collector. With `--metadata-only` they send what [`push`](commands.md#push) sends under its metadata tier, with `upload_tier: "metadata"` on the session; see [`hook`](commands.md#hook).
- The Python framework integrations in `agent_trace.integrations` (see [integrations.md](integrations.md)). They send events only.

Their POSTs do not follow redirects, so set the final URL.

Any other process ignores it, including a plain `python my_agent.py`, `agent-strace record`, `agent-strace watch` and `agent-strace push`. To stream from `watch`, use `--stream-to` (see [Live streaming from watch](#live-streaming-from-watch)). To upload sessions the hooks saved locally, use `push` (see [Upload saved sessions with push](#upload-saved-sessions-with-push)).

The server writes traces in the same `.agent-traces/` format as local mode. All existing CLI commands work against its storage directory, so an auditor can read it in place:

```bash
agent-strace --trace-dir ./traces list
agent-strace --trace-dir ./traces verify <session-id>
agent-strace --trace-dir ./traces health <session-id>
```

`verify` checks the hash chain the collector built as it stored each line. A session that `push` uploaded carries `seq` and the [contract session fields](collector-contract.md#session-fields), so `agent-strace validate` reports it as `schema_invalid`. [Standalone reports](#api-reference) are separate files that `list` does not show. To read a collector you cannot reach on disk, use [`org-report --endpoint`](#organization-reports-from-a-collector).

---

## Upload saved sessions with push

Hooks without `AGENT_STRACE_ENDPOINT` keep each session in the repository's `.agent-traces/`. To send those sessions to the collector later, sign the machine in once with [`login`](commands.md#login), then run [`push`](commands.md#push). `push` sends only the metadata tier: event types, times, IDs, counts and tool names, with prompts, commands, paths and tool output left out or replaced by `[OMITTED]`. It confirms each session by the collector's `event_count` and `max_seq`.

```bash
# On the collector host
agent-strace server keygen
agent-strace server --storage ./traces --auth-key ast_<key>

# On each agent machine, in a repository with recorded sessions
agent-strace login --endpoint https://collector.example.com
agent-strace push --dry-run --show
agent-strace push
```

`agent-strace server` has no [sign-in](collector-contract.md#sign-in), so `login` asks for the key and reads it without echo. Against a collector on `http://127.0.0.1:4317`:

```text
This machine signs in as work-laptop; --machine-name sets another name.
http://127.0.0.1:4317 does not offer sign-in. Give a key it accepts, such as one from agent-strace server keygen.
Key (not shown):
The collector accepted the key.
```

It then lists the projects with recent sessions, asks which to turn off, and offers automatic uploads. A later `push` prints one line for each session it sends:

```text
Pushing to http://127.0.0.1:4317 (metadata tier).
  sess-one  uploaded: 6 events confirmed (6 sent in this run)
Done: 1 uploaded, 0 up to date, 0 not uploaded.
```

A run with nothing new prints `Done: 0 uploaded, 1 up to date, 0 not uploaded.` and sends no event line. The collector stores each (`session_id`, `seq`) once, so a run that is cut off or repeated stores nothing twice.

- **CI job.** A job has no terminal, so pipe the key from a secret and keep the project list as shown: `printf '%s\n' "$COLLECTOR_KEY" | agent-strace login --endpoint "$COLLECTOR_URL" --key-stdin --yes`, then `agent-strace push`. Run both after the agent has recorded its sessions: `login` lists only projects that already have sessions, and `push` skips, with exit 0, the sessions of a project that `login` did not list. `push` exits 1 when a session it sends is not uploaded. To send each event as it happens instead, set `AGENT_STRACE_ENDPOINT` and `AGENT_STRACE_AUTH_KEY` for the hooks (see [Authentication](#authentication)).
- **New sessions on a laptop.** `agent-strace push on --all`, in a terminal, opts this machine in to automatic uploads of new hook sessions. A hook then starts a detached upload. See [Upload sessions across repositories](setup.md#upload-sessions-across-repositories) for sessions in many repositories.
- **What leaves the machine.** `push --dry-run --show` prints every body and line on your terminal and sends nothing. [push-files.md](push-files.md) has the files `login` and `push` keep.

`push` sends the key saved in `~/.agent-strace/push.json`, only to the endpoint saved with it. It never reads `AGENT_STRACE_ENDPOINT` or `AGENT_STRACE_AUTH_KEY`, so hook streaming and `push` have separate settings.

---

## Local evidence review

Start the collector with its local dashboard:

```bash
agent-strace server --storage ./traces --dashboard
```

Open `http://127.0.0.1:4317/`, select a session, and review ordered evidence, health reasons, provider limits, annotations, raw fields, and unresolved relationships. The dashboard shows session fields and event text as plain text. When the session recorded a git branch or commit, the session page shows the next step, `agent-strace review <id>`; the review API answers it as `review_hint` (`text` and `command`), or `null`. The command never names the server's storage path, so run it with `--trace-dir` when the session is not in the default store.

The page can compare two sessions, save a privacy-minimized HTML review, and download OTLP JSON. These actions read the configured local store and return local files. They do not upload trace data. If you start a comparison before the previous one finishes, the panel shows only the newest one and drops the result or error of the earlier one. When a session has an event timestamp that is not a Unix time in seconds, the review, compare, and share actions answer 400 with the message the CLI prints, and so does the OTLP action when that event is one it exports. The OTLP action also answers 400 that way when an event it exports, or the session's `started_at` or `ended_at`, is past the latest time OTLP can carry (2554-07-21T23:34:33.709551615Z). It also answers 400 that way when the session's `tenant_id` is one the store would refuse, such as a value that is not a string. When a session's `meta.json` is [corrupt](commands.md#list), the session list leaves it out, and every action on it answers 400 with the message the CLI prints. When a session's events name another session or tenant, or its `events.ndjson` holds a line that is not an event, its events and every action on it answer 400 the same way.

With `--dashboard`, the server defaults to `127.0.0.1`. An unauthenticated dashboard cannot bind to `0.0.0.0`, `::`, a LAN address, or a hostname. To expose it beyond loopback, set an API key explicitly:

```bash
agent-strace server --dashboard --host 0.0.0.0 --auth-key ast_<key>
```

The collector without `--dashboard` keeps its existing `0.0.0.0` default.

The server refuses two kinds of request that web pages can make:

- A POST with an `Origin` header, on any address and with or without `--auth-key`. Browsers add `Origin` to every POST. The `agent-strace` clients never send it.
- On a loopback address without `--auth-key`, a GET whose `Host` is not `localhost`, an IP address or a name given with `--allow-host`. The port is not checked.

Both get 403. This stops other sites from writing sessions into the collector, and stops DNS rebinding pages from reading them. If a GET gets 403 because a tunnel, a forwarded port or a reverse proxy passes its own name as the `Host`, start the server with `--allow-host NAME` for that name, or with `--auth-key`. A collector on `0.0.0.0` or another non-loopback address does not check the `Host`, so DNS rebinding can still read it. Set `--auth-key` there.

Use the event query parameter to target a recorded event:

```text
http://127.0.0.1:4317/session/<session-id>?event=<event-id>
```

---

## Docker

```dockerfile
FROM python:3.12-slim
RUN pip install agent-strace
ENV AGENT_STRACE_STORAGE=/data
VOLUME /data
EXPOSE 4317
CMD ["agent-strace", "server", "--port", "4317"]
```

```bash
docker build -t agent-strace-server .
docker run -p 4317:4317 -v $(pwd)/traces:/data agent-strace-server
```

`AGENT_STRACE_STORAGE` sets the storage directory when `--storage` is not given. The container listens on `0.0.0.0`, so give it a key for anything beyond your own machine: add `-e AGENT_STRACE_AUTH_KEY=ast_<key>` to `docker run` (see [Authentication](#authentication)).

---

## API reference

| Method | Path | Description |
|---|---|---|
| `POST` | `/events` | Receive a batch of NDJSON events |
| `POST` | `/sessions` | Create or update session metadata |
| `POST` | `/evidence` | Store one [standalone check report](collector-contract.md#standalone-check-reports) separately from sessions |
| `GET` | `/evidence/<case code>` | Read a report by the case code printed by `push --evidence-only` |
| `GET` | `/sessions` | List all sessions |
| `GET` | `/sessions/<id>` | Read metadata for a session, with `event_count` and `max_seq` |
| `GET` | `/sessions/<id>/events` | Stream events for a session |
| `GET` | `/health` | Liveness check: `{"status": "ok", "sessions": N}` |

The collector lists these routes on its `api` line on stderr when it starts.
With `--dashboard`, a `ui` line lists the dashboard's routes too.

The server does not serve the contract's `DELETE /sessions/<id>` and
`DELETE /sessions`, which get 501, or its sign-in paths `POST /auth/device`
and `POST /auth/token`, which get 401 without the key and 404 with it. See
[What agent-strace server implements](collector-contract.md#what-agent-strace-server-implements).

`POST /evidence` reads a body of at most 4096 bytes, or `--max-body-bytes`
when that is lower. The evidence contract sets that cap, so a larger
`--max-body-bytes` does not raise it, and the 413 message says so. It
answers 200 with the case code. The same report
sent again gets 200, and a different report under the same case code gets
409. A body that is not a valid report gets 400. `GET /evidence/<case code>`
answers 400 for a path that is not a case code (`ev1_` and 32 lowercase hex
digits) and 404 for a report it does not have. Each report is a file named
`.<case code>.json`, with mode `0600`, in the storage directory, apart from
the session directories. The access log names `/evidence` without the case
code.

Any POST with an `Origin` header gets `403`. On a loopback address without
`--auth-key`, a GET whose `Host` is not `localhost`, an IP address or an
`--allow-host` name gets `403` too. See
[Local evidence review](#local-evidence-review).

The [collector wire contract](collector-contract.md) specifies these routes
for any collector, with JSON fixtures to test one against. Every response
carries an `X-Request-Id` header: the request's own when it sends one of 1 to
128 characters from `A-Z a-z 0-9 . _ : / + = -`, a new one otherwise. Every
response also carries `Agent-Strace-Contract: 1`. A request with the
`Agent-Strace-Contract: 1` header gets an error as
`{"error": {"code": "not_found", "message": "<message>", "request_id": "<id>"}}`,
with the [public codes](collector-contract.md#codes). Without that header an
error keeps the `{"error": "<message>"}` body this page describes, and the
status is the same either way. When `POST /sessions` cannot write to the
storage directory, it answers 500 with
`the collector could not store the session` and prints the cause to stderr.

`GET /health` answers `{"status": "ok", "sessions": N}`. With `--dashboard`, a
request whose `Accept` header names `text/html`, as a browser's does, gets the
Health page instead. Every other request gets the JSON body, so curl, scripts
and uptime checks keep working. With `--dashboard`, both responses carry
`Vary: Accept`.

Events are accepted as NDJSON (`application/x-ndjson`), one event per line.
Each line is stored or refused on its own. The collector refuses a line that is
not a valid event, nests objects and arrays more than 128 levels deep, has an
invalid session ID, or has a `data` value that is not
a JSON object: an array, a string (including `""`), a number, a boolean, or
`null`. An event without `data` is stored with an empty object. The response is
`{"accepted": N, "errors": M}`, where `errors` counts the lines that were not
stored, with status 200 when every line was stored and 202 otherwise. A 202
response also names the refused lines and why (see
[Refused lines](#refused-lines)). An event refused for
its `data` is not stored and does not create a session. The collector prints
one line to stderr for it, naming the event type and the JSON type of `data`
but never data values or event IDs:

```
[server] Refused one tool_call event because its data is an array, not an object.
```

The collector also refuses an event whose `timestamp` is not a Unix time in
seconds from 0 to 9999-12-30T00:00:00Z: text such as an ISO date, `null`, a
boolean, an object, NaN, Infinity, a negative number, or a time after
9999-12-30T00:00:00Z, such as a time in milliseconds. The limit is the same in
every time zone. On Windows it can be lower, near the end of the year 3000.
Such an event is not stored, counts in `errors` and does not create a session.
An event without `timestamp` is stored with the current time. The stderr line
names the event type but never the timestamp:

```
[server] Refused one tool_call event because its timestamp is not a Unix time in seconds.
```

The collector stores and serves events as strict JSON. A NaN or infinite
number in any other field of a `POST /events` line, such as `NaN` or `1e400`
in `data`, is stored as `null`, and a NaN or infinite `duration_ms` is left
out. `GET /sessions/<id>/events` and the dashboard's
`GET /api/sessions/<id>/events` serve each stored event the same way. That
includes a session that an older collector stored with the bare `NaN`,
`Infinity` or `-Infinity` tokens, so `org-report --endpoint` and the dashboard
can read it. A collector older than v0.118.0 could also store such a
`timestamp`. The routes serve it as `null`, and `org-report --endpoint` still
refuses that session. The stored file is not rewritten. Older `watch --stream-to`
clients have one limit, described in
[Live streaming from watch](#live-streaming-from-watch).

`GET /sessions` and `GET /sessions/<id>` serve a NaN or infinite number in a
stored `meta.json` as `null`. With `--dashboard`, `GET /api/sessions` does the
same, and `GET /api/sessions/<id>/review` does it for `meta.json` and the
events. `POST /sessions` refuses such a number, so only an older collector, a
hand edit or another program that writes the store leaves one there.
`org-report --endpoint` reads such an `ended_at` as no end, and such a number
in `attribution` or in a key the collector does not know as `null`. It exits 1
with `collector returned invalid session metadata` when `started_at`,
`total_duration_ms` or a count, such as `tool_calls`, holds one. The stored
file is not rewritten.

`POST /sessions` checks the metadata before it writes anything. It returns
400 with `{"error": "<message>"}` and stores nothing when
`org-report --endpoint` could not read that metadata back from
`GET /sessions`:

- a field with the wrong type, such as text in `tool_calls` or `ended_at`, or
  `true` in `depth`
- a count, such as `tool_calls` or `depth`, that is negative or not a whole
  number
- a time or duration that is negative, NaN, Infinity or too large for a float
- `started_at` of 0, which would be stored as no `started_at`
- NaN or Infinity in a key the collector does not know
- a key the collector does not know that holds 64 or more levels of nested
  lists or objects

It also returns 400 when `started_at`, or `ended_at` when set, is out of
range, such as a time sent in milliseconds. `org-report --endpoint` can read
such a time, but commands run on the collector's store directory cannot.
`list` and `stats` would show the start time or duration as missing, and one
such `started_at` would stop the `tenant` commands and `org-report` for every
tenant in the store. A store written by an older collector, or edited by hand,
can still hold one. See [`tenant`](commands.md#tenant) for the fix.

A request that creates a session also gets 400 when its body has the reserved
key `_unknown_fields`. An update sets only metadata fields, such as `ended_at`
or `tool_calls`, and ignores other keys. The collector checks the metadata as
it would be after the update, so an update to a session whose stored metadata
is already bad gets 400 unless it fixes every bad field. An update cannot fix
a bad value in a key the collector does not know. A refused update changes
nothing, the tenant tag included.

The collector contract lets a collector refuse a few more
[bodies and lines](collector-contract.md#bodies-and-lines-a-receiver-may-refuse).
Of those, this collector refuses a bad `tenant_id`, a line without
`event_type`, and on a create the name `_unknown_fields`. That create gets
400 `_unknown_fields is a reserved key`. It measures a `tenant_id` after
trimming white space from both ends, as Python's `str.strip()` does, and
stores the trimmed value. It refuses one that is then empty, has more than
256 Unicode code points or holds a character of Unicode category Cc, so
`"x" * 256 + " "` is stored as 256 Unicode code points and `"\tteam\t"` as
`team`.
This applies to a session's `tenant_id` and to a line's. It stores the rest: it keeps the last value of
a repeated name, treats any other top-level name that starts with `_`, and
one that differs from a field only in letter case, such as `TENANT_ID`, as a
key it does not know, and fills in a missing `event_id` with an ID it makes
and a missing `timestamp` with the current time. An update ignores
`_unknown_fields`, as it ignores every key that is not a metadata field, and
a `POST /events` line keeps it.

It also keeps the shapes of a
[standalone report](collector-contract.md#standalone-check-reports) out of
sessions. `POST /sessions`, on a create and on an update, gets 400
`evidence requires a separate upload` when its `session_id` is a case code
(`ev1_` and 32 hex digits, in any letter case), when its `upload_tier` is
`evidence-only`, or when it has an `evidence` object with all four report
markers `version`, `chain_ok`, `matched_retries` and `clean_passes`. A
`POST /events` line with such a `session_id` is refused as
`invalid_session_id`, and one with such a top-level field as
`invalid_event`. An `evidence` field without all four markers is stored like
any other field.

GET session IDs are URL-decoded as one containment-safe path component, so
legacy IDs containing spaces, Unicode, or more than 128 characters remain
readable. POST routes retain the strict 1–128 character ASCII policy for new
session IDs.

`GET /sessions` leaves out a session whose `meta.json` is corrupt: not valid
JSON, not a JSON object, or nested more than 128 levels. `GET /sessions/<id>`
and `GET /sessions/<id>/events` answer 400 for it with
`{"error": "<message>"}`, the message the CLI prints. They answer the same 400
for an ID prefix whose only match is a corrupt session, not 404. See
[`list`](commands.md#list) for the fix.

They also answer 400 with `{"error": "<message>"}` for an ID prefix that
matches two or more sessions, as in
`{"error": "session ID prefix aaaa matches 2 sessions: aaaa111100000001, aaaa222200000002"}`.
An exact ID wins over a longer ID that starts with it. With `--dashboard`, the
session's events and its review, compare, share, and OTLP actions answer the
same way. See [Session IDs](commands.md#session-ids).

`GET /sessions/<id>` and `GET /sessions/<id>/events` answer 404 with
`{"error": "session not found: <id>"}`, as for a missing session, when the
session's directory or `meta.json` is a symlink, or its `meta.json` is not a
regular file. The collector does not follow the link, and `GET /sessions`
leaves the session out. The POST routes still refuse to write to it.

`GET /sessions/<id>/events` also answers 400 with `{"error": "<message>"}` when
an event names another session or tenant, or a line of `events.ndjson` is not
an event. `GET /sessions` still lists that session, so `org-report --endpoint`
stops with `collector request failed with HTTP 400` instead of reporting
without it. A `meta.json` whose `session_id` names another session counts as
corrupt. Before you rebuild it, see
[Sessions with mismatched or unreadable events](commands.md#sessions-with-mismatched-or-unreadable-events).

Upgrade the collector before its clients. A v0.106.0 or older collector
returns 400 for session metadata that contains `conversation_id`. See
[production.md](production.md#version-skew).

### Refused lines

When the collector refuses lines of a `POST /events` body, its response
lists them in `refused`, as the
[collector contract](collector-contract.md#refused-lines) describes:

```json
{"accepted": 1, "errors": 2, "refused": [{"line": 2, "code": "invalid_json"}, {"line": 3, "seq": 2, "code": "invalid_data"}]}
```

- `line` is the line's number in the request body, counting from 1. Only LF
  ends a line. A line that is empty or holds only spaces, tabs and CRs is
  skipped, neither stored nor refused, but it keeps its number.
- `seq` is there when the line has a `seq` that is a JSON integer from 1 to
  2^53 - 1.
- `refused` lists the first 100 refused lines, and `errors` counts them all.
  A response with no refused line has no `refused`.
- The list holds no text from the lines.
- The collector sends `refused` with or without `Agent-Strace-Contract`. The
  `agent-strace hook` commands, the Python integrations and
  `watch --stream-to` read only the status, so they work as before: each
  still counts a 202 as sent and prints nothing for it.

| The line | `code` |
|---|---|
| is not JSON, such as a line with U+2028 outside its strings | `invalid_json` |
| is JSON but not an object | `not_an_object` |
| has no `session_id`, or one that is not a string of 1 to 128 characters from `A-Z a-z 0-9 . _ -`, such as a number, `true` or `null` | `invalid_session_id` |
| has a `session_id` that is a standalone report case code, `ev1_` and 32 hex digits in any letter case | `invalid_session_id` |
| has a `data` that is not an object | `invalid_data` |
| has a `timestamp` that is not a Unix time in seconds | `invalid_timestamp` |
| has a `seq` that is not a JSON integer from 1 to 2^53 - 1, such as `0`, `2.0` or `"1"` | `invalid_seq` |
| has a `tenant_id` other than its session's | `tenant_mismatch` |
| has no `event_type` or an unknown one, nests more than 128 levels, or has a `tenant_id` that is not a string, is only white space, has more than 256 Unicode code points or holds a character of Unicode category Cc | `invalid_event` |
| is for a session that `agent-strace tenant delete` erased, or whose directory or `meta.json` is a symlink | `invalid_event` |
| has a top-level `upload_tier` of `evidence-only`, or an `evidence` object with all four report markers | `invalid_event` |
| is for a session whose stored files cannot be read, such as an `events.ndjson` with bytes that are not UTF-8, or a corrupt `meta.json` when the line has a `tenant_id` | `session_unreadable` |
| could not be written, such as to a read-only storage directory | `internal_error` |

For `internal_error`, the collector prints the cause to stderr with the
request ID.

Two kinds of line are handled differently from older collectors:

- A line whose `session_id` is not a string, such as `12345`, `true`,
  `false` or `null`, is refused and creates no session. Older collectors
  named a session by the value's Python text, such as `12345`, `True` or
  `None`, and then either stored the line there or left that session empty
  and refused the line.
- A line made of, or padded with, any of these 25 characters, which are
  white space to Python but not to JSON, is refused as `invalid_json`:
  U+000B, U+000C, U+001C to U+001F, U+0085, U+00A0, U+1680, U+2000 to
  U+200A, U+2028, U+2029, U+202F, U+205F and U+3000. Older collectors
  removed them from both ends of a line: they skipped a line made of them,
  and stored the event in a line padded with them. Inside a string and
  between tokens they are handled as before.

### Resent batches and counts

A `POST /events` line can carry `seq`: its line number in the client's own
`events.ndjson`, counting from 1. The collector stores each (session, `seq`)
once. A line whose `seq` a stored line of its session already has, from an
earlier POST or from earlier in the same one, counts in `accepted` and is not
stored again. So a client can resend a whole batch after a timeout or a cut
connection. A line without `seq` is stored each time it is sent, as before;
the hooks, the Python integrations and `watch --stream-to` send none. The
stored line keeps its `seq`, and `GET /sessions/<id>/events` returns it.

A `seq` must be an integer from 1 to 2^53 - 1. Any other value, such as a
string, `0`, a negative number, a number with a fraction or an exponent
(`2.0` and `1e0` included), a boolean, `null`, an array or an object, gets
the line refused: it is not stored, counts in `errors` and does not create a
session. The stderr line names the event type but never the value:

```
[server] Refused one tool_call event because its seq is not an integer from 1 to 2^53 - 1.
```

An integer of more than 4,300 digits is refused as `invalid_event` before its
`seq` is checked, as a line that does not parse: Python's JSON parser does not
read one that long. Its stderr line is the parse error, which does not quote
the number.

A repeat is checked like any other line first, so one that would be refused,
such as one whose `tenant_id` differs from its session's, is refused, not
accepted. A repeat never tags an untagged session with its `tenant_id`.

`GET /sessions/<id>` adds two fields to the stored metadata:

| Field | Value |
|---|---|
| `event_count` | The lines of the session's `events.ndjson` that read as events, split as `GET /sessions/<id>/events` splits them (a CR that is not part of a CRLF ends a line too), and the number that route returns when it can read every line. One unreadable line makes that route answer 400 |
| `max_seq` | The highest `seq` of those lines, `0` when none has one |

A client compares them with its own file to confirm an upload. `POST /sessions`
does not store `event_count` or `max_seq` from its body, and `GET /sessions`
does not list them, not even for a session whose `meta.json` holds them
because an older collector stored them from a `POST /sessions` body. When
`events.ndjson` is a symlink or not a regular file, such as a FIFO,
`GET /sessions/<id>` answers 400 (`session_unreadable`); when the collector
cannot read it, 500 with `the collector could not read the session`, and the
cause goes to stderr.

For a session, the collector keeps no file besides `meta.json` and
`events.ndjson`. It keeps, in memory, what each session's `events.ndjson`
holds: its count, its `seq` values, and the point up to which it has read
the file. The `seq` values are
kept as runs of consecutive numbers, 16 bytes per run, so a session numbered
1, 2, 3 and on takes one run however long it is. The first request about a
session after the collector starts reads its `events.ndjson` whole, which
takes about 2 seconds for a million events (170 MB) on a laptop. The server
answers one request at a time, so other requests wait for that read. Each
later request reads only the bytes added since: a batch of 10 lines takes
the same time and memory in a session of ten events or of a million.

The collector keeps at most 1,024 sessions, holding at most 1,000,000 runs
between them, about 16 MB. The session read least recently is dropped first
and read whole again the next time. A session whose `seq` values make more
than 1,000,000 runs is kept alone, so its runs can take more than 16 MB.
A batch that switches between it and another session reads it whole again
at each switch back.

Reading a session takes more memory than keeping it. For a session of
1,000,000 runs stored in falling `seq` order, on macOS, the Python
allocations peaked at about 44 MB and the process grew by about 55 MB, of
which it kept about 40 MB after the read: Python keeps memory it freed for
later use. Stored in rising order, the same session took about 16 MB in
Python and 11 to 15 MB more in the process.

Another program can write the same storage directory, such as a hook, a
second collector or `agent-strace tenant`. The collector reads only the lines
that program appends. It reads the whole file again when the file was
replaced, as agent-strace's own rewrites do, got shorter, kept its size but
was written since, as its mtime or ctime shows, or changed in the 4 KiB
before the point read. On Windows, where the ctime is the creation time, only
the mtime shows it. An edit in place more than 4 KiB before the point read, in
a file that also grew, goes unnoticed: the collector reads on from where it
stopped. A collector that restarts reads the files again, so it never stores a
`seq` twice.

The repeat check, the tag of an untagged session and the write hold the
store's write lock, so two collectors on one storage directory never both
store one `seq`, and a repeat never tags, where file locks work. Where the
lock file cannot be locked, as on some network file systems, the store
writes unlocked, as it does for every write, and two collectors can then
both store one `seq`.

### Request body limit

The collector reads a POST body only when its length is known first, and
refuses a body that is too large before it reads any of it. So one request
cannot make the collector hold more than the limit in memory.

| Request | Reply |
|---|---|
| `Content-Length` over the limit | `413` |
| No `Content-Length` | `411` |
| A `Transfer-Encoding` header, such as `chunked`, with or without `Content-Length` | `411` |
| A `Content-Length` that is not decimal digits, such as `-1`, `+5` or `0x10`, or more than one `Content-Length` header | `400` |
| A body that ends before `Content-Length` bytes arrive | `400`, and no event in it is stored |

Each reply is `{"error": "<message>"}`, or the
[error envelope](collector-contract.md#errors) with the code
`payload_too_large`, `length_required` or `invalid_request` when the request
sends `Agent-Strace-Contract: 1`. The collector closes the connection after
it. The 413 message names the limit. The checks come after
the `Origin` and `--auth-key` checks, so a request without the key still gets
401 or 403 first. Send `Content-Length: 0` with a POST that has no body.

The limit is 16 MiB (16777216 bytes) by default. Set another number of bytes
with `--max-body-bytes N` or `AGENT_STRACE_MAX_BODY_BYTES=N`. The flag wins
when both are set. The collector prints the limit when it starts, and refuses
to start when `AGENT_STRACE_MAX_BODY_BYTES` is not a whole number above 0.

The default leaves room for what the `agent-strace` clients send. A hook or a
Python integration sends one event per POST, and `watch --stream-to` sends up
to `--stream-batch-size` events (10 by default). A hook keeps at most 100,000
characters of a tool result (see [`hook`](commands.md#hook)), but a tool call
keeps its whole input, such as the text of a file the agent writes. A client
that sends a larger body gets 413, or a reset connection when the collector
closes it while the client is still sending. The hooks, the Python
integrations and `watch` print a line on stderr for either and go on, and no
event in that POST is stored, so one large event loses its whole `watch`
batch. If that happens, raise the limit or send smaller `watch` batches with
`--stream-batch-size`.

[`record-http`](commands.md#record-http) reads a POST body by the same status
rules, with its own `--max-body-bytes`. `AGENT_STRACE_MAX_BODY_BYTES` sets only the
collector's limit.

### Redaction of stored data

The collector redacts each event's `data` and four session metadata
fields before it stores them, with the same patterns as local capture,
whatever the client did before sending. In `data`, secrets become typed
markers such as `[REDACTED:github-token]`, and a run of 40 or more
lowercase hex characters, such as a commit ID, becomes
`[REDACTED:hex-token]`. An event whose `data` then holds a marker is
stored with `"redacted": true`. `POST /sessions`, on create and on update,
redacts `agent_name`, `command`, `attribution` and `tickets` the same way
and marks the session `redacted`. Other event and session fields, including
ones the collector does not know, are stored as sent. For each event or
session that it marks `redacted` and that was not marked already, the
collector prints one of these lines to stderr, without the value:

```
agent-strace: redacted secrets from trace event
agent-strace: redacted secrets from session metadata
```

[Secret redaction](security.md#secret-redaction) lists the patterns and
their exceptions, and the
[collector contract](collector-contract.md#optional-revision-evidence) says what
this does to `push --revision` IDs. Start the collector with
`AGENT_TRACE_NO_REDACT=1` to store data as clients send it.

---

## Multi-agent correlation

When multiple agents send to the same collector, sessions are linked via `parent_session_id` and `parent_event_id` in session metadata. Use `agent-strace replay --tree` or `agent-strace a2a-tree` to visualise the full call graph.

---

## Authentication

By default the server runs unauthenticated (local use). For any network-accessible deployment, enable API key auth:

```bash
# Generate a key
agent-strace server keygen
# → ast_a3f9b2c1d4e5f6a7b8c9d0e1f2a3b4c5

# Start server with key enforcement
agent-strace server --auth-key ast_a3f9b2c1d4e5f6a7b8c9d0e1f2a3b4c5

# Or via environment variable
AGENT_STRACE_AUTH_KEY=ast_a3f9b2c1d4e5f6a7b8c9d0e1f2a3b4c5 agent-strace server
```

Requests without a matching `Authorization: Bearer <key>` header receive `401 Unauthorized`. The server compares the header with the key in constant time. `--auth-key` is the server's only authentication; it has no SSO.

The key authorizes the entire collector instance; it is not scoped to a
`tenant_id`. Treat one collector and storage root as one organization boundary,
and run separate authenticated instances for organizations that must not access
one another. Tenant filters are customer-level scoping inside that boundary,
not an authorization mechanism.

### Organization reports from a collector

`agent-strace org-report --endpoint https://collector.example.com` reads the
existing `GET /sessions` and `GET /sessions/<id>/events` endpoints. It refuses
collectors that expose the session list without authentication. Supply the key
through `AGENT_STRACE_AUTH_KEY` or `--auth-key-file`; there is no literal key
flag, and `AGENT_STRACE_ENDPOINT` is deliberately ignored for this reporting
command.

The read client requires HTTPS except for loopback HTTP, rejects redirects and
credential-bearing URLs, disables ambient HTTP proxies, and applies bounded
response, session, event, line, nesting, and total-byte limits. `--ca-file`
trusts a private CA bundle, which replaces the system CA store, so include any
public CAs the collector also needs. `--allow-insecure-http` is an explicit opt-in for a
non-loopback test collector and should not be used on untrusted networks.

Collector reports use one metadata request followed by one event request for
each session selected after the month/team metadata filters. These N+1 reads
are bounded but are not a transactionally consistent snapshot; the generated
report records that limitation. See [Organization reporting](org-report.md).

**Client side:** set `AGENT_STRACE_AUTH_KEY` alongside `AGENT_STRACE_ENDPOINT` in the environment the agent starts from. The `agent-strace hook` commands and the Python integrations then add the `Authorization: Bearer` header to everything they send to the collector:

```bash
export AGENT_STRACE_ENDPOINT=https://collector.example.com
export AGENT_STRACE_AUTH_KEY=ast_a3f9b2c1d4e5f6a7b8c9d0e1f2a3b4c5
```

`agent-strace watch --stream-to` does not send an `Authorization` header and has no flag to add one, so a collector started with `--auth-key` rejects its requests with 401. Stream from `watch` only to a collector that runs without `--auth-key`.

Key format: `ast_` prefix + 32 hex characters. Generated with `secrets.token_hex(16)` — no new dependencies.

---

## Stop sending to a collector

Each way of sending has its own switch:

| To stop | Do this |
|---|---|
| Hooks and Python integrations streaming events | Unset `AGENT_STRACE_ENDPOINT` in the environment the agent starts from. The hooks then write to the local `.agent-traces/` again |
| Automatic uploads of new hook sessions | Run `agent-strace push off --all`. `agent-strace push off` in a directory excludes only that project, from manual and automatic uploads |
| Every `push` in one environment, such as a CI job | Set `AGENT_STRACE_PUSH=0`. `push` then stops with `Error: uploads disabled by AGENT_STRACE_PUSH.` and exits 1. `push --dry-run` stops the same way, and hooks queue no automatic upload |
| This machine's key | Run `agent-strace logout`. It keeps the project choices and sends no request |
| The key at the collector | Start `agent-strace server` with a new `--auth-key`. Every client then needs the new key |

`AGENT_STRACE_PUSH=0` does not stop hook streaming, and unsetting
`AGENT_STRACE_ENDPOINT` does not stop `push`. Product telemetry is separate:
see [Product telemetry](telemetry.md).

---

## Live streaming from watch

Stream events to the collector in real-time during a watched session:

```bash
agent-strace watch \
  --stream-to http://collector:4317/events \
  --stream-batch-size 20 \
  --stream-flush-interval 5.0 \
  SESSION_ID
```

HTTP failures are logged to stderr but never interrupt the watch loop. Each failure line, like the `[watch] Streaming events to` line at startup, names only the collector's `scheme://host[:port]`. Watch does not follow redirects, so pass the final URL, and it refuses a `--stream-to` URL that carries a user name or password. When watch stops, it waits up to 15 seconds for the last POST. See [Live OTLP streaming](production.md#live-otlp-streaming) for the startup checks, the stop wait, and `--stream-otlp`.

Upgrade `watch --stream-to` clients before or with the collector. A client
older than this release writes a NaN or infinite number in an event as a bare
token, and `watch --stream-to` sends that event with the `prev_hash` from the
client's session. The collector stores the number as `null`, so `verify` on the
collector's copy fails at that client's next event. The client's own copy
still verifies. What counts is the release that wrote the event, so a current
`watch` that streams events an older hook wrote has the same limit. The
`agent-strace hook` commands and the Python integrations do not have this
limit when they send to the collector themselves. They send each event with an
empty `prev_hash`, so the collector chains those events itself and they verify.
