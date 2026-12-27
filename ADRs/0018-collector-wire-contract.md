# ADR-0018: Collector Wire Contract v1

**Status:** Accepted
**Date:** 2026-12
**Deciders:** Siddhant Khare

Amends [ADR-0012](0012-server-side-event-collector.md).

## Context

ADR-0012 added `agent-strace server` with a short API table. Since then the
server gained a key, `GET /sessions/<id>`, tenant rules and many validation
rules, and the clients grew too: the hook commands, the Python integrations,
`watch --stream-to` and `org-report --endpoint`. The API lives in
`docs/server.md` prose and in `server.py`, so:

- Another collector, in any language, cannot tell which behavior is the
  contract and which is an accident of `http.server`.
- Errors are `{"error": "<message>"}`. A client can only act on the status,
  and messages can carry details of the server, such as a storage path.
- Nothing ties a client's failed request to a line in the server's log.
- A client that resends a batch after a timeout stores its events twice. It
  cannot confirm that an upload arrived complete.

## Decision

Write the contract down as version 1 in `docs/collector-contract.md`, with
JSON fixtures in `examples/collector-contract/v1/` that any language can run.
`tests/test_collector_contract.py` runs them against `agent-strace server`.
A fixture can name optional capabilities in `requires`, such as echoing the
client's request ID unchanged. A runner for a receiver without one skips that
fixture and says why.

### Versioning

- Clients send `Agent-Strace-Contract: 1`; receivers send the same header on
  every response.
- Version 1 grows by adding optional request fields, response fields,
  endpoints, and error or refusal codes. A receiver written before an
  addition fails its fixtures.
  Removing, renaming or retyping a field needs version 2.

### Error envelope

`{"error": {"code", "message", "request_id", "retry_after"}}` with a fixed
list of public codes, each with one HTTP status. `code` and `request_id` are
always there; clients act on `code` and never parse `message`. Errors carry
no internal details.

The existing body, `{"error": "<message>"}`, is documented in `server.md` and
read by the dashboard page. Changing its type would break those readers, so
`agent-strace server` sends the envelope only to a request with
`Agent-Strace-Contract: 1` and keeps the old body otherwise. Status codes do
not depend on the header. The errors that `http.server` sends itself after
it has read the headers, such as 501 for a method without a handler, use the
envelope too; the few it sends before, such as 414, cannot see the header and
keep its HTML page. Any receiver's HTTP stack may refuse malformed framing,
such as a conflicting `Content-Length`, in its own format before the
receiver's code runs, so clients take such a reply's meaning from its status
alone. A storage failure in `POST /sessions` becomes 500
`internal_error` with a generic message instead of 400 with the error text,
which could name the storage path.

### Request IDs and trace context

Every response carries `X-Request-Id`: the client's when it is 1 to 128 safe
characters, a new one otherwise. A receiver may also replace a usable ID,
such as one that looks like a credential, so clients read the ID from the
response. A `traceparent` is accepted and never fails
a request. The ID is checked before it is echoed, so a reply never carries an
unchecked header value.

### Duplicate-safe uploads and counts

Each event carries `seq`, its line number in the client's local file. A
receiver stores each (session, `seq`) once and counts a repeat as accepted,
so a client can resend a batch. `GET /sessions/<id>` returns `event_count` and
`max_seq`, so a client can confirm an upload before it changes anything
locally.

### Refused lines

A `POST /events` answer names its refused lines in `refused`: each by its
line number in the body, with its `seq` when it has a valid one, and a
public refusal code. `seq` alone cannot name a line, because a line without
`seq` is stored each time it is sent and the hooks send none. An entry never
holds text from the line, and the list stops at 100 entries, so a body of
bad lines cannot make a large answer; `errors` still counts every refused
line. A new response field breaks no reader, so `agent-strace server` sends
it with or without `Agent-Strace-Contract`, and clients that do not know it
ignore it.

### Deletion

`DELETE /sessions/<id>` deletes one session. `DELETE /sessions` deletes every
session the key can list and needs `?confirm=all`, because the server treats
`/sessions/` as `/sessions` and an empty ID must not delete everything.

### Session fields

`upload_tier`, `research_opt_in`, `local_chain_ok`, `sanitizer` and
`sanitizer_version` are new optional fields. Nothing is renamed or removed.

### Pending parts

Fixtures for behavior `agent-strace server` does not have yet are marked
`pending` and skipped: duplicate-safe `seq`, refusing an invalid `seq`, the
counts, the DELETE endpoints and storing the new session fields on update.
Each follow-up removes the mark from its fixtures.

## Consequences

- A collector in any language can test itself against the fixtures, with a
  small runner that the fixture format makes simple.
- Clients written for the contract handle both error bodies until every
  collector they talk to sends the envelope.
- `seq` and the new session fields are wire fields. Trace schema v1, which
  describes the files on disk, does not list them. `agent-strace server`
  keeps them in the stored records as sent, so `agent-strace validate`
  reports those sessions as `schema_invalid` until the schema or the storage
  changes.
- The contract and its fixtures change together. A test fails when the error
  codes or the refusal codes in the doc, the manifest and the server
  disagree, or when the doc leaves out a fixture.
- `agent-strace server` does not offer sign-in, so the `device-sign-in`
  fixtures run only against a fake receiver in
  `tests/test_collector_contract.py`. That shows the fixtures and the runner
  agree; a receiver that offers sign-in has to run them itself.
