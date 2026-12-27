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
or store, and passes either way. It names one of the manifest's
`optional_refusals`:

| Name | What a receiver may refuse |
|---|---|
| `repeated-name` | A body or line that repeats a member name |
| `reserved-name` | A body or line with a top-level name starting with `_`, reserved for receivers |
| `case-variant-name` | A body or line with a top-level name that differs from a contract field only in letter case, such as `TENANT_ID` |
| `invalid-tenant-id` | A `tenant_id` over 256 characters, with a control character, or of only white space |
| `missing-event-field` | A `POST /events` line without `event_type`, `event_id` or `timestamp` |

Such a fixture's step gives `outcomes` instead of `response`: a `stored`
and a `refused` outcome, each a `response` and `then`, the steps that check
what it left. The response's status says which outcome the receiver took.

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
receiver in the same file.
