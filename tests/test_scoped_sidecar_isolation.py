"""Regression coverage for server-scoped journal sidecars and safe migration."""

from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from desk_journal import DemoTradeJournal
from desk_learning import AlternativeExit, TradePathMetrics
from mt5_demo import DemoDeal

LOGIN = 77
SERVER_A = "Broker-Demo-A"
SERVER_B = "Broker-Demo-B"
POSITION = 8001
ORDER = 9001


def deal(ticket: int, entry: str, server: str, pnl: float, *, login: int = LOGIN) -> DemoDeal:
    """Make completed, economically distinct MT5 IN/OUT history."""
    return DemoDeal(
        ticket=ticket,
        timestamp=1_800_000_000_000 + (ticket % 100) * 1_000,
        symbol="EURUSD",
        side="BUY" if entry == "IN" else "SELL",
        entry=entry,
        volume=0.1,
        price=1.1000 if entry == "IN" else (1.1100 if pnl > 0 else 1.0900),
        profit=pnl,
        commission=0.0,
        swap=0.0,
        fee=0.0,
        reason="CLIENT" if entry == "IN" else ("TP" if pnl > 0 else "SL"),
        position_id=POSITION,
        order_ticket=ORDER,
        account_login=login,
        account_server=server,
    )


def completed_history(journal: DemoTradeJournal) -> None:
    # Deliberately reuse the exact login, position, order, and deal tickets on
    # two broker servers. Distinct outcomes expose any cross-server collapse.
    assert journal.record_deals(
        [deal(1001, "IN", SERVER_A, 0), deal(1002, "OUT", SERVER_A, 12)]
    ) == 2
    assert journal.record_deals(
        [deal(1001, "IN", SERVER_B, 0), deal(1002, "OUT", SERVER_B, -7)]
    ) == 2


def context(server: str) -> dict[str, object]:
    if server == SERVER_A:
        return {
            "strategy_id": "trend-A", "strategy_version": "1.2", "rationale": "A-only thesis",
            "session": "London", "market_regime": "trend", "high_impact_event": False,
            "stop_distance": 0.01, "tick_size": 0.0001, "tick_value": 1.0,
        }
    return {
        "strategy_id": "fade-B", "strategy_version": "9.0", "rationale": "B-only thesis",
        "session": "New York", "market_regime": "range", "high_impact_event": True,
        "stop_distance": 0.02, "tick_size": 0.0001, "tick_value": 2.0,
    }


def metrics(server: str) -> TradePathMetrics:
    if server == SERVER_A:
        return TradePathMetrics("COMPLETE", "path A", 17, 1.5, -0.4, 12, 4,
                                (AlternativeExit("take-profit", 1.2, "TP"),))
    return TradePathMetrics("COMPLETE", "path B", 29, 0.6, -1.8, 7, 22,
                            (AlternativeExit("stop-loss", -1.0, "SL"),))


