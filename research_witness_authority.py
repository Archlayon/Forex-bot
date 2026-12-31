"""STRICTLY OFFLINE, SAME-PROCESS RESEARCH SIMULATION — not runtime code.

The witness is an in-memory fake: it has no real durability, independent
protection, authentication, cross-process sharing, or rollback resistance.
Python same-process adversaries are not a security boundary. The test-only
synthetic evidence issuer is not trusted authentication. Claims and consumed
operations are deliberately never cleared: no worker-quiescence/fencing proof
is modeled, so reconciliation can stage evidence but cannot unblock an account.

Effects are recorded only by built-in ``list.append`` on an exact plain list,
using immutable tuple/string/bytes values; there is no user-supplied callback or
method lookup. Simulated worker crashes are exceptions only, not process death.
No broker, MT5, networking, or runtime imports. Do not wire into a bot or treat
this as a production fix.
"""
from __future__ import annotations

from dataclasses import dataclass
from threading import RLock
from typing import Literal


class AuthorityError(RuntimeError):
    pass


class WitnessUnavailable(AuthorityError):
    pass


class IntegrityViolation(AuthorityError):
    pass


class DuplicateKeyMismatch(AuthorityError):
    pass


class AlreadyConsumed(AuthorityError):
    pass


class UnresolvedOutcome(AuthorityError):
    pass


class EvidenceRejected(AuthorityError):
    pass


class SimulatedWorkerCrash(RuntimeError):
    """An exception-based fake crash; not an actual worker/process crash."""


class WitnessAckLost(AuthorityError):
    def __init__(self, operation_id: str, event_kind: str):
        self.operation_id, self.event_kind = operation_id, event_kind
        super().__init__(f"acknowledgement lost for {event_kind} {operation_id}")


@dataclass(frozen=True, slots=True)
class AccountIdentity:
    broker: str
    server: str
    login: str
    environment: str

    def __post_init__(self):
        if any(type(v) is not str or not v.strip() for v in
               (self.broker, self.server, self.login, self.environment)):
            raise ValueError("account identity fields must be non-empty strings")


@dataclass(frozen=True, slots=True)
class Receipt:
    operation_id: str
    account: AccountIdentity
    stable_key: str
    request_bytes: bytes


@dataclass(frozen=True, slots=True)
class WitnessEvent:
    event_id: str
    kind: Literal["claim", "consume"]
    operation_id: str
    account: AccountIdentity
    stable_key: str | None = None
    request_bytes: bytes | None = None
    evidence_id: str | None = None
    finality: str | None = None


@dataclass(frozen=True, slots=True)
class OperationView:
    receipt: Receipt
    state: Literal["claimed", "consumed"]


@dataclass(frozen=True, slots=True)
class SyntheticEvidence:
    """Evidence envelope created by the in-memory fake issuer only."""
    evidence_id: str
    account: AccountIdentity
    operation_id: str
    request_bytes: bytes
    finality: str
    scope: str
    history_event_ids: tuple[str, ...]
    coverage_complete: bool


class _SyntheticVerifier:
    """In-memory issuer registry; provides no real authentication."""
    def __init__(self):
        self._issued: dict[str, SyntheticEvidence] = {}

    def issue(self, evidence: SyntheticEvidence):
        if evidence.evidence_id in self._issued:
            raise EvidenceRejected("duplicate evidence id")
        self._issued[evidence.evidence_id] = evidence

    def verify(self, evidence: SyntheticEvidence) -> bool:
        return (type(evidence) is SyntheticEvidence
                and self._issued.get(evidence.evidence_id) == evidence)


