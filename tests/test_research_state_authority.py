"""Offline specification tests; these never import or contact MT5/network code."""

from dataclasses import replace
from decimal import Decimal
import threading
import unittest

from research_state_authority import (
    AuthorityError,
    AuthorityState,
    AuthorityUnavailable,
    CallbackCapability,
    DuplicateIntent,
    FakeCallback,
    Intent,
    IntentConflict,
    IntentState,
    InvalidPermit,
    OrderPayload,
    PendingIntent,
    ReconciliationEvidence,
    ReconciliationRejected,
    TrustedAuthority,
    UnknownState,
    claim_or_fail_closed,
)


ACCOUNT_A = "demo-account-A"
ACCOUNT_B = "demo-account-B"


def make_intent(
    *, account: str = ACCOUNT_A, key: str = "order-001", quantity: str = "0.10"
) -> Intent:
    return Intent(
        account_id=account,
        idempotency_key=key,
        payload=OrderPayload(
            symbol="EURUSD",
            side="BUY",
            quantity=Decimal(quantity),
            order_type="MARKET",
            limit_price=None,
            stop_loss=Decimal("1.05000"),
            take_profit=None,
            time_in_force="IOC",
        ),
    )


def new_ready_authority(*accounts: str) -> TrustedAuthority:
    scope = frozenset(accounts or (ACCOUNT_A, ACCOUNT_B))
    authority = TrustedAuthority(scope)
    authority.reconcile_initial_empty(
        ReconciliationEvidence(
            authority_identity=authority.identity_for_explicit_test_evidence,
            covered_accounts=scope,
            confirmed_no_pending_intents=True,
            evidence_reference="synthetic-test-fixture:empty-startup-state",
        )
    )
    return authority


