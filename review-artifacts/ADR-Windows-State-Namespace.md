# ADR: Windows order-state namespace and durability

- **Status:** Proposed; not approved for implementation or trading enablement
- **Date:** 2026-12-30
- **Decision owner:** TBD
- **Required reviewer:** Independent Windows/SQLite reviewer, TBD
- **Scope:** Native Windows order-state storage, namespace integrity, and crash durability for the Forex Trading Desk

## Decision summary

Keep Windows 11 as the preferred eventual host for native MT5/Python integration, but keep the runtime fail-closed. The first architecture to assess is a **restricted, service-owned state boundary**: one dedicated low-privilege Windows service identity owns the local SQLite state and the order-handoff coordinator; clients use a narrow local IPC interface and do not open or mutate the database directly.

This is a design candidate, not an approved implementation. Before selecting it, prove that the supported MT5 terminal/Python integration works reliably in the intended Windows session and identity model. If it does not, stop and compare a reviewed custom SQLite VFS or another explicitly isolated design. Do not substitute a path-check wrapper or registry marker and call Gate 2 closed.

Until all gates in this ADR pass, keep `_STATE_NAMESPACE_INTEGRITY_PROVEN = False`, automated entries blocked, and automated closes stopped. A test pass does not authorize demo or live trading.

## Context

- The current source package documents Windows and Python 3.13 as its target, while explicitly stating that this checkout has not been validated on Windows. Existing user-facing setup requires the MT5 desktop terminal to be running and signed in to the intended demo account.
- The current runtime contains a hard-false namespace-integrity gate. The order-state implementation currently refuses platforms without its verified Linux directory-fsync path.
- Experimental Windows guards use handle-derived IDs and omit `FILE_SHARE_DELETE` on some handles. They are not integrated into SQLite's file operations; they allow in-place writes, do not automatically cover transient WAL/SHM names, and their two-pass pathname check still has an acquisition race. Their mocked calls are not Windows-kernel evidence.
- Windows' `FILE_ID_INFO` is useful for comparing two open handles. It is not a durable authorization token for a path after handles close, and it does not by itself bind SQLite's later path opens to the inspected object.
- SQLite WAL creates `-wal` and `-shm` companion files and is designed for participating processes on the same host, not across network filesystems. WAL does **not** require those processes to use the same Windows account. This ADR proposes the stricter policy that only the state-owning service identity opens the database and its sidecars; other components use IPC. SQLite communicates with the filesystem through its VFS, so safeguards outside the actual VFS path do not automatically contain database and sidecar operations.
- `FlushFileBuffers` and registry flushing have documented file/hive scopes. `MoveFileEx(MOVEFILE_WRITE_THROUGH)` and `ReplaceFile` have different documented contracts; `ReplaceFile` says `REPLACEFILE_WRITE_THROUGH` is unsupported. These facts do not establish a universal Windows user-mode recipe for parent-directory durability through arbitrary power loss or hardware failure.
- A database plus a matching marker restored from the same old snapshot can still look internally consistent. A separate registry marker is neither atomic with SQLite nor, by itself, anti-rollback protection.

## Requirements and threat model

The design must state which of these it addresses; passing one must not be described as passing the others:

1. Process crash, abrupt process termination, and OS restart.
2. Concurrent or accidental modification by another ordinary process or Windows identity.
3. Namespace replacement/races by a process running with the same user rights.
4. Restore/rollback of an older database and its matching marker or backup.
5. Administrator/ SYSTEM modification, filesystem corruption, storage-controller failure, or sudden physical power loss.

The proposed service boundary targets ordinary clients that do not possess the service identity or administrator rights. It does **not** claim protection against administrators/SYSTEM, malicious code running inside the service identity, or storage hardware that fails to honor flushes. If same-identity adversarial replacement or rollback must be covered, that requirement needs a stronger, independently reviewed design and possibly a trusted external monotonic witness. If the threat model remains ambiguous, fail closed.

## Proposed architecture to assess