def test_context_path_reflection_and_memory_are_isolated_by_server(tmp_path):
    path = tmp_path / "journal.sqlite3"
    journal = DemoTradeJournal(path)
    completed_history(journal)

    for server in (SERVER_A, SERVER_B):
        journal.record_trade_context(
            account_login=LOGIN, account_server=server, order_ticket=ORDER,
            symbol="EURUSD", side="BUY", context=context(server), timestamp=1_800_000_000,
        )

    # Path-review candidates derive stop/risk values from the scoped context,
    # so identical order tickets must still resolve to each server's own data.
    for server, expected_stop, expected_risk in ((SERVER_A, 0.01, 10.0), (SERVER_B, 0.02, 40.0)):
        candidate, = journal.pending_path_reviews(account_login=LOGIN, account_server=server)
        assert candidate.position_id == POSITION
        assert candidate.stop_distance == expected_stop
        assert candidate.risk_cash == expected_risk

    for server in (SERVER_A, SERVER_B):
        journal.record_path_review(
            account_login=LOGIN, account_server=server, position_id=POSITION,
            metrics=metrics(server),
            actual_net_r=1.25 if server == SERVER_A else -1.5,
        )

    for server, expected_pnl, expected_r, expected_status, expected_rationale in (
        (SERVER_A, 12.0, 1.25, "COMPLETE", "A-only thesis"),
        (SERVER_B, -7.0, -1.5, "COMPLETE", "B-only thesis"),
    ):
        report = journal.learning_report(account_login=LOGIN, account_server=server)
        assert report.completed_trades == 1
        assert report.net_pnl == expected_pnl
        trade = report.recent_trades[0]
        assert trade.position_id == POSITION
        assert trade.decision_context
        assert json.loads(trade.decision_context)["rationale"] == expected_rationale
        assert trade.actual_net_r == expected_r
        assert trade.path_status == expected_status
        assert trade.path_message == metrics(server).message
        assert trade.tick_count == metrics(server).tick_count
        assert trade.alternatives_json == json.dumps(
            [{"name": metrics(server).alternatives[0].name,
              "gross_r": metrics(server).alternatives[0].gross_r,
              "exit_reason": metrics(server).alternatives[0].exit_reason}],
            ensure_ascii=False, allow_nan=False,
        )

    # Completed reflections are based on each server's actual closed IN/OUT
    # history and sidecar context; neither server should update the other's row.
    assert journal.reflect_completed_trades(account_login=LOGIN, account_server=SERVER_A) == 1
    assert journal.reflect_completed_trades(account_login=LOGIN, account_server=SERVER_B) == 1
    reflections_a = journal.recent_trade_reflections(account_login=LOGIN, account_server=SERVER_A)
    reflections_b = journal.recent_trade_reflections(account_login=LOGIN, account_server=SERVER_B)
    assert len(reflections_a) == len(reflections_b) == 1
    assert (reflections_a[0].position_id, reflections_a[0].net_pnl, reflections_a[0].actual_net_r) == (POSITION, 12.0, 1.25)
    assert (reflections_b[0].position_id, reflections_b[0].net_pnl, reflections_b[0].actual_net_r) == (POSITION, -7.0, -1.5)
    assert (reflections_a[0].account_server, reflections_a[0].strategy_id, reflections_a[0].reflection) == (
        SERVER_A, "trend-A", reflections_a[0].reflection
    )
    assert "A-only thesis" in reflections_a[0].reflection
    assert "B-only thesis" not in reflections_a[0].reflection
    assert reflections_b[0].account_server == SERVER_B
    assert reflections_b[0].strategy_id == "fade-B"
    assert "B-only thesis" in reflections_b[0].reflection
    assert "A-only thesis" not in reflections_b[0].reflection

    memory_a = journal.review_trade_memory(
        account_login=LOGIN, account_server=SERVER_A, symbol="EURUSD", side="BUY",
        strategy_id="trend-A", strategy_version="1.2", session="London",
        market_regime="trend", high_impact_event=False,
    )
    memory_b = journal.review_trade_memory(
        account_login=LOGIN, account_server=SERVER_B, symbol="EURUSD", side="BUY",
        strategy_id="fade-B", strategy_version="9.0", session="New York",
        market_regime="range", high_impact_event=True,
    )
    assert (memory_a.similar_positions, memory_a.scored_positions, memory_a.net_r) == (1, 1, 1.25)
    assert (memory_b.similar_positions, memory_b.scored_positions, memory_b.net_r) == (1, 1, -1.5)
    cross_memory = journal.review_trade_memory(
        account_login=LOGIN, account_server=SERVER_A, symbol="EURUSD", side="BUY",
        strategy_id="fade-B", strategy_version="9.0", session="New York",
        market_regime="range", high_impact_event=True,
    )
    assert cross_memory.similar_positions == 0


def test_sidecar_state_survives_database_reopen(tmp_path):
    path = tmp_path / "journal.sqlite3"
    journal = DemoTradeJournal(path)
    completed_history(journal)
    journal.record_trade_context(
        account_login=LOGIN, account_server=SERVER_A, order_ticket=ORDER,
        symbol="EURUSD", side="BUY", context=context(SERVER_A), timestamp=123,
    )
    journal.record_path_review(
        account_login=LOGIN, account_server=SERVER_A, position_id=POSITION,
        metrics=metrics(SERVER_A), actual_net_r=0.75,
    )
    assert journal.reflect_completed_trades(account_login=LOGIN, account_server=SERVER_A) == 1

    reopened = DemoTradeJournal(path)
    trade = reopened.learning_report(account_login=LOGIN, account_server=SERVER_A).recent_trades[0]
    assert json.loads(trade.decision_context)["rationale"] == "A-only thesis"
    assert trade.actual_net_r == 0.75
    reflections = reopened.recent_trade_reflections(account_login=LOGIN, account_server=SERVER_A)
    assert len(reflections) == 1 and reflections[0].strategy_id == "trend-A"
    assert reopened.review_trade_memory(
        account_login=LOGIN, account_server=SERVER_A, symbol="EURUSD", side="BUY",
        strategy_id="trend-A", strategy_version="1.2", session="London",
        market_regime="trend", high_impact_event=False,
    ).net_r == 0.75


