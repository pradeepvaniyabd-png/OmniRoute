"""
paper_broker.py — Public market-data feed and the simulated PaperBroker.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

import httpx
import pandas as pd

from config import (
    PaperSettings,
    Settings,
    canonical_symbol,
    paper_spec_for,
)
from broker_types import (  # noqa: F401
    BrokerAdapter, BrokerError, BrokerUnavailableError, MarketDataError, SymbolSpec, Tick, AccountInfo, PositionInfo, PendingOrderInfo, OrderResult, ClosedPositionSummary, volume_decimals, empty_rates, OHLCV,
)

log = logging.getLogger("execution")

UTC = timezone.utc


# --------------------------------------------------------------------------- #
# Public market data (paper trading)
# --------------------------------------------------------------------------- #
class PublicMarketDataFeed:
    """OHLCV + quotes from Binance spot and the Yahoo Finance chart API, with TTL caching."""

    BINANCE_HOSTS = ("https://data-api.binance.vision", "https://api.binance.com")
    YAHOO_HOSTS = ("https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com")
    BINANCE_INTERVALS = {"M1": "1m", "M5": "5m", "M15": "15m", "M30": "30m", "H1": "1h",
                         "H4": "4h", "D1": "1d"}
    YAHOO_INTERVALS = {"M1": ("1m", "5d"), "M5": ("5m", "10d"), "M15": ("15m", "30d"),
                       "M30": ("30m", "60d"), "H1": ("60m", "60d"), "H4": ("60m", "6mo"),
                       "D1": ("1d", "2y")}
    RATE_TTL = {"M1": 15.0, "M5": 20.0, "M15": 60.0, "M30": 90.0, "H1": 120.0, "H4": 300.0,
                "D1": 900.0}
    QUOTE_TTL = {"binance": 2.0, "yahoo": 20.0}

    def __init__(self, timeout: float = 10.0, client: httpx.Client | None = None):
        self._client = client or httpx.Client(
            timeout=timeout, follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) TradingSuperTerminal/1.0",
                     "Accept": "application/json"})
        self._lock = threading.RLock()
        self._rates: dict[tuple[str, str], tuple[float, pd.DataFrame]] = {}
        self._quotes: dict[str, tuple[float, tuple[float, float, datetime]]] = {}
        self._yahoo_last: dict[str, tuple[float, float, datetime]] = {}
        self.last_error: str | None = None
        self.last_ok: float = 0.0
        self.last_latency_ms: float | None = None

    def close(self) -> None:
        self._client.close()

    @staticmethod
    def parse_source(source: str) -> tuple[str, str]:
        provider, _, ticker = source.partition(":")
        provider = provider.strip().lower()
        if provider not in ("binance", "yahoo") or not ticker.strip():
            raise MarketDataError(f"invalid data source '{source}'")
        return provider, ticker.strip()

    def _get_json(self, hosts: tuple[str, ...], path: str, params: dict[str, Any]) -> Any:
        error: Exception | None = None
        for host in hosts:
            started = time.monotonic()
            try:
                response = self._client.get(host + path, params=params)
            except httpx.HTTPError as exc:
                error = exc
                continue
            self.last_latency_ms = round((time.monotonic() - started) * 1000.0, 1)
            if response.status_code == 200:
                self.last_ok = time.monotonic()
                return response.json()
            error = MarketDataError(f"HTTP {response.status_code} from {host}")
            if response.status_code in (418, 429):
                break
        raise MarketDataError(str(error) if error else "no host reachable")

    def get_rates(self, source: str, timeframe: str, count: int) -> pd.DataFrame:
        tf = timeframe.upper()
        key = (source, tf)
        with self._lock:
            cached = self._rates.get(key)
            if cached and time.monotonic() - cached[0] < self.RATE_TTL.get(tf, 60.0):
                return cached[1].tail(count).copy()
        try:
            provider, ticker = self.parse_source(source)
            frame = (self._binance_klines(ticker, tf, count) if provider == "binance"
                     else self._yahoo_chart(ticker, tf))
        except (httpx.HTTPError, MarketDataError, ValueError, KeyError, TypeError, IndexError) as exc:
            self.last_error = f"{source} {tf}: {exc}"
            if cached:
                return cached[1].tail(count).copy()
            raise MarketDataError(self.last_error) from exc
        with self._lock:
            self._rates[key] = (time.monotonic(), frame)
        return frame.tail(count).copy()

    def get_quote(self, source: str) -> tuple[float, float, datetime]:
        """Raw (bid, ask, time) — Yahoo provides a single last price (bid == ask)."""
        provider, ticker = self.parse_source(source)
        with self._lock:
            cached = self._quotes.get(source)
            if cached and time.monotonic() - cached[0] < self.QUOTE_TTL[provider]:
                return cached[1]
        try:
            if provider == "binance":
                data = self._get_json(self.BINANCE_HOSTS, "/api/v3/ticker/bookTicker",
                                      {"symbol": ticker})
                quote_value = (float(data["bidPrice"]), float(data["askPrice"]), datetime.now(UTC))
            else:
                recent = self._yahoo_last.get(ticker)
                if recent is None or (datetime.now(UTC) - recent[2]).total_seconds() > self.QUOTE_TTL["yahoo"]:
                    self._yahoo_chart(ticker, "M1")
                    recent = self._yahoo_last.get(ticker)
                if recent is None:
                    raise MarketDataError(f"no price for {ticker}")
                quote_value = recent
        except (httpx.HTTPError, MarketDataError, ValueError, KeyError, TypeError) as exc:
            self.last_error = f"{source} quote: {exc}"
            if cached:
                return cached[1]
            raise MarketDataError(self.last_error) from exc
        with self._lock:
            self._quotes[source] = (time.monotonic(), quote_value)
        return quote_value

    def _binance_klines(self, pair: str, timeframe: str, count: int) -> pd.DataFrame:
        interval = self.BINANCE_INTERVALS[timeframe]
        data = self._get_json(self.BINANCE_HOSTS, "/api/v3/klines",
                              {"symbol": pair, "interval": interval, "limit": min(1000, max(count, 10))})
        if not isinstance(data, list) or not data:
            raise MarketDataError(f"empty klines for {pair}")
        index = pd.DatetimeIndex(pd.to_datetime([int(row[0]) for row in data], unit="ms", utc=True),
                                 name="time")
        return pd.DataFrame({"open": [float(r[1]) for r in data], "high": [float(r[2]) for r in data],
                             "low": [float(r[3]) for r in data], "close": [float(r[4]) for r in data],
                             "volume": [float(r[5]) for r in data]}, index=index)

    def _yahoo_chart(self, ticker: str, timeframe: str) -> pd.DataFrame:
        interval, span = self.YAHOO_INTERVALS[timeframe]
        data = self._get_json(self.YAHOO_HOSTS, f"/v8/finance/chart/{quote(ticker, safe='=.-^')}",
                              {"interval": interval, "range": span, "includePrePost": "false"})
        chart = data.get("chart") or {}
        if chart.get("error"):
            raise MarketDataError(str(chart["error"]))
        result = (chart.get("result") or [None])[0]
        if not result:
            raise MarketDataError(f"no chart result for {ticker}")
        stamps = result.get("timestamp") or []
        quotes = ((result.get("indicators") or {}).get("quote") or [{}])[0]
        frame = pd.DataFrame({
            "open": pd.to_numeric(pd.Series(quotes.get("open") or [None] * len(stamps)), errors="coerce").to_numpy(),
            "high": pd.to_numeric(pd.Series(quotes.get("high") or [None] * len(stamps)), errors="coerce").to_numpy(),
            "low": pd.to_numeric(pd.Series(quotes.get("low") or [None] * len(stamps)), errors="coerce").to_numpy(),
            "close": pd.to_numeric(pd.Series(quotes.get("close") or [None] * len(stamps)), errors="coerce").to_numpy(),
            "volume": pd.to_numeric(pd.Series(quotes.get("volume") or [0] * len(stamps)), errors="coerce").to_numpy(),
        }, index=pd.DatetimeIndex(pd.to_datetime(stamps, unit="s", utc=True), name="time"))
        frame = frame.dropna(subset=["open", "high", "low", "close"])
        frame["volume"] = frame["volume"].fillna(0.0)
        meta = result.get("meta") or {}
        price = meta.get("regularMarketPrice")
        if price:
            self._yahoo_last[ticker] = (float(price), float(price), datetime.now(UTC))
        elif not frame.empty:
            last = float(frame["close"].iloc[-1])
            self._yahoo_last[ticker] = (last, last, datetime.now(UTC))
        if timeframe == "H4" and not frame.empty:
            frame = frame.resample("4h", label="left", closed="left").agg(
                {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
            ).dropna(subset=["open"])
        return frame.astype("float64")


# --------------------------------------------------------------------------- #
# Paper broker
# --------------------------------------------------------------------------- #
class MT5DataFeed:
    """Live candles and quotes from a logged-in MetaTrader 5 terminal (``mt5:<symbol>`` sources).

    Lets paper trading run on your broker's exact prices and spreads instead of public feeds.
    """

    def __init__(self, settings: Settings, db: Any = None):
        from mt5_broker import MT5Broker  # local import: only needed when an mt5: source is configured

        self._broker = MT5Broker(settings, db)
        self._symbols: dict[str, str] = {}
        self.last_latency_ms: float | None = None
        self.last_error: str | None = None

    def _symbol(self, source: str) -> str:
        ticker = source.partition(":")[2].strip()
        if not self._broker.ensure_connected():
            self.last_error = self._broker.last_error or "MetaTrader 5 terminal is not connected"
            raise MarketDataError(self.last_error)
        resolved = self._symbols.get(ticker) or self._broker.resolve_symbol(ticker)
        if not resolved:
            self.last_error = f"MT5 symbol {ticker} not found (check SYMBOL_MAP / SYMBOL_SUFFIX)"
            raise MarketDataError(self.last_error)
        self._symbols[ticker] = resolved
        return resolved

    def get_rates(self, source: str, timeframe: str, count: int) -> pd.DataFrame:
        started = time.perf_counter()
        frame = self._broker.get_rates(self._symbol(source), timeframe, count)
        self.last_latency_ms = (time.perf_counter() - started) * 1000.0
        if frame is None or frame.empty:
            self.last_error = f"no {timeframe} candles from MT5 for {source}"
            raise MarketDataError(self.last_error)
        return frame

    def get_quote(self, source: str) -> tuple[float, float, datetime]:
        tick = self._broker.get_tick(self._symbol(source))
        if tick is None:
            self.last_error = f"no MT5 tick for {source}"
            raise MarketDataError(self.last_error)
        return tick.bid, tick.ask, tick.time_utc

    @property
    def broker(self) -> Any:
        """The underlying ``MT5Broker`` (shared with the Strategy Lab for history downloads)."""
        return self._broker

    def close(self) -> None:
        self._broker.shutdown()


class MarketDataRouter:
    """Routes PAPER_DATA_SOURCES entries: ``binance:`` / ``yahoo:`` → public feed, ``mt5:`` → MT5 terminal."""

    def __init__(self, settings: Settings, db: Any = None, public: PublicMarketDataFeed | None = None):
        self.settings = settings
        self.db = db
        self.public = public or PublicMarketDataFeed(settings.paper.http_timeout)
        self._mt5: MT5DataFeed | None = None
        self._last: Any = self.public

    def _feed(self, source: str) -> Any:
        if source.partition(":")[0].strip().lower() == "mt5":
            if self._mt5 is None:
                try:
                    self._mt5 = MT5DataFeed(self.settings, self.db)
                except BrokerError as exc:
                    raise MarketDataError(str(exc)) from exc
            self._last = self._mt5
        else:
            self._last = self.public
        return self._last

    def get_rates(self, source: str, timeframe: str, count: int) -> pd.DataFrame:
        return self._feed(source).get_rates(source, timeframe, count)

    def get_quote(self, source: str) -> tuple[float, float, datetime]:
        return self._feed(source).get_quote(source)

    @property
    def last_latency_ms(self) -> float | None:
        return getattr(self._last, "last_latency_ms", None)

    @property
    def last_error(self) -> str | None:
        return getattr(self._last, "last_error", None)

    def mt5_broker(self) -> Any:
        """The MT5 connection used by ``mt5:`` sources, if one has been opened."""
        return self._mt5.broker if self._mt5 is not None else None

    def close(self) -> None:
        self.public.close()
        if self._mt5 is not None:
            self._mt5.close()


class PaperBroker(BrokerAdapter):
    """Simulated account with real-time marking on public market data."""

    mode = "PAPER"
    STATE_KEY = "paper_broker_state_v1"
    HISTORY_LIMIT = 500

    def __init__(self, settings: Settings, db: Any = None, feed: Any = None):
        super().__init__(settings)
        self.cfg: PaperSettings = settings.paper
        self.db = db
        self.feed = feed or MarketDataRouter(settings, db)
        self._lock = threading.RLock()
        state = (db.kv_get(self.STATE_KEY) if db is not None else None) or {}
        self._balance = float(state.get("balance", self.cfg.starting_balance))
        self._positions: dict[int, dict[str, Any]] = {int(k): v for k, v in (state.get("positions") or {}).items()}
        self._orders: dict[int, dict[str, Any]] = {int(k): v for k, v in (state.get("orders") or {}).items()}
        self._history: dict[int, dict[str, Any]] = {int(k): v for k, v in (state.get("history") or {}).items()}
        self._next_ticket = int(state.get("next_ticket", 100001))
        self._connected = False
        self._feed_ok_at = 0.0

    # ------------------------------------------------------------- state --
    def _save(self) -> None:
        if self.db is None:
            return
        if len(self._history) > self.HISTORY_LIMIT:
            for ticket in sorted(self._history)[:-self.HISTORY_LIMIT]:
                self._history.pop(ticket, None)
        self.db.kv_set(self.STATE_KEY, {
            "balance": round(self._balance, 2), "next_ticket": self._next_ticket,
            "positions": {str(k): v for k, v in self._positions.items()},
            "orders": {str(k): v for k, v in self._orders.items()},
            "history": {str(k): v for k, v in self._history.items()}})

    def reset_account(self, balance: float | None = None) -> None:
        with self._lock:
            self._balance = float(balance or self.cfg.starting_balance)
            self._positions.clear()
            self._orders.clear()
            self._history.clear()
            self._save()
        log.warning("Paper account reset to %.2f", self._balance)

    def _new_ticket(self) -> int:
        self._next_ticket += 1
        return self._next_ticket

    def _source(self, symbol: str) -> str:
        key = canonical_symbol(symbol)
        source = self.cfg.data_sources.get(key)
        if not source:
            raise MarketDataError(f"no PAPER_DATA_SOURCES entry for {key}")
        return source

    # --------------------------------------------------------- lifecycle --
    def connect(self) -> bool:
        self._connected = True
        ok = self.ensure_connected()
        log.info("Paper broker ready — balance %.2f %s, %s open positions (data feed %s)",
                 self._balance, self.cfg.account_currency, len(self._positions),
                 "online" if ok else "OFFLINE")
        return True

    def shutdown(self) -> None:
        self._connected = False
        self.feed.close()

    def ensure_connected(self) -> bool:
        if time.monotonic() - self._feed_ok_at < 60.0:
            return True
        for symbol in self.settings.symbols:
            if self.get_tick(symbol) is not None:
                return True
        return False

    def is_connected(self) -> bool:
        return self._connected and time.monotonic() - self._feed_ok_at < 120.0

    def ping_ms(self) -> float | None:
        return self.feed.last_latency_ms

    # ------------------------------------------------------- market data --
    def resolve_symbol(self, canonical: str) -> str | None:
        key = canonical_symbol(canonical)
        return key if key in self.cfg.data_sources else None

    def _conversion_to_usd(self, base: str, quote_ccy: str, price: float | None) -> float:
        if quote_ccy == "USD":
            return 1.0
        if base == "USD" and price:
            return 1.0 / price
        for source in (self.cfg.data_sources.get(f"{quote_ccy}USD"), f"yahoo:{quote_ccy}USD=X"):
            if not source:
                continue
            try:
                bid, ask, _ = self.feed.get_quote(source)
                return (bid + ask) / 2.0
            except MarketDataError:
                continue
        for source in (self.cfg.data_sources.get(f"USD{quote_ccy}"), f"yahoo:{quote_ccy}=X"):
            if not source:
                continue
            try:
                bid, ask, _ = self.feed.get_quote(source)
                mid = (bid + ask) / 2.0
                if mid > 0:
                    return 1.0 / mid
            except MarketDataError:
                continue
        raise MarketDataError(f"no USD conversion rate for {quote_ccy}")

    def get_symbol_spec(self, symbol: str) -> SymbolSpec | None:
        key = canonical_symbol(symbol)
        base = paper_spec_for(key)
        digits = int(base["digits"])
        point = 10.0 ** -digits
        try:
            tick = self.get_tick(key)
            conversion = self._conversion_to_usd(base["base"], base["quote"], tick.mid if tick else None)
        except MarketDataError:
            conversion = 1.0 if base["quote"] == "USD" else 0.0
        return SymbolSpec(
            name=key, digits=digits, point=point, tick_size=point,
            tick_value=point * float(base["contract_size"]) * conversion,
            contract_size=float(base["contract_size"]), volume_min=float(base["volume_min"]),
            volume_max=float(base["volume_max"]), volume_step=float(base["volume_step"]),
            currency_base=str(base["base"]), currency_profit=str(base["quote"]),
            trade_allowed=bool(base.get("tradeable", True)), description="Paper / simulated")

    def get_tick(self, symbol: str) -> Tick | None:
        key = canonical_symbol(symbol)
        try:
            bid, ask, stamp = self.feed.get_quote(self._source(key))
        except MarketDataError as exc:
            self.last_error = str(exc)
            return None
        self._feed_ok_at = time.monotonic()
        base = paper_spec_for(key)
        digits = int(base["digits"])
        point = 10.0 ** -digits
        spread_pts = float(self.cfg.spread_points.get(key, base["spread_points"]))
        mid = (bid + ask) / 2.0
        half = max(spread_pts * point, ask - bid) / 2.0
        return Tick(key, stamp, round(mid - half, digits), round(mid + half, digits))

    def get_rates(self, symbol: str, timeframe: str, count: int) -> pd.DataFrame:
        try:
            frame = self.feed.get_rates(self._source(symbol), timeframe, count)
        except MarketDataError as exc:
            self.last_error = str(exc)
            return empty_rates()
        self._feed_ok_at = time.monotonic()
        return frame

    # ------------------------------------------------------------ maths --
    def calc_profit(self, symbol: str, direction: str, volume: float, price_open: float,
                    price_close: float) -> float | None:
        base = paper_spec_for(symbol)
        diff = (float(price_close) - float(price_open)) * (1.0 if direction == "BUY" else -1.0)
        try:
            conversion = self._conversion_to_usd(base["base"], base["quote"], float(price_close))
        except MarketDataError:
            return None
        return diff * float(base["contract_size"]) * float(volume) * conversion

    def _margin(self, symbol: str, volume: float, price: float) -> float:
        base = paper_spec_for(symbol)
        try:
            conversion = self._conversion_to_usd(base["base"], base["quote"], price)
        except MarketDataError:
            conversion = 1.0
        return price * float(base["contract_size"]) * volume * conversion / self.cfg.leverage

    # ----------------------------------------------------------- account --
    def get_account(self) -> AccountInfo | None:
        with self._lock:
            self.process_market()
            floating = sum(float(p.get("profit", 0.0)) for p in self._positions.values())
            margin = sum(float(p.get("margin", 0.0)) for p in self._positions.values())
            equity = self._balance + floating
            return AccountInfo(login=0, server="PAPER", name="Paper Account",
                               currency=self.cfg.account_currency, balance=round(self._balance, 2),
                               equity=round(equity, 2), profit=round(floating, 2),
                               margin=round(margin, 2), free_margin=round(equity - margin, 2),
                               margin_level=round(equity / margin * 100.0, 2) if margin else 0.0,
                               leverage=int(self.cfg.leverage), trade_allowed=True,
                               company="Simulated", trade_mode="PAPER")

    def get_positions(self, symbol: str | None = None) -> list[PositionInfo]:
        with self._lock:
            self.process_market()
            key = canonical_symbol(symbol) if symbol else None
            return [self._to_position(p) for p in self._positions.values()
                    if key is None or p["symbol"] == key]

    def get_pending_orders(self, symbol: str | None = None) -> list[PendingOrderInfo]:
        with self._lock:
            key = canonical_symbol(symbol) if symbol else None
            return [PendingOrderInfo(ticket=int(o["ticket"]), symbol=o["symbol"],
                                     direction=o["direction"], kind=o["kind"],
                                     volume=float(o["volume"]), price=float(o["price"]),
                                     sl=o.get("sl"), tp=o.get("tp"),
                                     time_utc=datetime.fromisoformat(o["time"]),
                                     magic=int(o["magic"]), comment=o.get("comment", ""))
                    for o in self._orders.values() if key is None or o["symbol"] == key]

    @staticmethod
    def _to_position(p: dict[str, Any]) -> PositionInfo:
        return PositionInfo(ticket=int(p["ticket"]), identifier=int(p["ticket"]), symbol=p["symbol"],
                            direction=p["direction"], volume=float(p["volume"]),
                            price_open=float(p["price_open"]), sl=p.get("sl"), tp=p.get("tp"),
                            price_current=float(p.get("price_current", p["price_open"])),
                            profit=round(float(p.get("profit", 0.0)), 2), swap=0.0,
                            time_utc=datetime.fromisoformat(p["time"]), magic=int(p["magic"]),
                            comment=p.get("comment", ""))

    # ------------------------------------------------------- simulation --
    def process_market(self) -> None:
        """Mark positions to market and trigger SL / TP / pending orders."""
        with self._lock:
            symbols = {p["symbol"] for p in self._positions.values()} | {o["symbol"] for o in self._orders.values()}
            if not symbols:
                return
            ticks = {symbol: self.get_tick(symbol) for symbol in symbols}
            changed = False
            for ticket, order in list(self._orders.items()):
                tick = ticks.get(order["symbol"])
                if tick is None:
                    continue
                fill = self._order_fill_price(order, tick)
                if fill is None:
                    continue
                margin = self._margin(order["symbol"], float(order["volume"]), fill)
                equity = self._balance + sum(float(p.get("profit", 0.0)) for p in self._positions.values())
                used = sum(float(p.get("margin", 0.0)) for p in self._positions.values())
                del self._orders[ticket]
                changed = True
                if margin > equity - used:
                    log.warning("Paper order %s cancelled at trigger: insufficient margin", ticket)
                    continue
                self._open_position(order["symbol"], order["direction"], float(order["volume"]), fill,
                                    order.get("sl"), order.get("tp"), order.get("comment", ""),
                                    int(order["magic"]), ticket=ticket)
                log.info("Paper %s %s order %s filled @ %s", order["direction"], order["kind"], ticket, fill)
            for ticket, position in list(self._positions.items()):
                tick = ticks.get(position["symbol"])
                if tick is None:
                    continue
                buy = position["direction"] == "BUY"
                price = tick.bid if buy else tick.ask
                profit = self.calc_profit(position["symbol"], position["direction"],
                                          float(position["volume"]), float(position["price_open"]), price)
                position["price_current"] = price
                if profit is not None:
                    position["profit"] = profit
                sl, tp = position.get("sl"), position.get("tp")
                spread = tick.spread
                if sl and ((buy and tick.bid <= sl) or (not buy and tick.ask >= sl)):
                    near = abs(price - sl) <= max(spread, 1e-12)
                    self._close(ticket, sl if near else price, "SL")
                    changed = True
                elif tp and ((buy and tick.bid >= tp) or (not buy and tick.ask <= tp)):
                    self._close(ticket, tp, "TP")
                    changed = True
            if changed:
                self._save()

    @staticmethod
    def _order_fill_price(order: dict[str, Any], tick: Tick) -> float | None:
        price = float(order["price"])
        direction, kind = order["direction"], order["kind"]
        if direction == "BUY" and kind == "LIMIT" and tick.ask <= price:
            return min(price, tick.ask)
        if direction == "SELL" and kind == "LIMIT" and tick.bid >= price:
            return max(price, tick.bid)
        if direction == "BUY" and kind == "STOP" and tick.ask >= price:
            return max(price, tick.ask)
        if direction == "SELL" and kind == "STOP" and tick.bid <= price:
            return min(price, tick.bid)
        return None

    def _open_position(self, symbol: str, direction: str, volume: float, price: float,
                       sl: float | None, tp: float | None, comment: str, magic: int,
                       ticket: int | None = None) -> dict[str, Any]:
        ticket = ticket or self._new_ticket()
        commission = self.cfg.commission_per_lot * volume
        self._balance -= commission
        position = {"ticket": ticket, "symbol": symbol, "direction": direction, "volume": volume,
                    "initial_volume": volume, "price_open": price, "sl": sl, "tp": tp,
                    "price_current": price, "profit": 0.0, "commission": commission,
                    "realized": 0.0, "time": datetime.now(UTC).isoformat(), "magic": magic,
                    "comment": comment, "margin": self._margin(symbol, volume, price)}
        self._positions[ticket] = position
        return position

    def _close(self, ticket: int, price: float, reason: str, volume: float | None = None) -> OrderResult:
        position = self._positions.get(ticket)
        if position is None:
            return OrderResult(False, -1, f"position {ticket} not found")
        spec = self.get_symbol_spec(position["symbol"])
        lots = float(position["volume"]) if volume is None else min(float(volume), float(position["volume"]))
        if spec is not None:
            lots = spec.normalize_volume(lots) if volume is not None else lots
        if lots <= 0:
            return OrderResult(False, -1, "nothing to close")
        profit = self.calc_profit(position["symbol"], position["direction"], lots,
                                  float(position["price_open"]), price) or 0.0
        self._balance += profit
        position["realized"] = float(position.get("realized", 0.0)) + profit
        remaining = round(float(position["volume"]) - lots, 8)
        if remaining <= 1e-9:
            del self._positions[ticket]
            self._history[ticket] = {
                "ticket": ticket, "symbol": position["symbol"], "direction": position["direction"],
                "volume": float(position.get("initial_volume", lots)),
                "price_open": float(position["price_open"]), "price_close": float(price),
                "close_time": datetime.now(UTC).isoformat(),
                "profit": round(position["realized"] - float(position.get("commission", 0.0)), 2),
                "reason": reason}
        else:
            position["volume"] = remaining
            position["margin"] = self._margin(position["symbol"], remaining, float(position["price_open"]))
        log.info("Paper close %s %s %.2f @ %s (%s) P&L %.2f", position["symbol"], ticket, lots,
                 price, reason, profit)
        return OrderResult(True, 10009, f"closed {lots} @ {price}", ticket, ticket, price, lots)

    # ------------------------------------------------------------ trading --
    def place_market_order(self, symbol: str, direction: str, volume: float,
                           sl: float | None = None, tp: float | None = None, comment: str = "",
                           max_spread_points: float | None = None) -> OrderResult:
        with self._lock:
            key = canonical_symbol(symbol)
            spec, tick = self.get_symbol_spec(key), self.get_tick(key)
            if spec is None or tick is None:
                return OrderResult(False, -1, f"{key}: no market data ({self.last_error})")
            if not spec.trade_allowed:
                return OrderResult(False, -1, f"{key} is not tradeable in paper mode")
            spread_pts = tick.spread_points(spec.point)
            if max_spread_points is not None and spread_pts > max_spread_points:
                return OrderResult(False, -1, f"spread {spread_pts:.0f} > max {max_spread_points:.0f} pts")
            lots = spec.normalize_volume(volume)
            if lots < spec.volume_min:
                return OrderResult(False, -1, f"volume {volume} below minimum {spec.volume_min}")
            sl_n = spec.normalize_price(sl) if sl else None
            tp_n = spec.normalize_price(tp) if tp else None
            problem = self.validate_stops(direction, sl_n, tp_n, tick.bid, tick.ask, spec)
            if problem:
                return OrderResult(False, -1, problem)
            price = tick.ask if direction == "BUY" else tick.bid
            account = self.get_account()
            margin = self._margin(key, lots, price)
            if account is not None and margin > account.free_margin:
                return OrderResult(False, 10019, f"insufficient margin ({margin:.2f} > {account.free_margin:.2f})")
            position = self._open_position(key, direction, lots, price, sl_n, tp_n, comment[:31],
                                           self.settings.mt5.magic)
            self._save()
            log.info("Paper market %s %s %.2f @ %s (SL %s TP %s)", direction, key, lots, price, sl_n, tp_n)
            return OrderResult(True, 10009, "filled", position["ticket"], position["ticket"], price, lots)

    def place_pending_order(self, symbol: str, direction: str, kind: str, price: float,
                            volume: float, sl: float | None = None, tp: float | None = None,
                            comment: str = "") -> OrderResult:
        with self._lock:
            key = canonical_symbol(symbol)
            spec, tick = self.get_symbol_spec(key), self.get_tick(key)
            if spec is None or tick is None:
                return OrderResult(False, -1, f"{key}: no market data ({self.last_error})")
            kind = kind.upper()
            price_n = spec.normalize_price(price)
            valid = {("BUY", "LIMIT"): price_n < tick.ask, ("SELL", "LIMIT"): price_n > tick.bid,
                     ("BUY", "STOP"): price_n > tick.ask, ("SELL", "STOP"): price_n < tick.bid}.get((direction, kind))
            if not valid:
                return OrderResult(False, -1, f"{kind} price {price_n} invalid vs {tick.bid}/{tick.ask}")
            lots = spec.normalize_volume(volume)
            if lots < spec.volume_min:
                return OrderResult(False, -1, f"volume {volume} below minimum {spec.volume_min}")
            sl_n = spec.normalize_price(sl) if sl else None
            tp_n = spec.normalize_price(tp) if tp else None
            sign = 1 if direction == "BUY" else -1
            if (sl_n and (sl_n - price_n) * sign >= 0) or (tp_n and (tp_n - price_n) * sign <= 0):
                return OrderResult(False, -1, "SL/TP on the wrong side of the order price")
            ticket = self._new_ticket()
            self._orders[ticket] = {"ticket": ticket, "symbol": key, "direction": direction,
                                    "kind": kind, "volume": lots, "price": price_n, "sl": sl_n,
                                    "tp": tp_n, "time": datetime.now(UTC).isoformat(),
                                    "magic": self.settings.mt5.magic, "comment": comment[:31]}
            self._save()
            log.info("Paper pending %s %s %s %.2f @ %s", direction, kind, key, lots, price_n)
            return OrderResult(True, 10008, "placed", ticket, None, price_n, lots)

    def modify_position(self, ticket: int, sl: float | None = None,
                        tp: float | None = None) -> OrderResult:
        with self._lock:
            position = self._positions.get(int(ticket))
            if position is None:
                return OrderResult(False, -1, f"position {ticket} not found")
            spec, tick = self.get_symbol_spec(position["symbol"]), self.get_tick(position["symbol"])
            if spec is None or tick is None:
                return OrderResult(False, -1, "no market data")
            new_sl = spec.normalize_price(sl) if sl is not None else position.get("sl")
            new_tp = spec.normalize_price(tp) if tp is not None else position.get("tp")
            problem = self.validate_stops(position["direction"], new_sl, new_tp, tick.bid, tick.ask, spec)
            if problem:
                return OrderResult(False, -1, problem)
            position["sl"], position["tp"] = new_sl, new_tp
            self._save()
            return OrderResult(True, 10009, "modified", None, int(ticket))

    def close_position(self, ticket: int, volume: float | None = None,
                       comment: str = "") -> OrderResult:
        with self._lock:
            position = self._positions.get(int(ticket))
            if position is None:
                return OrderResult(False, -1, f"position {ticket} not found")
            tick = self.get_tick(position["symbol"])
            if tick is None:
                return OrderResult(False, -1, f"no market data ({self.last_error})")
            price = tick.bid if position["direction"] == "BUY" else tick.ask
            result = self._close(int(ticket), price, "EXPERT", volume)
            self._save()
            return result

    def cancel_order(self, ticket: int) -> OrderResult:
        with self._lock:
            if self._orders.pop(int(ticket), None) is None:
                return OrderResult(False, -1, f"order {ticket} not found")
            self._save()
            return OrderResult(True, 10009, "cancelled", int(ticket))

    def get_closed_position_summary(self, ticket: int) -> ClosedPositionSummary | None:
        with self._lock:
            record = self._history.get(int(ticket))
        if record is None:
            return None
        return ClosedPositionSummary(
            ticket=int(ticket), symbol=record["symbol"], direction=record["direction"],
            volume=float(record["volume"]), price_open=float(record["price_open"]),
            price_close=float(record["price_close"]),
            close_time_utc=datetime.fromisoformat(record["close_time"]),
            profit=float(record["profit"]), reason=record.get("reason", "CLOSED"))