class ResearchStateAuthorityTests(unittest.TestCase):
    def test_default_unknown_and_missing_unavailable_authority_fail_closed(self) -> None:
        authority = TrustedAuthority(frozenset({ACCOUNT_A}))
        self.assertIs(authority.state, AuthorityState.UNKNOWN)
        with self.assertRaises(UnknownState):
            claim_or_fail_closed(authority, make_intent())
        with self.assertRaises(AuthorityUnavailable):
            claim_or_fail_closed(None, make_intent())
        unavailable = TrustedAuthority(frozenset({ACCOUNT_A}), available=False)
        with self.assertRaises(AuthorityUnavailable):
            claim_or_fail_closed(unavailable, make_intent())

    def test_initial_reconciliation_requires_explicit_complete_bound_evidence(self) -> None:
        authority = TrustedAuthority(frozenset({ACCOUNT_A, ACCOUNT_B}))
        valid_identity = authority.identity_for_explicit_test_evidence
        with self.assertRaises(ReconciliationRejected):
            authority.reconcile_initial_empty(
                ReconciliationEvidence(valid_identity, frozenset({ACCOUNT_A}), True, "partial")
            )
        with self.assertRaises(ReconciliationRejected):
            authority.reconcile_initial_empty(
                ReconciliationEvidence(valid_identity, frozenset({ACCOUNT_A, ACCOUNT_B}), False, "uncertain")
            )
        with self.assertRaises(ReconciliationRejected):
            authority.reconcile_initial_empty(
                ReconciliationEvidence(object(), frozenset({ACCOUNT_A, ACCOUNT_B}), True, "other-authority")
            )
        self.assertIs(authority.state, AuthorityState.UNKNOWN)
        authority.reconcile_initial_empty(
            ReconciliationEvidence(valid_identity, frozenset({ACCOUNT_A, ACCOUNT_B}), True, "explicit-test-proof")
        )
        self.assertIs(authority.state, AuthorityState.READY)

    def test_claim_consumption_and_callback_are_one_shot(self) -> None:
        authority = new_ready_authority()
        intent = make_intent()
        permit = authority.claim(intent)
        self.assertIs(authority.state, AuthorityState.PENDING)
        self.assertEqual(authority.intent_states, ((intent, IntentState.CLAIMED),))

        capability = authority.consume_permit(permit)
        self.assertEqual(authority.intent_states, ((intent, IntentState.PERMIT_CONSUMED),))
        callback = FakeCallback()
        response = authority.invoke_fake(capability, callback)
        self.assertEqual(response.outcome, "accepted")
        self.assertEqual(callback.calls, [intent])
        self.assertEqual(authority.intent_states, ((intent, IntentState.CALLBACK_RETURNED),))

        with self.assertRaises(InvalidPermit):
            authority.consume_permit(permit)
        with self.assertRaises(InvalidPermit):
            authority.invoke_fake(capability, callback)
        self.assertEqual(len(callback.calls), 1)
        with self.assertRaises(PendingIntent):
            authority.claim(make_intent(account=ACCOUNT_B, key="different-order"))

    def test_same_key_payload_mutation_and_all_other_accounts_are_blocked(self) -> None:
        authority = new_ready_authority()
        original = make_intent()
        permit = authority.claim(original)
        with self.assertRaises(IntentConflict):
            authority.claim(make_intent(quantity="0.20"))
        # Decimal scale is part of the exact payload too (0.10 != 0.100 here).
        with self.assertRaises(IntentConflict):
            authority.claim(make_intent(quantity="0.100"))
        with self.assertRaises(PendingIntent):
            authority.claim(make_intent(account=ACCOUNT_B, key="other-key"))
        with self.assertRaises(InvalidPermit):
            authority.consume_permit(replace(permit, account_id=ACCOUNT_B))
        self.assertEqual(authority.intent_states, ((original, IntentState.CLAIMED),))

    def test_concurrent_duplicate_claims_have_exactly_one_winner(self) -> None:
        authority = new_ready_authority()
        intent = make_intent()
        gate = threading.Barrier(3)
        permits = []
        errors = []
        lock = threading.Lock()

        def worker() -> None:
            gate.wait()
            try:
                result = authority.claim(intent)
                with lock:
                    permits.append(result)
            except (DuplicateIntent, PendingIntent) as exc:
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        gate.wait()
        for thread in threads:
            thread.join(timeout=3)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(len(permits), 1)
        self.assertEqual(len(errors), 1)
        self.assertEqual(len(authority.intent_states), 1)

    def test_client_state_rollback_after_claim_cannot_reissue_or_mutate(self) -> None:
        authority = new_ready_authority()
        intent = make_intent()
        client_state = {"bundle": {"last_key": None, "last_payload": None}}
        snapshot = {"bundle": dict(client_state["bundle"])}

        permit = authority.claim(intent)
        client_state["bundle"].update(last_key=intent.idempotency_key, last_payload=intent.payload)
        client_state = snapshot  # simulate rollback/restoration by an uncontrolled writer
        self.assertIsNone(client_state["bundle"]["last_key"])
        with self.assertRaises(DuplicateIntent):
            authority.claim(intent)
        with self.assertRaises(IntentConflict):
            authority.claim(make_intent(quantity="0.30"))
        self.assertIsInstance(permit, object)
        self.assertIs(authority.state, AuthorityState.PENDING)

    def test_client_state_rollback_after_callback_cannot_duplicate(self) -> None:
        authority = new_ready_authority()
        intent = make_intent()
        permit = authority.claim(intent)
        capability = authority.consume_permit(permit)
        callback = FakeCallback()
        authority.invoke_fake(capability, callback)
        restored_client_bundle = {"last_key": None, "last_payload": None}
        self.assertIsNone(restored_client_bundle["last_key"])

        with self.assertRaises(DuplicateIntent):
            authority.claim(intent)
        with self.assertRaises(InvalidPermit):
            authority.consume_permit(permit)
        self.assertEqual(len(callback.calls), 1)

    def test_crash_after_permit_consumption_before_callback_is_never_retried(self) -> None:
        authority = new_ready_authority()
        intent = make_intent()
        permit = authority.claim(intent)
        abandoned_worker_capability = authority.consume_permit(permit)
        self.assertIsInstance(abandoned_worker_capability, CallbackCapability)
        callback = FakeCallback()
        # Simulate the worker dying and losing its local capability before call.
        abandoned_worker_capability = None
        self.assertIsNone(abandoned_worker_capability)
        with self.assertRaises(InvalidPermit):
            authority.consume_permit(permit)
        with self.assertRaises(DuplicateIntent):
            authority.claim(intent)
        self.assertEqual(callback.calls, [])
        self.assertEqual(authority.intent_states, ((intent, IntentState.PERMIT_CONSUMED),))

    def test_unknown_response_and_callback_exception_remain_ambiguous(self) -> None:
        for outcome in ("unknown", "raise"):
            with self.subTest(outcome=outcome):
                authority = new_ready_authority()
                intent = make_intent(key=f"order-{outcome}")
                permit = authority.claim(intent)
                capability = authority.consume_permit(permit)
                callback = FakeCallback(outcome)
                if outcome == "raise":
                    with self.assertRaises(RuntimeError):
                        authority.invoke_fake(capability, callback)
                else:
                    self.assertEqual(authority.invoke_fake(capability, callback).outcome, "unknown")
                self.assertEqual(authority.intent_states, ((intent, IntentState.AMBIGUOUS),))
                self.assertEqual(len(callback.calls), 1)
                with self.assertRaises(InvalidPermit):
                    authority.invoke_fake(capability, callback)
                with self.assertRaises(DuplicateIntent):
                    authority.claim(intent)
                with self.assertRaises(PendingIntent):
                    authority.claim(make_intent(account=ACCOUNT_B, key=f"new-{outcome}"))
                self.assertEqual(len(callback.calls), 1)

    def test_no_post_intent_reconciliation_or_fake_gateway_substitution(self) -> None:
        authority = new_ready_authority()
        intent = make_intent()
        permit = authority.claim(intent)
        evidence = ReconciliationEvidence(
            authority.identity_for_explicit_test_evidence,
            frozenset({ACCOUNT_A, ACCOUNT_B}),
            True,
            "claimed-empty-is-not-authoritative",
        )
        with self.assertRaises(ReconciliationRejected):
            authority.reconcile_initial_empty(evidence)
        with self.assertRaises(AuthorityError):
            authority.invoke_fake(authority.consume_permit(permit), object())  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
