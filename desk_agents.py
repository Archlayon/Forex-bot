from __future__ import annotations

import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Sequence

from desk_strategy import (
    ATR_PERIOD,
    FAST_PERIOD,
    SLOW_PERIOD,
    STOP_ATR_MULTIPLIER,
    atr,
    crossover_direction,
    multi_timeframe_signal,
    sma,
    trend_direction,
)

PAIR_CURRENCIES = {
    "EURUSD": ("EUR", "USD"),
    "GBPUSD": ("GBP", "USD"),
    "USDJPY": ("USD", "JPY"),
    "XAUUSD": ("XAU", "USD"),
}
CURRENCY_NEWS_TERMS = {
    "EUR": ("euro", "eurozone", "european central bank", "ecb"),
    "USD": ("dollar", "federal reserve", "fed", "treasury", "united states"),
    "GBP": ("pound", "sterling", "bank of england", "boe"),
    "JPY": ("yen", "bank of japan", "boj"),
    "XAU": ("gold", "bullion"),
}
@dataclass(frozen=True)
class Candle:
    timestamp: int
    open: float
    high: float
    low: float
    close: float
    spread_points: float = 0.0


@dataclass(frozen=True)
class PairAnalysis:
    symbol: str
    signal: str
    close: float | None
    fast_sma: float | None
    slow_sma: float | None
    rsi: float | None
    atr: float | None
    stop_distance: float | None
    session: str
    reason: str
    timeframe_status: tuple[str, ...] = ()


@dataclass(frozen=True)
class NewsItem:
    timestamp: int
    source: str
    headline: str
    summary: str
    url: str


@dataclass(frozen=True)
class CalendarEvent:
    timestamp: int
    country: str
    impact: str
    event: str
    actual: str
    estimate: str
    previous: str
    all_day: bool = False


@dataclass(frozen=True)
class Challenge:
    approved: bool
    verdict: str
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class SimulationResult:
    trades: int
    wins: int
    losses: int
    net_r: float
    message: str


def _sma(values: Sequence[float], period: int) -> float | None:
    return sma(values, period)


def _rsi(values: Sequence[float], period: int = 14) -> float | None:
    if len(values) <= period:
        return None
    changes = [right - left for left, right in zip(values[-period - 1 : -1], values[-period:])]
    gains = sum(max(change, 0.0) for change in changes) / period
    losses = sum(max(-change, 0.0) for change in changes) / period
    if losses == 0:
        return 100.0 if gains > 0 else 50.0
    return 100 - 100 / (1 + gains / losses)


def _atr(candles: Sequence[Candle], period: int = ATR_PERIOD) -> float | None:
    return atr(candles, period)


def session_for_timestamp(timestamp: int) -> str:
    hour = datetime.fromtimestamp(timestamp, timezone.utc).hour
    if 0 <= hour < 7:
        return "Asia"
    if 7 <= hour < 13:
        return "London"
    if 13 <= hour < 21:
        return "New York"
    return "Rollover"


def news_mentions_currency(text: str, currency: str) -> bool:
    normalized = text.lower()
    if re.search(rf"\b{re.escape(currency.lower())}\b", normalized):
        return True
    for term in CURRENCY_NEWS_TERMS.get(currency, ()):
        if len(term) <= 4:
            if re.search(rf"\b{re.escape(term)}\b", normalized):
                return True
        elif term in normalized:
            return True
    return False


