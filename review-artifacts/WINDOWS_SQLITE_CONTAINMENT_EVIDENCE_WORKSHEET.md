# Windows SQLite containment evidence worksheet

**Companion plan:** `WINDOWS_SQLITE_CONTAINMENT_TEST_MATRIX.md`
**Purpose:** Record native Windows evidence without turning a skipped, unclear, or Linux-only result into a pass. W00–W17 remain `NOT RUN` unless their specific matrix cases are executed. Supplemental registry-only evidence R01 is recorded separately below; it does not pass a W row or authorize demo/live trading or open the runtime gate.

## Optional W00 capture helper

`review-artifacts/capture_windows_sqlite_evidence.ps1` captures environment details and a metadata/ACL inventory for a disposable fixture. It does **not** run matrix tests, open SQLite, or prove containment, race safety, durability, or gate readiness. Use it only on native Windows, with a quiescent fixture and no local actor replacing paths. The helper has not yet been parsed or run in native PowerShell, so treat it as source-reviewed, not validated.

Example from the repository root; use a fresh disposable directory and never point it at production state:

```powershell
$fixture = Join-Path $env:TEMP ("offline-sqlite-fixture-" + [Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $fixture | Out-Null
[System.IO.File]::WriteAllText((Join-Path $fixture '.offline-windows-sqlite-fixture'), 'DISPOSABLE-WINDOWS-SQLITE-FIXTURE', [System.Text.Encoding]::ASCII)
# Populate and run only the approved synthetic tests, then stop them and close all handles.
.\review-artifacts\capture_windows_sqlite_evidence.ps1 -FixtureRoot $fixture -TestsStopped -RunId 'W00-2026-12-30'
```

The output directory is printed by the helper and contains `environment.json`, `fixture-manifest.json`, and `capture-summary.json`. Record the directory and run ID below. `INCOMPLETE` or `ABORTED` is not a pass; optional hashes are off by default. Reparse-point and multiply hard-linked entries remain inventoried, but their hashes and potentially unsafe ACL lookups are skipped. The bundle can contain account/SID, path, volume, and ACL details, so keep it private and redact before sharing.

## Run identity and environment

| Field | Record |
|---|---|
| Evidence bundle / run ID | |
| Date and time (include UTC offset) | |
| Runner label (avoid personal name) | |
| Machine label (pseudonym) | |
| Windows edition, version, build, UBR, architecture | |
| Python version and architecture | |
| SQLite runtime version and source ID | |
| Test branch/commit or exact source snapshot | |
| Worktree dirty? If yes, identify the reviewed patch without including secrets | |
| Volume type and filesystem | |
| Volume label/serial (store privately if sensitive) | |
| Fixed local volume verified? How? | |
| Test identity role (state owner / ordinary user / admin / other) | |
| Test fixture root (disposable path only) | |
| Fixture confirmed separate from production state? | |
| `_STATE_NAMESPACE_INTEGRITY_PROVEN` value | |
| MT5 initialized / terminal launched / network or broker used? | **Must be No** |

Do not include passwords, tokens, broker/account identifiers, or unredacted personal data. Use pseudonyms in this worksheet; keep exact security identifiers only in an appropriately restricted local evidence bundle if necessary.

## Safety preflight

- [ ] Native Windows host confirmed; not Wine, Linux compatibility, or a mocked Win32 backend.
- [ ] Disposable local NTFS fixture created; no production DB, identity marker, lock, WAL, SHM, or journal opened.
- [ ] Test account and fixture permissions recorded; no unnecessary elevation.
- [ ] Offline-only run confirmed; no MT5 initialization, terminal launch, network, broker, order, or service installation.
- [ ] Fake gateway tripwires installed for submit and close; actual runtime gate left false.
- [ ] Baseline file/handle manifest captured before the first mutation.
- [ ] Failure artifacts will be preserved; no broad cleanup or fixture recreation after an unexpected result.

