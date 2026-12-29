"""Offline, in-memory *model* of a separate trusted order authority.

This module is an executable specification, not a security mechanism or a
production trading component. Its state survives a simulated application-worker
restart only while the same ``TrustedAuthority`` instance/process survives.
It is not durable, tamperproof, isolated from a hostile writer, or a trust anchor.
It has no MT5, broker, gateway, filesystem, or network integration.

A future real authority would need independently provisioned identity and
storage, authenticated identity-bound reconciliation, process isolation, and
reviewed failure semantics. None of those are provided here. Keep the existing
hard stop in place; do not use this model to authorize real orders.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from threading import RLock
from typing import Final


class AuthorityError(RuntimeError):
    """Base class for fail-closed model rejections."""


class AuthorityUnavailable(AuthorityError):
    """The model authority is missing or unavailable."""


class UnknownState(AuthorityError):
    """No explicit initial reconciliation has established an empty state."""


class PendingIntent(AuthorityError):
    """An unresolved account intent blocks all new attempts."""


class DuplicateIntent(AuthorityError):
    """The same account/key has already been claimed."""


class IntentConflict(AuthorityError):
    """An account/key was reused with a different exact payload."""


class InvalidPermit(AuthorityError):
    """The permit/capability is not the exact one issued by this authority."""


class ReconciliationRejected(AuthorityError):
    """Initial evidence is absent, incomplete, or bound to another identity."""


@dataclass(frozen=True, slots=True)
class OrderPayload:
    """A fully specified immutable model order; nullable fields are explicit."""

    symbol: str
    side: str
    quantity: Decimal
    order_type: str
    limit_price: Decimal | None
    stop_loss: Decimal | None
    take_profit: Decimal | None
    time_in_force: str

    def __post_init__(self) -> None:
        if not isinstance(self.symbol, str) or not self.symbol.strip():
            raise ValueError("symbol must be a non-empty string")
        if self.side not in {"BUY", "SELL"}:
            raise ValueError("side must be BUY or SELL")
        if not _positive_decimal(self.quantity):
            raise ValueError("quantity must be a finite positive Decimal")
        if self.order_type not in {"MARKET", "LIMIT"}:
            raise ValueError("order_type must be MARKET or LIMIT")
        if self.order_type == "MARKET" and self.limit_price is not None:
            raise ValueError("market orders must explicitly set limit_price=None")
        if self.order_type == "LIMIT" and not _positive_decimal(self.limit_price):
            raise ValueError("limit orders need a finite positive limit_price")
        for name, value in (("stop_loss", self.stop_loss), ("take_profit", self.take_profit)):
            if value is not None and not _positive_decimal(value):
                raise ValueError(f"{name} must be None or a finite positive Decimal")
        if self.time_in_force not in {"GTC", "DAY", "IOC", "FOK"}:
            raise ValueError("time_in_force must be explicitly selected")

    def exactly_equals(self, other: object) -> bool:
        """Compare field-for-field, including Decimal scale/exponent representation."""
        if type(other) is not OrderPayload:
            return False
        for name in self.__dataclass_fields__:
            left = getattr(self, name)
            right = getattr(other, name)
            if isinstance(left, Decimal) or isinstance(right, Decimal):
                if not isinstance(left, Decimal) or not isinstance(right, Decimal):
                    return False
                if left.as_tuple() != right.as_tuple():
                    return False
            elif left != right:
                return False
        return True


def _positive_decimal(value: object) -> bool:
    return isinstance(value, Decimal) and value.is_finite() and value > 0


@dataclass(frozen=True, slots=True)
class Intent:
    """Immutable account + idempotency key + exact, complete order payload."""

    account_id: str
    idempotency_key: str
    payload: OrderPayload

    def __post_init__(self) -> None:
        if not isinstance(self.account_id, str) or not self.account_id.strip():
            raise ValueError("account_id must be a non-empty string")
        if not isinstance(self.idempotency_key, str) or not self.idempotency_key.strip():
            raise ValueError("idempotency_key must be a non-empty string")
        if type(self.payload) is not OrderPayload:
            raise ValueError("payload must be an immutable OrderPayload")

    def exactly_equals(self, other: object) -> bool:
        return (
            type(other) is Intent
            and self.account_id == other.account_id
            and self.idempotency_key == other.idempotency_key
            and self.payload.exactly_equals(other.payload)
        )


@dataclass(frozen=True, slots=True)
class ReconciliationEvidence:
    """Abstract trusted startup input; the model cannot authenticate its source.

    A real system must obtain this from an independent, authoritative source.
    The booleans and identity reference here are only an explicit test fixture,
    not proof and not cryptographic verification.
    """

    authority_identity: object
    covered_accounts: frozenset[str]
    confirmed_no_pending_intents: bool
    evidence_reference: str


class AuthorityState(str, Enum):
    UNKNOWN = "unknown"
    READY = "ready"
    PENDING = "pending"


class IntentState(str, Enum):
    CLAIMED = "claimed"
    PERMIT_CONSUMED = "permit_consumed"
    CALLBACK_STARTED = "callback_started"
    CALLBACK_RETURNED = "callback_returned"
    AMBIGUOUS = "ambiguous"


@dataclass(frozen=True, slots=True)
class Permit:
    """Opaque-by-convention model permit; Python object identity is checked."""

    account_id: str
    idempotency_key: str
    _issuer_identity: object
    _permit_identity: object


@dataclass(frozen=True, slots=True)
class CallbackCapability:
    """One-use model capability created only after permit consumption commits."""

    account_id: str
    idempotency_key: str
    _issuer_identity: object
    _capability_identity: object


@dataclass(frozen=True, slots=True)
class FakeResponse:
    outcome: str


class FakeCallback:
    """In-memory fake only. Records calls; never opens a real connection."""

    __slots__ = ("outcome", "calls")
    _ALLOWED: Final[frozenset[str]] = frozenset({"accepted", "rejected", "unknown", "raise"})

    def __init__(self, outcome: str = "accepted") -> None:
        if outcome not in self._ALLOWED:
            raise ValueError("unsupported fake outcome")
        self.outcome = outcome
        self.calls: list[Intent] = []

    def submit(self, intent: Intent) -> FakeResponse:
        self.calls.append(intent)
        if self.outcome == "raise":
            # The append models a request that may have reached a remote system
            # before an exception; callers must therefore treat it as ambiguous.
            raise RuntimeError("simulated ambiguous callback exception")
        return FakeResponse(self.outcome)


class TrustedAuthority:
    """Single-process reference model; every account shares one pending gate."""

    def __init__(self, account_scope: frozenset[str], *, available: bool = True) -> None:
        if type(account_scope) is not frozenset or not account_scope:
            raise ValueError("account_scope must be a non-empty frozenset")
        if any(not isinstance(account, str) or not account.strip() for account in account_scope):
            raise ValueError("account_scope contains an invalid identity")
        self._account_scope = account_scope
        self._identity = object()
        self._lock = RLock()
        self._available = available
        self._state = AuthorityState.UNKNOWN
        self._intents: dict[tuple[str, str], Intent] = {}
        self._intent_states: dict[tuple[str, str], IntentState] = {}
        self._permits: dict[tuple[str, str], Permit] = {}
        self._consumed: set[tuple[str, str]] = set()
        self._capabilities: dict[tuple[str, str], CallbackCapability] = {}
        self._invoked: set[tuple[str, str]] = set()

    @property
    def state(self) -> AuthorityState:
        with self._lock:
            return self._state

    @property
    def intent_states(self) -> tuple[tuple[Intent, IntentState], ...]:
        with self._lock:
            return tuple((self._intents[key], self._intent_states[key]) for key in self._intents)

    @property
    def identity_for_explicit_test_evidence(self) -> object:
        """Expose an in-process identity token for synthetic model fixtures only."""
        return self._identity

    def reconcile_initial_empty(self, evidence: ReconciliationEvidence) -> None:
        """Explicitly establish the model's initial empty state, once only.

        This accepts an abstract assertion as input. It does not verify that the
        assertion is true or that its producer is trustworthy.
        """
        with self._lock:
            self._require_available()
            if self._state is not AuthorityState.UNKNOWN or self._intents:
                raise ReconciliationRejected("initial reconciliation is one-time and only valid from UNKNOWN")
            if type(evidence) is not ReconciliationEvidence:
                raise ReconciliationRejected("explicit evidence object required")
            if evidence.authority_identity is not self._identity:
                raise ReconciliationRejected("evidence is bound to another authority instance")
            if evidence.covered_accounts != self._account_scope:
                raise ReconciliationRejected("evidence must cover the complete configured account scope")
            if evidence.confirmed_no_pending_intents is not True:
                raise ReconciliationRejected("evidence did not explicitly confirm no pending intents")
            if not isinstance(evidence.evidence_reference, str) or not evidence.evidence_reference.strip():
                raise ReconciliationRejected("evidence reference is required")
            self._state = AuthorityState.READY

    def claim(self, intent: Intent) -> Permit:
        """Atomically claim one exact intent; any outstanding claim blocks all accounts."""
        with self._lock:
            self._require_available()
            if type(intent) is not Intent:
                raise ValueError("exact immutable Intent required")
            if intent.account_id not in self._account_scope:
                raise ValueError("account identity is outside configured scope")
            key = (intent.account_id, intent.idempotency_key)
            prior = self._intents.get(key)
            if prior is not None:
                if not prior.exactly_equals(intent):
                    raise IntentConflict("same account/key reused with a different exact payload")
                raise DuplicateIntent("account/key already claimed; permits are never reissued")
            if self._state is AuthorityState.UNKNOWN:
                raise UnknownState("authority remains UNKNOWN until explicit initial reconciliation")
            if self._state is AuthorityState.PENDING or self._intents:
                raise PendingIntent("an unresolved intent blocks all new account attempts")
            self._intents[key] = intent
            self._intent_states[key] = IntentState.CLAIMED
            self._state = AuthorityState.PENDING
            permit = Permit(intent.account_id, intent.idempotency_key, self._identity, object())
            self._permits[key] = permit
            return permit

    def consume_permit(self, permit: Permit) -> CallbackCapability:
        """Commit permit consumption before returning any callback capability."""
        with self._lock:
            self._require_available()
            key = self._validate_permit(permit)
            if key in self._consumed:
                raise InvalidPermit("permit already consumed; ambiguous attempts are never retried")
            self._consumed.add(key)
            self._intent_states[key] = IntentState.PERMIT_CONSUMED
            capability = CallbackCapability(key[0], key[1], self._identity, object())
            self._capabilities[key] = capability
            return capability

    def invoke_fake(self, capability: CallbackCapability, callback: FakeCallback) -> FakeResponse:
        """Invoke only the bundled fake callback, committing one-use before call."""
        with self._lock:
            self._require_available()
            if type(callback) is not FakeCallback:
                raise AuthorityError("only the bundled in-memory FakeCallback is accepted")
            key = self._validate_capability(capability)
            if key in self._invoked:
                raise InvalidPermit("callback capability already used")
            # Commit before entering callback code. Any exception/unknown outcome
            # remains unresolved and cannot be retried or cleared by this model.
            self._invoked.add(key)
            self._intent_states[key] = IntentState.CALLBACK_STARTED
            intent = self._intents[key]
            try:
                response = callback.submit(intent)
            except BaseException:
                self._intent_states[key] = IntentState.AMBIGUOUS
                raise
            if response.outcome == "unknown":
                self._intent_states[key] = IntentState.AMBIGUOUS
            else:
                self._intent_states[key] = IntentState.CALLBACK_RETURNED
            return response

    def _validate_permit(self, permit: Permit) -> tuple[str, str]:
        if type(permit) is not Permit or permit._issuer_identity is not self._identity:
            raise InvalidPermit("permit is missing or belongs to another authority")
        key = (permit.account_id, permit.idempotency_key)
        issued = self._permits.get(key)
        if issued is not permit:
            raise InvalidPermit("permit identity/account/key does not match issuance")
        return key

    def _validate_capability(self, capability: CallbackCapability) -> tuple[str, str]:
        if type(capability) is not CallbackCapability or capability._issuer_identity is not self._identity:
            raise InvalidPermit("capability is missing or belongs to another authority")
        key = (capability.account_id, capability.idempotency_key)
        issued = self._capabilities.get(key)
        if issued is not capability:
            raise InvalidPermit("capability identity/account/key does not match issuance")
        return key

    def _require_available(self) -> None:
        if not self._available:
            raise AuthorityUnavailable("authority unavailable; fail closed")


def claim_or_fail_closed(authority: TrustedAuthority | None, intent: Intent) -> Permit:
    """Client-facing helper: absent or wrong-type authority never grants a permit."""
    if type(authority) is not TrustedAuthority:
        raise AuthorityUnavailable("authority missing or invalid; fail closed")
    return authority.claim(intent)