class PairResearchAgent:
    def analyze(
        self,
        symbol: str,
        candles: Sequence[Candle],
        *,
        m15_candles: Sequence[Candle] = (),
        m30_candles: Sequence[Candle] = (),
        m5_candles: Sequence[Candle] = (),
        h4_candles: Sequence[Candle] = (),
    ) -> PairAnalysis:
        timeframes = (
            ("H4", h4_candles),
            ("H1", candles),
            ("M30", m30_candles),
            ("M15", m15_candles),
            ("M5", m5_candles),
        )
        if any(
            not all(math.isfinite(value) for value in (candle.open, candle.high, candle.low, candle.close))
            for _, timeframe_candles in timeframes
            for candle in timeframe_candles
        ):
            return PairAnalysis(
                symbol, "WAIT", None, None, None, None, None, None, "Unknown",
                "MT5 history contained a non-finite OHLC value.",
            )
        closes = [candle.close for candle in candles]
        session = session_for_timestamp(candles[-1].timestamp) if candles else "Unknown"
        atr = _atr(candles)
        if any(len(timeframe_candles) < SLOW_PERIOD + 1 for _, timeframe_candles in timeframes):
            return PairAnalysis(
                symbol,
                "WAIT",
                closes[-1] if closes else None,
                None,
                None,
                None,
                atr,
                None,
                session,
                "Not enough completed H4, H1, M30, M15, and M5 bars; all five timeframes are required.",
                tuple(f"{name}: unavailable" for name, _ in timeframes),
            )

        if atr is None or atr <= 0:
            return PairAnalysis(
                symbol, "WAIT", closes[-1], None, None, None, atr, None, session,
                "H1 ATR is unavailable; risk-based stop sizing cannot be calculated.",
            )

        h4_closes = [candle.close for candle in h4_candles]
        h1_fast = _sma(closes, FAST_PERIOD)
        h1_slow = _sma(closes, SLOW_PERIOD)
        m30_closes = [candle.close for candle in m30_candles]
        m15_closes = [candle.close for candle in m15_candles]
        m5_closes = [candle.close for candle in m5_candles]

        h4_bias = trend_direction(h4_closes, len(h4_closes) - 1)
        h1_bias = trend_direction(closes, len(closes) - 1)
        m30_bias = trend_direction(m30_closes, len(m30_closes) - 1)
        m15_bias = trend_direction(m15_closes, len(m15_closes) - 1)
        m5_cross = crossover_direction(m5_closes, len(m5_closes) - 1)

        timeframe_status = (
            f"H4: {h4_bias} regime",
            f"H1: {h1_bias} direction",
            f"M30: {m30_bias} confirmation",
            f"M15: {m15_bias} confirmation",
            f"M5: {m5_cross} crossover",
        )
        signal = "WAIT"
        higher_timeframes = (h4_bias, h1_bias, m30_bias, m15_bias)
        aligned_signal = multi_timeframe_signal(
            h4_bias, h1_bias, m30_bias, m15_bias, m5_cross
        )
        reason = "No aligned closed-candle H4/H1/M30/M15 trend and M5 crossover."
        if aligned_signal == "BUY":
            signal = aligned_signal
            reason = (
                "H4 regime, H1 direction, and M30/M15 confirmations agree upward; "
                "M5 confirmed an upward crossover."
            )
        elif aligned_signal == "SELL":
            signal = aligned_signal
            reason = (
                "H4 regime, H1 direction, and M30/M15 confirmations agree downward; "
                "M5 confirmed a downward crossover."
            )
        elif len(set(higher_timeframes)) > 1:
            reason = "H4/H1/M30/M15 trends conflict or are flat; skip the trade."
        elif m5_cross != "NONE":
            reason = (
                f"M5 crossed {m5_cross.lower()}, but H4/H1/M30/M15 do not all confirm "
                "that direction."
            )

        return PairAnalysis(
            symbol=symbol,
            signal=signal,
            close=closes[-1],
            fast_sma=h1_fast,
            slow_sma=h1_slow,
            rsi=_rsi(closes),
            atr=atr,
            stop_distance=atr * STOP_ATR_MULTIPLIER,
            session=session,
            reason=reason,
            timeframe_status=timeframe_status,
        )


