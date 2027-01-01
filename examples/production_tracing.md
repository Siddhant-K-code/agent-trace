# Production tracing with agent-trace

agent-trace captures sessions locally as NDJSON. The OTLP exporter converts them
to OpenTelemetry spans and sends them to your existing observability stack.

## How it works

```
Claude Code / Cursor / any agent
        ↓
  agent-strace (hooks or proxy)
        ↓
  .agent-traces/ (local NDJSON)
        ↓
  agent-strace export --format otlp
        ↓
  OTLP collector (Datadog, Honeycomb, New Relic, Splunk, Grafana Tempo)
```

Each session becomes an OpenTelemetry trace. Each tool call becomes a span with
duration, input arguments, and output. Errors become spans with error status and
exception events. User prompts and assistant responses become events on the root span.

These examples use `--format otlp`. `--format otlp-genai` sends the same
session with a span per model call, tokens and cost, and is what most
recipes in the
[per-backend setup](https://github.com/Siddhant-K-code/agent-trace/blob/main/docs/production.md#per-backend-setup)
use.

## Datadog

Send traces through the Datadog Agent. The Agent has a built-in OTLP receiver
on port 4318. Enable it in
`datadog.yaml`:

```yaml
otlp_config:
  receiver:
    protocols:
      http:
        endpoint: 0.0.0.0:4318
```

Then export:

```bash
agent-strace export <session-id> --format otlp \
  --endpoint http://localhost:4318 \
  --service-name my-coding-agent
```

Traces appear in Datadog APM under the service name you specify. Send them
to the Agent, not to the Datadog logs intake
(`http-intake.logs.datadoghq.com`); see
[production.md](https://github.com/Siddhant-K-code/agent-trace/blob/main/docs/production.md#datadog).

## Honeycomb

```bash
agent-strace export <session-id> --format otlp \
  --endpoint https://api.honeycomb.io \
  --header "x-honeycomb-team: $HONEYCOMB_API_KEY" \
  --service-name my-coding-agent
```

Honeycomb natively supports OTLP. Traces appear in the dataset matching your
service name. Each tool call is a span you can query, filter, and visualize.

## New Relic

```bash
agent-strace export <session-id> --format otlp \
  --endpoint https://otlp.nr-data.net \
  --header "api-key: $NEW_RELIC_LICENSE_KEY" \
  --service-name my-coding-agent
```

For EU region, use `https://otlp.eu01.nr-data.net`.

Traces appear in New Relic's distributed tracing view.

## Splunk Observability Cloud

```bash
agent-strace export <session-id> --format otlp \
  --endpoint https://ingest.<realm>.signalfx.com \
  --header "X-SF-Token: $SPLUNK_ACCESS_TOKEN" \
  --service-name my-coding-agent
```

Replace `<realm>` with your Splunk realm (e.g., `us0`, `us1`, `eu0`).

## Grafana Tempo

```bash
# Via a local OpenTelemetry Collector forwarding to Tempo
agent-strace export <session-id> --format otlp \
  --endpoint http://localhost:4318
```

Or send directly to Grafana Cloud. `tr -d '\n'` removes the line breaks GNU
`base64` adds to long output, because a header value must be one line:

```bash
agent-strace export <session-id> --format otlp \
  --endpoint https://otlp-gateway-<zone>.grafana.net/otlp \
  --header "Authorization: Basic $(printf '%s' "$GRAFANA_INSTANCE_ID:$GRAFANA_API_KEY" | base64 | tr -d '\n')"
```

## Jaeger

```bash
# Jaeger with OTLP receiver enabled
agent-strace export <session-id> --format otlp \
  --endpoint http://localhost:4318
```

## Automation

Export every session automatically after Claude Code finishes. Replace the
`SessionEnd` hook that `agent-strace setup` wrote with this one, and keep
anything its command had before `session-end`, such as
`AGENT_TRACE_NO_REDACT=1`:

```json
{
  "hooks": {
    "SessionEnd": [{
      "hooks": [{
        "type": "command",
        "command": "agent-strace hook session-end && agent-strace export --format otlp --endpoint http://localhost:4318"
      }]
    }]
  }
}
```

`hook session-end` closes the session first, and `export` without a session
ID sends the newest session in the store, which is the one that just ended
unless another session in the same repository started after it. On success
`export` prints one line on stderr, such as
`Exported 4 events to http://localhost:4318 (HTTP 200)`, and exits 0.

Keep the two commands in one hook. Claude Code runs the hooks of one event
in parallel, so a separate export hook can run before the session is closed.

## Inspecting the OTLP payload

To see what agent-trace sends without hitting a collector, write the payload
to a file. Without `--endpoint`, export prints nothing on stdout.

```bash
agent-strace export <session-id> --format otlp --output trace.json
jq . trace.json
```

Without `--output`, export writes `trace-<12-character session ID>-otlp.json`.

## What you see in your dashboard

The repository's
[synthetic session](https://github.com/Siddhant-K-code/agent-trace/blob/main/tests/fixtures/otlp_genai/session.json),
exported with `--format otlp`, is this trace:

```
agent-session (claude-code)     [4.0s]   ERROR (ShellError)
├── tool/Read                   [20ms]   tool.input.file_path: README.md
├── tool/Bash                   [50ms]   ERROR, exception: command failed
└── tool/Search                 [1ms]

Events on root span:
  user_prompt: "[REDACTED:synthetic-secret] inspect the fixture"
  gen_ai.system.message: chat, claude-3-5-sonnet, 12 input tokens
  gen_ai.assistant.message: 8 output tokens, finish reason end_turn
  assistant_response: "The fixture is complete."
```

Each span has attributes for tool inputs and outputs. Errors have exception
events with the failure message. You can filter, query, and alert on these
using your existing observability tools.
