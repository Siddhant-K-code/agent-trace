# Collector contract fixtures

Language-neutral request and response fixtures for the agent-strace collector
wire contract. `v1/manifest.json` lists the fixtures of contract version 1 in
order, with the default request headers and the public error codes.

The contract, the fixture format and the matching rules are in
[docs/collector-contract.md](../../docs/collector-contract.md#conformance-fixtures).
`tests/test_collector_contract.py` runs the fixtures against
`agent-strace server`.