class AppendOnlyWitnessFake:
    """Lock-serialized in-memory event log; all durability is assumed, not real."""
    def __init__(self):
        self._lock = RLock()
        self._events: list[WitnessEvent] = []
        self._available = True
        self._fault: str | None = None
        self._verifier = _SyntheticVerifier()
        self._next_evidence = 1
        self._staged_evidence: dict[str, SyntheticEvidence] = {}

    def set_available(self, available: bool):
        with self._lock:
            self._available = bool(available)

    def fail_next_append_before_write(self):
        with self._lock:
            self._fault = "before"

    def lose_next_ack(self, *, make_query_unavailable=False):
        with self._lock:
            self._fault = "lost_ack_down" if make_query_unavailable else "lost_ack"

    def _require_available(self):
        if not self._available:
            raise WitnessUnavailable("witness unavailable; fail closed")

    def _event_id(self, events: list[WitnessEvent] | None = None) -> str:
        log = self._events if events is None else events
        return f"evt-{len(log) + 1:08d}"

    @staticmethod
    def _project(events: list[WitnessEvent] | tuple[WitnessEvent, ...]) -> dict[str, OperationView]:
        """Validate a whole proposed log without mutating witness state."""
        ops: dict[str, OperationView] = {}
        keys: set[tuple[AccountIdentity, str]] = set()
        outstanding: set[AccountIdentity] = set()
        for n, event in enumerate(events, 1):
            if type(event) is not WitnessEvent or event.event_id != f"evt-{n:08d}":
                raise IntegrityViolation("event sequence/type is invalid")
            if event.kind == "claim":
                key = (event.account, event.stable_key)
                if (event.operation_id in ops or type(event.account) is not AccountIdentity
                        or type(event.stable_key) is not str or not event.stable_key.strip()
                        or type(event.request_bytes) is not bytes or not event.request_bytes
                        or key in keys or event.account in outstanding):
                    raise IntegrityViolation("malformed, duplicate, or concurrent outstanding claim")
                keys.add(key)
                outstanding.add(event.account)
                receipt = Receipt(event.operation_id, event.account, event.stable_key, event.request_bytes)
                ops[event.operation_id] = OperationView(receipt, "claimed")
            elif event.kind == "consume":
                view = ops.get(event.operation_id)
                if (view is None or view.state != "claimed"
                        or view.receipt.account != event.account):
                    raise IntegrityViolation("consume must follow exactly one matching claim")
                ops[event.operation_id] = OperationView(view.receipt, "consumed")
            else:
                raise IntegrityViolation("unknown event kind")
        # Claimed and consumed both remain permanently outstanding in this model.
        return ops

    def _append(self, event: WitnessEvent):
        """Validate first; commit atomically or leave the existing log untouched."""
        self._require_available()
        proposed = [*self._events, event]
        self._project(proposed)  # all invariants checked before committing
        fault, self._fault = self._fault, None
        if fault == "before":
            raise WitnessUnavailable("append outcome uncertain; no effect permitted")
        self._events = proposed
        if fault in ("lost_ack", "lost_ack_down"):
            if fault == "lost_ack_down":
                self._available = False
            raise WitnessAckLost(event.operation_id, event.kind)

    def snapshot(self) -> tuple[WitnessEvent, ...]:
        with self._lock:
            self._require_available()
            self._project(self._events)
            return tuple(self._events)

    def lookup(self, operation_id: str) -> OperationView | None:
        with self._lock:
            self._require_available()
            return self._project(self._events).get(operation_id)

    def claim(self, account: AccountIdentity, stable_key: str, request_bytes: bytes) -> Receipt:
        if (type(account) is not AccountIdentity or type(stable_key) is not str
                or not stable_key.strip()):
            raise ValueError("exact identity and stable key required")
        if type(request_bytes) is not bytes or not request_bytes:
            raise ValueError("request must be non-empty immutable bytes")
        with self._lock:
            self._require_available()
            ops = self._project(self._events)
            matching_key = [v for v in ops.values()
                            if v.receipt.account == account and v.receipt.stable_key == stable_key]
            if matching_key:
                receipt = matching_key[0].receipt
                if receipt.request_bytes != request_bytes:
                    raise DuplicateKeyMismatch("key is bound to different exact bytes")
                return receipt
            if any(v.receipt.account == account for v in ops.values()):
                raise UnresolvedOutcome("account has an outstanding claimed/consumed intent")
            operation_id = f"op-{len(ops) + 1:08d}"
            receipt = Receipt(operation_id, account, stable_key, request_bytes)
            self._append(WitnessEvent(self._event_id(), "claim", operation_id, account,
                                      stable_key, request_bytes))
            return receipt

    def consume(self, receipt: Receipt):
        if type(receipt) is not Receipt:
            raise IntegrityViolation("exact receipt required")
        with self._lock:
            self._require_available()
            view = self._project(self._events).get(receipt.operation_id)
            if view is None or view.receipt != receipt:
                raise IntegrityViolation("receipt mismatch")
            if view.state != "claimed":
                raise AlreadyConsumed("operation already consumed; retry prohibited")
            self._append(WitnessEvent(self._event_id(), "consume", receipt.operation_id,
                                      receipt.account))

    def issue_synthetic_evidence(self, operation_id: str, *,
            account: AccountIdentity | None = None, request_bytes: bytes | None = None,
            finality="effect_applied", scope="full-operation-history",
            history_event_ids: tuple[str, ...] | None = None,
            coverage_complete=True) -> SyntheticEvidence:
        """Issue test evidence; even valid evidence never clears an outstanding intent."""
        with self._lock:
            self._require_available()
            view = self._project(self._events).get(operation_id)
            if view is None or view.state != "consumed":
                raise EvidenceRejected("only consumed operations may be evidenced")
            history = tuple(e.event_id for e in self._events if e.operation_id == operation_id)
            evidence_id = f"syn-evidence-{self._next_evidence:08d}"
            self._next_evidence += 1
            evidence = SyntheticEvidence(
                evidence_id, account if account is not None else view.receipt.account,
                operation_id,
                request_bytes if request_bytes is not None else view.receipt.request_bytes,
                finality, scope,
                history if history_event_ids is None else tuple(history_event_ids),
                coverage_complete,
            )
            self._verifier.issue(evidence)
            return evidence

    def reconcile(self, evidence: SyntheticEvidence) -> OperationView:
        """Validate and stage synthetic evidence; cannot resolve/unblock anything."""
        with self._lock:
            self._require_available()
            if type(evidence) is not SyntheticEvidence or not self._verifier.verify(evidence):
                raise EvidenceRejected("not issued by this witness's synthetic verifier")
            view = self._project(self._events).get(evidence.operation_id)
            if view is None or view.state != "consumed":
                raise EvidenceRejected("operation is absent or not consumed")
            expected_history = tuple(e.event_id for e in self._events
                                     if e.operation_id == evidence.operation_id)
            if (evidence.account != view.receipt.account
                    or evidence.request_bytes != view.receipt.request_bytes
                    or evidence.finality not in ("effect_applied", "no_effect_final")
                    or evidence.scope != "full-operation-history"
                    or evidence.history_event_ids != expected_history
                    or not evidence.coverage_complete):
                raise EvidenceRejected("identity/finality/scope/full-history evidence mismatch")
            # Staging is not a witness resolution or an authorization to execute.
            self._staged_evidence[evidence.operation_id] = evidence
            return view

    def staged_evidence(self, operation_id: str) -> SyntheticEvidence | None:
        with self._lock:
            return self._staged_evidence.get(operation_id)


