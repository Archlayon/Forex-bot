# Restart-safe, service-owned state design

- **Status:** Architecture proposal and synthetic-only validation scope; not approved or implemented in the trading runtime.
- **Purpose:** Define what a future state-owning service must persist and how it must recover after a process restart without replaying an uncertain external action.
- **Hard limits:** No Windows service registration, MT5 initialization, broker/account connection, order operation, production-state access, or change to execution gates. Existing IPC v1 remains synthetic-only and must not gain order-capable operations as part of this work.

## Decision in one sentence

Use durable local intent plus a single service-owned gateway, but treat a crash after the durable pre-dispatch marker as **unknown**, reconcile from authoritative account data, and never blindly resend. Local SQLite and a correlation ID cannot make a broker side effect atomic or exactly-once.

## Required invariants

1. **One authority:** The service owns the state store, risk/reservation decisions, and any future gateway call. A client submits a bounded request to the service; it never receives a DB handle, writable path, account switch, arbitrary SQL, or a gateway capability.
2. **Observed account only:** The service obtains the current account identity from its own trusted session. A caller cannot select or override login, server, or trade mode. Any mismatch between the observed identity and the reservation's persisted scope blocks the action. Local scope and `correlation_id` are metadata, not proof that a broker accepted or deduplicated a request.
3. **Durable before side effect:** The complete normalized intent, payload digest, idempotency key, account scope, risk reservation, and a unique local intent ID must commit before the service can call the gateway. The service must commit a distinct `DISPATCH_INTENT` state before entering the external-call path.
4. **No false exactly-once claim:** No local transaction can atomically commit with a remote broker action. Unless a broker-documented idempotency key and authoritative lookup are independently verified, `DISPATCH_INTENT` without a durable result is ambiguous. It becomes `UNKNOWN` and is never automatically retried.
5. **Fencing:** Acquire an OS-enforced singleton service lock for the service lifetime, then increment a durable, monotonic `service_epoch` in a committed transaction before accepting commands. Every mutation must compare both the current epoch and expected prior state/version; stale owners fail closed. Do not rely on an expiring wall-clock lease as the sole singleton mechanism. Epoch checks do not fence an external gateway by themselves; the singleton boundary and service-only gateway are also required.
6. **Namespace containment is separate:** The current path/marker checks do not make identity verification atomic with a gateway callback. A service proposal does not close that race. The SQLite main DB and WAL/SHM sidecars must be protected and verified as the actual opened objects, or the namespace question remains unresolved. Native Windows ACL, reparse-point, replacement, VFS, and crash tests are still required.
7. **Holds are durable and monotonic by default:** Any ambiguous I/O, persistence error, identity/account change, invariant violation, or failed reconciliation latches a store/account hold. Health checks, process restart, a new file, or client IPC cannot clear it. Recovery is a separate reviewed action with evidence and an audit record.

## Durable record and uniqueness

A future schema should persist, at minimum:

- stable store ID and schema version;
- monotonically increasing service epoch and current owner metadata;
- immutable local `intent_id`, caller idempotency key, canonical request digest, and state version;
- normalized symbol, side/action, size, protection parameters, strategy/config version, closed-bar identity, and creation time;
- observed account login/server/trade-mode scope and the evidence/source version used to read it;
- risk reservation and the exact risk-budget version/guard decision;
- lifecycle state, last transition, structured hold reason, and append-only transition evidence;
- broker order/deal identifiers and response facts only after they are actually observed from a trusted result or authoritative reconciliation.

A duplicate idempotency key with the same canonical digest returns the existing local status; the same key with a different digest is a conflict and must not create a second intent. A local request key is not a broker idempotency key. Keep current conservative symbol/bar uniqueness until a separately reviewed account-scoped risk guard exists; account-binding fields do not by themselves solve portfolio-level duplicate risk.

## State machine and commit boundaries