class NewsResearchAgent:
    endpoint = "https://finnhub.io/api/v1/news"

    def __init__(self, cache_seconds: float = 300):
        self.cache_seconds = cache_seconds
        self._cached_items: list[NewsItem] = []
        self._cached_token = ""
        self._fetched_at = 0.0

    def fetch(self, api_key: str | None = None, timeout: float = 6) -> tuple[list[NewsItem], str]:
        token = api_key or os.environ.get("FINNHUB_API_KEY", "").strip()
        if not token:
            return [], "Set the FINNHUB_API_KEY environment variable to enable live Forex headlines."
        now = time.monotonic()
        if token == self._cached_token and now - self._fetched_at < self.cache_seconds:
            return list(self._cached_items), f"Finnhub: cached {len(self._cached_items)} Forex headline(s)."
        query = urllib.parse.urlencode({"category": "forex", "token": token})
        request = urllib.request.Request(
            f"{self.endpoint}?{query}",
            headers={"User-Agent": "ForexDesk/1.0"},
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                if response.status != 200:
                    return [], f"Finnhub returned HTTP {response.status}."
                payload: Any = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            return [], _finnhub_http_status("news", error.code)
        except (OSError, TimeoutError, urllib.error.URLError, json.JSONDecodeError):
            return [], "Finnhub news request failed; check connectivity and try again."
        if not isinstance(payload, list):
            return [], "Finnhub returned an unexpected news response."
        items = []
        for item in payload:
            if not isinstance(item, dict):
                continue
            headline = str(item.get("headline", "")).strip()
            timestamp = item.get("datetime")
            if not headline or not isinstance(timestamp, (int, float)):
                continue
            items.append(
                NewsItem(
                    timestamp=int(timestamp),
                    source=str(item.get("source", "Unknown source")),
                    headline=headline,
                    summary=str(item.get("summary", "")),
                    url=str(item.get("url", "")),
                )
            )
        items.sort(key=lambda item: item.timestamp, reverse=True)
        self._cached_items = items[:50]
        self._cached_token = token
        self._fetched_at = now
        return list(self._cached_items), f"Finnhub: {len(items)} Forex headline(s) retrieved."


class FinanceCalendarAgent:
    endpoint = "https://www.financecalendar.com/wp-json/fc/v1/calendar"
    cache_seconds = 3600

    def __init__(self) -> None:
        self._cached_events: list[CalendarEvent] = []
        self._cached_date = ""
        self._fetched_at = 0.0
        self._cached_complete = True

    @staticmethod
    def _parse_event_time(item: dict[str, Any]) -> int | None:
        value = item.get("release_at_utc") or item.get("time_utc")
        if not isinstance(value, str) or not value.strip():
            return None
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return int(parsed.timestamp())
        except ValueError:
            return None

    def fetch(
        self,
        *,
        now: datetime | None = None,
        timeout: float = 6,
    ) -> tuple[list[CalendarEvent], str]:
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        start_date = current.astimezone(timezone.utc).date()
        start = start_date.isoformat()
        end = (start_date + timedelta(days=7)).isoformat()
        monotonic_now = time.monotonic()
        if (
            start == self._cached_date
            and monotonic_now - self._fetched_at < self.cache_seconds
        ):
            status_prefix = (
                "FinanceCalendar:"
                if self._cached_complete
                else "FinanceCalendar incomplete:"
            )
            return list(self._cached_events), (
                f"{status_prefix} cached {len(self._cached_events)} event(s), "
                f"{start} through {end} UTC."
            )
        query = urllib.parse.urlencode(
            {
                "from": start,
                "to": end,
                "country": "US,GB,JP,EU",
                "impact": "high",
                "limit": 500,
            }
        )
        request = urllib.request.Request(
            f"{self.endpoint}?{query}",
            headers={"User-Agent": "ForexDesk/1.0"},
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                if response.status != 200:
                    return [], f"FinanceCalendar returned HTTP {response.status}."
                payload: Any = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            return [], f"FinanceCalendar request failed with HTTP {error.code}."
        except (OSError, TimeoutError, urllib.error.URLError, json.JSONDecodeError):
            return [], "FinanceCalendar economic calendar is unavailable."
        if not isinstance(payload, dict) or not isinstance(payload.get("events"), list):
            return [], "FinanceCalendar returned an unexpected calendar response."

        events = []
        incomplete_high_impact = 0
        for raw_item in payload["events"]:
            if not isinstance(raw_item, dict):
                continue
            timestamp = self._parse_event_time(raw_item)
            date_value = raw_item.get("date")
            event_date: date | None = None
            if isinstance(date_value, str):
                try:
                    event_date = datetime.fromisoformat(date_value).date()
                except ValueError:
                    event_date = None
            event = str(raw_item.get("name") or raw_item.get("title") or "").strip()
            country = str(raw_item.get("country", "")).strip().upper()
            impact = str(raw_item.get("impact", "")).strip().lower()
            all_day = timestamp is None and event_date is not None
            if all_day and event_date is not None:
                timestamp = int(
                    datetime.combine(event_date, datetime.min.time(), timezone.utc).timestamp()
                )
            if impact == "high" and (timestamp is None or not country or not event):
                incomplete_high_impact += 1
                continue
            if timestamp is None or not event or not country:
                continue
            if impact == "high" and raw_item.get("data_stale") is True:
                incomplete_high_impact += 1
            events.append(
                CalendarEvent(
                    timestamp=timestamp,
                    country=country,
                    impact=impact,
                    event=event,
                    actual=str(raw_item.get("actual") or ""),
                    estimate=str(raw_item.get("consensus") or ""),
                    previous=str(raw_item.get("prior") or ""),
                    all_day=all_day,
                )
            )
        events.sort(key=lambda item: item.timestamp)
        self._cached_events = events
        self._cached_date = start
        self._fetched_at = monotonic_now
        reported_total = payload.get("total")
        truncated = (
            isinstance(reported_total, int)
            and reported_total > len(payload["events"])
        )
        self._cached_complete = incomplete_high_impact == 0 and not truncated
        if not self._cached_complete:
            return list(events), (
                "FinanceCalendar incomplete: "
                f"{incomplete_high_impact} high-impact event(s) had missing or stale data"
                + ("; results were truncated" if truncated else "")
                + "; new entries are blocked."
            )
        return list(events), (
            f"FinanceCalendar: {len(events)} high-impact event(s), "
            f"{start} through {end} UTC; coverage varies by source. "
            "Date-only events block entries for their full UTC date."
        )


def _finnhub_http_status(service: str, status: int) -> str:
    if status in {401, 403}:
        return f"Finnhub {service} API key was rejected (HTTP {status}); verify the key and account access."
    if status == 429:
        return f"Finnhub {service} rate limit reached (HTTP 429); wait before retrying."
    return f"Finnhub {service} request failed with HTTP {status}."


ECONOMIC_EVENT_COUNTRIES = {
    "EUR": frozenset({"EU", "EA", "EMU"}),
    "USD": frozenset({"US", "USA"}),
    "GBP": frozenset({"GB", "UK", "GBR"}),
    "JPY": frozenset({"JP", "JPN"}),
    "XAU": frozenset(),
}


def relevant_high_impact_events(
    symbol: str,
    events: Sequence[CalendarEvent],
    *,
    now: int | None = None,
    before_seconds: int = 30 * 60,
    after_seconds: int = 20 * 60,
) -> tuple[CalendarEvent, ...]:
    currencies = PAIR_CURRENCIES.get(symbol, ())
    countries = set().union(
        *(ECONOMIC_EVENT_COUNTRIES.get(currency, frozenset()) for currency in currencies)
    )
    current_time = int(time.time()) if now is None else now
    current_date = datetime.fromtimestamp(current_time, timezone.utc).date()
    relevant = [
        event
        for event in events
        if event.country in countries
        and event.impact == "high"
        and (
            event.all_day
            and datetime.fromtimestamp(event.timestamp, timezone.utc).date() == current_date
            or not event.all_day
            and -after_seconds <= event.timestamp - current_time <= before_seconds
        )
    ]
    return tuple(sorted(relevant, key=lambda event: event.timestamp))


class ChallengeAgent:
    def review(
        self,
        analysis: PairAnalysis,
        spread: float | None,
        headlines: Sequence[NewsItem],
        *,
        news_available: bool,
        calendar_available: bool = False,
        calendar_events: Sequence[CalendarEvent] = (),
        data_available: bool = True,
        current_time: int | None = None,
    ) -> Challenge:
        reasons = []
        if analysis.signal not in {"BUY", "SELL"}:
            return Challenge(False, "NO ENTRY", ("No aligned multi-timeframe entry signal to challenge.",))
        if not data_available:
            reasons.append("MT5 quote, symbol, or completed-bar data is unavailable.")
        if (
            analysis.atr is None
            or not math.isfinite(analysis.atr)
            or analysis.stop_distance is None
            or not math.isfinite(analysis.stop_distance)
            or analysis.stop_distance <= 0
        ):
            reasons.append("ATR or stop distance is unavailable.")
        elif spread is None or not math.isfinite(spread) or spread <= 0:
            reasons.append("A valid live bid/ask spread is unavailable.")
        elif spread > analysis.atr * 0.15:
            reasons.append("Spread exceeds 15% of recent H1 ATR.")
        if (
            analysis.fast_sma is None
            or analysis.slow_sma is None
            or not math.isfinite(analysis.fast_sma)
            or not math.isfinite(analysis.slow_sma)
        ):
            reasons.append("Trend confirmation is unavailable.")
        elif (
            analysis.signal == "BUY" and analysis.fast_sma <= analysis.slow_sma
        ) or (
            analysis.signal == "SELL" and analysis.fast_sma >= analysis.slow_sma
        ):
            reasons.append("The H1 SMA trend does not confirm the proposed direction.")
        if not news_available:
            reasons.append("Live Forex news is unavailable; the news agent cannot review this proposal.")
        if not calendar_available:
            reasons.append("Scheduled economic calendar is unavailable; the event filter cannot run.")

        now = int(time.time()) if current_time is None else current_time
        for event in relevant_high_impact_events(
            analysis.symbol,
            calendar_events,
            now=now,
        ):
            if event.all_day:
                event_time = datetime.fromtimestamp(
                    event.timestamp, timezone.utc
                ).strftime("%Y-%m-%d UTC (time unknown)")
                reasons.append(
                    f"High-impact {event.country} event scheduled on {event_time}: "
                    f"{event.event}; entries are paused for the full UTC date."
                )
            else:
                event_time = datetime.fromtimestamp(
                    event.timestamp, timezone.utc
                ).strftime("%Y-%m-%d %H:%M UTC")
                reasons.append(
                    f"High-impact {event.country} event near entry ({event_time}): "
                    f"{event.event}; new entries are paused."
                )
        currencies = PAIR_CURRENCIES.get(analysis.symbol, ())
        keywords = ("rate", "inflation", "central bank", "employment", "payroll", "war", "sanction")
        for headline in headlines:
            if now - headline.timestamp > 6 * 60 * 60:
                continue
            text = f"{headline.headline} {headline.summary}"
            mentions_pair = any(
                news_mentions_currency(text, currency) for currency in currencies
            )
            if mentions_pair and any(keyword in text for keyword in keywords):
                reasons.append(
                    f"Recent macro/geopolitical headline requires review: {headline.headline}"
                )

        if reasons:
            return Challenge(False, "BLOCKED BY CHALLENGER", tuple(reasons))
        return Challenge(
            True,
            "PROPOSAL CLEARED",
            (
                "The H4/H1/M30/M15 trend, M5 crossover, spread, and data checks passed.",
                "Headlines are keyword-screened, not interpreted by an AI model.",
                "High-impact scheduled events are filtered within 30 minutes before and 20 minutes after.",
            ),
        )


class ScenarioAgent:
    def simulate(
        self,
        candles: Sequence[Candle],
        relevant_news: Sequence[NewsItem] = (),
    ) -> SimulationResult:
        if len(candles) < SLOW_PERIOD + ATR_PERIOD + 3:
            return SimulationResult(0, 0, 0, 0.0, "Not enough H1 history for a simulation.")

        wins = losses = 0
        net_r = 0.0
        last_entry_index = -1
        closes = [candle.close for candle in candles]
        for index in range(SLOW_PERIOD + ATR_PERIOD + 1, len(candles) - 1):
            if index <= last_entry_index:
                continue
            prior_closes = closes[: index + 1]
            fast_previous = _sma(prior_closes[:-1], FAST_PERIOD)
            slow_previous = _sma(prior_closes[:-1], SLOW_PERIOD)
            fast_now = _sma(prior_closes, FAST_PERIOD)
            slow_now = _sma(prior_closes, SLOW_PERIOD)
            if (
                fast_previous is None
                or slow_previous is None
                or fast_now is None
                or slow_now is None
            ):
                continue
            if not (fast_previous <= slow_previous and fast_now > slow_now):
                continue
            atr = _atr(candles[: index + 1])
            if atr is None or atr <= 0:
                continue
            entry = candles[index].close
            stop = entry - atr * STOP_ATR_MULTIPLIER
            target = entry + atr * STOP_ATR_MULTIPLIER * 2
            last_entry_index = index
            for future_index in range(index + 1, len(candles)):
                future = candles[future_index]
                hit_stop = future.low <= stop
                hit_target = future.high >= target
                if hit_stop and hit_target:
                    losses += 1
                    net_r -= 1
                    last_entry_index = future_index
                    break
                if hit_stop:
                    losses += 1
                    net_r -= 1
                    last_entry_index = future_index
                    break
                if hit_target:
                    wins += 1
                    net_r += 2
                    last_entry_index = future_index
                    break
        trades = wins + losses
        note = (
            "Historical SMA/ATR scenario only; excludes spread, slippage, swaps, "
            "news price effects, and future uncertainty."
        )
        if relevant_news:
            note += (
                f" Includes {len(relevant_news)} recent pair-related headline(s) as "
                "qualitative context only."
            )
        return SimulationResult(trades, wins, losses, net_r, note)


def calculate_volume(
    *,
    equity: float,
    risk_percent: float,
    stop_distance: float,
    tick_size: float,
    tick_value: float,
    volume_min: float,
    volume_max: float,
    volume_step: float,
) -> tuple[float | None, str]:
    values = (equity, risk_percent, stop_distance, tick_size, tick_value, volume_min, volume_max, volume_step)
    if not all(math.isfinite(value) for value in values):
        return None, "Risk sizing inputs must be finite numbers."
    if equity <= 0 or risk_percent <= 0 or risk_percent > 2:
        return None, "Set risk per trade to a value greater than 0 and no higher than 2%."
    if min(stop_distance, tick_size, tick_value, volume_min, volume_step) <= 0:
        return None, "Broker tick and volume specifications must be positive."
    if volume_max < volume_min:
        return None, "Broker volume limits are invalid."

    money_risk = equity * risk_percent / 100
    loss_per_lot = stop_distance / tick_size * tick_value
    raw_volume = money_risk / loss_per_lot
    steps = math.floor((raw_volume + 1e-12) / volume_step)
    volume = min(volume_max, steps * volume_step)
    volume = math.floor(volume / volume_step + 1e-12) * volume_step
    if volume + 1e-12 < volume_min:
        return None, "The calculated risk-sized lot is below this symbol's minimum volume."
    return round(volume, 8), f"Estimated risk at stop: {volume * loss_per_lot:.2f} account-currency units."
