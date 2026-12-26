# Collector contract fixtures

Language-neutral request and response fixtures for the agent-strace collector
wire contract. `v1/manifest.json` lists the fixtures of contract version 1 in
order, with the default request headers, the public error codes and the
optional capabilities. A fixture with `requires` needs those capabilities;
a runner for a receiver without one skips it and says which. The
capabilities are:

- `client-tenant`: the receiver takes `tenant_id` from the request.
- `echo-request-id`: the receiver echoes every usable `X-Request-Id`.
- `unsequenced-lines`: the receiver stores a line without `seq` each time it
  is sent.

`agent-strace server` has all of them.

A step whose response has `"status_only": true` tests a framing error or a
size limit that the receiver's HTTP stack may refuse in its own format, so a
runner checks only its status. A request header given as a list is sent once
for each item.

The contract, the fixture format and the matching rules are in
[docs/collector-contract.md](../../docs/collector-contract.md#conformance-fixtures).
`tests/test_collector_contract.py` runs the fixtures against
`agent-strace server`.
