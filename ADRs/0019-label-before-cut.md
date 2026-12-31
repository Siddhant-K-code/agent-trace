# ADR-0019: Make the Label Before Cutting the Output

**Status:** Proposed (RFC, comments welcome)
**Date:** 2026-12
**Deciders:** Siddhant Khare

## Context

`push --verification` sends a short label, such as "test passed", instead of
private text. Four gaps are left:

| Gap | Why it happens |
|---|---|
| A long passing test reads `unknown` | The output is cut before the label is made |
| `rm -rf` or a force push has no label | Only tests and checks get one |
| Automatic uploads have no labels | Only manual uploads add them |
| A customer name in a tool or field name is sent | Only values are hidden, not names |

Today:

```mermaid
flowchart LR
    A[Command runs] --> B[Cut the output] --> C[Save] --> D[Make the label] --> E[Manual upload]
    C --> F[Automatic upload, no label]
```

## Proposed decision

Make the label first, while the full output is still there. Then cut.

```mermaid
flowchart LR
    A[Command runs] --> B[Make the label] --> C[Cut the output] --> D[Save both] --> E[Any upload]
```

1. **Label before the cut.** Save `passed`, `failed` or `unknown` with the event.
2. **Label risky actions.** Use a few fixed words, never the command itself.
3. **Send labels in automatic uploads too.** Off until a team turns it on.
4. **Send only names we know.** Any other tool or field name is replaced. A team
   can list its own safe names.

| What happened | Sent today | Sent after |
|---|---|---|
| A test passed with long output | `unknown` | `passed` |
| `git push --force` | no label | `force_pushed` |
| Tool `mcp__jane_doe__open` | `mcp__jane_doe__open` | `custom_tool` |

If accepted, build it in four small pull requests, one per step.

## Alternatives

- **Keep more output.** Longer output would still be cut, more private text
  would sit on the laptop, and the other three gaps would stay.
- **Send the full text.** It closes the gaps but gives up the privacy promise.

## Consequences

- Only words from a fixed list are added, so labels cannot leak private text.
- Labels also work when a team saves no output at all.
- A risky command hidden inside a script is still missed.
- Custom tools look the same in an upload until a team lists them.
- Test commands take about 0.3 seconds longer, because the hook does more work.
  Load that code only for commands that need it.
- Uploads gain new fields, so the contract in
  [ADR-0018](0018-collector-wire-contract.md) needs an update.

## Open questions

1. Should unknown tool names be hidden by default, or only when a team asks?
2. Which risky actions come first? Suggested: deletes, force pushes, database
   changes, uploads and deploys.
3. Is 0.3 seconds more on test commands acceptable?
