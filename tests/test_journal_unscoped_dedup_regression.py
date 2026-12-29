import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from desk_journal import DemoTradeJournal
from mt5_demo import DemoDeal


def deal(**changes):
    base = DemoDeal(
        ticket=42, timestamp=1800000000000, symbol="EURUSD", side="SELL",
        entry="OUT", volume=0.1, price=1.09, profit=12.0, commission=-1.0,
        swap=-0.5, fee=0.0, reason="CLIENT", position_id=7,
        account_login=77, account_server="Practice-A",
    )
    return replace(base, **changes)


def rows(path):
    with sqlite3.connect(path) as db:
        return db.execute(
            "SELECT id, account_login, account_server, ticket FROM journal_events "
            "WHERE kind = 'deal' ORDER BY id"
        ).fetchall()


def test_scoped_replay_and_same_ticket_on_distinct_servers(tmp_path):
    path = tmp_path / 'journal.sqlite3'
    journal = DemoTradeJournal(path)
    a = deal()
    b = replace(a, account_server='Practice-B')
    assert journal.record_deals((a,)) == 1
    assert journal.record_deals((a,)) == 0
    assert journal.record_deals((b,)) == 1
    assert journal.record_deals((b,)) == 0
    assert [(r[1], r[2], r[3]) for r in rows(path)] == [
        (77, 'Practice-A', 42), (77, 'Practice-B', 42)
    ]


def test_unscoped_replay_rejected_without_guessing_server(tmp_path):
    path = tmp_path / 'journal.sqlite3'
    journal = DemoTradeJournal(path)
    unknown = deal(account_server=None)
    assert journal.record_deals((unknown,)) == 1
    with pytest.raises(RuntimeError, match='Ambiguous unscoped'):
        journal.record_deals((unknown,))
    assert [(r[1], r[2], r[3]) for r in rows(path)] == [(77, None, 42)]
    with pytest.raises(RuntimeError, match='Unscoped'):
        journal.loss_streak_watermark(77, 'Practice-A')


def test_unscoped_collision_rolls_back_whole_batch(tmp_path):
    path = tmp_path / 'journal.sqlite3'
    journal = DemoTradeJournal(path)
    unknown = deal(account_server=None)
    assert journal.record_deals((unknown,)) == 1
    with pytest.raises(RuntimeError, match='Ambiguous unscoped'):
        journal.record_deals((deal(ticket=43), unknown))
    assert len(rows(path)) == 1


def test_missing_login_does_not_merge_with_known_account(tmp_path):
    path = tmp_path / 'journal.sqlite3'
    journal = DemoTradeJournal(path)
    assert journal.record_deals((deal(),)) == 1
    with pytest.raises(RuntimeError, match='Ambiguous unscoped'):
        journal.record_deals((deal(account_login=None),))
    assert len(rows(path)) == 1


def test_existing_unscoped_duplicates_are_preserved_and_new_replay_rejected(tmp_path):
    path = tmp_path / 'journal.sqlite3'
    journal = DemoTradeJournal(path)
    unknown = deal(account_server=None)
    assert journal.record_deals((unknown,)) == 1
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO journal_events (timestamp,timestamp_msc,kind,symbol,side,ticket,price,volume,pnl,signal,challenge,action,details,order_ticket,position_id,account_login,account_server) SELECT timestamp,timestamp_msc,kind,symbol,side,ticket,price,volume,pnl,signal,challenge,action,details,order_ticket,position_id,account_login,account_server FROM journal_events WHERE kind='deal'")
    before = rows(path)
    reopened = DemoTradeJournal(path)
    assert rows(path) == before and len(before) == 2
    with pytest.raises(RuntimeError, match='Ambiguous unscoped'):
        reopened.record_deals((unknown,))
    assert rows(path) == before


def test_concurrent_unscoped_writers_cannot_insert_duplicate(tmp_path):
    path = tmp_path / 'journal.sqlite3'
    journal = DemoTradeJournal(path)
    unknown = deal(account_server=None)
    def write():
        try:
            return journal.record_deals((unknown,))
        except RuntimeError as exc:
            assert 'Ambiguous unscoped' in str(exc)
            return 'blocked'
    with ThreadPoolExecutor(max_workers=2) as pool:
        result = list(pool.map(lambda _: write(), range(2)))
    assert sorted(map(str, result)) == ['1', 'blocked']
    assert len(rows(path)) == 1


def test_scoped_deal_cannot_silently_overlap_unknown_row(tmp_path):
    path = tmp_path / 'journal.sqlite3'
    journal = DemoTradeJournal(path)
    assert journal.record_deals((deal(account_server=None),)) == 1
    with pytest.raises(RuntimeError, match='Ambiguous unscoped'):
        journal.record_deals((deal(),))
    assert [(r[1], r[2], r[3]) for r in rows(path)] == [(77, None, 42)]


def test_unscoped_deal_cannot_overlap_scoped_row(tmp_path):
    path = tmp_path / 'journal.sqlite3'
    journal = DemoTradeJournal(path)
    assert journal.record_deals((deal(),)) == 1
    with pytest.raises(RuntimeError, match='Ambiguous unscoped'):
        journal.record_deals((deal(account_server=None),))
    assert len(rows(path)) == 1


def test_old_login_ticket_index_migrates_without_assigning_legacy_server(tmp_path):
    path = tmp_path / 'journal.sqlite3'
    journal = DemoTradeJournal(path)
    assert journal.record_deals((deal(account_server=None),)) == 1
    with sqlite3.connect(path) as db:
        db.execute('DROP INDEX journal_events_account_server_ticket')
        db.execute("CREATE UNIQUE INDEX journal_events_account_ticket ON journal_events(account_login, ticket) WHERE kind='deal' AND ticket IS NOT NULL AND account_login IS NOT NULL")
    before = rows(path)
    migrated = DemoTradeJournal(path)
    assert rows(path) == before
    with pytest.raises(RuntimeError, match='Ambiguous unscoped'):
        migrated.record_deals((deal(),))
    assert migrated.record_deals((deal(ticket=43),)) == 1
    assert migrated.record_deals((deal(ticket=43, account_server='Practice-B'),)) == 1
    assert rows(path)[0] == before[0]
