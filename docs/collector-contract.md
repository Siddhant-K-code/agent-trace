# Collector wire contract

This page is the wire contract between agent-strace clients and a collector:
`agent-strace server` or any other program that receives sessions over HTTP.
Any language can implement it. Request and response fixtures in
[`examples/collector-contract/v1/`](https://github.com/Siddhant-K-code/agent-trace/tree/main/examples/collector-contract/v1)
let you test an implementation (see [Conformance fixtures](#conformance-fixtures)).

The clients are the `agent-strace hook` commands, the Python integrations,
`watch --stream-to`, `org-report --endpoint`, `login` and `push`. See [server.md](server.md)
for running `agent-strace server`,
[ADR-0018](https://github.com/Siddhant-K-code/agent-trace/blob/main/ADRs/0018-collector-wire-contract.md)
for why the contract looks like this, and [push-files.md](push-files.md) for
the files `login` and `push` keep on the client: `push.json` and the upload
ledger.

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
- Version 1 may also let a receiver refuse the bodies and lines in
  [Bodies and lines a receiver may refuse](#bodies-and-lines-a-receiver-may-refuse),
  with an existing code: `invalid_request` for a body and `invalid_event`
  for a line.
- Version 1 may also require a receiver to refuse, or fill in, a line that
  [trace schema v1](trace-schema.md) already makes invalid, such as one
  without `event_type`, which every receiver refuses.
  [GET /sessions/<id>/events](#get-sessionsevents) says what each stored
  line has, and [POST /events](#post-events) which lines are refused. A
  client sends `event_type`, `event_id` and `timestamp` on every line.
- Version 1 may also require a receiver that stores a body or line that
  repeats a name to read it back with one of its values, as
  [GET /sessions/<id>](#get-sessions_1) and
  [GET /sessions/<id>/events](#get-sessionsevents) say. RFC 8259 asks this
  of the names in a JSON object, and I-JSON (RFC 7493) requires it of its
  messages.

## Transport

- HTTP/1.1 or HTTP/1.0 with JSON bodies in UTF-8 (ADR-0006: no gRPC). Use
  HTTPS for anything that is not loopback.
- A session read names each member once in every object: the answers of
  `GET /sessions` and `GET /sessions/<id>`, and every line of
  `GET /sessions/<id>/events`. Every other JSON answer, error envelopes
  included, should too
  ([RFC 8259, section 4](https://www.rfc-editor.org/rfc/rfc8259#section-4)).
- The client is given a base URL, such as `https://collector.example.com`, and
  appends the paths below to it. A receiver treats one trailing `/` on a path
  as absent.
- Clients do not follow redirects. A receiver answers on the URL it was asked.
- A session ID in a path is one percent-encoded path segment.
- Authentication is `Authorization: Bearer <key>`. A receiver that requires a
  key answers 401 `unauthorized` without it, and stores nothing. A receiver
  that offers [sign-in](#sign-in) needs no key on its two paths.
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
| `Authorization` | every request except [sign-in](#sign-in), when the receiver has a key | `Bearer <key>` |
| `Content-Type` | POST | `application/json` for `/sessions` and sign-in, `application/x-ndjson` for `/events` |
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
| `POST` | `/evidence` | Optional [standalone report](#standalone-check-reports) |
| `GET` | `/evidence/<id>` | Standalone report by case code on the built-in server |
| `POST` | `/sessions` | `200` `{"session_id": "<id>", "status": "ok"}` |
| `POST` | `/events` | `200` or `202` `{"accepted": N, "errors": M}`, with `refused` when a line was refused |
| `GET` | `/sessions` | `200` JSON array of session metadata |
| `GET` | `/sessions/<id>` | `200` session metadata with `event_count` and `max_seq` |
| `GET` | `/sessions/<id>/events` | `200` NDJSON, the session's stored lines |
| `DELETE` | `/sessions/<id>` | `200` `{"session_id": "<id>", "deleted": true}` |
| `DELETE` | `/sessions?confirm=all` | `200` `{"deleted": N}` |
| `POST` | `/auth/device` | `200` with a `device_code` and a `user_code`; [sign-in](#sign-in) only |
| `POST` | `/auth/token` | `200` with a key once the user approves; sign-in only |

Every JSON answer is `Content-Type: application/json`; the event stream is
`application/x-ndjson`. A receiver may add fields to any answer.
[What agent-strace server implements](#what-agent-strace-server-implements)
lists the parts that server does not serve.

### Standalone check reports

This optional extension accepts a single client observation through
`POST /evidence`. It uses the usual authentication and contract headers.
The UTF-8 JSON body is at most 4096 bytes or a smaller configured limit.
The [example](https://github.com/Siddhant-K-code/agent-trace/blob/main/tests/fixtures/evidence-only.json)
shows every permitted field. Reject duplicates, missing fields, unknown
members, fractions, exponents and negative counts. No event rows are sent.

The three top-level keys are `session_id` (a newly generated case code
matching `ev1_[0-9a-f]{32}`, never the recording ID), `upload_tier`
(`evidence-only`) and `evidence`. Reserve this case namespace for reports.
The exact members of `evidence` follow.

| Field | Interpretation |
| --- | --- |
| `version` | Integer 1 |
| `chain_ok` | Boolean. Local chain consistent, without an external trust anchor |
| `ended` | Boolean. The last complete event was a session end |
| `gaps` | Tool calls with no unique outcome plus unpaired result events |
| `errors` | Recorded error events. One that records a check's outcome also counts in `failed` or `unknown`, and one with incomplete check evidence in `unclassified` |
| `unclassified` | Calls with incomplete check evidence, including multiple runners or a passing test inside a failed shell command. They can overlap classified results and cannot earn retry credit |
| `passed`, `failed`, `unknown` | Linked locally classified check outcomes |
| `matched_retries` | Failures followed directly for that runner by a passing comparison with the same recorded command, explicit context fields and literal test selection. Both [comparisons](#optional-verification-evidence) must read `same`, so a command that runs `export` or `source` first, or a retry after such a call in a shell that stays open, earns none |
| `later_edits` | Matched retries with a visible write after the retry began, including overlapping edits |
| `clean_passes`, `clean_retries` | Passes and the matched subset with consistent local chains and matching clean before and after snapshots |
| `stale_passes` | Passes with an overlapping or later visible write |

Each count is a decimal integer from 0 to 50,000. The three outcome
counts sum to at most 50,000. Each matched retry accounts for one failure
and one pass. Clean and stale counts are subsets of their respective
passes and retries, including among non-retry passes. Clean counts require
`chain_ok`. An edit can occur after clean snapshots, so those counts can
overlap. Shell writes, intervening environment changes and uncaptured
actions may be invisible. A match cannot prove which files a test exercised.

Return `200` with `{"session_id": "<same case code>", "status": "ok"}`.
Identical retries are idempotent. Refuse a changed report under the same
code with `409`. Clients require a matching receipt and must never fall
back to `POST /events` or `POST /sessions` after a refusal.

The built-in server also serves `GET /evidence/<case code>` with the
stored envelope, `404` for an absent report, or `400` for a path that is
not a case code. It stores the record separately from sessions. See
[retention](security.md#standalone-reports) and
[server.md](server.md#api-reference).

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
  accepted; a receiver may keep or drop it. The only names a receiver may
  refuse instead are those in
  [Bodies and lines a receiver may refuse](#bodies-and-lines-a-receiver-may-refuse).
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
object or have no `event_type`, an invalid `session_id`, a `data` that is
not an object, a `timestamp` that is not a Unix time in seconds, or an
invalid `seq`. A receiver may also refuse the lines in
[Bodies and lines a receiver may refuse](#bodies-and-lines-a-receiver-may-refuse);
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
order is not defined; sort on the client. Each session names each member once
in every object, as in [GET /sessions/<id>](#get-sessions_1).

### GET /sessions/<id>

Answers the session's metadata as stored, plus two fields the receiver
computes:

| Field | Meaning |
|---|---|
| `event_count` | Number of event lines stored for the session |
| `max_seq` | Highest `seq` stored for the session, `0` when none has one |

A client compares them with its local file to confirm an upload: when
`event_count` and `max_seq` match what it sent, every line arrived once.
[`agent-strace push`](commands.md#push) is the agent-strace client that
uploads this way. A
receiver ignores `event_count` and `max_seq` in a `POST /sessions` body.

The answer names each member once in every object. A receiver that stores a
body that repeats a name keeps one of its values (see
[Bodies and lines a receiver may refuse](#bodies-and-lines-a-receiver-may-refuse)).

An unknown ID answers 404 `not_found`. Clients send full IDs. `agent-strace
server` also accepts a unique ID prefix and answers 400 `invalid_request` for
one that matches two or more sessions.

### GET /sessions/<id>/events

Answers the session's stored lines as NDJSON, in the order they were stored.
Each line carries the `seq` it was sent with, when it had one. Each line has
`event_type`, `event_id` and `timestamp`, and one value for each name in
every object. A receiver never adds content a client did not send, so a
session uploaded with only metadata comes back with only metadata. The one
exception: a receiver that stores a line without `event_id` or `timestamp`
fills in the missing field (see
[Bodies and lines a receiver may refuse](#bodies-and-lines-a-receiver-may-refuse)).
An unknown ID answers 404 `not_found`.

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

## Sign-in

A receiver may offer sign-in, so that a user gets a key without copying one
by hand. Sign-in is the device authorization grant of
[RFC 8628](https://www.rfc-editor.org/rfc/rfc8628), with its field names:

1. The client sends `POST /auth/device` and gets a `device_code`, a
   `user_code` and a `verification_uri`.
2. It shows the user the `user_code` and the `verification_uri`. The user
   opens that page, signs in there and approves the code.
3. Meanwhile the client polls `POST /auth/token` with the `device_code`. After
   the approval the answer is a key, which the client sends as
   `Authorization: Bearer <key>` to the other endpoints.

[`agent-strace login`](commands.md#login) is the agent-strace client that signs in
this way.

- Both paths need no key. The client sends no `Authorization`, and a receiver
  that offers sign-in never answers them with 401.
- Bodies are JSON objects, as everywhere else in the contract, not the RFC's
  form encoding: the answers use the contract's error envelope, so a client
  written for the RFC alone could not use these endpoints unchanged anyway. A
  body that is not a JSON object gets 400 `invalid_request`.
- A client sends `Agent-Strace-Contract: 1`, but a receiver answers errors on
  these paths in the envelope with or without it. No client predates them,
  and the sign-in codes have status 400, as `invalid_request` does, so only
  the `code` tells them apart. RFC 6749's own error body,
  `{"error": "authorization_pending"}`, would read as the older body, whose
  code a client takes from the status.
- [Transport](#transport) applies as on every POST: `Content-Length` and the
  body limit, `X-Request-Id`, and the 403 a receiver may send to a request
  with `Origin`.
- The contract also differs from the RFCs here: there is no `client_id` or
  `scope`; `interval` is required; a `grant_type` other than the device one
  gets `invalid_request`, not RFC 6749's `unsupported_grant_type`; and a
  spent or unknown `device_code` gets `expired_token`, not `invalid_grant`.
  A receiver must also answer `slow_down` to a pending code polled too soon,
  which RFC 8628 leaves to it.

A receiver without sign-in answers these paths as it answers any path it does
not serve: 404, 405 or 501, or 401 when it requires a key on every path, as
`agent-strace server` does. A client that gets 401 from `POST /auth/device`
asks the user for a key instead. One that gets 404, 405 or 501 asks for a
key or goes on without one, and asks for a key when a later request gets 401.

### POST /auth/device

Starts a sign-in. The body is one JSON object with `machine_name`, a name for
the key the sign-in makes: 1 to 64 characters from `A-Z a-z 0-9 . _ -`. Each
machine signs in for its own key, so the user can revoke one machine's key
and keep the others. The receiver can show the name when the user approves
and in its list of keys. A client lets the user choose the name. A missing or
invalid `machine_name` gets 400 `invalid_request`.

The answer is `200` with `Cache-Control: no-store`, since `device_code` is a
secret, and these fields:

| Field | Meaning |
|---|---|
| `device_code` | The secret the client polls with |
| `user_code` | The code the user approves on the receiver's page |
| `verification_uri` | That page: an `https` URL, or `http` on loopback (`localhost`, `127.0.0.1` or `[::1]`) |
| `verification_uri_complete` | Optional: the page with the code filled in, for a link the user can open directly |
| `expires_in` | Whole seconds until the codes expire |
| `interval` | Whole seconds to wait before the first poll and between polls, until a `slow_down` |

A client shows `verification_uri` and `user_code` as the receiver sent them,
and may also show or open `verification_uri_complete`. It never builds the
URL itself, and never assumes which service the user signs in with: that is
the receiver's choice, and it can change without a new client.

Anyone can start a sign-in and send a user its link, and the key it gives
reads and deletes that user's sessions. So the receiver's approval page
shows the `machine_name` and the `user_code`, and asks the user to approve
only when the code is the one their own terminal shows, also when they
opened `verification_uri_complete`
([RFC 8628, section 5.4](https://www.rfc-editor.org/rfc/rfc8628#section-5.4)).
The client chose `machine_name`, so the page does not present it as checked.

```http
POST /auth/device HTTP/1.1
Content-Type: application/json
Agent-Strace-Contract: 1

{"machine_name": "work-laptop"}
```

```json
{"device_code": "GmRhmhcxhwAzkoEqiMEg_DnyEysNkuNhszIySk9eS", "user_code": "WDJB-MJHT",
 "verification_uri": "https://collector.example.com/device",
 "verification_uri_complete": "https://collector.example.com/device?user_code=WDJB-MJHT",
 "expires_in": 900, "interval": 5}
```

### POST /auth/token

The client polls with one JSON object:

```json
{"grant_type": "urn:ietf:params:oauth:grant-type:device_code", "device_code": "<device_code>"}
```

- A body without this `grant_type`, or without a string `device_code`, gets
  400 `invalid_request` and changes nothing.
- A poll with a code that is spent, expired or unknown gets 400
  `expired_token`. A code is spent once it has given the key or
  `access_denied`, and expires `expires_in` seconds after the device answer.
  The client stops, and the user can sign in again.
- After the user denies, the next poll gets 400 `access_denied`. After the
  user approves, the next poll gets the key. Either comes however soon the
  poll does.
- Until the user acts, a poll gets 400 `authorization_pending`. The client
  waits its interval, at first `interval` seconds, after the device answer
  and after each poll. A poll that comes sooner gets 400 `slow_down` instead,
  and the client adds 5 seconds to its interval for every later poll of the
  code. A receiver never answers `slow_down` to a poll that waited the
  client's interval.

The key comes in a `200` answer with `Cache-Control: no-store`, as
[RFC 6749, section 5.1](https://www.rfc-editor.org/rfc/rfc6749#section-5.1)
asks of every answer with a token:

| Field | Meaning |
|---|---|
| `access_token` | The key: `ast_` followed by 1 to 256 characters from `A-Z a-z 0-9 . _ ~ + / -` |
| `token_type` | `Bearer` |
| `key_id` | The key's ID in the receiver's list of keys: 1 to 128 characters from `A-Z a-z 0-9 . _ -`. It is not secret |

```json
{"access_token": "ast_5c0f8e1d2b3a49768f0e1d2c3b4a5968", "token_type": "Bearer", "key_id": "key-4f1a9c"}
```

### Sign-in security

- The key is the receiver's own, and it accepts the key like any other on the
  other endpoints. A receiver never returns a token it got from the service
  the user signed in with.
- A key from sign-in works until the receiver revokes it, such as when the
  user revokes that machine's key. A client that gets 401 with the key tells
  the user to sign in again.
- Each approval gives one key: once a `device_code` has given the key, every
  later poll with it gets `expired_token`.
- A `device_code` is a secret until it is spent. A receiver makes it from a
  cryptographically secure random source, with at least 128 bits, and a
  client never shows or logs it.
- A `user_code` is short so that a person can type it, which also makes it
  easy to guess. Whoever guesses one approves it with their own account, and
  that machine then uploads its sessions to them
  ([RFC 8628, section 5.1](https://www.rfc-editor.org/rfc/rfc8628#section-5.1)).
  A receiver makes it from a cryptographically secure random source, with at
  least 30 bits (8 letters from a 20-letter alphabet give 34, as in
  [RFC 8628, section 6.1](https://www.rfc-editor.org/rfc/rfc8628#section-6.1)),
  and limits wrong codes for each signed-in user and across all users, not
  only for one browser or address, so that no code can be guessed before it
  expires.
- `POST /auth/device` needs no key, so a receiver limits how often one
  address calls it, with 429 `rate_limited`, and how many codes are pending
  at once. Each pending code is state an anonymous client made, and one more
  code a guess can hit.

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

## Optional verification evidence

A batch client can add `data.verification` to a metadata-only
`tool_result` or `error` line with a positive integer `seq` and a nonempty `parent_id`
of at most 128 UTF-8 bytes, without surrounding whitespace or the
`[OMITTED]` marker. See the [example batch](https://github.com/Siddhant-K-code/agent-trace/blob/main/tests/fixtures/verification.ndjson).
This is a client observation. The receiver cannot reconstruct the
command or independently establish its outcome from these labels.

| Required field | Values |
| --- | --- |
| `kind` | `test`, `check` |
| `outcome` | `passed`, `failed`, `unknown` |
| `source` | `exit_code`, `runner_summary`, `none`, `conflict` |
| `reply` | `recorded`, `truncated`, `omitted`, `absent` at the client before projection |
| `prior_seq` | Integer zero or an earlier tool **call** line number in this session |
| `invocation` | `same`, `different`, `unknown` for the parsed runner arguments; `same` only in the same known directory and environment |
| `selection` | `same`, `different`, `unknown` for the literal test selection under the same variables, wrappers, program and earlier commands; `unknown` after a command such as `export` or `source` in the call, or in a call between them when the shell stays open, or when a test file visibly changed between them |

The object has exactly these seven keys. An unknown outcome has source
`none` or `conflict`. A pass or failure has source `exit_code` or
`runner_summary`. A pass from `exit_code` requires a `recorded` reply. A
failure from `exit_code`, and a pass or failure from `runner_summary`, can
have a `recorded` or a `truncated` one. Zero means there is no comparable
prior call. Both comparisons must then be `unknown`. Otherwise the
previous call of this runner must have a linked result or error line before this call.
A receiver reading one chunk may have neither call in its window.

Missing evidence means unknown. Older metadata may contain only omission
markers under this key. Never count those as observations. A repeated
selection establishes neither identical test execution nor the revision
tested. Commands, test IDs, names, text and their digests have no place
in this object.

### Optional revision evidence

Only a result or error line with a valid `data.verification` can also carry
`data.verification_revision`. Omitting it means no revision report was
requested or recorded. Its three permitted shapes have exactly the fields
below. The [illustrative fixture](https://github.com/Siddhant-K-code/agent-trace/blob/main/tests/fixtures/verification-revision.ndjson) combines reports from different options.

| `state` | Other required fields | Meaning |
| --- | --- | --- |
| `missing`, `unavailable`, `changed`, `dirty`, `different`, `unverified` | None | Missing snapshot, unsupported evidence or session origin, changed revision or tree, local edits, repository or run mismatch, or unverified local chain, respectively |
| `local` | `commit`, `tree` | Both snapshots report the same clean revision. No run was requested. |
| `matched` | `commit`, `tree`, `repository_id`, `run_id`, `attempt`, `ci`, `event` | Local snapshots match one GitHub Actions run's reported head and tree. Its repository matches the session origin. |

The commit and tree are distinct, nonzero, lowercase 40-digit hexadecimal
Git object IDs. The three numeric fields are plain decimal integers from
1 through 9007199254740991. `ci` is `success`, `failure`, `pending` or
`inconclusive`. `event` is `pull_request`, `push` or `other`.
The IDs can identify a project. Only send them with explicit consent.
`agent-strace server`, in this and earlier versions, redacts each stored
event: it keeps this object but stores `commit` and `tree` as
`[REDACTED:hex-token]` and marks the event `redacted`. A server started
with `AGENT_TRACE_NO_REDACT=1` keeps them, and stops redacting secrets in
every other field too.

The client compares the state captured on the linked call and result.
This says nothing about changes between or after those snapshots, such
as a command that edits files, runs the check and restores them. Files
that Git ignores are not part of the tree.
The workflow outcome describes one attempt at lookup time. A pull request
workflow may check out a merge commit. Independently verify the checkout,
required jobs, test selection and authorization before using this client
report to settle a review.

## Bodies and lines a receiver may refuse

This section is about a `POST /sessions` body, for a create or an update,
and a `POST /events` line. A receiver may refuse a body or line that
repeats a member name in any object, has a top-level name starting with
`_` (reserved for receivers), or has a top-level name that differs from a
contract field only in ASCII letter case: 400 `invalid_request` for a
body, or a refused line counted in `errors`. A receiver may refuse the
same way:

- a `tenant_id` of more than 256 Unicode code points, with a character of
  general category Cc, or of only Unicode White_Space characters;
- a line without `event_id` or `timestamp`.

Collectors supporting [standalone reports](#standalone-check-reports)
may also refuse a reserved case code (including case variants on
case-insensitive stores), the `evidence-only` tier or a top-level
`evidence` object with all four report markers `version`, `chain_ok`,
`matched_retries` and `clean_passes`. Unrelated extensions named
`evidence` remain valid.

A line without `event_type` is always refused (see
[POST /events](#post-events)).

A client does not send them. One that gets such a refusal does not resend
the body or line, as for any other `invalid_request` or `invalid_event`.

The words above mean:

- **Repeats a member name in any object:** the body or line, or an object
  at any depth inside it, names one member twice.
- **Contract field:** a name in the manifest's `contract_fields`, the same
  list for a body and a line: the event and session metadata fields of
  [trace schema v1](trace-schema.md), the
  [contract session fields](#session-fields), and `seq`. These are the
  fields a receiver stores from a body or line. The list leaves out
  `event_count` and `max_seq`, which `GET /sessions/<id>` computes and a
  body cannot set, and the names of other requests and of answers, such as
  `device_code` or `accepted`, which are not fields of a session or event.
  The list is fixed for version 1: a field that version 1 gains later is
  not on it, so a name that differs from that field only in case stays a
  name the receiver does not know.
- **Differs only in ASCII letter case:** the name is not a contract field,
  but is one once each ASCII letter `A` to `Z` in it is read as `a` to
  `z`. No other code point counts as another case of a letter. So
  `TENANT_ID` in a body and `Agent_Name` in a line are such names, and a
  name with U+212A KELVIN SIGN where a field has `k` is not.
- **Unicode code points:** the length counts code points, not UTF-16 code
  units or UTF-8 bytes, so U+1F600 counts once.
- **General category Cc:** U+0000 to U+001F and U+007F to U+009F.
- **Unicode White_Space characters:** U+0009 to U+000D, U+0020, U+0085,
  U+00A0, U+1680, U+2000 to U+200A, U+2028, U+2029, U+202F, U+205F and
  U+3000. An empty `tenant_id` is no tenant, not white space.

A refused body changes nothing: a refused create leaves no session, and a
refused update leaves the session as it was. A refused line is not stored,
and `refused` lists it with the code `invalid_event`; the other lines of
its batch are stored or refused on their own. A receiver may instead store
any of these, but what it stores reads back with one value for each name,
as [GET /sessions/<id>](#get-sessions_1) and
[GET /sessions/<id>/events](#get-sessionsevents) say, and each line it
stores also with `event_type`, `event_id` and `timestamp`. So it keeps one
value of a repeated name, and fills in a missing `event_id` or `timestamp`.
It has nothing to fill in for `event_type`, which is why a line without one
is always refused. A name that differs from a contract field only in case
is kept apart from that field, or dropped. Every other field a receiver
does not know is still accepted, as [POST /sessions](#post-sessions) says.

Why a receiver may refuse each one:

- **Repeated name:** [RFC 8259, section 4](https://www.rfc-editor.org/rfc/rfc8259#section-4)
  leaves which value a parser keeps unpredictable, so two programs can
  read one body differently.
- **Name starting with `_`:** a receiver may keep fields of its own under
  `_` beside the ones a client sends.
- **Case variant:** some stores bind column names without regard to case,
  so `TENANT_ID` would land in the `tenant_id` column.
- **Long `tenant_id`:** it goes into every log line and exported attribute
  of its sessions, so a long one grows each of them.
- **Control character in `tenant_id`:** a `tenant_id` ends up in logs and
  terminals, where a control character can change what is shown.
- **`tenant_id` of only white space:** it is a tenant that reads as none.
- **Line without `event_id` or `timestamp`:** storing it means making up
  the ID or the time, and agent-strace's `org-report --endpoint` stops on a
  session with a line that lacks either.

agent-strace's own clients add none of these names and send all three
event fields on every line, so nothing changes for them.
[What agent-strace server implements](#what-agent-strace-server-implements)
says which ones that server refuses.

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
| `invalid_event` | Any refusal that no other code names, such as a line without `event_type` or one in [Bodies and lines a receiver may refuse](#bodies-and-lines-a-receiver-may-refuse) | No |
| `session_unreadable` | The stored session cannot take the line, such as one whose stored events cannot be read | No |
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

Like every JSON answer, the envelope should name each member once in every
object (see [Transport](#transport)). Its members decide what a client does
next: `code` says whether it retries (see [Codes](#codes)) and
`retry_after` how long it waits. With either named twice, a client that
keeps the first value would act differently from one that keeps the last.

A receiver sends this envelope to a request with `Agent-Strace-Contract: 1`,
except in a framing refusal from its HTTP stack (see [Transport](#transport)).
Without that header a receiver may send the older body
`{"error": "<message>"}`, which `agent-strace server` keeps for clients that
predate the contract. A receiver that offers [sign-in](#sign-in) sends the
envelope on the sign-in paths with or without the header. A client accepts
both, and takes the code from the status when `error` is a string.

Errors never carry internal details: no stack traces, file paths, host names,
software versions, query text, or other tenants' IDs. A 5xx message says only
that the receiver failed; the details go to the receiver's own log under the
request ID.

### Codes

| Code | Status | Meaning | Retry |
|---|---|---|---|
| `invalid_request` | 400 | The request is malformed or fails validation: not JSON, missing `session_id`, an invalid ID, a field of the wrong type, a `Content-Length` that is not decimal digits or two that differ, `DELETE /sessions` without `confirm=all`, or a body in [Bodies and lines a receiver may refuse](#bodies-and-lines-a-receiver-may-refuse) | No; fix the request |
| `session_unreadable` | 400 | The stored session cannot be served, such as a corrupt `meta.json` or events that name another session | No |
| `authorization_pending` | 400 | Sign-in: the user has not approved or denied the code yet | After the client's interval |
| `slow_down` | 400 | Sign-in: the poll came sooner than the client's interval | After the interval plus 5 seconds, kept for later polls |
| `expired_token` | 400 | Sign-in: the `device_code` is spent, expired or unknown | No; sign in again |
| `access_denied` | 400 | Sign-in: the user denied the request | No |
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
The fixtures with `may_refuse` are in `v1/may-refuse/`. `manifest.json`
lists them all in order and holds what a runner needs:

| Key | Meaning |
|---|---|
| `name` | The name of the fixture set, `agent-strace collector contract` |
| `spec` | The URL of this page |
| `version` | The contract version the fixtures test |
| `request_headers` | Headers every request sends. `{credential}` is the receiver's key, `{fixture}` the fixture name and `{step}` the step number from 1 |
| `request_id_pattern` | What a response's `X-Request-Id` must match |
| `error_codes` | Each public code and its status |
| `refusal_codes` | Each refusal code for a line of `POST /events` |
| `refused_limit` | The most entries one `refused` list holds |
| `capabilities` | Optional receiver behaviors a fixture can require, each with what it means |
| `optional_refusals` | The [bodies and lines a receiver may refuse](#bodies-and-lines-a-receiver-may-refuse) or store, each with what it is |
| `contract_fields` | The [contract fields](#bodies-and-lines-a-receiver-may-refuse), sorted and fixed for version 1: the names a case variant differs from |
| `fixtures` | The fixture files that steps 1 to 5 below run |
| `may_refuse_fixtures` | The fixture files with `may_refuse`, which need step 6 too. A runner without step 6 reads only `fixtures` |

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
client's request ID (`echo-request-id`) or [sign-in](#sign-in)
(`device-sign-in`). A runner for a receiver without one of them skips the
fixture and says which. `agent-strace server` has `echo-request-id` but not
`device-sign-in`.

A fixture may also have `may_refuse`: a name from `optional_refusals`.
Such a fixture is listed in `may_refuse_fixtures`, not `fixtures`. It
sends a body or line that a receiver may refuse or store, and passes either
way. Its steps that send one have `outcomes` in place of `response`:
`stored` and `refused`, each an object with the `response` to expect and
`then`, a list of steps that check what that outcome left, such as a `GET`
that finds the session or answers 404. The two responses have different
statuses, so the status says which outcome the receiver took. No response
in `outcomes` or `then` has `save` or `status_only`. `{step}` in a `then`
step is its step's number, a dot and its own number from 1, such as `2.1`.

The sign-in fixtures carry values from one step to the next, and have steps
that are not requests:

- A response's `save` lists fields of its JSON answer to keep, such as
  `device_code`. In later steps, `{name}` in a header value or in a string of
  a `json` body is the saved value. A `{name}` with no value is an error in
  the fixture or the manifest, not text to send.
- `{"user": "approve"}` and `{"user": "deny"}` are the user approving or
  denying the saved `user_code` on the receiver's page. How a runner does
  that depends on the receiver, such as a hook in a test build.
- `{"wait": "interval"}` waits the client's interval: the saved `interval`,
  plus 5 seconds for each `slow_down` the fixture has got.
  `{"wait": "expires_in"}` waits the saved `expires_in`. A runner may sleep,
  or move a test receiver's clock forward.

To run a fixture:

1. Start a fresh receiver with no sessions that requires a key.
2. For each step in order, do its `user` or `wait` action, or send its
   request. The request's headers are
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
      lines, each parsed as JSON. Each line must also have `event_type`,
      `event_id` and `timestamp`, and name no member twice in any object.
    - A `200` answer to `GET /sessions` or `GET /sessions/<id>`, with or
      without one trailing `/`, is JSON that names no member twice in any
      object, whether or not the step gives `json`. Any other
      `application/json` answer that repeats a name, or is not JSON, gets a
      warning, not a failure, though the step's other checks still apply.
      So does a JSON answer to `GET /sessions/<id>/events`, which answers
      NDJSON whose lines the check above covers.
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
6. For a step with `outcomes`, steps 3 to 5 use the `response` of the
   outcome whose `status` is the response's; a status that neither has
   fails the step. Then run that outcome's `then` steps as in steps 2 to 5.
   Only the fixtures in `may_refuse_fixtures` have such steps, so a runner
   without this step reads only `fixtures` and never meets one.

Matching: an object in the fixture matches an object that has at least its
keys, each matching, except a key whose value is `{"$absent": true}`, which
the object must not have. An array matches an array of the same length, item by
item. `{"$type": "string"}` matches any value of that JSON type (`string`,
`number`, `integer`, `boolean`, `null`, `object` or `array`); with
`"$pattern"` the string must also contain a match of that regular
expression. Patterns use only syntax that RE2, ECMAScript and Python share,
and `$` matches only at the end of the string, as in RE2 and ECMAScript
(`\Z` in Python, whose `$` also matches before a final line break).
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
| `post-sessions-repeated-name` | A create that repeats a member name at the top, one that repeats it in `attribution`, and an update that repeats one: each 400 and no change, or stored with one of the values |
| `post-sessions-reserved-name` | A create and an update with a top-level name starting with `_`: each 400 and no change, or stored |
| `post-sessions-case-variant-name` | A create with `tenant_id` and `TENANT_ID`, one with `Event_Type`, and an update with `TENANT_ID`: each 400 and no change, or stored with `tenant_id` as sent and no `event_type` |
| `post-sessions-invalid-tenant-id` | A create with a `tenant_id` of 257 code points, one with a control character (BEL) and one of only spaces, and an update with the long one: each 400 and no change, or stored |
| `post-events-batch` | A batch is stored, and read back with `seq` |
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
| `post-events-repeated-name` | A valid line, then one that repeats a member name at the top or in `data`: the second refused as `invalid_event` and the first stored, or both stored with one of the values |
| `post-events-reserved-name` | A valid line, then one with a top-level name starting with `_`: the second refused as `invalid_event` and the first stored, or both stored |
| `post-events-case-variant-name` | A valid line, then one with `tenant_id` and `TENANT_ID` or one with `Agent_Name`: the second refused as `invalid_event` and the first stored, or both stored with `tenant_id` as sent and no `agent_name` |
| `post-events-invalid-tenant-id` | A valid line, then one with a `tenant_id` of 257 code points, a control character (BEL) or only spaces: the second refused as `invalid_event` and the first stored, or both stored |
| `post-events-missing-event-field` | A valid line, then one without `event_id` or without `timestamp`: the second refused as `invalid_event` and the first stored, or both stored with the field filled in |
| `post-events-no-event-type` | A valid line, then one without `event_type`: the second is refused as `invalid_event` and the first stored |
| `get-sessions-list` | `GET /sessions` |
| `get-session-counts` | `event_count` and `max_seq`, before and after a repeat |
| `get-session-not-found` | 404 for an unknown session |
| `get-session-events-not-found` | 404 for an unknown session's events |
| `unknown-route` | 404 for a path outside the contract |
| `delete-session` | Delete one session; a second delete gets 404 |
| `delete-sessions` | `DELETE /sessions` needs `confirm=all` |
| `delete-requires-auth` | A delete without the key gets 401 |
| `sign-in-flow` | `authorization_pending`, approval, then a key the other endpoints accept |
| `sign-in-invalid-machine-name` | 400 for a missing or invalid `machine_name`, with or without `Agent-Strace-Contract`; 64 characters are accepted |
| `sign-in-poll-too-fast` | `slow_down` for a poll sooner than the interval, after the device answer or after a poll |
| `sign-in-slow-down` | No `slow_down` once the client adds 5 seconds, and the code still gives a key |
| `sign-in-expired` | `expired_token` after `expires_in`, and for an unknown `device_code` |
| `sign-in-expired-after-approval` | `expired_token` for an approved code that was not redeemed before `expires_in` |
| `sign-in-denied` | `access_denied` right after the denial, then `expired_token` |
| `sign-in-reused-device-code` | The key right after the approval, then `expired_token` |
| `sign-in-invalid-token-request` | 400 for another `grant_type`, no `device_code` or a form body, with or without `Agent-Strace-Contract`; the code stays pending |

Every `sign-in-` fixture requires `device-sign-in`. Every fixture whose
checks say "or stored" has `may_refuse`.

`tests/test_collector_contract.py` runs the fixtures against
`agent-strace server`, and the `device-sign-in` fixtures against a small fake
receiver in the same file, since that server has no sign-in. It also runs
each `may_refuse` fixture against a fake receiver that refuses what the
fixture sends and one that stores it:

```bash
python -m unittest discover -s tests -p 'test_collector_contract.py' -v
```

In this runner, a warning from step 3 above is a Python warning of class
`ContractWarning`, a `UserWarning` defined in that file. Its text names the
fixture, the step and the request, such as `get-session-not-found step 1:
GET /sessions/contract-missing: a JSON answer repeats a name: ...`. By
default a warning never fails a step, though the step's other checks still
apply. The `agent-strace server` run records them, even where warnings are
ignored, and fails if it gets one, since that server names each member once
in every JSON answer. A run that does not record them shows them as Python
shows any warning: unittest prints each one on stderr.

To make them errors, put both `tests` and `src` on `PYTHONPATH`. Python
reads `-W` before it adds site-packages to its path, so the class, and the
`agent_trace` package it imports, must come from there, even after
`pip install -e .`. A step then fails where its warning is raised, in the
`agent-strace server` run too:

```bash
PYTHONPATH=tests:src python -W error::test_collector_contract.ContractWarning \
  -m unittest discover -s tests -p 'test_collector_contract.py' -v
```

Without both on `PYTHONPATH`, Python prints `Invalid -W option ignored:
invalid module name: 'test_collector_contract'`, and the warnings stay
warnings.

## What agent-strace server implements

`agent-strace server` serves version 1 except:

| Part | Status | Fixtures skipped |
|---|---|---|
| `DELETE /sessions/<id>` and `DELETE /sessions` | Pending: today it answers 501 `not_implemented` | `delete-session`, `delete-sessions`, `delete-requires-auth` |
| Contract session fields on update | Pending: a create stores them, an update ignores them | `post-sessions-contract-fields-update` |
| [Sign-in](#sign-in) | Not offered: its one key is made with `server keygen` and set with `--auth-key`. A well-formed `POST /auth/device` or `POST /auth/token` gets 401 `unauthorized` without that key, and 404 `not_found` with it or when the server has no key | Every fixture that requires `device-sign-in` |

It refuses a `seq` of `2.0` or `1e0` rather than read it as `2` or `1` (see
[server.md](server.md#resent-batches-and-counts)). It also keeps the older
error body for requests without `Agent-Strace-Contract`, and keeps `seq` and
the contract session fields in `events.ndjson` and `meta.json` as sent. Trace
schema v1 does not list them, so `agent-strace validate` reports such a
session as `schema_invalid`.

Of the [bodies and lines a receiver may refuse](#bodies-and-lines-a-receiver-may-refuse),
it refuses three: a create that names `_unknown_fields`, a line without
`event_type`, and a bad `tenant_id`. Every receiver refuses the second.
It measures a `tenant_id` after trimming white space from both ends, and
stores the trimmed value. Trimming removes the code points Python's
`str.isspace()` matches: the Unicode White_Space characters above and
U+001C to U+001F. It refuses the trimmed value when it is empty, has more
than 256 code points or holds a character of category Cc. So it stores
`"x" * 256 + " "` as 256 code points and `"\tteam\t"` as `team`, and
refuses U+3000 or U+0085 alone. It stores the
rest: it keeps the last value of a repeated name at any depth, treats any
other name that starts with `_`, and a name that differs from a field only
in case, as a field it does not know, and fills in a missing `event_id`
with an ID it makes and a missing `timestamp` with the time it stores the
line. An update ignores `_unknown_fields`, and a line keeps it (see
[server.md](server.md#api-reference)).

It serves [standalone reports](#standalone-check-reports), so it also
refuses their shapes outside `POST /evidence`: a case code as a
`session_id`, in any letter case, an `upload_tier` of `evidence-only`, and
an `evidence` object with all four report markers. A create or an update
gets 400 `invalid_request`, and a line is refused as `invalid_session_id`
for the case code and `invalid_event` for the two fields. The manifest's
`optional_refusals` does not name these, and no fixture sends them.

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
