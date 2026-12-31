# Windows service IPC protocol v1 (proposal)

**Status:** design/test artifact only. This is not a Windows service, production IPC contract, or authorization to run the bot. It must not be used to clear issue #27 or any execution gate.

## Scope and framing

The named-pipe scaffold accepts one bounded message per exchange. A frame is a 4-byte big-endian unsigned length followed by 1–4096 UTF-8 JSON bytes. The top-level value must be an object. Duplicate JSON keys, invalid UTF-8/JSON, non-finite JSON constants, oversized frames, and unknown fields are rejected. No implicit path, SQL, identity, or account fields are accepted.

Every request uses an exact versioned envelope:

```json
{"version":1,"request_id":"demo-1","op":"ping"}
```

`version` must be the JSON integer `1` (booleans are not integers here). `request_id` must match `[A-Za-z0-9_.-]{1,64}`. Each operation has a closed exact-key schema; extra keys fail closed. Responses echo the request id when it is valid.

## Synthetic allowlist

| Operation | Exact additional fields | Effect in scaffold |
|---|---|---|
| `ping` | none | Reports synthetic service identity and zero gateway/MT5 counters. |
| `status` | none | Reads only in-memory synthetic hold/record counts. |
| `write_synthetic` | `label` matching `[A-Za-z0-9_-]{1,32}` | Adds an in-memory test record; same id and label is a duplicate, same id with a different label is rejected. |
| `latch_hold` | `reason` exactly `synthetic-test` | Sets an in-memory hold that cannot be cleared through this protocol. |
| `close` | none | Acknowledges client shutdown. |

No trading, order, account selection, persistent-state, hold-clear, filesystem, or database operation is defined. Unknown operations are rejected. The allowlist is deliberately not a production service API.

## Response envelope

Success is exactly `{"version":1,"request_id":"demo-1","ok":true,"result":{...}}`. Error is exactly `{"version":1,"request_id":"demo-1","ok":false,"error":"invalid_fields"}`; for an unparseable request the server may use `request_id:null` and then closes the connection. Error codes are bounded lowercase identifiers. A client rejects a mismatched response id.

## Idempotency and state limits

The synthetic write's request-id map exists only in process memory. It is not durable, anti-replay protection, cross-process coordination, or restart-safe idempotency. The test hold is also only in memory. These are protocol-shape exercises, not the durable reservation/commit record required by the bot.

## Trust boundary and unresolved work

The scaffold is a single-client synchronous probe. Its pure-Python tests can validate schema and state-machine behavior only. They do not establish Windows SID/ACL enforcement, logon-session isolation, service identity, message deadlines, client liveness, SQLite/VFS containment, WAL/SHM ownership, rollback resistance, crash durability, or atomicity between durable reservation and a gateway handoff. The synchronous read path has no deadline and can be blocked by a client withholding a frame.

A real service boundary would still need a separately reviewed service-owned state design, independent resolution of the namespace/replacement race and issue #27, correct session architecture, native Windows security/durability testing, and explicit authorization for each later stage. No MT5, broker, account, or order path is included or tested here. Keep `_STATE_NAMESPACE_INTEGRITY_PROVEN = False` and all existing execution barriers unchanged.