**If any safety item is unchecked:** stop. Record the run as `INCONCLUSIVE`; do not continue with production-facing code.

## Matrix run register

Status values: `NOT RUN`, `PASS`, `FAIL`, `INCONCLUSIVE`, or `N/A` with a reason. A skip is `INCONCLUSIVE`, never `PASS`. For W01, record the current store’s Windows refusal as the expected baseline; it is not evidence that Windows readiness passed.

| ID | Scenario | Status | Attempt / time | Evidence references | Reviewer notes |
|---|---|---|---|---|---|
| W00 | Environment attestation | NOT RUN | | | |
| W01 | Production-store startup characterization | NOT RUN | | | |
| W02 | Execution-gate tripwire | NOT RUN | | | |
| W03 | Guard API and handle lifecycle | NOT RUN | | | |
| W04 | Main DB and namespace rename/delete | NOT RUN | | | |
| W05 | SQLite operation under lease | NOT RUN | | | |
| W06 | WAL/SHM creation and replacement | NOT RUN | | | |
| W07 | Sidecar DELETE-access observational probe | NOT RUN | | | |
| W08 | Rollback-journal and recovery lifecycle | NOT RUN | | | |
| W09 | Path aliases and reparse behavior | NOT RUN | | | |
| W10 | Deterministic namespace races | NOT RUN | | | |
| W11 | In-place write and ACL boundary | NOT RUN | | | |
| W12 | Handle cleanup and lease misuse | NOT RUN | | | |
| W13 | Windows process-crash recovery | NOT RUN | | | |
| W14 | OS restart versus hard VM reset | NOT RUN | | | |
| W15 | Backup/rollback | NOT RUN | | | |
| W16 | Coordinator-to-storage boundary | NOT RUN | | | |
| W17 | Independent review and evidence completeness | NOT RUN | | | |

## Supplemental registry-only evidence (separate from W00–W17)

This record does not change any W-row status. W00 remains incomplete and W13 remains `NOT RUN`.

| ID | Status | Evidence / result | Limits |
|---|---|---|---|
| R01 | **NARROW PASS** (supplemental only) | User-provided `registry_anchor_probe_b6c54e0bed6642e68ac067a732cdab3e.json` and `.txt`; schema `toqi.windows-registry-anchor-probe.v2`; run ID `07696d3a6c344eb78304297f29532e6e`. Windows 11 build 26300 / Python 3.13.14 / SQLite 3.50.4; 9/9 expected cases and event sequences; 16 successful `FlushKey` calls; no worker errors, stderr, timeouts, or malformed output; registry and temporary-tree cleanup reported successful. | Synthetic HKCU anchor plus disposable SQLite identity DB; orderly worker exits and same-parent readback only. No abrupt crash/restart/power-loss, production-store, SQLite containment/sidecar, alias/race, or ACL test. `FlushKey` success is not durability proof; `REG_OPTION_NON_VOLATILE = 0` was not independently verified. Volume/filesystem and source snapshot are absent. No W00–W17 row passes from this result. |

**SHA-256 of inline-rendered payload copies (UTF-8/LF, final newline):** JSON `122f6df9af449c0ec46160e320d3c05e18f78a526b17633815b0005e0297b9c4` (12,750 bytes); TXT `f79a4899c21c8c8ce676f254002730b4b9d12e5a0dfe6c0fd7ef750664f7b5ab` (2,294 bytes). The attachment text was rendered inline and copied for hashing; upload bytes were not accessible for direct comparison, so these identify the rendered-text copies, not a verified byte-for-byte upload.

## Per-test evidence record

Copy this block once for each attempted matrix ID. Do not omit failed or inconclusive attempts.

### W__ — [scenario]

