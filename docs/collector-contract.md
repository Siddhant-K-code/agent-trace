# Collector wire contract

This page is the wire contract between agent-strace clients and a collector:
`agent-strace server` or any other program that receives sessions over HTTP.
Any language can implement it. Request and response fixtures in
[`examples/collector-contract/v1/`](https://github.com/Siddhant-K-code/agent-trace/tree/main/examples/collector-contract/v1)
let you test an implementation (see [Conformance fixtures](#conformance-fixtures)).

The clients are the `agent-strace hook` commands, the Python integrations,
`watch --stream-to` and `org-report --endpoint`. See [server.md](server.md)
for running `agent-strace server`, and
[ADR-0018](https://github.com/Siddhant-K-code/agent-trace/blob/main/ADRs/0018-collector-wire-contract.md)
for why the contract looks like this.

"Must", "should" and "may" are used as in RFC 2119. A **receiver** is the
collector that serves the contract. A **client** is a program that calls it.

---

## Version

This is contract version **1**.

- A client names the version it speaks in the `Agent-Strace-Contract: 1`
  request header.
- A receiver sends `Agent-Strace-Contract: 1` on every response except a
  framing refusal from its HTTP stack (see [Transport](#transport)). A client
  that gets no such header on a reply to a well-formed request is talking to
  a collector that predates the contract.
- A request that names a higher version is answered in the highest version the
  receiver speaks, and the response header says which.
- Version 1 can grow without a new number: new optional request fields, new
  response fields, new endpoints and new error or refusal codes. Clients
  ignore response fields they do not know. Removing or renaming a field, or
  changing its type or meaning, needs version 2.

## Transport

- HTTP/1.1 or HTTP/1.0 with JSON bodies in UTF-8 (ADR-0006: no gRPC). Use
  HTTPS for anything that is not loopback.
- The client is given a base URL, such as `https://collector.example.com`, and
  appends the paths below to it. A receiver treats one trailing `/` on a path
  as absent.
- Clients do not follow redirects. A receiver answers on the URL it was asked.
- A session ID in a path is one percent-encoded path segment.
- Authentication is `Authorization: Bearer <key>`. A receiver that requires a
  key answers 401 `unauthorized` without it, and stores nothing.
- Clients are not browsers and never send `Origin`. A receiver may refuse a
  write that carries `Origin` with 403 `forbidden`. `agent-strace server`
  refuses every such POST.
- A POST body needs one `Content-Length` of decimal digits; send
  `Content-Length: 0` for an empty body. A request with `Transfer-Encoding`,
  such as `chunked`, or without `Content-Length` gets 411 `length_required`;
  one with both `Transfer-Encoding` and `Content-Length` may get 400 instead.
  A `Content-Length` that is not decimal digits, or two or more with
  different values, gets 400 `invalid_request`. Repeated `Content-Length`
  headers with the same value may be taken as one ([RFC 9110, section
  8.6](https://www.rfc-editor.org/rfc/rfc9110#section-8.6)) or refused with
  400; `agent-strace server` refuses them. A body over the receiver's limit
  gets 413 `payload_too_large` before any of it is read. A receiver may close
  the connection after any of these replies.
- Many HTTP stacks refuse malformed framing before the receiver's own code
  sees the request: a malformed or conflicting `Content-Length`, a
  `Transfer-Encoding` they do not support, a body over their own size limit,
  or headers that are too large.
  Such a reply comes in the stack's own format and may lack the error
  envelope, `X-Request-Id` and `Agent-Strace-Contract`. A client takes its
  meaning from the status code alone.

### Request headers

| Header | Sent by | Meaning |
|---|---|---|
| `Authorization` | every request, when the receiver has a key | `Bearer <key>` |
| `Content-Type` | POST | `application/json` for `/sessions`, `application/x-ndjson` for `/events` |
| `Agent-Strace-Contract` | clients of this contract | the contract version, `1` |
| `X-Request-Id` | optional | the client's ID for this request |
| `traceparent`, `tracestate` | optional | W3C Trace Context of the client's own trace |

### Request IDs and trace context

- A receiver sends `X-Request-Id` on every response, errors included,
  except a framing refusal from its HTTP stack (see
  [Transport](#transport)).
- A usable `X-Request-Id` is one header of 1 to 128 characters from
  `A-Z a-z 0-9 . _ : / + = -`. When the request has one, the receiver sends
  the same value back. It may instead replace it with an ID it makes, for
  example when the value looks like a credential and must not be logged, and
  then sends the ID it used. Without a usable one, the receiver makes a new ID
  with the same characters and sends that.
- A client reads the request ID from the response and does not assume it is
  the one it sent. `agent-strace server` echoes every usable ID and makes 32
  lowercase hex characters.
- The error envelope's `request_id` is the response's `X-Request-Id`. A
  receiver should log it with the error, so a user can quote it.
- A receiver accepts `traceparent` and `tracestate` and may use them for its
  own tracing. It never fails a request because they are missing or
  malformed, and they never change what is stored.

---

## Endpoints

| Method | Path | Answer |
|---|---|---|
| `GET` | `/health` | `200` `{"status": "ok"}` |
| `POST` | `/sessions` | `200` `{"session_id": "<id>", "status": "ok"}` |
| `POST` | `/events` | `200` or `202` `{"accepted": N, "errors": M}` |
| `GET` | `/sessions` | `200` JSON array of session metadata |
| `GET` | `/sessions/<id>` | `200` session metadata with `event_count` and `max_seq` |
| `GET` | `/sessions/<id>/events` | `200` NDJSON, the session's stored lines |
| `DELETE` | `/sessions/<id>` | `200` `{"session_id": "<id>", "deleted": true}` |
| `DELETE` | `/sessions?confirm=all` | `200` `{"deleted": N}` |

Every JSON answer is `Content-Type: application/json`; the event stream is
`application/x-ndjson`. A receiver may add fields to any answer.
[What agent-strace server implements](#what-agent-strace-server-implements)
lists the parts that server does not serve yet.

### GET /health

Answers `200` with `{"status": "ok"}` while the receiver can take requests. A
receiver may serve it without a key. `agent-strace server` requires the key
when it has one, and adds `"sessions": N`.

### POST /sessions

Creates a session, or updates the one with that `session_id`. The body is one
JSON object: the session metadata, as in the
[`meta.json` schema](trace-schema.md), plus the
[contract session fields](#session-fields).

- `session_id` is required: 1 to 128 characters from `A-Z a-z 0-9 . _ -`.
- A create stores the fields it is sent. A field the receiver does not know is
  accepted; a receiver may keep or drop it.
- An update sets only the fields it is sent. Fields it leaves out keep their
  stored values.
- Once a session has a `tenant_id`, an update that changes or clears it gets
  409 `conflict` and changes nothing. `tenant_id` is a tag inside one
  organization's collector, not an authorization boundary; in `agent-strace
  server` one key reads and writes every tenant's sessions (see
  [server.md](server.md#authentication)).
- A body that is not a JSON object, has no `session_id`, has an invalid ID or
  holds a field of the wrong type gets 400 `invalid_request` and changes
  nothing.

```http
POST /sessions HTTP/1.1
Content-Type: application/json
Agent-Strace-Contract: 1
X-Request-Id: 7d2c0f9e-session-start

{"session_id": "contract-session-1", "started_at": 1767225600, "agent_name": "claude-code",
 "upload_tier": "metadata", "research_opt_in": false}
```

```http
HTTP/1.1 200 OK
Content-Type: application/json
X-Request-Id: 7d2c0f9e-session-start
Agent-Strace-Contract: 1

{"session_id": "contract-session-1", "status": "ok"}
```

### POST /events

The body is NDJSON: one event object per line, as in the
[event schema](trace-schema.md), plus `seq`. Each LF ends a line. A line
that is empty or holds only JSON white space (space, tab and CR) is skipped:
it is neither stored nor refused, but it keeps its number. Every other line
is stored or refused on its own. The answer is `{"accepted": N, "errors": M}`:
`200` when every line was accepted, `202` when one or more was refused. A
refused line is not stored, and the answer lists it in `refused` (see
[Refused lines](#refused-lines)). Lines are refused when they are not a JSON
object or have an invalid `session_id`, a `data` that is not an object, a
`timestamp` that is not a Unix time in seconds, or an invalid `seq`;
[server.md](server.md#api-reference) lists the other limits of
`agent-strace server`.

- **`seq`** is the event's line number in the client's local `events.ndjson`,
  counting from 1. It is a JSON integer from 1 to 2^53 - 1, written with
  digits only (`2`, not `2.0` or `2e0`). A string, `0`, a negative number, a
  fraction or a boolean makes the line refused; a receiver may read `2.0` as
  `2`, since some JSON parsers cannot tell them apart. Clients should not send
  `"seq": null`.
- A receiver stores each (`session_id`, `seq`) once. A line whose pair is
  already stored, from an earlier batch or earlier in the same batch, counts
  as accepted and is not stored again. A client can therefore resend a whole
  batch after a timeout or a cut connection.
- A line without `seq` is stored each time it is sent, as clients older than
  the contract expect.
- A line whose `tenant_id` differs from its session's is refused, and counts
  in `errors`.
- `prev_hash`: a client should leave it out. The receiver chains the lines it
  stores, in the order it stores them, so `agent-strace verify` passes on the
  stored copy. `agent-strace server` keeps a `prev_hash` a client sends, as
  `watch --stream-to` does.
- A receiver should create a session that `POST /sessions` did not create
  first; the hooks and integrations rely on it. A client of this contract
  sends `POST /sessions` first.

```http
POST /events HTTP/1.1
Content-Type: application/x-ndjson
Agent-Strace-Contract: 1

{"event_type":"session_start","timestamp":1767225600,"event_id":"e1","session_id":"contract-session-1","data":{},"seq":1}
{"event_type":"tool_call","timestamp":1767225601,"event_id":"e2","session_id":"contract-session-1","data":{"tool_name":"Bash"},"seq":2}
```

```json
{"accepted": 2, "errors": 0}
```

### GET /sessions

Answers a JSON array with the metadata of every session the key can read. The
order is not defined; sort on the client.

### GET /sessions/<id>

Answers the session's metadata as stored, plus two fields the receiver
computes:

| Field | Meaning |
|---|---|
| `event_count` | Number of event lines stored for the session |
| `max_seq` | Highest `seq` stored for the session, `0` when none has one |

A client compares them with its local file to confirm an upload: when
`event_count` and `max_seq` match what it sent, every line arrived once. A
receiver ignores `event_count` and `max_seq` in a `POST /sessions` body.

An unknown ID answers 404 `not_found`. Clients send full IDs. `agent-strace
server` also accepts a unique ID prefix and answers 400 `invalid_request` for
one that matches two or more sessions.

### GET /sessions/<id>/events

Answers the session's stored lines as NDJSON, in the order they were stored.
Each line carries the `seq` it was sent with, when it had one. A receiver
never adds content a client did not send, so a session uploaded with only
metadata comes back with only metadata. An unknown ID answers 404
`not_found`.

### DELETE /sessions/<id>

Deletes the session's metadata and events. Answers
`{"session_id": "<id>", "deleted": true}`. An unknown ID, or one already
deleted, answers 404 `not_found`; a client retrying a delete treats that as
done. The ID must be exact: a receiver does not delete by prefix.

### DELETE /sessions

Deletes every session the key can list with `GET /sessions`, and nothing
else. In `agent-strace server` that is every session in the collector, of
every tenant. The query must be `?confirm=all`. Without it the receiver answers 400
`invalid_request` and deletes nothing, so a client bug that drops the session
ID from `DELETE /sessions/<id>` cannot delete everything. Answers
`{"deleted": N}` with the number of sessions deleted, `0` when there were
none.

---

## Session fields

A receiver accepts and stores these optional fields on `POST /sessions`, on
create and on update, and returns them from `GET /sessions` and
`GET /sessions/<id>`. They are new fields: no existing field is renamed or
removed.

| Field | Type | Meaning |
|---|---|---|
| `upload_tier` | string | How much of the session the client uploads: `metadata` (event types, timing, IDs and counts, with content values replaced by `[OMITTED]`) or `content` (the whole session after a sanitizer). A receiver stores another value as given. |
| `research_opt_in` | boolean | The user agreed that the session may be used for research. Absent means no. |
| `local_chain_ok` | boolean | `agent-strace verify` passed on the client's copy before upload. |
| `sanitizer` | string | Name of the sanitizer that rewrote the session before upload. |
| `sanitizer_version` | string | Version of that sanitizer. |

A sanitized event may also carry `sanitizer` and `sanitizer_version`; a
receiver stores them with the line like any other event field.

Events and metadata otherwise follow the
[public trace schema](trace-schema.md). Trace schema v1 describes the files
on disk and does not list `seq` or the fields above.

## Refused lines

A `POST /events` answer lists the lines it refused in `refused`, so a client
can tell its user which lines were not stored and why:

```json
{
  "accepted": 2,
  "errors": 3,
  "refused": [
    {"line": 2, "code": "invalid_json"},
    {"line": 4, "seq": 3, "code": "invalid_timestamp"},
    {"line": 5, "seq": 4, "code": "tenant_mismatch"}
  ]
}
```

- A receiver lists each refused line in `refused`, in the order of the body,
  up to 100 of them. When more than 100 lines are refused, it lists the
  first 100, and `errors` still counts every refused line. A batch of at
  most 100 lines has every refused line listed.
- A receiver leaves `refused` out when no line was refused.
- An answer whose `errors` is above 0 and that has no `refused` comes from a
  receiver that predates this rule.
- A line with more than one problem gets the code of one of them.
- An entry holds no text from the line. Its keys are:

| Key | Present | Meaning |
|---|---|---|
| `line` | always | The line's number in the request body, counting from 1. Each LF ends a line, and a skipped line keeps its number |
| `seq` | when the line has a valid `seq` | The line's `seq`. Lines without `seq` are common (the hooks send none), so `line` is what names a refused line |
| `code` | always | One of the refusal codes below |

A client shows its user the refused lines by code. To retry, it resends only
the refused lines whose code allows it, not the batch: an accepted line
without `seq` is stored again each time it is sent.

### Refusal codes

| Code | Meaning | Retry |
|---|---|---|
| `invalid_json` | The line is not valid JSON | No; fix the line |
| `not_an_object` | The line is JSON but not an object, such as an array | No; fix the line |
| `invalid_session_id` | No `session_id`, or one that is not a string of 1 to 128 characters from `A-Z a-z 0-9 . _ -` | No; fix the line |
| `invalid_data` | `data` is there but is not an object | No; fix the line |
| `invalid_timestamp` | `timestamp` is there but is not a Unix time in seconds | No; fix the line |
| `invalid_seq` | `seq` is there but is not valid (see [POST /events](#post-events)) | No; fix the line |
| `tenant_mismatch` | `tenant_id` differs from its session's | No; fix the line |
| `invalid_event` | Any refusal that no other code names, including one for a limit of the receiver's own | No |
| `session_unreadable` | The stored session cannot take the line, such as one whose stored events cannot be read | After the receiver's operator repairs the session |
| `internal_error` | The receiver failed to store the line | Yes, with backoff |

A client that gets a refusal code it does not know shows it as it is and
does not resend the line. `session_unreadable` and `internal_error` mean for
one line what they mean as [error codes](#codes).

## Errors

An error answer is JSON:

```json
{
  "error": {
    "code": "rate_limited",
    "message": "too many requests",
    "request_id": "4bf92f35-77b3-4da6-a3ce-929d0e0e4736",
    "retry_after": 60
  }
}
```

| Key | Present | Meaning |
|---|---|---|
| `code` | always | One of the public codes below |
| `message` | usually | Text for a person. Clients show it and never parse it |
| `request_id` | always | The response's `X-Request-Id` |
| `retry_after` | with 429; with 503 when the receiver knows | Whole seconds to wait before retrying; the `Retry-After` header carries the same value |

A receiver sends this envelope to a request with `Agent-Strace-Contract: 1`,
except in a framing refusal from its HTTP stack (see [Transport](#transport)).
Without that header a receiver may send the older body
`{"error": "<message>"}`, which `agent-strace server` keeps for clients that
predate the contract. A client accepts both, and takes the code from the
status when `error` is a string.

Errors never carry internal details: no stack traces, file paths, host names,
software versions, query text, or other tenants' IDs. A 5xx message says only
that the receiver failed; the details go to the receiver's own log under the
request ID.

### Codes

| Code | Status | Meaning | Retry |
|---|---|---|---|
| `invalid_request` | 400 | The request is malformed or fails validation: not JSON, missing `session_id`, an invalid ID, a field of the wrong type, a `Content-Length` that is not decimal digits or two that differ, `DELETE /sessions` without `confirm=all` | No; fix the request |
| `session_unreadable` | 400 | The stored session cannot be served, such as a corrupt `meta.json` or events that name another session | No |
| `unauthorized` | 401 | No key, or a key the receiver does not accept | No; fix the key |
| `forbidden` | 403 | The key cannot do this, or the request came from a browser | No |
| `not_found` | 404 | No such session for this key, or no such path | No |
| `method_not_allowed` | 405 | The path exists but not with this method | No |
| `conflict` | 409 | The request conflicts with what is stored, such as a change of `tenant_id` | No |
| `length_required` | 411 | A POST without `Content-Length`, or with `Transfer-Encoding` such as `chunked` | No; resend with `Content-Length` |
| `payload_too_large` | 413 | The body is over the receiver's limit; send smaller batches | After splitting |
| `rate_limited` | 429 | Too many requests | After `retry_after` |
| `quota_exceeded` | 429 | The caller's quota, such as sessions per day or storage, is used up | After `retry_after` |
| `internal_error` | 500 | The receiver failed | Yes, with backoff |
| `not_implemented` | 501 | The receiver does not implement this endpoint | No |
| `unavailable` | 503 | The receiver is down for a while, such as for maintenance | After `retry_after`, or with backoff |

A client that gets a code it does not know acts on the status: retry 429, 500,
502, 503 and 504 with backoff; do not retry other 4xx. A collector that
predates an endpoint can answer 404, 405 or 501 for it, possibly without the
envelope; a client treats all three as "not supported here".

---

## Conformance fixtures

The fixtures are JSON files in
[`examples/collector-contract/v1/`](https://github.com/Siddhant-K-code/agent-trace/tree/main/examples/collector-contract/v1).
`manifest.json` lists them in order and holds what a runner needs:

| Key | Meaning |
|---|---|
| `version` | The contract version the fixtures test |
| `request_headers` | Headers every request sends. `{credential}` is the receiver's key, `{fixture}` the fixture name and `{step}` the step number from 1 |
| `request_id_pattern` | What a response's `X-Request-Id` must match |
| `error_codes` | Each public code and its status |
| `refusal_codes` | Each refusal code for a line of `POST /events` |
| `refused_limit` | The most entries one `refused` list holds |
| `capabilities` | Optional receiver behaviors a fixture can require, each with what it means |
| `fixtures` | The fixture files |

Each fixture is one object:

```json
{
  "name": "post-sessions-create",
  "summary": "POST /sessions creates a session that GET /sessions/<id> reads back.",
  "steps": [
    {
      "request": {"method": "POST", "path": "/sessions",
                  "headers": {"Content-Type": "application/json"},
                  "json": {"session_id": "contract-session-1", "started_at": 1767225600}},
      "response": {"status": 200, "json": {"session_id": "contract-session-1", "status": "ok"}}
    }
  ]
}
```

A fixture may also have `requires`: a list of names from `capabilities`.
It tests behavior that a conforming receiver may lack, such as echoing the
client's request ID (`echo-request-id`). A runner for a receiver without
one of them skips the fixture and says which. `agent-strace server` has every
capability in the manifest.

To run a fixture:

1. Start a fresh receiver with no sessions that requires a key.
2. For each step in order, send the request. Its headers are
   `request_headers` with the step's `headers` on top; a step header set to
   `null` is not sent, and one set to a list of strings is sent once for each
   item, in order. The body is `json` (one JSON value), `ndjson` (each item
   as one line ending in `\n`), `text` (sent as is) or nothing. Send
   `Content-Length` for the body yourself, except when the step sets
   `Content-Length` or `Transfer-Encoding`: then send its headers and its
   body bytes exactly as given, without framing the body.
3. Check the response:
    - `status` is equal.
    - Each header in `headers` appears once and matches.
    - `json` matches the body; `ndjson` matches the list of non-empty body
      lines, each parsed as JSON.
    - With `"status_only": true`, check only `status` and skip steps 4 and 5. The
      step tests a framing error or a size limit that the receiver's HTTP
      stack may refuse in its own format (see [Transport](#transport)); a reply with the envelope
      passes too.
4. Check the rules for every response: one `X-Request-Id` that matches
   `request_id_pattern` and, for a receiver with `echo-request-id`, equals the
   one sent when the request sent a usable one; `Agent-Strace-Contract` equal
   to `version`; and for a status of
   400 or more, a body that is the error envelope with only the keys above, a
   `code` whose status in `error_codes` is the response status, and a
   `request_id` equal to the `X-Request-Id` header.
5. For a `200` or `202` answer to `POST /events`, check `refused` against
   `errors`. It is absent when `errors` is 0 and present when `errors` is
   above 0: an array of `errors` or `refused_limit` entries, whichever is
   fewer, in increasing `line` order. Each entry has only the keys in
   [Refused lines](#refused-lines): a `line` that is an integer from 1, a
   `code` from `refusal_codes`, and any `seq` an integer from 1 to
   2^53 - 1.

Matching: an object in the fixture matches an object that has at least its
keys, each matching, except a key whose value is `{"$absent": true}`, which
the object must not have. An array matches an array of the same length, item by
item. `{"$type": "string"}` matches any value of that JSON type (`string`,
`number`, `integer`, `boolean`, `null`, `object` or `array`); with
`"$pattern"` the string must also contain a match of that regular
expression. Patterns use only syntax that RE2, ECMAScript and Python share.
Other values must be equal, and numbers compare by value.

A fixture with `pending` is part of the contract, but `agent-strace server`
does not implement it yet; its test skips it with that reason. Other
receivers run every fixture whose `requires` they meet.

| Fixture | Checks |
|---|---|
| `health` | `GET /health` |
| `request-id-echo` | A usable `X-Request-Id` is echoed, also in the error envelope; requires `echo-request-id` |
| `request-id-generated` | A missing or unusable `X-Request-Id` is replaced |
| `traceparent` | A valid or malformed `traceparent` never fails a request |
| `contract-version` | A request for version 2 is answered in version 1 |
| `auth-required` | No key or a wrong key gets 401 and stores nothing |
| `post-sessions-create` | Create, then read back |
| `post-sessions-update` | An update sets only the fields it sends |
| `post-sessions-contract-fields` | The contract session fields are stored on create |
| `post-sessions-contract-fields-update` | The contract session fields are stored on update |
| `post-sessions-unknown-field` | An unknown field is accepted |
| `post-sessions-missing-session-id` | 400 without `session_id` |
| `post-sessions-invalid-json` | 400 for a body that is not JSON |
| `post-sessions-not-an-object` | 400 for a JSON array |
| `post-sessions-invalid-session-id` | 400 for an ID with `/` or over 128 characters |
| `post-sessions-tenant-conflict` | 409 for a change of `tenant_id` |
| `post-sessions-ignores-counts` | `event_count` and `max_seq` cannot be set |
| `post-events-batch` | A batch is stored, and read back with `seq`; the answer has no `refused` |
| `post-events-partial` | 202 when some lines are refused |
| `post-events-without-seq` | A line without `seq` is stored each time it is sent |
| `post-events-refused-lines` | `refused` names each refused line by `line`, with its `seq` when it has a valid one, and a code for each rule; skipped lines keep their numbers |
| `post-events-refused-limit` | `refused` lists the first 100 of 101 refused lines |
| `post-length-required` | 411 for a POST with `Transfer-Encoding`; status only |
| `post-payload-too-large` | 413 for a `Content-Length` over the limit, before the body is read; status only |
| `post-invalid-content-length` | 400 for a `Content-Length` that is not decimal digits, or two that differ; status only |
| `post-events-duplicate-seq` | A repeated (`session_id`, `seq`) is accepted once |
| `post-events-invalid-seq` | A `seq` that is not an integer from 1 is refused |
| `post-events-refused-invalid-seq` | A line refused for its `seq` is listed as `invalid_seq`, without the `seq` |
| `get-sessions-list` | `GET /sessions` |
| `get-session-counts` | `event_count` and `max_seq`, before and after a repeat |
| `get-session-not-found` | 404 for an unknown session |
| `get-session-events-not-found` | 404 for an unknown session's events |
| `unknown-route` | 404 for a path outside the contract |
| `delete-session` | Delete one session; a second delete gets 404 |
| `delete-sessions` | `DELETE /sessions` needs `confirm=all` |
| `delete-requires-auth` | A delete without the key gets 401 |

`tests/test_collector_contract.py` runs the fixtures against
`agent-strace server`:

```bash
python -m unittest discover -s tests -p 'test_collector_contract.py' -v
```

## What agent-strace server implements

`agent-strace server` serves version 1 except:

| Part | Status | Fixtures skipped |
|---|---|---|
| Store each (`session_id`, `seq`) once | Pending: today every line is stored | `post-events-duplicate-seq` |
| Refuse a `seq` that is not an integer from 1 | Pending: today `seq` is kept as sent, whatever its value | `post-events-invalid-seq`, `post-events-refused-invalid-seq` |
| `event_count` and `max_seq` on `GET /sessions/<id>` | Pending | `get-session-counts`, `post-sessions-ignores-counts` |
| `DELETE /sessions/<id>` and `DELETE /sessions` | Pending: today it answers 501 `not_implemented` | `delete-session`, `delete-sessions`, `delete-requires-auth` |
| Contract session fields on update | Pending: a create stores them, an update ignores them | `post-sessions-contract-fields-update` |

It also keeps the older error body for requests without
`Agent-Strace-Contract`, and keeps `seq` and the contract session fields in
`events.ndjson` and `meta.json` as sent. Trace schema v1 does not list them,
so `agent-strace validate` reports such a session as `schema_invalid`.

Its Python `http.server` base answers a few errors before it has read the
request headers, so it cannot see `Agent-Strace-Contract` and sends an HTML
page instead of the envelope: 400 for a malformed request line, 414 for a
request line over 64 KiB, 431 for a header line that is too long or too many
headers, and 505 for an HTTP version of 2.0 or later. On Python 3.12 and
older, 3.13 before 3.13.15 and 3.14 before 3.14.7, the 505 and most 400s for
a malformed request line are the page alone, without a status line or
headers. An HTTP/0.9 request has no headers, so it gets the older body
too. Every other error, the 501 for a
method it does not serve (such as `PUT`) included, uses the envelope when the
request named the contract. That includes the framing errors its own code
refuses, such as a `Content-Length` that is not decimal digits.
