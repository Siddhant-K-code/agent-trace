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
