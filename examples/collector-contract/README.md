# Collector contract fixtures

Language-neutral request and response fixtures for the agent-strace collector
wire contract. `v1/manifest.json` lists the fixtures of contract version 1 in
order, with the default request headers, the public error codes, the
refusal codes for lines of `POST /events` and the optional capabilities. A
fixture with `requires` needs those capabilities; a runner for a receiver
without one skips it and says which. The capabilities are:

- `echo-request-id`: the receiver echoes every usable `X-Request-Id`.
- `device-sign-in`: the receiver offers sign-in with `POST /auth/device` and
  `POST /auth/token`.

`agent-strace server` has `echo-request-id`. It does not offer sign-in.

A fixture with `may_refuse` sends a body or line that a receiver may refuse
or store, and passes either way. Such fixtures are in `v1/may-refuse/` and
the manifest lists them in `may_refuse_fixtures`, not `fixtures`, so a
runner written before they existed never reads them. Each names one of the
manifest's `optional_refusals`:

| Name | What a receiver may refuse |
|---|---|
| `repeated-name` | A body or line that repeats a member name in any object, at any depth |
| `reserved-name` | A body or line with a top-level name starting with `_`, reserved for receivers |
| `case-variant-name` | A body or line with a top-level name that differs from a name in `contract_fields` only in ASCII letter case, such as `TENANT_ID` |
| `invalid-tenant-id` | A `tenant_id` of more than 256 Unicode code points, with a character of general category Cc, or of only Unicode White_Space characters |
| `missing-event-field` | A `POST /events` line without `event_id` or `timestamp`. A receiver that stores one fills it in. A line without `event_type` is always refused |

Such a fixture's step gives `outcomes` instead of `response`: a `stored`
and a `refused` outcome, each a `response` and `then`, the steps that check
what it left. The response's status says which outcome the receiver took.
A `POST /events` step sends a valid line before the one with the shape, so
a receiver must refuse that line, not the batch.

A step whose response has `"status_only": true` tests a framing error or a
size limit that the receiver's HTTP stack may refuse in its own format, so a
runner checks only its status. A request header given as a list is sent once
for each item. A response's `save` keeps fields of the answer for later
steps, and a step with `user` or `wait` is an action of the user or the
client, not a request.

The contract, the fixture format and the matching rules are in
[docs/collector-contract.md](../../docs/collector-contract.md#conformance-fixtures).
`tests/test_collector_contract.py` runs the fixtures against
`agent-strace server`, and the `device-sign-in` fixtures against a small fake
receiver in the same file. A JSON answer other than a session read that
repeats a name, or is not JSON, gives a `ContractWarning` there, not a
failure, though the step's other checks still apply;
[Conformance fixtures](../../docs/collector-contract.md#conformance-fixtures)
says how it shows up and how to make it an error.