- **Attempt / timestamp / timezone:**
- **Operator and test identity role:**
- **Source snapshot / test artifact version:**
- **Objective and threat being tested:**
- **Fixture ID and disposable root:**
- **Preconditions and control arms:** `no guard` / `guard held` / `guard released` / other:
- **Exact operation sequence:**
- **Expected result from matrix:**
- **Observed result:**
- **Outcome:** `NOT RUN` / `PASS` / `FAIL` / `INCONCLUSIVE` / `N/A`
- **Reason for any deviation, skip, or N/A:**
- **Before/after manifest:** relative artifact name, file type, volume/file ID, parent ID, size, last-write time, SHA-256, and whether the object existed at lease acquisition:
- **Win32 result:** operation, decimal error code, symbolic name, and whether it was sharing violation, access denied, or another result:
- **SQLite result, when applicable:** `journal_mode`, `synchronous`, `locking_mode`, `busy_timeout`, WAL checkpoint tuple, `integrity_check`, expected/observed rows, and recovery result:
- **Fake-gateway counters, when applicable:** submit calls ___; close calls ___; expected ___; actual ___:
- **Handles:** acquired, released, outstanding before/after, and cleanup errors:
- **Evidence artifacts:** logs/screenshots/manifest names and SHA-256 values:
- **Failure fixture preserved at:**
- **Reviewer and review date:**
- **Reviewer conclusion and specific claim supported (not a generic “Windows safe”):**

## Extra capture by test family

| IDs | Record in addition to the per-test block |
|---|---|
| W03–W04 | Requested access/share flags; object type; first/second handle identity; exact rename/delete/replace attempt; result while held and after release; evidence of successful positive-control operation. |
| W05–W08 | DB/WAL/SHM/journal names and file IDs; which objects existed when the lease was acquired; actual SQLite PRAGMA values; transaction/checkpoint/recovery sequence; integrity check and row comparison. For W07, explicitly note that opening and closing with DELETE access is observational and does not itself prove rename/delete behavior. |
| W09 | Input spelling and normalized path; resolved volume/file identity; alias type (junction, hard link, 8.3, SUBST, case variant, UNC/device, etc.); whether rejected or mapped to the same object. |
| W10 | Barrier ID and exact race window; actor/process identity; before/after path and handle identities; whether any callback or write occurred. |
| W11 | DACL before/after; test identities and role; attempted access; Win32 error; whether the authorized writer still completed normal SQLite work. Never treat an unexplained `ACCESS_DENIED` as proof of the intended boundary. |
| W12 | Acquire/release loop count; handle counts at start/end; every injected failure point; close/cleanup outcome; cross-thread or double-close behavior. |
| W13–W15 | Durability class exactly: child-process termination, clean OS restart, hard VM reset, or rollback restore. Record the last completed durability step, expected old/new state, recovered state, integrity check, marker/DB consistency, and whether ambiguity caused a hold. Physical power interruption is outside these matrix cases; attach it only as separately authorized supplemental evidence from dedicated hardware. Do not combine these classes into one “crash test.” |
| W16 | Event timeline from reservation through persistence and fake handoff; injected failure point; submit/close callback counts; duplicate-submit prevention and reconciliation result. No real MT5 or broker. |
| W17 | Reviewer independence; exact evidence set reviewed; open failures/limitations; test rows skipped or inconclusive; scope of the sign-off; any remaining blockers. |

## Run-level decision

- **P0 result:** `PASS` / `FAIL` / `INCONCLUSIVE`
- **Applicable P1 rows all resolved without skip/inconclusive?** `Yes` / `No`
- **P2 rows required by the selected threat model resolved?** `Yes` / `No` / `N/A` (explain)
- **Open blockers or unexplained results:**
- **Independent reviewer’s specific conclusion:**
- **Gate recommendation:** `KEEP CLOSED` / `NO RECOMMENDATION`

**Default:** keep the execution gate closed. Native evidence only qualifies the exact Windows build, filesystem, Python/SQLite versions, identities, and scenarios recorded here; it does not establish untested alias, race, ACL, durability, or power-loss behavior.
