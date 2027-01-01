# Push files

Two files keep what [`agent-strace login`](commands.md#login) and
[`agent-strace push`](commands.md#push) need between runs:

- `push.json`: this machine's collector key and the project choices.
- The upload ledger: what each collector has confirmed of each session.

Any client of the [collector contract](collector-contract.md) can read and
write them in this format, so another client on the same machine can take
over where agent-strace stopped. Fixtures of both are in
[`examples/push-files/v1/`](https://github.com/Siddhant-K-code/agent-trace/tree/main/examples/push-files/v1).

Both files are one JSON object in UTF-8. Version 1 can gain keys: a reader
ignores keys it does not know. A change to the meaning of a key needs a new
`version`, and a client never writes over a file whose version it does not
know.

## push.json

`~/.agent-strace/push.json`. `login` writes it. Project controls, discovery
and `logout` can change it.

```json
{
  "version": 1,
  "endpoint": "https://collector.example.com",
  "key": "ast_5c0f8e1d2b3a49768f0e1d2c3b4a5968",
  "key_id": "key-4f1a9c",
  "machine_name": "work-laptop",
  "saved_at": 1798372800,
  "projects": {
    "/home/dev/src/app": {"upload": true},
    "/home/dev/src/client-work": {"upload": false}
  }
}
```

| Field | Type | Meaning |
|---|---|---|
| `version` | integer | `1`, the version of this format |
| `endpoint` | string | The collector base URL, without a trailing `/`, at most 2048 characters |
| `key` | string | The key, sent as `Authorization: Bearer <key>`: 16 to 4096 printable ASCII characters without spaces. `push` does not send a shorter one |
| `key_id` | string, optional | The key's ID in the collector's list of keys. Only for a key from [sign-in](collector-contract.md#sign-in) |
| `machine_name` | string | The machine's name: 1 to 64 characters from `A-Z a-z 0-9 . _ -` |
| `saved_at` | integer | When `login` saved the file, in Unix seconds |
| `projects` | object | Each project directory with a saved choice of `{"upload": true}` or `{"upload": false}` |

Two optional fields apply to the current login. A new login requires a
fresh review of stores and fresh consent for automatic uploads.

- `project_stores` maps each absolute path to a reviewed `.agent-traces`
  directory to a list of exact project paths reviewed in that store.
  `push --all` checks both the store and project against this map. A project
  listed under one store grants no access to its sessions in another store.
- `auto_push` records consent for automatic uploads of new hook sessions.
  Its `id` is a random identifier of 32 lowercase hexadecimal characters and
  `since` is the opt-in time in Unix seconds, a number that `login` and
  `push on --all` write with a fraction, such as `1798786368.10814`. Only
  sessions that started at or after `since` go automatically. Missing or
  malformed consent leaves automatic uploads off. `push off --all` removes
  this field.

After `logout` the file holds only `version` and `projects`, or is gone.

How a client reads it:

- It uploads only when `key` and `endpoint` are both there, and sends the
  key to `endpoint` and nowhere else.
- A session's project is the `attribution.working_dir` in its `meta.json`,
  when that is an absolute path, normalized. Otherwise it is the directory
  that holds the trace store.
- A manual upload requires `"upload": true`. Automatic uploads also include
  new hook sessions from directories with no saved choice, once the user has
  opted in. An explicit `"upload": false` excludes the directory from both.
- Nothing of a directory turned off is sent, so discovery and `push --all`
  do not read its project configuration: a `push.endpoint` there that names
  another collector does not stop them.

The file has mode `0600`, in a `~/.agent-strace` directory with mode `0700`.
A writer holds an exclusive lock on `push.json.lock` next to it, writes a
temporary file in the same directory and renames it over `push.json`.

The CLI also keeps a local work queue for automatic uploads in
`~/.agent-strace/push-pending.json`. It contains paths and IDs and no
collector key. See [push](commands.md#push) for how hooks retry pending
sessions. The queue holds up to 4,096 sessions. If it fills, a later
trigger can still drain it. Use manual review for anything left out.
A writer of the queue holds a lock on `push-pending.json.lock`, and the one
upload worker of the machine holds `push-worker.lock`, both next to
`push.json`.
Private files in `~/.agent-strace/push-receipts/`, one for each session and
named by the SHA-256 of its ID, bind session IDs to their original store,
project and start time through digests. They retain
the last approved event digest and any out-of-order links. This allows
the worker to skip recordings with gaps in consent. A new opt-in starts
a separate generation. Each store keeps its own ledger for both upload
modes.

## The upload ledger

`push-ledger.json` in the trace store: the `--trace-dir` directory, or its
`workspaces/<id>` directory when `AGENT_STRACE_WORKSPACE` is set. `push`
writes it. It is never sent.

```json
{
  "version": 1,
  "endpoints": {
    "https://collector.example.com": {
      "sessions": {
        "2f4c9a1b7e3d4c55": {
          "confirmed_seq": 214,
          "confirmed_count": 213,
          "confirmed_bytes": 98304,
          "meta_sha256": "9b1d0c6f3e2a4d5b8c7e6f1a2b3c4d5e6f708192a3b4c5d6e7f8091a2b3c4d5e",
          "status": "uploaded",
          "tier": "metadata",
          "sanitizer_version": "1",
          "updated_at": 1798373100
        },
        "8a1d3e5f7b9c0d2e": {
          "confirmed_seq": 0,
          "confirmed_count": 0,
          "confirmed_bytes": 0,
          "meta_sha256": "",
          "status": "sending",
          "tier": "metadata",
          "sanitizer_version": "1",
          "updated_at": 1798373160,
          "error": "count_mismatch"
        }
      }
    }
  }
}
```

`endpoints` has one key for each endpoint, written as `push.json` names it,
with `sessions` under it: one entry for each session ID. What one collector
confirmed does not count at another.

| Field | Type | Meaning |
|---|---|---|
| `status` | string | `uploaded` once the collector's `event_count` and `max_seq` equal the local file's, after the last `POST /sessions` of the run was accepted, when `push` finds the session streamed (see `streamed_count`), and when it settles the session by exact count (see `settled`). `sending` while part or none of the session is confirmed. Before it first posts a session the ledger has no entry for, or one for a session it found streamed, with no line confirmed, and counted exactly (see `streamed_exact`), `push` writes the ledger with a `sending` entry for it, so a run that stops or is killed after the post leaves that entry. For a session with no entry, the entry goes with the write after the session before it in the run, so a run can leave it before it sent anything of the session. Otherwise, as for the run's first session, `push` writes it just before the post. It holds nothing confirmed and no `streamed_count` that run found, so the next run reads the counts first, and claims a chain result, as it would with no entry, or with the entry it had, but the session settles nothing from it |
| `confirmed_seq` | integer | The `max_seq` the collector confirmed, `0` before the first match. The next run sends the lines after it. When the collector later reports fewer events or a lower `max_seq` than the local file, it lost lines, and `confirmed_seq`, `confirmed_count` and `confirmed_bytes` go back to `0` and `meta_sha256` to `""`, so the next run sends the whole session |
| `confirmed_count` | integer | The `event_count` the collector confirmed |
| `confirmed_bytes` | integer | The bytes of `events.ndjson` the confirmed lines cover, up to the end of the last full line. While the file keeps this size and the metadata is unchanged, a run does not read the file again |
| `meta_sha256` | string | SHA-256, as lowercase hex, of the session metadata that was sent, without the [contract session fields](collector-contract.md#session-fields): UTF-8 bytes of JSON with sorted keys, `", "` and `": "` as separators, and every character outside ASCII as a `\uXXXX` escape, as Python's `json.dumps(body, sort_keys=True)` writes it. When the local metadata gives another digest, the next run sends the metadata again. `""` before the first match. A client that computes it another way sends the metadata once more and nothing else |
| `tier` | string | The `upload_tier` the lines were prepared for: `metadata` |
| `sanitizer_version` | string | The version of the rules that prepared the lines after the ones in `earlier_rules`. For the metadata tier this is the version of push's metadata rules, `1` |
| `earlier_rules` | array, optional | One object for each earlier version of the rules the session went with, oldest first: `sanitizer_version`, and `up_to_seq`, the `confirmed_seq` when the rules changed |
| `streamed_count` | integer, optional | How many lines, at least, the collector has for the session that this machine never had: lines without a `seq`, as [hooks](commands.md#hook) stream them, with or without `--metadata-only`. This version writes it with `status` `uploaded`, and with `confirmed_seq` and `confirmed_count` `0`, when it finds the session streamed: no local event lines, and the collector's events all without a `seq`. It also writes it with `status` `uploaded` and the local lines confirmed when it settles the session by exact count (see `settled`). `push` cannot confirm those lines, and does not send the session again until the metadata it sends changes or `events.ndjson` gains an event line: a blank line, or a change to a field it leaves out, sends nothing. While an entry has it, the collector holds lines this machine never had, so `push` posts the session's metadata without `local_chain_ok`. A later run keeps it on a `sending` entry when a request fails. When the collector's counts are those the streamed lines explain, the local file's `max_seq` and at least this many more events than the file, the run sets it to the events beyond the file's: this count, or more, as streamed lines can hide in the `seq` gaps that blank lines leave. Other counts drop it. A `sending` entry also gets it in three cases: when the counts `push` reads first, for a session the ledger has confirmed no line of, show more events than `max_seq` (the difference: a line with a `seq` is stored once, so at least that many have none); when a run's counts have the file's `max_seq` and more events than the file, and the entry has no `streamed_count` (the events beyond the file's); and with `streamed_lost`, below. A `push` that does not know this field reads an `uploaded` entry with it as an uploaded session with no lines, and skips it the same way; when the session changes, such a `push` fails it with `count_mismatch` and keeps the field, also on a `sending` entry. This version reads it whatever the status: when the collector has fewer events than this, plus the lines sent in that run, the run fails with `streamed_lost`. Only an `uploaded` entry with it is skipped as streamed, and only when it is not settled by exact count |
| `streamed_exact` | integer, optional | `streamed_count`, counted exactly: `push` read it before it posted anything of the session, from counts with a `max_seq` of `0`, for a session the collector stores with `upload_tier: "metadata"`, while the ledger showed no `push` had posted the session there. It counts only on an `uploaded` entry whose `streamed_count` is the same: a `push` that does not know it keeps it on the `sending` entry of a run that fails, and writes an `uploaded` entry anew without it, so what such a `push` leaves counts for nothing. With it, a run whose last counts have the local file's `max_seq` and the local lines plus exactly this many events settles the session. Each run that sends the session writes it again or drops it |
| `settled` | string, optional | `exact_count` on an `uploaded` entry with local lines and streamed ones that `push` settled by exact count: the collector had every local line, as far as counts tell, the `streamed_exact` lines, and no more. A local line the collector lost at any time after `push` counted the streamed lines, in that run or between runs, goes unseen when the hooks streamed one more line since: a later run that settles the session again goes by the same count. The entry also has `streamed_count`, so a `push` that does not know these fields still posts the metadata without `local_chain_ok`, checks for lost streamed lines, and fails the session with `count_mismatch` once it changes. While the entry is unchanged, this version counts the session as up to date |
| `updated_at` | integer | When the entry was last written, in Unix seconds |
| `error` | string, optional | Why the last run did not mark the session `uploaded`: a [public code](collector-contract.md#codes) the collector answered with, or one of the codes below. No other text from the collector is written |

| Code | Meaning |
|---|---|
| `count_mismatch` | The collector's `event_count` or `max_seq` differs from the local file's, for example because it also holds lines without `seq` for the session that `push` did not count exactly (see `streamed_exact`), because it lost lines, or because the local file got shorter |
| `streamed_lost` | The collector has fewer events than the `streamed_count` an earlier run recorded, plus the lines sent in this run: it lost lines the hooks streamed, or the session was deleted there. This machine has no copy of them, so `confirmed_seq`, `confirmed_count` and `confirmed_bytes` go back to `0` and `meta_sha256` to `""`. `streamed_count` becomes the collector's count less the lines sent in this run, the streamed lines it still has, when that is above `0`; the next run checks against it, or, with none left, records what the collector has then |
| `refused` | The collector refused a line with a code other than `internal_error`, or without listing which line |
| `connection_reset` | The collector closed the connection on a one-line batch, maybe one over its body limit |
| `payload_too_large` | A one-line batch is over the collector's body limit |
| `unexpected_answer` | A 2xx answer to `POST /events` or `GET /sessions/<id>` is not a JSON object, or the answer to `POST /events` does not count the lines of the batch |
| `not_found` | The collector has no such session after the upload |
| `http_<status>` | An error answer without a public code, such as `http_500` |

Rules for a client:

- The collector's counts are the record, not the ledger. A ledger that is
  lost or emptied costs one more upload, since the collector stores each
  (`session_id`, `seq`) once: deleting it is how to send every session again.
  The counts are read only for a session that is sent, so a collector that
  lost an uploaded session gets it back only once the session changes.
- The ledger records what the client confirmed. Lines that a run sent but
  did not confirm, because it failed or was stopped, may be stored under that
  run's rules, whatever `sanitizer_version` and `earlier_rules` say: the
  collector keeps the first copy of each `seq`.
- An entry with a missing field or a field of the wrong type counts as
  absent: the session is sent again from `seq` 1.
- An entry whose `tier` is not the one the client prepares lines with is
  left as it is. It is up to date while it is `uploaded` with
  `confirmed_bytes` bytes still in `events.ndjson`; once the session has new
  lines, the client sends nothing more of it.
- An entry from an earlier `sanitizer_version` that is `uploaded`, with
  `confirmed_bytes` bytes still in `events.ndjson`, is up to date. When the
  session has new lines, they go with the client's rules, and the entry gains
  the earlier version in `earlier_rules`. An entry from a later version, or
  from one that is not a number without leading zeros, gets no new lines.
- A JSON object with a `version` other than `1` stops the client before it
  sends anything, whatever else it holds, and is left as it is. Any other
  ledger that is not an object with `version` and `endpoints` is replaced,
  after a warning.
- An entry that says `uploaded`, whose `events.ndjson` still has
  `confirmed_bytes` bytes and whose metadata gives the same `meta_sha256`, is
  up to date without reading the file: event files are only appended to.
  Digests made with other rules do not compare, so for such an entry the
  size alone tells.
- A writer holds an exclusive lock on `push-ledger.json.lock` for its whole
  run, and writes the ledger after each session, to a temporary file with
  mode `0600` that it renames over `push-ledger.json`.

### Upgrading from 0.155.0 and earlier, and going back

The ledger keeps version `1`. This version adds two optional fields,
`streamed_exact` and `settled`, and changes no other field.

- **Upgrading.** No version up to 0.155.0 writes `streamed_exact`, so no
  session that a ledger from 0.155.0 and earlier records settles by exact
  count. Ledgers that 0.152.0, 0.153.0, 0.154.0 and 0.155.0 wrote read the
  same: a session with local lines and streamed ones keeps failing with
  `count_mismatch`, as it did. A session the ledger has no entry for can
  settle in its first run. That includes one that 0.152.0, 0.153.0, 0.154.0
  or 0.155.0 posted in a run that stopped or was killed before it wrote the
  ledger, since they write no entry before they post: it can settle next to
  lines a hook without `--metadata-only` streamed since (see
  [push](commands.md#push)).
- **Going back.** 0.152.0, 0.153.0, 0.154.0 and 0.155.0, which have the
  same `push`, read a ledger this version wrote. While a settled session is
  unchanged, they send nothing for it and count it as streamed, which fails
  no run. Once the session changes, they post the metadata without
  `local_chain_ok`, since the entry has `streamed_count`, check for lost
  streamed lines, and fail the session with `count_mismatch`, as they fail
  any session with local lines and streamed ones. They keep the new fields
  on that `sending` entry, and this version then settles nothing from it. A
  run of this version that stopped or was killed while it sent a session, or
  once it was done with the session before it, leaves a `sending` entry with
  nothing confirmed. In the same place they leave no entry, or the entry the
  session had, and they read the `sending` entry as they read that: they
  read the counts first, and claim a chain result, just the same.
- **Receivers.** Nothing changes in the contract. A run that settles a
  session sends the requests it would send anyway, and every body of such a
  session leaves `local_chain_ok` out. When `push` cannot write the ledger,
  as on a full disk, a run still stops at the first write that fails, but
  that can now be the write just before a post: the run then stops before
  it posts that session, where it used to post it and then stop.
