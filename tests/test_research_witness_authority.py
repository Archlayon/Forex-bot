"""Offline-only research tests; all effects are immutable values in local lists."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest

from research_witness_authority import (
    AccountIdentity,
    AlreadyConsumed,
    AppendOnlyWitnessFake,
    DuplicateKeyMismatch,
    EvidenceRejected,
    IntegrityViolation,
    ResearchAuthorityClient,
    SimulatedWorkerCrash,
    UnresolvedOutcome,
    WitnessEvent,
    WitnessUnavailable,
)

ACCOUNT = AccountIdentity("SyntheticBroker", "DEMO-SERVER", "login-001", "demo")
REQUEST = b'{"symbol":"SYNTH","side":"buy","volume":"0.01"}'


def setup_client():
    witness = AppendOnlyWitnessFake()
    return witness, ResearchAuthorityClient(witness)


def test_client_cache_deletion_and_rollback_cannot_replay_with_intact_witness():
    witness, client = setup_client()
    effects = []
    client.execute_once(ACCOUNT, "intent-1", REQUEST, effects)
    op_id = next(iter(client.cache))
    client.cache.clear()
    restarted = ResearchAuthorityClient(witness)
    restarted.cache[op_id] = replace(restarted.cache[op_id], state="claimed")
    with pytest.raises(AlreadyConsumed):
        restarted.execute_once(ACCOUNT, "intent-1", REQUEST, effects)
    assert len(effects) == 1


def test_witness_unavailable_and_uncertain_append_never_record_effect():
    witness, client = setup_client()
    effects = []
    witness.set_available(False)
    with pytest.raises(WitnessUnavailable):
        client.execute_once(ACCOUNT, "u1", REQUEST, effects)
    witness.set_available(True)
    witness.fail_next_append_before_write()
    with pytest.raises(WitnessUnavailable):
        client.execute_once(ACCOUNT, "u2", REQUEST, effects)
    assert effects == []


def test_lost_claim_ack_with_unavailable_query_blocks_effect_until_receipt_verifiable():
    witness, client = setup_client()
    effects = []
    witness.lose_next_ack(make_query_unavailable=True)
    with pytest.raises(WitnessUnavailable):
        client.execute_once(ACCOUNT, "lost-claim", REQUEST, effects)
    assert effects == []
    witness.set_available(True)
    client.execute_once(ACCOUNT, "lost-claim", REQUEST, effects)
    assert len(effects) == 1


def test_lost_consume_ack_with_unavailable_query_blocks_effect_and_all_retries():
    witness, client = setup_client()
    effects = []
    client.claim(ACCOUNT, "lost-consume", REQUEST)
    witness.lose_next_ack(make_query_unavailable=True)
    with pytest.raises(WitnessUnavailable):
        client.execute_once(ACCOUNT, "lost-consume", REQUEST, effects)
    assert effects == []
    witness.set_available(True)
    with pytest.raises(AlreadyConsumed):
        client.execute_once(ACCOUNT, "lost-consume", REQUEST, effects)
    assert effects == []


@pytest.mark.parametrize("crash_at,expected_effects", [("before_effect", 0), ("after_effect", 1)])
def test_exception_only_worker_crashes_leave_consumed_intent_and_do_not_retry(crash_at, expected_effects):
    witness, client = setup_client()
    effects = []
    with pytest.raises(SimulatedWorkerCrash):
        client.execute_once(ACCOUNT, f"crash-{crash_at}", REQUEST, effects, crash_at=crash_at)
    assert len(effects) == expected_effects
    with pytest.raises(AlreadyConsumed):
        client.execute_once(ACCOUNT, f"crash-{crash_at}", REQUEST, effects)
    with pytest.raises(UnresolvedOutcome):
        client.execute_once(ACCOUNT, f"new-key-{crash_at}", b"new request", effects)
    assert len(effects) == expected_effects


@pytest.mark.parametrize("bad_fields", [
    {"account": AccountIdentity("Other", "DEMO-SERVER", "login-001", "demo")},
    {"request_bytes": b"different exact bytes"},
    {"finality": "not-found"},
    {"scope": "partial-operation-history"},
    {"history_event_ids": ("evt-00000001",)},
    {"coverage_complete": False},
])
def test_mismatched_partial_or_nonterminal_evidence_rejected(bad_fields):
    witness, client = setup_client()
    effects = []
    client.execute_once(ACCOUNT, "evidence-key", REQUEST, effects)
    op_id = next(iter(client.cache))
    evidence = witness.issue_synthetic_evidence(op_id, **bad_fields)
    with pytest.raises(EvidenceRejected):
        client.reconcile(evidence)
    assert witness.lookup(op_id).state == "consumed"
    with pytest.raises(UnresolvedOutcome):
        client.execute_once(ACCOUNT, "blocked-new-key", b"new", effects)


def test_forged_verifier_evidence_rejected_and_no_caller_verifier_parameter():
    witness, client = setup_client()
    effects = []
    client.execute_once(ACCOUNT, "forgery-key", REQUEST, effects)
    op_id = next(iter(client.cache))
    genuine = witness.issue_synthetic_evidence(op_id)
    forged = replace(genuine, evidence_id="caller-invented-id")
    with pytest.raises(EvidenceRejected):
        client.reconcile(forged)
    with pytest.raises(TypeError):
        client.reconcile(genuine, authenticated=True)
    with pytest.raises(TypeError):
        client.reconcile(genuine, verifier=lambda *_: True)
    assert witness.lookup(op_id).state == "consumed"


def test_even_verified_synthetic_terminal_evidence_only_stages_and_never_unblocks():
    witness, client = setup_client()
    effects = []
    client.execute_once(ACCOUNT, "old-key", REQUEST, effects)
    old_id = next(iter(client.cache))
    evidence = witness.issue_synthetic_evidence(old_id, finality="no_effect_final")
    returned = client.reconcile(evidence)
    assert returned.state == "consumed"
    assert witness.lookup(old_id).state == "consumed"
    assert witness.staged_evidence(old_id) == evidence
    with pytest.raises(AlreadyConsumed):
        client.execute_once(ACCOUNT, "old-key", REQUEST, effects)
    with pytest.raises(UnresolvedOutcome):
        client.execute_once(ACCOUNT, "new-key", b"new exact request", effects)
    assert len(effects) == 1
    assert all(event.kind in ("claim", "consume") for event in witness.snapshot())


def test_concurrent_duplicate_same_key_and_lost_consume_ack_record_one_effect():
    witness, _ = setup_client()
    clients = [ResearchAuthorityClient(witness) for _ in range(8)]
    effects = []
    clients[0].claim(ACCOUNT, "racing-key", REQUEST)
    witness.lose_next_ack()
    barrier = Barrier(len(clients))

    def worker(client):
        barrier.wait()
        try:
            return client.execute_once(ACCOUNT, "racing-key", REQUEST, effects)
        except AlreadyConsumed:
            return "blocked"

    with ThreadPoolExecutor(max_workers=len(clients)) as pool:
        outcomes = list(pool.map(worker, clients))
    assert outcomes.count("synthetic-effect-recorded") == 1
    assert outcomes.count("blocked") == len(clients) - 1
    assert len(effects) == 1
    assert sum(e.kind == "claim" for e in witness.snapshot()) == 1
    assert sum(e.kind == "consume" for e in witness.snapshot()) == 1


def test_parallel_different_keys_same_account_accepts_exactly_one_and_log_valid():
    witness, _ = setup_client()
    clients = [ResearchAuthorityClient(witness) for _ in range(8)]
    effects = []
    barrier = Barrier(len(clients))

    def worker(i):
        barrier.wait()
        try:
            return clients[i].execute_once(ACCOUNT, f"distinct-{i}", REQUEST, effects)
        except UnresolvedOutcome:
            return "blocked"

    with ThreadPoolExecutor(max_workers=len(clients)) as pool:
        outcomes = list(pool.map(worker, range(len(clients))))
    assert outcomes.count("synthetic-effect-recorded") == 1
    assert outcomes.count("blocked") == len(clients) - 1
    assert len(effects) == 1
    events = witness.snapshot()
    assert sum(e.kind == "claim" for e in events) == 1
    assert sum(e.kind == "consume" for e in events) == 1


def test_sequential_distinct_claim_rejected_without_mutating_or_poisoning_log():
    witness = AppendOnlyWitnessFake()
    witness.claim(ACCOUNT, "first", REQUEST)
    before = witness.snapshot()
    with pytest.raises(UnresolvedOutcome):
        witness.claim(ACCOUNT, "second", b"different request")
    assert witness.snapshot() == before
    witness._project(witness.snapshot())  # explicit full-log invariant check
    assert len(witness.snapshot()) == 1


def test_invalid_proposed_event_is_atomic_and_does_not_poison_snapshot():
    witness = AppendOnlyWitnessFake()
    witness.claim(ACCOUNT, "first", REQUEST)
    before = witness.snapshot()
    invalid = WitnessEvent("evt-00000002", "consume", "not-a-claim", ACCOUNT)
    with pytest.raises(IntegrityViolation):
        witness._append(invalid)
    assert witness.snapshot() == before
    witness._project(witness.snapshot())


def test_duplicate_key_exact_bytes_and_account_identity_are_witness_enforced():
    witness = AppendOnlyWitnessFake()
    first = witness.claim(ACCOUNT, "stable", REQUEST)
    assert witness.claim(ACCOUNT, "stable", REQUEST) == first
    with pytest.raises(DuplicateKeyMismatch):
        witness.claim(ACCOUNT, "stable", b"not same bytes")
    other_account = AccountIdentity("SyntheticBroker", "OTHER-SERVER", "login-001", "demo")
    second = witness.claim(other_account, "stable", REQUEST)
    assert second.operation_id != first.operation_id


def test_new_client_process_simulation_replays_only_from_intact_witness():
    witness, client = setup_client()
    effects = []
    first = client.execute_once(ACCOUNT, "process-key", REQUEST, effects)
    restarted = ResearchAuthorityClient(witness)
    with pytest.raises(AlreadyConsumed):
        restarted.execute_once(ACCOUNT, "process-key", REQUEST, effects)
    assert first == "synthetic-effect-recorded" and len(effects) == 1


def test_negative_control_rolled_back_witness_allows_replay_and_breaks_assumption():
    witness, client = setup_client()
    effects = []
    client.execute_once(ACCOUNT, "rollback-key", REQUEST, effects)
    rolled_back_client = ResearchAuthorityClient(AppendOnlyWitnessFake())
    rolled_back_client.execute_once(ACCOUNT, "rollback-key", REQUEST, effects)
    assert len(effects) == 2
    assert witness.snapshot()


def test_effect_sink_must_be_exact_list_and_no_user_callback_is_accepted():
    class EvilList(list):
        def append(self, item):
            raise AssertionError("should never dispatch to overridden method")

    witness, client = setup_client()
    with pytest.raises(TypeError):
        client.execute_once(ACCOUNT, "evil", REQUEST, EvilList())
    effects = []
    with pytest.raises(TypeError):
        client.execute_once(ACCOUNT, "callback", REQUEST, effects, callback=lambda: None)
    assert effects == []
    assert witness.snapshot() == ()
