from __future__ import annotations


import json
import math
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Protocol, Sequence, runtime_checkable


from agent_debate import DebateVerdict, compute_dynamic_confluence, debate_signal
from desk_agents import (
    PAIR_CURRENCIES,
    CalendarEvent,
    Challenge,
    ChallengeAgent,
    FinanceCalendarAgent,
    NewsItem,
    NewsResearchAgent,
    PairAnalysis,
    PairResearchAgent,
    ScenarioAgent,
    SimulationResult,
    news_mentions_currency,
    relevant_high_impact_events,
)
from desk_backtest import (
    BacktestCosts,
    PortfolioInstrument,
    format_portfolio_validation_report,
    format_validation_report,
    run_portfolio_validation,
    run_strategy_validation,
)
from desk_blocked_trades import BlockedTradeStore
from desk_journal import DemoTradeJournal, TradeMemoryReview
from desk_kill_switch import PortfolioKillSwitch
from desk_kronos import KronosAdapter
from desk_learned_setups import LearnedSetupsStore
from desk_learning import TradePathMetrics, TradeTick, analyze_trade_path
from desk_paths import (
    STATE_PATH,
    ensure_user_data_directory,
    migrate_legacy_state,
)
from desk_projection import TradeProjection, project_trade
from desk_risk import RiskGuard
from desk_strategy import FAST_PERIOD, SLOW_PERIOD, STOP_ATR_MULTIPLIER, STRATEGY_LABELS
from local_llm_advisor import LocalLLMAdvisory, LocalLLMReviewer
from local_llm_trader import LLMTradeDecision, LocalLLMTrader, TraderContext
from mt5_demo import (
    DESK_MAGIC,
    AccountSnapshot,
    BrokerSnapshot,
    DemoDeal,
    MT5DemoGateway,
    PairSnapshot,
)




@dataclass(frozen=True)
class StrategyLabResult:
    symbol: str
    report_text: str
    report: object
    candles: tuple




@dataclass(frozen=True)
class StrategySweepResult:
    symbol: str
    scores: tuple
    best_strategy_id: str | None




def latest_completed_bar_timestamp(candles: tuple) -> int | None:
    if not candles:
        return None
    return max(c.timestamp for c in candles)


SYMBOLS = ("EURUSD", "GBPUSD", "USDJPY", "XAUUSD")