class ResearchAuthorityClient:
    """Disposable projection facade; only the witness fake governs decisions."""
    def __init__(self, witness: AppendOnlyWitnessFake):
        if type(witness) is not AppendOnlyWitnessFake:
            raise TypeError("offline witness fake required")
        self.witness = witness
        self.cache: dict[str, OperationView] = {}
        self.refresh()

    def refresh(self):
        events = self.witness.snapshot()
        rebuilt: dict[str, OperationView] = {}
        for event in events:
            if event.kind == "claim":
                receipt = Receipt(event.operation_id, event.account,
                                  event.stable_key or "", event.request_bytes or b"")
                rebuilt[event.operation_id] = OperationView(receipt, "claimed")
            else:
                old = rebuilt[event.operation_id]
                rebuilt[event.operation_id] = OperationView(old.receipt, "consumed")
        self.cache.clear()
        self.cache.update(rebuilt)

    def claim(self, account: AccountIdentity, stable_key: str, request_bytes: bytes) -> Receipt:
        try:
            receipt = self.witness.claim(account, stable_key, request_bytes)
        except WitnessAckLost as lost:
            view = self.witness.lookup(lost.operation_id)
            if (view is None or view.receipt.account != account
                    or view.receipt.stable_key != stable_key
                    or view.receipt.request_bytes != request_bytes):
                raise WitnessUnavailable("lost claim ack without exact verifiable receipt")
            receipt = view.receipt
        self.refresh()
        return receipt

    def execute_once(self, account: AccountIdentity, stable_key: str,
                     request_bytes: bytes, effects: list, *,
                     crash_at: Literal["before_effect", "after_effect"] | None = None) -> str:
        """Consume first, then record only a hard-coded local synthetic effect.

        effects must be an exact built-in list. No user callback or list method
        dispatch occurs. This is still not a same-process security boundary.
        """
        if type(effects) is not list:
            raise TypeError("effects must be an exact plain list")
        if crash_at not in (None, "before_effect", "after_effect"):
            raise ValueError("unsupported synthetic crash point")
        receipt = self.claim(account, stable_key, request_bytes)
        try:
            self.witness.consume(receipt)
        except WitnessAckLost:
            # Invoke only if exact receipt lookup proves this consume is committed.
            view = self.witness.lookup(receipt.operation_id)
            if view is None or view.receipt != receipt or view.state != "consumed":
                raise WitnessUnavailable("lost consume ack without verifiable consumed status")
        self.refresh()
        if crash_at == "before_effect":
            raise SimulatedWorkerCrash("synthetic exception before local effect")
        list.append(effects, (receipt.operation_id, receipt.request_bytes))
        if crash_at == "after_effect":
            raise SimulatedWorkerCrash("synthetic exception after local effect")
        return "synthetic-effect-recorded"

    def reconcile(self, evidence: SyntheticEvidence) -> OperationView:
        view = self.witness.reconcile(evidence)
        self.refresh()
        return view


__all__ = ["AccountIdentity", "AlreadyConsumed", "AppendOnlyWitnessFake", "AuthorityError",
           "DuplicateKeyMismatch", "EvidenceRejected", "IntegrityViolation", "OperationView",
           "Receipt", "ResearchAuthorityClient", "SimulatedWorkerCrash", "SyntheticEvidence",
           "UnresolvedOutcome", "WitnessAckLost", "WitnessEvent", "WitnessUnavailable"]
