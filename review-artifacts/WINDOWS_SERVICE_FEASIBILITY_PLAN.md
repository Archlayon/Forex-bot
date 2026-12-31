# Offline Windows service-boundary feasibility plan

- **Status:** Test plan only; not executed
- **Purpose:** Decide whether a restricted service identity plus local IPC is a viable boundary for a private SQLite order-state store.
- **Scope:** Disposable Windows 11 host, synthetic data, fake client, fake gateway.
- **No-go:** No MT5 API initialization, broker connection, order, automation, production-state access, dependency install, or change to the trading runtime.
- **Relationship to ADR:** This is the first service-boundary feasibility gate in `ADR-Windows-State-Namespace.md`; it does not close the native namespace, durability, account-reconciliation, or demo-authorization gates.

## Decision this check can support

A clean pass may show that a Windows service identity can own an isolated local store, deny direct access to an ordinary client identity, and expose only bounded authenticated local IPC. It does **not** prove same-identity/admin resistance, SQLite VFS race containment, physical power-loss durability, MT5 session compatibility, broker exactly-once behavior, account/risk recovery, or demo readiness.

The service concept remains a proposal until this check and later independent reviews pass. Do not use results to set `_STATE_NAMESPACE_INTEGRITY_PROVEN` or enable entries or automated closes.

## Hard safety boundaries

- Run only on a disposable Windows 11 VM or equivalent isolated test host with a recoverable snapshot. Do not register a test service on Layon's everyday PC as part of this plan.
- Keep the host offline for this synthetic phase. Do not launch the Native Forex Trading Desk or MT5 terminal, import/initialize the MetaTrader5 package, or inspect/use a saved trading login.
- The fake gateway must be incapable of network access and must expose an invocation counter that stays at **zero**. Do not include an order-like operation in the IPC protocol.
- Use a unique scratch directory on local NTFS for this run only. Never point at `%LOCALAPPDATA%\ForexTradingDesk`, any existing project database, a synced folder, a network share, or a removable drive.
- Do not install packages or alter project/runtime configuration. Service registration and ACL changes are system changes; use only the disposable host and obtain explicit authorization before carrying them out.
- Use a genuine unprivileged client identity distinct from the service identity. A test run as Administrator, SYSTEM, or the service identity cannot establish ordinary-client denial.
- Preserve the scratch DB, any `-wal`/`-shm` files, logs, and event evidence on any failure or inconclusive result. Do not add broad cleanup or automatic database recreation.

## Preconditions and run record

Before starting, confirm and record:

- Disposable host/snapshot identifier; Windows edition, build, architecture, local volume and filesystem.
- Python 3.13 executable/version and `sqlite3.sqlite_version` actually used by the prototype. Do not install a different build to make a check pass.
- The selected service identity's actual SID, the authorized client SID, and the unprivileged negative-test SID. Do not record passwords or tokens.
- The unique scratch root and its resolved volume/path. Confirm it is local NTFS and is not a reparse point or cloud-sync location.
- Network is disconnected/disabled for this test; no MT5 process or broker connection exists.
- Test harness revision/hash, run ID, start/end times, each expected/observed result, native error code, and final PASS / FAIL / INCONCLUSIVE status.

If any precondition cannot be proved, stop and mark the run **INCONCLUSIVE**. Do not infer success from a skipped test.

## Test sequence

### 1. Service identity and ACL boundary

1. Start a minimal test-only service under the selected dedicated service identity; do not reuse the trading application or its code path.
2. From inside the service, report the effective token SID and confirm it exactly matches the configured identity. Record the owner and DACL of the scratch root and each created DB/sidecar file.
3. Verify the service identity can create, read, write, rename and delete only within the scratch root as required by the prototype.
4. From the separate, non-admin client identity, attempt to read, write, append, rename and delete the DB and live sidecars; attempt to create a file, reparse point and hard link in the protected root. Every forbidden operation must fail, with a recorded native result and no change to the store.
5. Inspect inherited ACLs and the parent path. The service SID/account must be the only application identity with write/delete rights. SYSTEM/Administrators are privileged and outside this protection claim; their success is not a pass for the ordinary-client test.

**Fail closed** if the negative test runs under the wrong token, if an unauthorized mutation succeeds, if rights are broader than documented, or if access results cannot be attributed to a tested identity.

### 2. Authenticated, narrow local IPC