1. **One state authority.** A dedicated low-privilege service identity owns the state directory and is the sole application identity with write/delete rights. The deployment specification must name its actual service SID/account and document the DACL; any SYSTEM or administrator access is privileged maintenance access and explicitly outside the protection claim. One service process owns the SQLite connection, account-bound order state, and reserve/submit/reconcile coordinator. Other components use authenticated local IPC with an explicit allow-list of typed operations and caller authorization. Clients cannot supply SQL, database paths, or unvalidated account identifiers; the service derives or validates account binding itself.
2. **Local storage only.** Use a fixed local NTFS volume. Reject network shares, removable media, cloud-synced directories, unexpected reparse points, unsupported filesystems, and paths that cannot be resolved unambiguously. Do not move active state between Linux and Windows. Prove that namespace checks apply to the exact DB and sidecar objects SQLite opens; checking a pathname before or after SQLite opens it is not sufficient. If the service boundary cannot prevent relevant actors from replacing those objects, keep the gate closed or use a reviewed VFS design.
3. **Explicit SQLite profile.** Pin the supported Windows build, Python 3.13 patch level, bundled SQLite version, journal mode, synchronous setting, timeout and checkpoint/recovery behavior. Record the actual PRAGMA values at startup and fail closed on mismatch. Do not rely on SQLite defaults. WAL requires participating processes to be on the same host, not the same Windows account; this architecture intentionally restricts DB and sidecar access to the state-owning service identity. Test the `-wal`/`-shm` lifecycle under that boundary.
4. **Identity and recovery.** Bind the account identity and store identity to the durable state. Missing, malformed, mismatched, unreadable, or partially initialized state must stop new entries; never silently create a replacement store over an existing or ambiguous database. After restart or restore, missing, partial, or ambiguous broker history blocks new submissions until reconciliation is complete. Recovery after uncertain submit acceptance is reconciliation, not automatic resubmission.
5. **Rollback boundary.** Define backup/restore policy separately. A restored older matching DB/marker is not detected merely because the pair matches. If rollback detection is required, identify and review an independent trusted witness; otherwise explicitly exclude hostile rollback and require complete broker/account reconciliation before reopening entries after any restore.
6. **MT5 session compatibility.** Prototype whether the service identity can reliably own or reach the intended signed-in MT5 demo terminal, including restart, logout, terminal update, and IPC failure behavior. If the terminal requires an interactive session that the service cannot safely support, do not weaken the storage boundary silently; return to architecture review.

A custom SQLite VFS is the fallback candidate if the service boundary cannot satisfy the namespace requirement. It would need to control and test the complete SQLite file-operation surface, including main DB, journal/WAL/SHM, locking, access checks, delete/rename, checkpoint, error cleanup and sync. A standalone pre/post path guard is not equivalent. No custom VFS or service code is authorized by this ADR.

## Alternatives considered

| Option | Assessment |
|---|---|
| **Registry anchor plus `RegFlushKey`** | Useful for persisting registry-hive data, but not atomically coupled to SQLite, does not contain DB/WAL/SHM opens, and does not by itself prevent restoring an older matching pair. Rejected as a Gate 2 solution. |
| **Two-pass `FILE_ID_INFO` pathname guard / no-delete-sharing lease** | Can detect some substitutions and may block some rename/delete operations while handles are open. It does not cover in-place writes, all aliases, SQLite's transient sidecars or the race before the handles are acquired. Keep as a test component only, not the security boundary. |
| **Private local NTFS directory, ACL and singleton mutex in the desktop process** | Good baseline against accidental access and other identities. A mutex prevents cooperating duplicate instances, not a same-rights process from editing files; it does not solve rollback or physical durability. Insufficient alone for the current race gate. |
| **Restricted service-owned store with local IPC** | Preferred architecture to assess because it creates a distinct OS access-control boundary and gives one owner responsibility for the DB and handoff. Adds service lifecycle, IPC, installation, permissions and MT5-session complexity; must be proven natively. |
| **Custom SQLite VFS** | Most direct place to mediate SQLite's actual file operations if path-race containment is required. High complexity and native-code risk; use only with expert review and complete Windows test evidence. |
| **Linux state store with Windows MT5 bridge** | Avoid as the default: adds a cross-host or bridge boundary to order handoff and does not simplify native MT5/Python integration for this project. Reconsider only with a separately reviewed bridge design. |

## Consequences

### Benefits if validated

- A single authority serializes state transitions and broker handoff.
- OS ACLs separate ordinary clients from the persistent state instead of relying solely on pathname observations.
- The storage, account binding, and handoff protocol can be tested as one Windows deployment unit.

### Costs and limitations

- Requires a Windows-native service, authenticated IPC, service installer/update behavior, least-privilege ACL review, and operational recovery procedures.
- MT5 terminal/session behavior may make the service model unsuitable; this is an early feasibility gate, not an implementation detail to defer.
- SQLite sync calls cannot prove that every drive/controller honors flushes. Process-crash tests, VM hard-reset tests, and physical power-loss evidence are distinct; none should be overstated as universal proof.
- The design does not claim to resist a local administrator/SYSTEM or protect against all hardware/filesystem failures.
- Existing uncommitted project work must be preserved. This ADR is a review artifact only; it does not authorize changing production code, staging, committing, enabling a bypass, or connecting to a broker.

## Required gates and evidence

