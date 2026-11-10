"""
demo.py — The full web terminal on a simulated market: no MetaTrader 5, no internet, no real money.

    python demo.py              → http://127.0.0.1:8810   (or: run_terminal.bat demo)
    python demo.py --reset      → start again with a fresh demo account

Everything except the market is real: the SMC/ICT engine, risk rules, position protector,
circuit breaker, journal, analytics and the Strategy Lab behave exactly as in paper trading.
Prices come from a deterministic synthetic market (history plus a ticking live candle), the
economic calendar is a sample week, Telegram and MT5 credentials are never used, and a separate
data folder (``<DATA_DIR>/demo``) keeps your real journal untouched.
"""

from __future__ import annotations

import argparse
import math
import os
import shutil
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

from config import BASE_DIR, ConfigError, Settings, canonical_symbol, load_settings, setup_logging
from broker_types import MarketDataError
from forex_factory_engine import EconomicEvent, ForexFactoryEngine, make_event_id
from history import AGGREGATION, resample, synthetic_ohlcv

UTC = timezone.utc
DEMO_PORT = 8810
# Values forced in demo mode — never trade, broadcast or log in with real credentials.
SAFE_ENV = {
    "BROKER_MODE": "paper", "DEMO_MODE": "true", "ALLOW_LIVE_TRADING": "false",
    "TELEGRAM_ENABLED": "false", "TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHANNEL_ID": "", "TELEGRAM_ADMIN_CHAT_ID": "",
    "MT5_LOGIN": "", "MT5_PASSWORD": "", "MT5_SERVER": "", "WEB_PASSWORD": "",
}
# Demo defaults (an explicit environment variable still wins).
DEMO_DEFAULTS = {"AUTO_START_BOT": "true", "REQUIRE_KILLZONE": "false", "SCAN_INTERVAL_SECONDS": "5",
                 "SYMBOLS": "XAUUSD,BTCUSD,EURUSD,GBPUSD"}


class SyntheticLiveFeed:
    """PaperBroker market data: a reproducible synthetic history with a live, ticking last candle."""

    HISTORY_DAYS = 45
    HORIZON_DAYS = 10

    def __init__(self, settings: Settings, seed: int = 11):
        self.seed = seed
        self._sources = {source: symbol for symbol, source in settings.paper.data_sources.items()}
        self._lock = threading.RLock()
        self._series: dict[str, tuple[datetime, pd.DataFrame]] = {}
        self._frames: dict[tuple[str, str], tuple[pd.Timestamp, pd.DataFrame]] = {}
        self.last_latency_ms: float | None = 0.4
        self.last_error: str | None = None
        self.last_ok = time.monotonic()

    def close(self) -> None:
        """Nothing to release (no network connections)."""

    def _symbol(self, source: str) -> str:
        symbol = self._sources.get(source)
        if symbol is None:
            ticker = source.partition(":")[2] or source
            symbol = canonical_symbol(ticker.replace("=X", "").replace("=F", ""))
        return symbol

    def _minutes(self, symbol: str) -> pd.DataFrame:
        now = datetime.now(UTC)
        with self._lock:
            cached = self._series.get(symbol)
            if cached is None or now >= cached[0] - timedelta(hours=6):
                start = (now - timedelta(days=self.HISTORY_DAYS)).replace(hour=0, minute=0, second=0, microsecond=0)
                end = start + timedelta(days=self.HISTORY_DAYS + self.HORIZON_DAYS)
                cached = (end, synthetic_ohlcv(symbol, "M1", start, end, seed=self.seed))
                self._series[symbol] = cached
                self._frames = {k: v for k, v in self._frames.items() if k[0] != symbol}
            return cached[1]

    def _forming(self, symbol: str, now: datetime) -> tuple[pd.Timestamp, pd.Series | None, float]:
        minute = pd.Timestamp(now).floor("1min")
        m1 = self._minutes(symbol)
        bar = m1.loc[minute] if minute in m1.index else None
        if bar is None:
            return minute, None, 0.0
        fraction = (now - minute.to_pydatetime()).total_seconds() / 60.0
        span = float(bar["high"] - bar["low"])
        wiggle = span * 0.35 * math.sin(now.timestamp() * 1.7)
        price = float(bar["open"] + (bar["close"] - bar["open"]) * fraction + wiggle * (1.0 - fraction))
        price = min(max(price, float(bar["low"])), float(bar["high"]))
        return minute, bar, price

    def _completed(self, symbol: str, timeframe: str, minute: pd.Timestamp) -> pd.DataFrame:
        key = (symbol, timeframe)
        with self._lock:
            cached = self._frames.get(key)
            if cached is not None and cached[0] == minute:
                return cached[1]
            m1 = self._minutes(symbol)
            past = m1[m1.index < minute]
            frame = past if timeframe == "M1" else resample(past, timeframe, align="utc")
            self._frames[key] = (minute, frame)
            return frame

    def get_rates(self, source: str, timeframe: str, count: int) -> pd.DataFrame:
        symbol = self._symbol(source)
        tf = timeframe.upper()
        now = datetime.now(UTC)
        minute, bar, price = self._forming(symbol, now)
        frame = self._completed(symbol, tf, minute)
        if bar is None:
            return frame.tail(count).copy()
        bucket = minute if tf == "M1" else minute.floor(_rule(tf))
        live = {"open": float(bar["open"]), "high": max(float(bar["open"]), price),
                "low": min(float(bar["open"]), price), "close": price,
                "volume": float(bar["volume"]) * max(0.05, (now - minute.to_pydatetime()).total_seconds() / 60.0)}
        out = frame.tail(count + 1).copy()
        if len(out) and out.index[-1] == bucket:
            row = out.iloc[-1]
            out.loc[bucket, ["high", "low", "close", "volume"]] = [
                max(float(row["high"]), live["high"]), min(float(row["low"]), live["low"]), price,
                float(row["volume"]) + live["volume"]]
        else:
            out.loc[bucket] = [live[c] for c in AGGREGATION]
        return out.tail(count)

    def get_quote(self, source: str) -> tuple[float, float, datetime]:
        symbol = self._symbol(source)
        now = datetime.now(UTC)
        _, bar, price = self._forming(symbol, now)
        if bar is None:
            m1 = self._minutes(symbol)
            past = m1[m1.index < pd.Timestamp(now)]
            if past.empty:
                raise MarketDataError(f"no demo prices for {symbol}")
            price = float(past["close"].iloc[-1])
        self.last_ok = time.monotonic()
        return price, price, now


