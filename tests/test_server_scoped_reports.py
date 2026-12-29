from dataclasses import replace
from datetime import datetime, timezone

import pytest

from desk_journal import DemoTradeJournal
from mt5_demo import DemoDeal


def sample(ticket, entry, profit, server, *, login=77, position_id=7):
    return DemoDeal(
        ticket=ticket, timestamp=1800000000000 + ticket * 1000, symbol='EURUSD',
        side='BUY' if entry == 'IN' else 'SELL', entry=entry, volume=0.1,
        price=1.1, profit=profit, commission=0, swap=0, fee=0, reason='CLIENT',
        position_id=position_id, order_ticket=100, account_login=login,
        account_server=server,
    )


def populated(tmp_path):
    journal = DemoTradeJournal(tmp_path / 'journal.sqlite3')
    a = [sample(1, 'IN', 0, 'A'), sample(2, 'OUT', 10, 'A')]
    b = [sample(1, 'IN', 0, 'B'), sample(2, 'OUT', -5, 'B')]
    unknown = [sample(3, 'IN', 0, None), sample(4, 'OUT', 1000, None)]
    assert journal.record_deals(a) == 2
    assert journal.record_deals(b) == 2
    assert journal.record_deals(unknown) == 2
    return journal


def test_identical_positions_are_isolated_across_servers_and_unknown(tmp_path):
    journal = populated(tmp_path)
    assert journal.account_logins() == [(77, 'A'), (77, 'B')]
    for server, pnl in [('A', 10), ('B', -5)]:
        scope = dict(account_login=77, account_server=server)
        report = journal.learning_report(**scope)
        assert report.completed_trades == 1
        assert report.net_pnl == pnl
        assert len(report.recent_trades) == 1
        summary = journal.summary(0, **scope)
        assert summary.closed_positions == 1
        assert summary.closed_deals == 1
        assert summary.total_net == pnl
        assert [d.pnl for d in journal.recent_deals_for_account(**scope)] == [pnl]
        date = datetime.fromtimestamp(1800000000, tz=timezone.utc)
        assert journal.daily_pnl_for_month(date.year, date.month, **scope) == {date.day: pnl}
        daily = journal.daily_net_history(30, end_timestamp=1800000010, **scope)
        assert len(daily) == 30
        assert sum(value for _, value in daily) == pnl


def test_reports_refuse_missing_or_malformed_scope(tmp_path):
    journal = populated(tmp_path)
    for method, args in [(journal.learning_report, ()), (journal.summary, (0,)),
                         (journal.daily_pnl_for_month, (2027, 1)),
                         (journal.daily_net_history, (30,)),
                         (journal.recent_deals_for_account, ())]:
        with pytest.raises(TypeError):
            method(*args, account_login=77)
        for scope in [dict(account_login=77, account_server=''),
                      dict(account_login=-1, account_server='A'),
                      dict(account_login=True, account_server='A')]:
            with pytest.raises(ValueError):
                method(*args, **scope)


def test_sidecars_require_scope_and_keep_servers_separate(tmp_path):
    journal = populated(tmp_path)
    for server, label in [('A', 'alpha'), ('B', 'beta')]:
        journal.record_trade_context(
            account_login=77, account_server=server, order_ticket=100,
            symbol='EURUSD', side='BUY', context={'rationale': label},
            timestamp=1800000000,
        )
    a = journal.learning_report(account_login=77, account_server='A')
    b = journal.learning_report(account_login=77, account_server='B')
    assert 'alpha' in a.recent_trades[0].decision_context
    assert 'beta' not in a.recent_trades[0].decision_context
    assert 'beta' in b.recent_trades[0].decision_context
    assert 'alpha' not in b.recent_trades[0].decision_context
    for method in (journal.reflect_completed_trades, journal.pending_path_reviews,
                   journal.recent_trade_reflections):
        with pytest.raises(TypeError):
            method(account_login=77)
