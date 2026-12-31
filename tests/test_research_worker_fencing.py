"""Strictly offline worker-quiescence/fencing research simulations.

These tiny deterministic schedules are executable counterexamples and a
conditional control, not an authority implementation. They model no real
broker, MT5, network, process death, cryptography, or durable state.

IMPORTANT: the control's effect sink is deliberately GIVEN an authoritative,
atomic generation check and effect commit. A lock/check performed only in a
local client before calling MT5 cannot make MT5 honor a fence and cannot provide
this property. There is no real broker fence here and no production readiness
or solution claim.
"""
from __future__ import annotations

from dataclasses import dataclass
from threading import Lock


@dataclass(frozen=True)
class Token:
    operation: str
    generation: int


class ClearingCoordinator:
    """Intentionally unsafe model: clears on observation, not quiescence."""

    def __init__(self) -> None:
        self.generation = 0
        self.pending: str | None = None

    def start(self, operation: str) -> Token:
        assert self.pending is None
        self.pending = operation
        return Token(operation, self.generation)

    def observe_no_effect_and_clear(self, operation: str) -> None:
        assert self.pending == operation
        # Counterexample assumption: a no-effect observation is treated as if
        # it proved that every worker for this operation is unable to act.
        # It does not: a paused worker can still resume with its old token.
        self.pending = None
        self.generation += 1


class UnfencedEffectSink:
    """Intentionally unsafe sink: it accepts every worker's late effect."""

    def __init__(self) -> None:
        self.effects: list[str] = []

    def apply(self, token: Token) -> None:
        # No authoritative validation at the effect boundary.
        self.effects.append(token.operation)


class AtomicFencedEffectSink:
    """Conditional toy control, assuming the sink itself is authoritative.

    The generation comparison and effect append occur in one critical section.
    This is a simulation-only assumption, not a capability of a local pre-call
    check and not a claim that any broker/MT5 endpoint supports fencing.
    """

    def __init__(self) -> None:
        self._lock = Lock()
        self._generation = 0
        self.effects: list[str] = []

    def current_generation(self) -> int:
        with self._lock:
            return self._generation

    def revoke_and_advance(self) -> int:
        with self._lock:
            self._generation += 1
            return self._generation

    def apply_atomically(self, token: Token) -> bool:
        with self._lock:
            if token.generation != self._generation:
                return False
            # The simulated effect commit is inside the same sink critical
            # section as the generation comparison: no revoke can interleave.
            self.effects.append(token.operation)
            return True


class CheckThenSeparateEffectSink:
    """Intentionally racy check-then-act model with an explicit schedule hook."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._generation = 0
        self.effects: list[str] = []

    def current_generation(self) -> int:
        with self._lock:
            return self._generation

    def revoke_and_advance(self) -> int:
        with self._lock:
            self._generation += 1
            return self._generation

    def check_before_effect(self, token: Token) -> bool:
        # Check only; lock is released before any effect is performed.
        with self._lock:
            return token.generation == self._generation

    def effect_after_prior_check(self, token: Token) -> None:
        # Deliberately does not re-check. Models a separated external effect.
        self.effects.append(token.operation)


def test_no_effect_observation_without_quiescence_admits_overlap_and_late_effect() -> None:
    coordinator = ClearingCoordinator()
    sink = UnfencedEffectSink()

    old_worker_token = coordinator.start("operation-A")
    # Worker A is paused after receiving its token; it remains runnable.
    coordinator.observe_no_effect_and_clear("operation-A")
    new_worker_token = coordinator.start("operation-B")

    # B acts first. The stale A worker then resumes and also acts.
    sink.apply(new_worker_token)
    sink.apply(old_worker_token)

    assert sink.effects == ["operation-B", "operation-A"]
    assert len(sink.effects) == 2  # two effects despite one account intent at a time


def test_atomic_sink_generation_check_blocks_stale_worker_conditionally() -> None:
    sink = AtomicFencedEffectSink()
    old_worker_token = Token("operation-A", sink.current_generation())

    # The model assumes revocation is authoritative at this very sink.
    next_generation = sink.revoke_and_advance()
    new_worker_token = Token("operation-B", next_generation)

    # Deterministic schedule: old worker resumes after revocation.
    assert sink.apply_atomically(old_worker_token) is False
    assert sink.apply_atomically(new_worker_token) is True
    assert sink.effects == ["operation-B"]

    # This test establishes only the behavior coded into this fake sink. A
    # local client lock/check before MT5 cannot guarantee the remote sink does
    # an atomic generation validation with its effect commit.


def test_separated_precheck_allows_revoked_worker_to_slip_effect_afterward() -> None:
    sink = CheckThenSeparateEffectSink()
    stale_worker_token = Token("operation-A", sink.current_generation())

    # Worker A checks successfully and pauses before the separate effect.
    assert sink.check_before_effect(stale_worker_token) is True
    sink.revoke_and_advance()
    # Revocation happened, but the already-passed check is stale and unchecked.
    sink.effect_after_prior_check(stale_worker_token)

    assert sink.effects == ["operation-A"]
    assert sink.current_generation() == stale_worker_token.generation + 1
