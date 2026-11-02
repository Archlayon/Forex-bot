from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st

from desk_journal import DemoTradeJournal
from desk_paths import JOURNAL_PATH

BASE_DIR = Path(__file__).resolve().parent
TRADE_HISTORY_FILE = BASE_DIR / "trade_history.csv"
EVALUATION_LOG_FILE = BASE_DIR / "eval_log.txt"
STRATEGY_FEEDBACK_FILE = BASE_DIR / "strategy_feedback.json"

MIN_TRADES = 30

TIMESTAMP_PATTERN = re.compile(
    r"^\[(?P<timestamp>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]\s*(?P<message>.*)$"
)
SYMBOL_PATTERN = re.compile(r"^\[(?P<symbol>[A-Z0-9._-]+)\]\s*(?P<message>.*)$")


def _read_trade_history(path: Path) -> pd.DataFrame:
    try:
        source = pd.read_csv(path)
    except (OSError, pd.errors.EmptyDataError, pd.errors.ParserError):
        source = pd.DataFrame()
    return _normalise_trade_history(source)


def _normalise_trade_history(source: pd.DataFrame) -> pd.DataFrame:
    if source.empty:
        return pd.DataFrame(
            columns=["Timestamp", "Ticket", "Symbol", "Event", "Volume", "Price", "Comment"]
        )

    def column(*names: str) -> pd.Series:
        for name in names:
            if name in source.columns:
                return source[name]
        return pd.Series("", index=source.index, dtype="object")

    result = pd.DataFrame(
        {
            "Timestamp": column("Timestamp", "timestamp"),
            "Ticket": column("Ticket", "ticket"),
            "Symbol": column("Symbol", "symbol"),
            "Event": column("Side", "Event", "Action", "side", "event"),
            "Volume": column("Volume", "volume"),
            "Price": column("Price", "price"),
            "Comment": column("Comment", "comment"),
        }
    )
    result["Timestamp"] = result["Timestamp"].fillna("").astype(str)
    result["Event"] = result["Event"].fillna("").astype(str)
    result["Symbol"] = result["Symbol"].fillna("").astype(str)
    result["Comment"] = result["Comment"].fillna("").astype(str)
    return result.sort_values("Timestamp", ascending=False, kind="stable").reset_index(drop=True)