def _rule(timeframe: str) -> str:
    return {"M5": "5min", "M15": "15min", "M30": "30min", "H1": "1h", "H4": "4h", "D1": "1D"}[timeframe]


class DemoCalendar(ForexFactoryEngine):
    """A sample economic week around "now" instead of the live Forex Factory feed."""

    SAMPLE = (("ISM Services PMI", "USD", 95, "High", "52.1", "51.4"),
              ("German Factory Orders m/m", "EUR", 35, "Medium", "0.5%", "-1.2%"),
              ("BOE Gov Bailey Speaks", "GBP", -180, "High", "", ""),
              ("Crude Oil Inventories", "USD", 240, "Medium", "-1.2M", "2.1M"),
              ("Unemployment Claims", "USD", 1560, "High", "221K", "218K"),
              ("FOMC Member Speaks", "USD", 1680, "High", "", ""),
              ("Spanish Services PMI", "EUR", -360, "Low", "54.1", "54.9"),
              ("Core CPI m/m", "USD", 2900, "High", "0.3%", "0.3%"),
              ("Bank Holiday", "JPY", -600, "Holiday", "", ""))

    _anchor: datetime | None = None

    def _sample(self, now: datetime) -> list[EconomicEvent]:
        if self._anchor is None or now - self._anchor > timedelta(hours=12):
            self._anchor = now.replace(second=0, microsecond=0) - timedelta(minutes=now.minute % 15)
        events = []
        for title, currency, minutes, impact, forecast, previous in self.SAMPLE:
            when = self._anchor + timedelta(minutes=minutes)
            events.append(EconomicEvent(make_event_id(title, currency, when.isoformat()), title, currency, impact,
                                        when, forecast=forecast, previous=previous, source="demo"))
        return events

    def _fetch_json(self, now: datetime) -> list[EconomicEvent]:
        return self._sample(now)

    def _fetch_xml(self, now: datetime) -> list[EconomicEvent]:
        return []

    def _fetch_html(self, now: datetime) -> list[EconomicEvent]:
        return []


def demo_environment(reset: bool = False) -> dict[str, str]:
    """os.environ + .env, with the safety overrides and an isolated demo data folder."""
    try:
        from dotenv import dotenv_values
    except ImportError:  # pragma: no cover - dependency is in requirements.txt
        dotenv_values = None
    env: dict[str, str] = {}
    if dotenv_values is not None and (BASE_DIR / ".env").is_file():
        env.update({k: v for k, v in dotenv_values(BASE_DIR / ".env").items() if v is not None})
    env.update(os.environ)
    for key, value in DEMO_DEFAULTS.items():
        env.setdefault(key, value)
    data_root = Path(env.get("DATA_DIR") or "data")
    log_root = Path(env.get("LOG_DIR") or "logs")
    env["DATA_DIR"] = str(data_root / "demo")
    env["LOG_DIR"] = str(log_root / "demo")
    env.update(SAFE_ENV)
    if reset:
        target = Path(env["DATA_DIR"]).resolve()
        if target.name == "demo" and target.is_dir():
            shutil.rmtree(target)
    return env


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Quant Super-Terminal demo on a simulated market")
    parser.add_argument("--port", type=int, default=None, help=f"web port (default {DEMO_PORT})")
    parser.add_argument("--reset", action="store_true", help="delete the demo account and journal first")
    parser.add_argument("--no-browser", action="store_true", help="do not open the browser")
    args = parser.parse_args(argv)
    env = demo_environment(args.reset)
    env["WEB_HOST"] = "127.0.0.1"
    env["WEB_PORT"] = str(args.port or DEMO_PORT)
    try:
        settings = load_settings(env)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    setup_logging(settings)
    from background_worker import TradingWorker
    from database import Database
    from paper_broker import PaperBroker
    from server import run_server

    db = Database(settings.app.db_path)
    broker = PaperBroker(settings, db, SyntheticLiveFeed(settings))
    news = DemoCalendar(settings.news, settings.app.cache_dir, db)
    worker = TradingWorker(settings, db, broker=broker, news=news)
    print("  DEMO MODE — simulated prices and paper money; your real journal and credentials are not used.")
    return run_server(settings, db, worker, start_bot=True, open_browser=not args.no_browser, label=" · DEMO")


if __name__ == "__main__":
    sys.exit(main())