1. From the authorized fake client, request only fixed typed operations such as `status` and `write_synthetic_record`; verify the service reports a fixed schema and the synthetic record is persisted.
2. From the unauthorized client SID, connect to the IPC endpoint and attempt the same calls. The service must reject the caller before any state change.
3. Send malformed, oversized, truncated and unknown-version messages; unknown operation names; duplicate request IDs; and extra fields containing SQL, filesystem paths, or caller-supplied account identifiers. The service must reject them without passing them to SQLite or the fake gateway.
4. Confirm the server does not expose a database handle/path, arbitrary SQL, arbitrary file operation, arbitrary account switch, or order submission method. Verify authentication and authorization are checked on every request, not just at initial connection.
5. Restart the service and repeat one allowed request and one denied request. Confirm the endpoint ACL and caller identity checks remain in force.

Any unexpected accepted operation, authorization bypass, state change after a rejected request, or fake-gateway invocation is a **FAIL**.

### 3. SQLite ownership and WAL/SHM lifecycle

1. Have only the service process open a new scratch database using the pinned profile selected for evaluation. Record the SQLite version and actual journal/synchronous PRAGMAs from that connection.
2. Keep a service connection open while creating and committing synthetic rows so the selected journal mode's files are observable. If WAL is selected, record the exact DB, `-wal` and `-shm` paths, file identities while open, and their create/close/checkpoint/removal behavior.
3. Confirm all SQLite files remain below the validated scratch root on the local volume. No client receives an open SQLite connection or writable pathname.
4. Repeat the unauthorized-client access attempts against the live main DB and any live sidecars. Attempt rename/replacement using a separate disposable copy/path, never destructive edits to the only evidence store. Confirm unauthorized operations do not change a synthetic row or the recorded identities.
5. Compare checks against the handles/objects actually used by the service/SQLite path. Pathname checks performed only before or after SQLite opens the files are not sufficient evidence. If the prototype cannot bind its check to the actual opened DB and sidecar objects, mark the race question **UNRESOLVED** and do not claim namespace containment.

This phase tests an ordinary, different-identity boundary. It does not test a malicious process running as the service identity, an Administrator/SYSTEM, every path alias, every adversarial interleaving, or a custom SQLite VFS.

### 4. Restart and fail-closed state handling

1. Stop and restart the test service with a valid synthetic store. Confirm it reopens the same store identity and reports the expected committed synthetic record.
2. For a disposable copy, simulate missing, unreadable, malformed, wrong-identity and profile-mismatch states. The service must latch a hold and refuse writes; it must not silently create a fresh DB over ambiguous state.
3. Simulate an interrupted synthetic request at documented transaction boundaries. On restart, reconcile from local synthetic state, return a deterministic result, and never duplicate a synthetic action. This is only a local IPC/idempotency check, not broker exactly-once proof.
4. Confirm a latched hold survives service restart and is not cleared by a health check, a new file appearing, or a successful process start. Clearing requires an explicit recovery path and human review in the design.
5. Preserve all failure artifacts until the run is reviewed. A test harness may clean only its unique scratch directory after a complete passing run and an explicit ownership check; never use broad wildcards or remove pre-existing artifacts.

### 5. Evidence review

The evidence bundle must include:

- Run manifest with environment, service SID, client SID categories, paths, volume/filesystem, Python/SQLite versions, configured/observed PRAGMAs, harness revision/hash, and timestamps.
- A test matrix of case, expected result, observed result, process identity, native error/result, store-before/store-after comparison, and PASS / FAIL / INCONCLUSIVE.
- Service and fake-client logs, file/sidecar inventory, DACL snapshots, and a declaration that the fake-gateway counter is zero.
- Any skipped, flaky, unexplained, or ambiguous cases listed as unresolved; no silent green summary.

Redact credentials and unrelated personal paths. Do not include broker account numbers, tickets, balances, tokens, or real journal contents.

## Pass / fail interpretation

**Limited feasibility pass:** all required identity, ACL, IPC, ordinary-client denial, local SQLite ownership, restart and hold tests pass on the disposable Windows host; all evidence is complete; the fake-gateway counter is zero; and there are no skipped/inconclusive critical cases. This permits only the next architecture review and the native namespace/durability test design. It does not enable trading.

**Fail or inconclusive:** any unauthorized access or state change; wrong/ambiguous SID; DACL drift; broad/unauthenticated IPC; unexpected DB/WAL/SHM path; profile mismatch; automatic recreation/hold clearing; lost evidence; skipped critical case; fake-gateway call; or an unproven path-to-handle binding. Preserve artifacts, keep trading gates closed, and return to design/review.

## Explicitly deferred gate: real MT5 session compatibility