1. **Threat-model sign-off:** enumerate actors, failure classes, rollback expectations, and excluded privileged actors. Ambiguity blocks progress.
2. **Offline service-boundary feasibility prototype:** on a disposable Windows 11 environment, test the service identity/SID, DACLs, start/stop/restart behavior, authenticated local IPC, SQLite ownership and WAL/SHM, and fail-closed recovery using synthetic state and a fake client/gateway only. Do not initialize MT5, launch the terminal, connect to a broker, or submit orders. Follow `WINDOWS_SERVICE_FEASIBILITY_PLAN.md`. A pass does not establish MT5 session compatibility.
3. **Separate MT5 session-compatibility gate:** only after the offline prototype passes and the user explicitly authorizes it, perform a read-only, demo-only session check with the account type and intended login verified. Place no orders. Without authorization, this remains unresolved and demo qualification cannot proceed.
4. **Implementation review:** review service/VFS choice, exact SQLite/Python versions and PRAGMAs, handle ownership, identity bootstrap, recovery, updates, and ACLs. Reviewer must be independent of the implementation.
5. **Native namespace matrix:** use disposable state only. Exercise DB, journal/WAL/SHM creation and removal, replacement and rename races, reparse points/junctions, hard links, path aliases/case behavior, concurrent processes, service restart, and unauthorized identities. Validate expected outcomes from the actual SQLite connection and process boundary, not only mocked Win32 calls. Any unexpected successful mutation, unexplained access-denied result, skipped critical case, leaked handle, or ambiguous identity keeps the gate closed.
6. **Durability matrix:** test ordinary process termination, OS restart, and abrupt VM termination as separate evidence classes. Capture database integrity, identity, transaction outcome, directory entries and logs at each crash cut. Do not label VM tests as universal physical power-loss proof. Obtain specialist review of the documented flush contract and exact storage hardware before making a stronger claim.
7. **Production coordinator offline tests:** use the real coordinator with a fake gateway across reserve, submit, broker-acceptance ambiguity, receipt, persistence and restart cuts. An ambiguous acceptance must remain unresolved and must not auto-retry. The callback/order tripwire must remain at zero for every pre-submit storage uncertainty.
8. **Account and operational recovery:** test wrong account, account switch, open exposure, partial/unknown orders, stale/missing broker history, loss-guard restoration, kill switch, service failure, and manual recovery instructions. Uncertainty blocks new entries.
9. **Independent sign-off and separate authorization:** record complete evidence and unresolved limitations. Only after all gates may the user separately consider a bounded demo-only qualification. This ADR itself never enables trading.

## Stop conditions

Keep the runtime fail-closed if the service identity or DACL cannot be enforced; IPC authentication or authorization fails; the MT5 session model is unreliable; SQLite opens any state file outside the validated boundary; a namespace race can substitute or mutate state; an unexpected DB, `-wal`, or `-shm` file appears or changes; the configured SQLite profile or observed PRAGMAs mismatch; a critical test is skipped or inconclusive; or any claimed durability exceeds the evidence. Any broker/account mismatch, or missing, partial, stale, or ambiguous order/exposure history, blocks new entries. Uncertain broker acceptance must never trigger an automatic retry.

**Hold behavior.** A stop condition latches a manual hold: block automated submissions; do not silently recreate or overwrite state; and do not clear the hold automatically on restart, health check, or appearance of new files. Preserve the DB, WAL/SHM sidecars, logs, and relevant evidence for investigation. Resume only after direct broker/account verification and reconciled state, followed by independent review. Define the alert path and responsible human before any runtime qualification.

**Open exposure.** The hold is not position management. Automated closes remain blocked under the current gate; do not imply the hold will close or otherwise manage an open position. The designated human must be alerted and verify/manage exposure through the broker's manual process. This ADR does not authorize an automated close or any trading action.

## References

- Microsoft: [`CreateFileW` sharing modes and directory handles](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-createfilew)
- Microsoft: [`FILE_ID_INFO`](https://learn.microsoft.com/en-us/windows/win32/api/winbase/ns-winbase-file_id_info) and [handle information](https://learn.microsoft.com/en-us/windows/win32/api/winbase/nf-winbase-getfileinformationbyhandleex)
- Microsoft: [`RegFlushKey`](https://learn.microsoft.com/en-us/windows/win32/api/winreg/nf-winreg-regflushkey)
- Microsoft: [`MoveFileExW`](https://learn.microsoft.com/en-us/windows/win32/api/winbase/nf-winbase-movefileexw) and [`ReplaceFileW`](https://learn.microsoft.com/en-us/windows/win32/api/winbase/nf-winbase-replacefilew)
- SQLite: [Write-Ahead Logging](https://www.sqlite.org/wal.html), [Atomic Commit](https://www.sqlite.org/atomiccommit.html), [VFS interface](https://www.sqlite.org/c3ref/vfs.html), and [How To Corrupt An SQLite Database File](https://www.sqlite.org/howtocorrupt.html)