| State | Durable meaning | Restart treatment |
|---|---|---|
| `PREPARED` | Validated immutable intent and risk reservation committed. The implementation invariant says no gateway I/O is permitted before the next state is committed. | Never auto-send. It may be marked `NOT_DISPATCHED` only if the no-I/O-before-marker invariant and exclusive-owner recovery are independently verified; otherwise hold. |
| `DISPATCH_INTENT` | The service committed that it is about to enter the gateway call. The external call may or may not have reached the broker. | Convert to `UNKNOWN` and latch the account/store hold. Do not retry. Reconcile first. |
| `ACKNOWLEDGED` | A response was received and its facts were durably committed. This records an observed response, not necessarily a final fill. | Restore the recorded status; reconcile live orders/positions before any new risk decision. |
| `REJECTED` | A definitive rejection was received and durably recorded. | Preserve the rejection and evidence. Do not reinterpret a transport/timeout error as rejection. |
| `UNKNOWN` | The action may have crossed the external boundary, but the result is not durably known. | Remain held until authoritative reconciliation establishes a unique outcome. Never blind-retry. |
| `RECONCILED` | A reviewer/service reconciled the intent to authoritative account history/open-order state and stored the evidence/reference. | Keep the evidence immutable; release/adjust reserved risk only from the verified outcome and the approved recovery policy. |
| `NOT_DISPATCHED` | Evidence proves no external call was made. | Terminal for this intent. A later attempt requires a new intent and fresh validation, never reuse the old dispatch token. |

Do not hold a SQLite transaction open across an external call. The intended sequence is: validate and `PREPARED` commit; revalidate account/risk/epoch; commit `DISPATCH_INTENT`; immediately perform one gateway call; record the actual response in a new compare-and-swap transaction. Any failure after `DISPATCH_INTENT`—including timeout, lost IPC response, process death, SQLite commit error after receiving a response, or malformed gateway result—must become or remain `UNKNOWN` unless the durable record already proves a final result.

## Recovery procedure

1. Start with automatic entry/exit actions disabled. Acquire the OS singleton lock and validate the exact store identity, schema, SQLite profile, sidecars, and account binding. Missing, replaced, malformed, unreadable, or mismatched state means stop and hold; never create a replacement store implicitly.
2. Commit a new service epoch under a serialized transaction. Refuse startup if the epoch cannot be advanced and read back from the same verified store.
3. Scan every nonterminal record and rebuild risk reservations conservatively. `DISPATCH_INTENT` and `UNKNOWN` block new actions for the affected account. Do not infer “not sent” from an absent local ticket or a missing response.
4. Reconcile using read-only, authoritative account/open-order/history evidence scoped to the exact observed account. If there are zero or multiple plausible matches, retain the hold. A local correlation ID is only a matching hint unless the broker itself echoes and guarantees it.
5. Persist the reconciliation evidence and transition through a compare-and-swap write under the current epoch. If any persistence, path identity, or account check fails, keep the hold and preserve evidence.
6. Clear a hold only through a separately authorized, reviewed recovery procedure after all unresolved intents and the account-level risk guard are resolved. A successful process start, health call, or client request is never sufficient.

## IPC boundary

Keep the current v1 allowlist (`ping`, `status`, synthetic write, one-way synthetic hold, `close`) unchanged. The restart-safe model in this document is not authorization to add an order, reserve, dispatch, account-selection, arbitrary reconciliation, or hold-clear operation to v1. A future production IPC contract would require its own threat model, authorization, account binding, bounded schema, auditability, native identity tests, and explicit safety review.

## What the current repo does and does not prove

- `tests/test_order_state_account_binding.py` exercises persisted account fields, local correlation metadata, conservative cross-server uniqueness, legacy migration, and concurrent local reservations. It does not prove an account-scoped loss guard or broker semantics.
- `tests/test_state_replacement_submit_regression.py` intentionally demonstrates the final identity-check/callback race with a fake callback. The expected-failure reproducer remains a blocker, not a passing safety claim.
- The existing fake service harness proves only portable process/SQLite mock behavior. Its protocol has no order operation and its fake gateway must remain at zero calls.
- SQLite WAL + `synchronous=FULL`, process restart, inode/marker checks, and local fencing tests are not proof of NTFS sidecar containment, native service SID/DACL behavior, atomic namespace-to-gateway handoff, or power-loss durability.
- The execution gates remain closed: `_STATE_NAMESPACE_INTEGRITY_PROVEN` stays `False`; the unconditional submission stop remains; no demo or live runtime test is authorized by these design/tests.

## Acceptance gates before any future execution discussion

- Resolve the state namespace/replacement race with evidence tied to the actual DB/WAL/SHM objects and the service-to-gateway boundary; keep the race regression expected-failing until fixed and independently verified.
- Define and verify the account-scoped loss guard and risk-reservation recovery; account fields alone are insufficient.
- Review issue #27 and document its criteria/resolution.
- Run the separate disposable-Windows plan with distinct service/client identities, native ACL/IPC and sidecar/replacement tests, and preserved failure evidence.
- Prove restart/reconciliation behavior for every crash boundary using synthetic tests first. A mock pass advances only design; it does not authorize a broker connection, a demo order, or enabling the safety gate.