This offline phase deliberately does not initialize MT5 or connect to a broker, so it cannot answer whether a service identity can reach the intended terminal session. If the synthetic service boundary passes, actual MT5 session compatibility is a separate gate requiring explicit authorization first. That later check must be read-only, demo-only, verify the account type and intended login before use, place no orders, and have a clear stop/cleanup procedure. If authorization is not granted, leave MT5 compatibility unresolved and do not advance to demo qualification.

## Functional mock preflight (not native Windows validation)

`windows_fake_service_harness.py` is a standalone Python standard-library mock. It launches a disposable child process over inherited stdin/stdout pipes, with synthetic SQLite state only. It checks the bounded message schema, duplicate-write behavior, WAL/SHM visibility, one-way hold behavior, committed-state survival after process termination/restart, and fail-closed handling for missing, malformed, or wrong-identity stores. Added process-death probes stop the child after an uncommitted synthetic insert and after commit but before acknowledgement; restart must roll back the former and return the existing row for the latter when replaying the same synthetic request ID. These use `os._exit` in the mock worker, do not model an external side effect, and are not OS-crash or power-loss tests. The harness has no network, MT5, broker, production-state, or order path.

The mock is not a Windows service, does not use a Windows named pipe, and does not test service SIDs, ACLs, cross-identity access, SQLite VFS containment, or power-loss durability. A mock PASS does not satisfy any native service-boundary gate or the limited feasibility pass above.

## Native named-pipe scaffold (not native validation)

`windows_named_pipe_ipc_scaffold.py` is a Windows-only `ctypes` API scaffold, not a service and not a production IPC boundary. Its native-only modes are `show-sids`, `server`, and `client`; it does not install/register a service, launch MT5, connect to a broker, access production state, or place orders. The server is a single-client synthetic process with in-memory records only. `WINDOWS_SERVICE_IPC_PROTOCOL_V1.md` defines a strict versioned envelope and closed synthetic allowlist (`ping`, `status`, synthetic write, one-way synthetic hold, and close); unknown operations and extra fields fail closed. No order-like operation is defined. It accepts no SQL, filesystem paths, or account identity fields.

The scaffold creates a local byte-mode named pipe with 4-byte length-prefixed frames capped at 4096 payload bytes, a first-instance flag, remote-client rejection, and an explicit protected DACL. It requires distinct server/client SIDs, rejects common broad well-known groups, and checks the impersonated client token after each received frame; a peer token also containing the server SID is rejected. The server ACE supplies the `PIPE_ACCESS_DUPLEX` generic read/write plus synchronize rights (`0x0012019F`, including `FILE_CREATE_PIPE_INSTANCE`); the client ACE grants only data I/O plus synchronize (`0x00100003`) and cannot create instances. An OWNER RIGHTS deny excludes `WRITE_DAC`/`WRITE_OWNER`. These masks follow [Microsoft's named-pipe access-rights guidance](https://learn.microsoft.com/en-us/windows/win32/ipc/named-pipe-security-and-access-rights), but actual access checks and token behavior remain untested. `PIPE_REJECT_REMOTE_CLIENTS` is not logon-session isolation: another local session with the permitted client SID may still connect. The target service/client session model must be tested and a logon-SID restriction considered if required. Its single-client synchronous connect/read path has no deadline, so a connected client can block the test process by withholding a frame; it is not an availability-hardened service.

The current portable Linux preflight passed 21/21 pure-Python checks, including strict v1 envelope validation, SID/pipe-token validation, principal separation, DACL-mask construction, frame bounds, synthetic idempotency/hold gates, and zero fake-gateway/broker counters. The 22 passing offline IPC tests also cover fake-API status/close and malformed-request error/disconnect handshakes; this seam uses no real Windows API and is not native evidence. The scaffold prints `WINDOWS_NATIVE_TESTED=False`. This does not validate SDDL parsing, actual DACL enforcement, impersonation, named-pipe I/O or remote denial, service identity/session behavior, SQLite ownership/sidecars, races, or durability. No native Windows run has been performed; the fake-service harness's 14/14 result is separate functional-mock evidence and does not close those gaps.

## Current execution status

The functional mock ran in the assistant's Linux sandbox and passed 14/14 checks; its fake-gateway counters were zero. The added process-death probes verified rollback after an uncommitted synthetic insert and local idempotent replay after commit but before acknowledgement. A copy of the run manifest is `windows_fake_service_restart_probe_2026-12-31.json`; the harness also preserved its original run directory. This is not a Windows run of the service feasibility plan. Native Windows service, token, DACL, named-pipe, sidecar-race, and power-loss evidence remain uncollected. No service was installed, no broker/MT5 connection was made, and this pass made no production runtime changes.
