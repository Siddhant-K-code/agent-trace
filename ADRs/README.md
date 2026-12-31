# Architecture Decision Records

This directory documents significant architectural and design decisions made in agent-strace. Each ADR captures the context, the decision, and its consequences.

## Format

Each ADR follows this structure:

```
# ADR-NNNN: Title

**Status:** Proposed | Accepted | Deprecated | Superseded by ADR-XXXX
**Date:** YYYY-MM
**Deciders:** Name(s)

## Context
What situation or problem prompted this decision?

## Decision
What was decided and how does it work?

## Consequences
What are the trade-offs, limitations, and follow-on effects?
```

## Index

| ADR | Title | Status |
|---|---|---|
| [0001](0001-flat-event-stream-data-model.md) | Flat Event Stream as the Core Data Model | Accepted |
| [0002](0002-ndjson-file-storage-no-database.md) | NDJSON File Storage — No Database | Accepted |
| [0003](0003-zero-runtime-dependencies.md) | Zero Runtime Dependencies | Accepted |
| [0004](0004-hook-integration-via-separate-processes.md) | Hook Integration via Separate OS Processes | Accepted |
| [0005](0005-mcp-proxy-stdio-man-in-the-middle.md) | MCP Proxy as a Transparent stdio Man-in-the-Middle | Accepted |
| [0006](0006-otlp-http-json-no-grpc.md) | OTLP Export via HTTP/JSON — No gRPC, No SDK | Accepted |
| [0007](0007-heuristic-redaction.md) | Heuristic Secret Redaction | Accepted |
| [0008](0008-token-cost-estimation-heuristic.md) | Token and Cost Estimation via Character-Count Heuristic | Accepted |
| [0009](0009-claude-code-jsonl-import.md) | Claude Code JSONL Session Import | Accepted |
| [0010](0010-session-explain-phase-detection.md) | Session Explanation via Prompt-Boundary Phase Detection | Accepted |
| [0011](0011-otlp-genai-semantic-conventions.md) | OTLP GenAI Semantic Conventions Export Format | Accepted |
| [0012](0012-server-side-event-collector.md) | Server-Side Event Collector | Accepted; amended by ADR-0018 |
| [0013](0013-opt-in-product-telemetry.md) | Opt-in Anonymous Product Telemetry | Superseded by ADR-0014 |
| [0014](0014-default-on-product-telemetry.md) | Default-on Anonymous Product Telemetry | Accepted |
| [0015](0015-extension-native-product-telemetry.md) | Extension-native Product Telemetry | Accepted |
| [0016](0016-analytics-session-ids-in-product-telemetry.md) | Analytics Session IDs in Product Telemetry | Accepted |
| [0017](0017-review-evidence-git-notes.md) | Review Evidence in a Git Note | Accepted |
| [0018](0018-collector-wire-contract.md) | Collector Wire Contract v1 | Accepted |
| [0019](0019-count-before-cut.md) | Count Test Results Before Cutting the Output | Proposed |

## Adding a new ADR

1. Copy the format above into a new file: `NNNN-short-title.md`
2. Use the next available number.
3. Add a row to the index table above.
4. Set status to `Proposed` until the decision is merged.
