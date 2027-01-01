# MCP trace recording and trace-reader server

agent-trace can proxy an MCP server to record observed JSON-RPC traffic. It can
also expose the resulting local trace store as a read-only MCP tool server for
an analysis client.

## Record an MCP stdio server

Place `agent-strace record` where the client would normally launch the server:

```bash
agent-strace record --name local-mcp -- /path/to/mcp-server
```

The proxy forwards stdin and stdout while recording the MCP messages it sees.
The [record command reference](commands.md#record) covers parent-session links
and redaction controls.

## Record an MCP HTTP or SSE server

```bash
agent-strace record-http --url http://127.0.0.1:8000/mcp --port 5100 --name local-mcp
```

Point the MCP client at `http://127.0.0.1:5100`. The proxy sends requests for
its root to the `--url` path, here `/mcp`, and any other path, such as a legacy
SSE server's message path, to the same path on the server. It refuses requests
from web pages on other sites, and requests to a host name other than
`localhost` or an IP address. To allow another name, start it with
[`--allow-host NAME`](commands.md#record-http). It reads a request body only
when a `Content-Length` header gives its size, and refuses one over 16 MiB
before it reads any of it. To change the limit, start it with
[`--max-body-bytes N`](commands.md#record-http).

## Query traces through MCP

```bash
agent-strace mcp
```

The trace-reader server uses MCP over stdio and exposes tools for listing
sessions, reading stored events, searching events, summarizing a session, and
diffing two sessions. It also exposes evidence health and skill adoption
reports, and the pull request reviewability check (`review`). The server opens
the trace store read-only and makes no network calls.
Configure an MCP client to launch `agent-strace mcp` as a local command.

The published MCP server metadata is [`server.json`](https://github.com/Siddhant-K-code/agent-trace/blob/main/server.json), with
registry name `io.github.Siddhant-K-code/agent-trace` and the PyPI package
`agent-strace`. The release workflow checks its version against the core
package. See [MCP server setup](mcp.md) for Amp, Claude Code, Copilot CLI,
Codex, and Gemini CLI configuration.

## Boundaries and risks

- The proxy records only traffic that passes through it.
- It does not observe provider reasoning, UI actions, direct filesystem access,
  direct shell activity, or network calls outside the proxied MCP connection.
- Transport failures can leave a partial trace.
- Redaction is heuristic and does not certify that a trace is free of secrets
  or personal data.
- The trace-reader can return raw stored event data. Give it access only to
  clients that are allowed to read the trace directory.
- `agent-strace mcp` is a local stdio server. It is not the authenticated HTTP
  collector documented in [server.md](server.md).

Use `agent-strace health SESSION_ID` before relying on a recorded session for
review.

## Related documentation

- [MCP recording setup](setup.md#option-2-mcp-proxy-any-mcp-client)
- [`record` command reference](commands.md#record)
- [Trace-reader command](commands.md#mcp)
- [MCP client setup and tool reference](mcp.md)
- [Registry metadata](https://github.com/Siddhant-K-code/agent-trace/blob/main/server.json)
- [Evidence health](evidence-health.md)
- [Collector server](server.md)