def _read_evaluation_log(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


def _parse_evaluation_records(lines: list[str]) -> list[dict[str, str]]:
    records = []
    for line in lines:
        timestamp_match = TIMESTAMP_PATTERN.match(line)
        if not timestamp_match:
            continue

        message = timestamp_match.group("message")
        symbol_match = SYMBOL_PATTERN.match(message)
        symbol = symbol_match.group("symbol") if symbol_match else ""
        records.append(
            {
                "Timestamp": timestamp_match.group("timestamp"),
                "Symbol": symbol,
                "Message": symbol_match.group("message") if symbol_match else message,
                "Raw": line,
            }
        )
    return records


def _read_strategy_feedback(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _strategy_trials(feedback: dict[str, Any]) -> pd.DataFrame:
    history = feedback.get("results_history", [])
    if not isinstance(history, list):
        history = []

    rows = []
    for trial in history:
        if not isinstance(trial, dict):
            continue
        rows.append(
            {
                "Symbol": trial.get("symbol", ""),
                "Fast": trial.get("pfast", ""),
                "Slow": trial.get("pslow", ""),
                "Final value": trial.get("final_value", ""),
                "Recorded P/L": trial.get("profit", ""),
            }
        )
    return pd.DataFrame(rows, columns=["Symbol", "Fast", "Slow", "Final value", "Recorded P/L"])


def _recent_activity(
    trade_history: pd.DataFrame, evaluation_records: list[dict[str, str]], limit: int = 12
) -> pd.DataFrame:
    events: list[dict[str, str]] = []
    for record in evaluation_records:
        events.append(
            {
                "Timestamp": record["Timestamp"],
                "Source": "Evaluation log",
                "Event": f"{record['Symbol']} · {record['Message'][:90]}".strip(" ·"),
                "Details": record["Raw"],
            }
        )

    for _, trade in trade_history.iterrows():
        symbol = trade["Symbol"] or "Unknown symbol"
        event = trade["Event"] or "Recorded event"
        details = f"Ticket {trade['Ticket']} · Volume {trade['Volume']} · Price {trade['Price']}"
        if trade["Comment"]:
            details = f"{details} · {trade['Comment']}"
        events.append(
            {
                "Timestamp": trade["Timestamp"],
                "Source": "Trade history",
                "Event": f"{symbol} · {event}",
                "Details": details,
            }
        )

    if not events:
        return pd.DataFrame(columns=["Timestamp", "Source", "Event", "Details"])

    result = pd.DataFrame(events)
    result["_sort_timestamp"] = pd.to_datetime(result["Timestamp"], errors="coerce", format="mixed")
    result = result.sort_values(
        "_sort_timestamp", ascending=False, na_position="last", kind="stable"
    ).head(limit)
    return result.drop(columns="_sort_timestamp").reset_index(drop=True)


def _scanner_snapshot(records: list[dict[str, str]]) -> list[dict[str, str]]:
    latest_by_symbol: dict[str, dict[str, str]] = {}
    for record in records:
        symbol = record["Symbol"]
        if symbol and (
            symbol not in latest_by_symbol
            or record["Timestamp"] >= latest_by_symbol[symbol]["Timestamp"]
        ):
            latest_by_symbol[symbol] = record
    return list(latest_by_symbol.values())


st.set_page_config(page_title="Forex Trading Desk", layout="wide", page_icon="📊")

st.markdown(
    """
    <style>
    [data-testid="stAppViewContainer"] { background: #0b1016; }
    [data-testid="stHeader"] { background: rgba(11, 16, 22, 0.88); }
    [data-testid="stMainBlockContainer"] {
        max-width: 1480px;
        padding-top: 1.35rem;
        padding-bottom: 2rem;
    }
    [data-testid="stMetric"] {
        background: #111922;
        border: 1px solid #253342;
        border-radius: 12px;
        padding: 12px 15px;
    }
    [data-testid="stMetricLabel"] { color: #95a5b7; }
    [data-testid="stMetricValue"] { color: #edf4fc; }
    [data-testid="stVerticalBlockBorderWrapper"] {
        border-color: #253342;
        border-radius: 12px;
        background: #0f1720;
    }
    .desk-eyebrow {
        color: #6dd6c2;
        font-size: 0.72rem;
        font-weight: 700;
        letter-spacing: 0.14em;
        margin: 0 0 0.35rem 0;
    }
    .desk-title {
        color: #f0f5fa;
        font-size: 2rem;
        font-weight: 700;
        letter-spacing: -0.035em;
        line-height: 1.1;
        margin: 0;
    }
    .desk-subtitle {
        color: #98a8b8;
        font-size: 0.94rem;
        margin: 0.45rem 0 0 0;
    }
    </style>
    <div>
      <p class="desk-eyebrow">FOREX / MT5 · LOCAL RECORDS</p>
      <p class="desk-title">Trading team</p>
      <p class="desk-subtitle">A read-only view of saved activity and strategy research. Broker state is not queried.</p>
    </div>
    """,
    unsafe_allow_html=True,
)

trade_history = _read_trade_history(TRADE_HISTORY_FILE)
evaluation_lines = _read_evaluation_log(EVALUATION_LOG_FILE)
evaluation_records = _parse_evaluation_records(evaluation_lines)
feedback = _read_strategy_feedback(STRATEGY_FEEDBACK_FILE)
trials = _strategy_trials(feedback)
scanner_snapshot = _scanner_snapshot(evaluation_records)

st.button("Refresh local records", icon=":material/refresh:", key="refresh_local_records")

metric_columns = st.columns(4)
metric_columns[0].metric("Recorded trade events", f"{len(trade_history):,}", border=True)
metric_columns[1].metric("Evaluation log records", f"{len(evaluation_records):,}", border=True)
metric_columns[2].metric("Stored strategy trials", f"{len(trials):,}", border=True)
metric_columns[3].metric("MT5 telemetry", "Not queried", border=True)

st.subheader("Team roles")
role_columns = st.columns(4)

with role_columns[0]:
    with st.container(border=True):
        st.markdown("**Scanner**")
        st.caption("Historical log snapshot")
        if scanner_snapshot:
            latest_record = max(item["Timestamp"] for item in scanner_snapshot)
            st.write(f"{len(scanner_snapshot)} symbol(s) in the last saved scan lines.")
            st.caption(f"Latest stored scan timestamp: {latest_record}")
            st.caption("This is a file snapshot, not a monitored process.")
        else:
            st.write("No scanner snapshot is available in the local evaluation log.")
            st.caption("No dedicated market-scanner agent is connected to this dashboard.")

with role_columns[1]:
    with st.container(border=True):
        st.markdown("**Entry**")
        st.caption("Current check unavailable")
        st.write("No current signal or entry-check result is persisted for display.")
        st.caption("A saved scan line is not an entry approval.")

with role_columns[2]:
    with st.container(border=True):
        st.markdown("**Execution**")
        st.caption("Broker state not queried")
        st.write(f"{len(trade_history):,} historical trade event(s) in the local CSV.")
        st.caption("The dashboard does not initialize MT5 or send orders.")

with role_columns[3]:
    with st.container(border=True):
        st.markdown("**Trending**")
        st.caption("No live trend feed")
        st.write(f"{len(trials):,} stored strategy trial(s) in the feedback file.")
        st.caption("These are historical optimization records, not live trend signals.")

st.subheader("Journal performance (closed trades)")
st.caption("Closed positions from the local SQLite journal, not the legacy CSV. "
           "Values are net of commission, swap and fees, in account currency.")
if not JOURNAL_PATH.exists():
    st.info("No trade journal found yet.")
else:
    try:
        journal = DemoTradeJournal(JOURNAL_PATH, read_only=True)
        logins = journal.account_logins()
        if not logins:
            st.info("The journal has no completed deals yet.")
        else:
            login = st.selectbox(
                "Account",
                logins,
                format_func=lambda x: "Legacy / unattributed" if x == -1 else f"Login {x}",
                key="journal_account_selectbox",
            )
            report = journal.learning_report(limit=1, account_login=login)

            n = report.completed_trades
            metric_columns = st.columns(4)
            metric_columns[0].metric("Completed trades", n, border=True)
            metric_columns[1].metric(
                "Win / loss / flat",
                f"{report.wins} / {report.losses} / {report.breakeven}",
                border=True,
            )
            metric_columns[2].metric(
                "Win rate",
                f"{report.wins / n:.0%}" if n else "n/a",
                border=True,
            )
            metric_columns[3].metric(
                "Net P/L",
                f"{report.net_pnl:+,.2f}" if n else "n/a",
                border=True,
            )
            if n < MIN_TRADES:
                st.caption(f"Only {n} closed trades: too few to draw conclusions.")
            st.caption("Not R-multiples. Demo test orders may be included if run on a demo login.")
    except sqlite3.Error as error:
        st.warning(f"Journal unavailable: {error}")

st.divider()
positions_column, checks_column = st.columns([1.5, 1])

with positions_column:
    st.subheader("Open positions")
    st.info(
        "Open positions are unavailable: this dashboard intentionally does not query or initialize MT5.",
        icon=":material/info:",
    )
    empty_positions = pd.DataFrame(
        columns=["Ticket", "Symbol", "Side", "Volume", "Open price", "Current price", "P/L"]
    )
    st.dataframe(
        empty_positions,
        hide_index=True,
        width="stretch",
        alt="Open positions are unavailable because MT5 is not queried",
    )

with checks_column:
    st.subheader("Entry checks")
    checks = pd.DataFrame(
        [
            {"Check": "Current signal", "Status": "Not recorded"},
            {"Check": "Risk validation", "Status": "Not recorded"},
            {"Check": "Broker approval", "Status": "Not checked"},
            {"Check": "Live position state", "Status": "Not queried"},
        ]
    )
    st.dataframe(
        checks,
        hide_index=True,
        width="stretch",
        alt="Entry and broker checks unavailable from saved project data",
    )
    st.caption("No PASS, BLOCK, or live execution state is inferred from historical logs.")

st.divider()
activity_column, strategy_column = st.columns([1.45, 1])

with activity_column:
    st.subheader("Recent event feed")
    st.caption("Saved records only; this feed does not monitor a running process.")
    activity = _recent_activity(trade_history, evaluation_records)
    if activity.empty:
        st.info("No evaluation or trade-history records are available yet.")
    else:
        st.dataframe(
            activity,
            hide_index=True,
            width="stretch",
            alt="Recent rows from the saved evaluation log and trade history",
        )

with strategy_column:
    st.subheader("Historical strategy trials")
    if trials.empty:
        st.info("No optimization trials are available in `strategy_feedback.json`.")
    else:
        st.caption("Stored optimization values only; not account equity or live performance.")
        st.dataframe(
            trials.tail(8).iloc[::-1].reset_index(drop=True),
            hide_index=True,
            width="stretch",
            alt="Recent historical strategy optimization trials",
        )
