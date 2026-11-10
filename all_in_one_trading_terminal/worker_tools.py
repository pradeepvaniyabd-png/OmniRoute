"""
worker_tools.py — Data for the web terminal's tools: specs, sparklines, correlation, volatility, paper reset.

Mixed into ``background_worker.TradingWorker``; relies on the state created in its
``__init__`` (settings, db, broker, telegram, news, locks and caches).
"""

from __future__ import annotations

import copy
import logging
import time
from typing import Any, Callable

import pandas as pd

from analytics import correlation_matrix, volatility_row
from config import (
    pip_size_for,
)
from mt5_execution_engine import (
    BrokerError,
)
from quant_strategy_engine import (
    prepare_ohlcv,
)

from worker_common import FINAL_SIGNAL_STATUSES, UTC, log, utc_now  # noqa: F401


class WebToolsMixin:
    # --------------------------------------------------------- web tools --
    def _cached_tool(self, key: tuple[Any, ...], ttl: float, build: Callable[[], Any]) -> Any:
        cached = self._tool_cache.get(key)
        if cached is not None and time.monotonic() - cached[0] < ttl:
            return cached[1]
        value = build()
        self._tool_cache[key] = (time.monotonic(), value)
        return value

    def _frame_for(self, canonical: str, timeframe: str, count: int) -> pd.DataFrame | None:
        """Scanner frame when it is long enough, else a (cached) broker fetch; never raises."""
        with self._state_lock:
            frame = self._frames.get((canonical, timeframe))
        if frame is not None and len(frame) >= count:
            return frame
        cached = self._chart_cache.get((canonical, timeframe))
        if cached is not None and time.monotonic() - cached[0] < 60.0 and len(cached[1]) >= count:
            return cached[1]
        broker = self.broker
        if broker is None or not self._get_state("broker_connected"):
            return frame
        try:
            symbol = self._broker_symbol(canonical)
            fetched = broker.get_rates(symbol, timeframe, count) if symbol else None
        except BrokerError as exc:
            self._log_throttled(f"frame-{canonical}-{timeframe}", logging.WARNING,
                                "%s %s candles unavailable: %s", canonical, timeframe, exc)
            return frame
        if fetched is None or fetched.empty:
            return frame
        self._chart_cache[(canonical, timeframe)] = (time.monotonic(), fetched)
        return fetched

    def symbol_specs(self) -> dict[str, Any]:
        """Contract specs + live quotes for the calculators (pip value, margin, lot size)."""
        broker = self.broker
        with self._state_lock:
            account = self._account_cache
            quotes = copy.deepcopy(self._state.get("symbols", {}))
        currency = account.currency if account else self.settings.paper.account_currency
        leverage = int(account.leverage) if account and account.leverage else None
        rows: list[dict[str, Any]] = []
        for canonical in self.settings.symbols:
            row: dict[str, Any] = {"symbol": canonical, "available": False}
            try:
                symbol = self._broker_symbol(canonical) if broker is not None else None
                spec = broker.get_symbol_spec(symbol) if broker is not None and symbol else None
            except BrokerError:
                symbol, spec = None, None
            if spec is not None:
                quote = quotes.get(canonical, {})
                bid, ask = quote.get("bid"), quote.get("ask")
                mid = (bid + ask) / 2.0 if bid and ask else None
                pip = pip_size_for(canonical, spec.point, spec.digits)
                per_unit = spec.tick_value / spec.tick_size if spec.tick_size > 0 else None
                notional = mid * per_unit if mid and per_unit else None
                row.update({"available": True, "broker_symbol": symbol, "digits": spec.digits,
                            "point": spec.point, "tick_size": spec.tick_size,
                            "tick_value": spec.tick_value, "contract_size": spec.contract_size,
                            "volume_min": spec.volume_min, "volume_max": spec.volume_max,
                            "volume_step": spec.volume_step, "pip": pip,
                            "pip_value": per_unit * pip if per_unit else None,
                            "value_per_unit": per_unit, "bid": bid, "ask": ask,
                            "notional_per_lot": notional,
                            "margin_per_lot": notional / leverage if notional and leverage else None,
                            "currency_base": spec.currency_base,
                            "currency_profit": spec.currency_profit,
                            "description": spec.description})
            rows.append(row)
        return {"account_currency": currency, "leverage": leverage,
                "balance": account.balance if account else None,
                "equity": account.equity if account else None, "symbols": rows}

    def sparklines(self, points: int = 96, timeframe: str | None = None) -> dict[str, list[float]]:
        """Recent closes per symbol for watchlist mini-charts (scanner cache only — no I/O)."""
        timeframe = timeframe or self.settings.mtf
        with self._state_lock:
            frames = {c: self._frames.get((c, timeframe)) for c in self.settings.symbols}
        result: dict[str, list[float]] = {}
        for canonical, frame in frames.items():
            if frame is None or frame.empty or "close" not in frame:
                result[canonical] = []
                continue
            closes = frame["close"].astype(float).tail(max(2, int(points)))
            result[canonical] = [round(float(value), 6) for value in closes]
        return result

    def correlation(self, timeframe: str | None = None, bars: int = 200) -> dict[str, Any]:
        timeframe = (timeframe or self.settings.htf).upper()
        bars = max(20, min(int(bars), 1000))

        def build() -> dict[str, Any]:
            closes = {}
            for canonical in self.settings.symbols:
                frame = self._frame_for(canonical, timeframe, bars + 5)
                if frame is not None and not frame.empty and "close" in frame:
                    closes[canonical] = prepare_ohlcv(frame)["close"]
            result = correlation_matrix(closes, bars)
            result["timeframe"] = timeframe
            return result

        return self._cached_tool(("correlation", timeframe, bars), 120.0, build)

    def volatility(self) -> list[dict[str, Any]]:
        """ADR (14 days of H1 bars), today's range used and the strategy-timeframe ATR."""

        def build() -> list[dict[str, Any]]:
            rows = []
            broker = self.broker
            for canonical in self.settings.symbols:
                spec = None
                try:
                    symbol = self._broker_symbol(canonical) if broker is not None else None
                    spec = broker.get_symbol_spec(symbol) if broker is not None and symbol else None
                except BrokerError:
                    spec = None
                pip = pip_size_for(canonical, spec.point if spec else None, spec.digits if spec else None)
                frame = self._frame_for(canonical, "H1", 24 * 16)
                analysis = self.get_analysis(canonical)
                features = getattr(analysis, "features", None)
                atr = float(features.atr_now) if features is not None and features.atr_now else None
                h1 = prepare_ohlcv(frame) if frame is not None else None
                row = volatility_row(canonical, h1, pip, atr)
                row["digits"] = spec.digits if spec else None
                rows.append(row)
            return rows

        return self._cached_tool(("volatility",), 120.0, build)

    def reset_paper_account(self, balance: float | None = None,
                            clear_history: bool = False) -> dict[str, Any]:
        """Paper mode only: flatten the simulated account and restart from a clean balance."""
        broker = self.broker
        if broker is None or broker.mode != "PAPER" or not hasattr(broker, "reset_account"):
            return {"ok": False, "error": "account reset is only available in paper mode"}
        if balance is not None and float(balance) <= 0:
            return {"ok": False, "error": "balance must be positive"}
        now = utc_now()
        broker.reset_account(balance)
        with self._state_lock:
            self._managed.clear()
            self._closing_retries.clear()
            self._known_positions = set()
            self._positions_cache, self._orders_cache = [], []
        purged = {"trades": 0, "equity_points": 0}
        if clear_history:
            purged = self.db.purge_mode_history(broker.mode)
        else:
            for trade in self.db.get_active_trades(broker.mode):
                self.db.update_trade(trade["id"], status="CANCELLED", close_reason="RESET",
                                     closed_at=now, volume_open=0.0, notes="paper account reset")
        account = broker.get_account()
        if account is not None:
            self.dd_guard.rebase(account, now)
            with self._state_lock:
                self._account_cache = account
            self._set_state(account=account.to_dict(), positions=[], orders=[])
        new_balance = account.balance if account else float(balance or 0.0)
        log.warning("Paper account reset to %.2f (history %s)", new_balance,
                    "cleared" if clear_history else "kept")
        self._emit("bot", "Paper account reset", f"new balance {new_balance:,.2f}", "warning")
        return {"ok": True, "balance": new_balance, **purged}
