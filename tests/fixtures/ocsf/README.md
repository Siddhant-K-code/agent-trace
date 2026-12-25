# OCSF schema

`schema.json` is a compact copy of the OCSF 1.10.0 definitions of the three event
classes `export --format ocsf` writes and the objects under them, from
<https://schema.ocsf.io/1.10.0> ([ocsf/ocsf-schema](https://github.com/ocsf/ocsf-schema),
Apache-2.0). `tests/test_ocsf_export.py` checks every exported record against it, so the
tests need no network.

For another version, change `OCSF_VERSION` in `src/agent_trace/ocsf_export.py` and run
`python tests/fixtures/ocsf/build_schema.py`.