def test_legacy_sidecar_rows_are_not_assigned_or_copied_during_migration(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute(
            """CREATE TABLE journal_events (
                id INTEGER PRIMARY KEY, timestamp INTEGER NOT NULL, kind TEXT NOT NULL,
                symbol TEXT NOT NULL, side TEXT NOT NULL, ticket INTEGER, price REAL,
                volume REAL, pnl REAL, signal TEXT NOT NULL, challenge TEXT NOT NULL,
                action TEXT NOT NULL, details TEXT NOT NULL, order_ticket INTEGER,
                position_id INTEGER, account_login INTEGER
            )"""
        )
        db.executemany(
            """INSERT INTO journal_events
                (timestamp, kind, symbol, side, ticket, price, volume, pnl, signal,
                 challenge, action, details, order_ticket, position_id, account_login)
                VALUES (?, 'deal', 'EURUSD', ?, ?, 1.1, 0.1, ?, '', '', ?,
                        'legacy detail', ?, ?, 77)""",
            [(100, "BUY", 71, 0.0, "MT5 deal IN", ORDER, POSITION),
             (200, "SELL", 72, 10.0, "MT5 deal OUT", ORDER, POSITION)],
        )
        db.execute(
            """CREATE TABLE trade_contexts (
                account_login INTEGER NOT NULL, order_ticket INTEGER NOT NULL, symbol TEXT NOT NULL,
                side TEXT NOT NULL, timestamp INTEGER NOT NULL, context_json TEXT NOT NULL,
                PRIMARY KEY(account_login, order_ticket)
            )"""
        )
        db.execute("INSERT INTO trade_contexts VALUES (77, 9001, 'EURUSD', 'BUY', 101, ?)",
                   (json.dumps({"strategy_id": "legacy", "rationale": "unattributed context"}),))
        db.execute(
            """CREATE TABLE trade_path_reviews (
                account_login INTEGER NOT NULL, position_id INTEGER NOT NULL, status TEXT NOT NULL,
                message TEXT NOT NULL, tick_count INTEGER NOT NULL, mfe_r REAL, mae_r REAL,
                mfe_time_seconds INTEGER, mae_time_seconds INTEGER, actual_net_r REAL,
                alternatives_json TEXT NOT NULL, updated_at INTEGER NOT NULL,
                PRIMARY KEY(account_login, position_id)
            )"""
        )
        db.execute("INSERT INTO trade_path_reviews VALUES (77, 8001, 'COMPLETE', 'legacy path', 3, 1, -1, 1, 2, 9, '[]', 102)")
        db.execute(
            """CREATE TABLE trade_reflections (
                account_login INTEGER NOT NULL, position_id INTEGER NOT NULL, symbol TEXT NOT NULL,
                side TEXT NOT NULL, strategy_id TEXT NOT NULL, strategy_version TEXT NOT NULL,
                session TEXT NOT NULL, market_regime TEXT NOT NULL, high_impact_event INTEGER NOT NULL,
                net_pnl REAL NOT NULL, actual_net_r REAL, closed_at INTEGER NOT NULL,
                reflection TEXT NOT NULL, PRIMARY KEY(account_login, position_id)
            )"""
        )
        db.execute("INSERT INTO trade_reflections VALUES (77, 8001, 'EURUSD', 'BUY', 'legacy', '1', 'London', 'trend', 0, 10, 9, 200, 'legacy reflection')")

    migrated = DemoTradeJournal(path)
    with migrated._connect() as db:
        event_identity = db.execute(
            "SELECT COUNT(*), COUNT(account_server), SUM(account_login = 77) FROM journal_events WHERE ticket IN (71, 72)"
        ).fetchone()
        sidecar_counts = tuple(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                               for table in ("trade_contexts", "trade_path_reviews", "trade_reflections"))
        v2_counts = tuple(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                          for table in ("trade_contexts_v2", "trade_path_reviews_v2", "trade_reflections_v2"))
    assert event_identity == (2, 0, 2)
    assert sidecar_counts == (1, 1, 1), "legacy evidence must remain intact"
    assert v2_counts == (0, 0, 0), "do not guess a server for legacy sidecars"
    assert migrated.learning_report(account_login=LOGIN, account_server=SERVER_A).completed_trades == 0
    assert migrated.learning_report(account_login=LOGIN, account_server=SERVER_B).completed_trades == 0
    assert migrated.recent_trade_reflections(account_login=LOGIN, account_server=SERVER_A) == ()
    assert migrated.recent_trade_reflections(account_login=LOGIN, account_server=SERVER_B) == ()
    assert migrated.review_trade_memory(
        account_login=LOGIN, account_server=SERVER_A, symbol="EURUSD", side="BUY",
        strategy_id="legacy", strategy_version="1", session="London",
        market_regime="trend", high_impact_event=False,
    ).similar_positions == 0


def test_readonly_legacy_database_without_v2_tables_fails_closed(tmp_path):
    path = tmp_path / "readonly-old.sqlite3"
    writable = DemoTradeJournal(path)
    completed_history(writable)
    # Remove only v2 sidecars to model a deployed/old read-only database.
    with sqlite3.connect(path) as db:
        for table in ("trade_contexts_v2", "trade_path_reviews_v2", "trade_reflections_v2"):
            db.execute(f"DROP TABLE {table}")
    read_only = DemoTradeJournal(path, read_only=True)
    report = read_only.learning_report(account_login=LOGIN, account_server=SERVER_A)
    assert report.completed_trades == 1
    assert report.recent_trades[0].decision_context == ""
    assert report.recent_trades[0].path_status == "UNAVAILABLE"
    assert read_only.pending_path_reviews(account_login=LOGIN, account_server=SERVER_A)
    assert read_only.recent_trade_reflections(account_login=LOGIN, account_server=SERVER_A) == ()
    assert read_only.review_trade_memory(
        account_login=LOGIN, account_server=SERVER_A, symbol="EURUSD", side="BUY",
        strategy_id="trend-A", strategy_version="1.2", session="London",
        market_regime="trend", high_impact_event=False,
    ).similar_positions == 0
    with pytest.raises(RuntimeError, match="read-only"):
        read_only.record_trade_context(
            account_login=LOGIN, account_server=SERVER_A, order_ticket=ORDER,
            symbol="EURUSD", side="BUY", context=context(SERVER_A),
        )
    with pytest.raises(RuntimeError, match="read-only"):
        read_only.record_path_review(
            account_login=LOGIN, account_server=SERVER_A, position_id=POSITION,
            metrics=metrics(SERVER_A), actual_net_r=1.0,
        )
    with pytest.raises(RuntimeError, match="read-only"):
        read_only.reflect_completed_trades(account_login=LOGIN, account_server=SERVER_A)
    with sqlite3.connect(path) as db:
        assert not any(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
                       for table in ("trade_contexts_v2", "trade_path_reviews_v2", "trade_reflections_v2"))


def test_missing_or_invalid_account_identity_is_rejected_before_sidecar_access(tmp_path):
    journal = DemoTradeJournal(tmp_path / "journal.sqlite3")
    invalid_identities = (
        {"account_login": 0, "account_server": SERVER_A},
        {"account_login": -1, "account_server": SERVER_A},
        {"account_login": True, "account_server": SERVER_A},
        {"account_login": LOGIN, "account_server": " "},
    )
    for identity in invalid_identities:
        with pytest.raises(ValueError):
            journal.record_trade_context(
                **identity, order_ticket=ORDER, symbol="EURUSD", side="BUY", context={},
            )
        with pytest.raises(ValueError):
            journal.record_path_review(
                **identity, position_id=POSITION, metrics=metrics(SERVER_A), actual_net_r=0.5,
            )
        with pytest.raises(ValueError):
            journal.learning_report(**identity)
        with pytest.raises(ValueError):
            journal.pending_path_reviews(**identity)
        with pytest.raises(ValueError):
            journal.recent_trade_reflections(**identity)
        with pytest.raises(ValueError):
            journal.reflect_completed_trades(**identity)
        with pytest.raises(ValueError):
            journal.review_trade_memory(
                **identity, symbol="EURUSD", side="BUY", strategy_id="trend-A",
                strategy_version="1.2", session="London", market_regime="trend",
                high_impact_event=False,
            )
    with journal._connect() as db:
        assert db.execute("SELECT COUNT(*) FROM trade_contexts_v2").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM trade_path_reviews_v2").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM trade_reflections_v2").fetchone()[0] == 0


def test_concurrent_context_upserts_keep_same_ticket_on_both_servers(tmp_path):
    path = tmp_path / "concurrent.sqlite3"
    DemoTradeJournal(path)
    barrier = Barrier(2)

    def write(server: str) -> None:
        journal = DemoTradeJournal(path)
        barrier.wait(timeout=5)
        journal.record_trade_context(
            account_login=LOGIN, account_server=server, order_ticket=ORDER,
            symbol="EURUSD", side="BUY", context={"server_marker": server}, timestamp=99,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(write, server) for server in (SERVER_A, SERVER_B)]
        for future in futures:
            future.result(timeout=10)
    with sqlite3.connect(path) as db:
        rows = db.execute(
            "SELECT account_server, context_json FROM trade_contexts_v2 WHERE account_login=? AND order_ticket=? ORDER BY account_server",
            (LOGIN, ORDER),
        ).fetchall()
    assert rows == [(SERVER_A, json.dumps({"server_marker": SERVER_A}, sort_keys=True)),
                    (SERVER_B, json.dumps({"server_marker": SERVER_B}, sort_keys=True))]
