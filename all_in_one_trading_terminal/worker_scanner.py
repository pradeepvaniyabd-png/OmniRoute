"""
worker_scanner.py — Market scanning, signal gating and automated execution.

Mixed into ``background_worker.TradingWorker``; relies on the state created in its
``__init__`` (settings, db, broker, telegram, news, locks and caches).
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta
from typing import Any

import pandas as pd

from config import (
    pip_size_for,
    symbol_value,
)
from database import parse_iso
from mt5_execution_engine import (
    AccountInfo,
    BrokerAdapter,
    BrokerError,
    ManagedTradeState,
    SymbolSpec,
    Tick,
)
from quant_strategy_engine import (
    TradeSignal,
    calculate_position_size,
    closed_bars,
    prepare_ohlcv,
)
from telegram_broadcaster import (
    format_status_alert,
)

from worker_common import FINAL_SIGNAL_STATUSES, UTC, log, utc_now  # noqa: F401


class ScannerMixin:
    # ------------------------------------------------------------- scanner --
    def _scan_cycle(self) -> None:
        broker = self.broker
        if broker is None or not self._get_state("broker_connected"):
            return
        now = utc_now()
        for canonical in self.settings.symbols:
            if self._stop.is_set():
                return
            try:
                self._scan_symbol(broker, canonical, now)
            except BrokerError as exc:
                self._log_throttled(f"scan-{canonical}", logging.WARNING, "%s scan skipped: %s",
                                    canonical, exc)
            except Exception:  # noqa: BLE001
                log.exception("Scan failed for %s", canonical)
        self._set_state(last_scan_at=utc_now().isoformat(timespec="seconds"))

    def _scan_symbol(self, broker: BrokerAdapter, canonical: str, now: datetime) -> None:
        symbol = self._broker_symbol(canonical)
        if not symbol:
            self._log_throttled(f"resolve-{canonical}", logging.WARNING,
                                "%s is not available at the broker / data feed", canonical,
                                interval=600)
            return
        s = self.settings
        ltf = broker.get_rates(symbol, s.ltf, s.strategy.ltf_bars)
        if ltf.empty:
            self._log_throttled(f"rates-{canonical}", logging.WARNING, "No %s candles for %s (%s)",
                                s.ltf, canonical, broker.last_error)
            return
        frames: dict[str, pd.DataFrame] = {s.ltf: ltf}
        frames[s.mtf] = broker.get_rates(symbol, s.mtf, s.strategy.mtf_bars)
        frames[s.htf] = broker.get_rates(symbol, s.htf, s.strategy.htf_bars)
        if s.strategy.crt_timeframe not in frames:
            frames[s.strategy.crt_timeframe] = broker.get_rates(symbol, s.strategy.crt_timeframe, 60)
        if ("time_candle_breakout" in self.runtime.enabled_strategies
                and s.strategy.time_candle_timeframe not in frames):
            frames[s.strategy.time_candle_timeframe] = broker.get_rates(
                symbol, s.strategy.time_candle_timeframe, 200)
        with self._state_lock:
            for timeframe, frame in frames.items():
                self._frames[(canonical, timeframe)] = frame
        tick = broker.get_tick(symbol)
        spec = broker.get_symbol_spec(symbol)
        if tick is not None and spec is not None:
            self._store_quote(canonical, symbol, tick, spec)
        self._set_symbol_state(canonical, change_24h_pct=self._change_24h(ltf))
        closed = closed_bars(prepare_ohlcv(ltf), s.ltf, now)
        if closed.empty or self._last_analyzed.get(canonical) == closed.index[-1]:
            return
        dxy = self._dxy_frame(broker) if s.strategy.dxy_filter else None
        analysis = self.strategy.analyze(
            canonical, ltf, frames[s.mtf], frames[s.htf],
            crt_df=frames.get(s.strategy.crt_timeframe),
            time_candle_df=frames.get(s.strategy.time_candle_timeframe), dxy_df=dxy, now=now,
            bid=tick.bid if tick else None, ask=tick.ask if tick else None)
        with self._state_lock:
            self._analysis[canonical] = analysis
        self._last_analyzed[canonical] = closed.index[-1]
        summary = analysis.summary()
        self._set_symbol_state(canonical, analysis=summary,
                               last_analysis_at=now.isoformat(timespec="seconds"))
        for trade_signal in analysis.signals:
            self._handle_signal(trade_signal, symbol, spec, tick, now)

    def _store_quote(self, canonical: str, symbol: str, tick: Tick, spec: SymbolSpec) -> None:
        self._set_symbol_state(canonical, broker_symbol=symbol, bid=tick.bid, ask=tick.ask,
                               spread_points=round(tick.spread_points(spec.point), 1),
                               digits=spec.digits, tick_time=tick.time_utc.isoformat())

    def _refresh_quotes(self, min_interval: float = 2.0) -> None:
        """Keep market-watch quotes live between scans (cheap: ticks are cached by the broker)."""
        if self.broker is None or time.monotonic() - self._last_quote_refresh < min_interval:
            return
        self._last_quote_refresh = time.monotonic()
        for canonical in self.settings.symbols:
            symbol = self._broker_symbol(canonical)
            if not symbol:
                continue
            tick, spec = self.broker.get_tick(symbol), self.broker.get_symbol_spec(symbol)
            if tick is not None and spec is not None:
                self._store_quote(canonical, symbol, tick, spec)

    @staticmethod
    def _change_24h(frame: pd.DataFrame) -> float | None:
        """Percent change of the last close versus the close 24 hours earlier."""
        if frame is None or frame.empty:
            return None
        closes = frame["close"]
        prior = closes[closes.index <= closes.index[-1] - pd.Timedelta(hours=24)]
        if prior.empty or not float(prior.iloc[-1]):
            return None
        return round((float(closes.iloc[-1]) / float(prior.iloc[-1]) - 1.0) * 100.0, 3)

    def _dxy_frame(self, broker: BrokerAdapter) -> pd.DataFrame | None:
        stamp, frame = self._dxy_cache
        if time.monotonic() - stamp < 300 and stamp:
            return frame
        symbol = self._broker_symbol(self.settings.strategy.dxy_symbol)
        frame = broker.get_rates(symbol, self.settings.htf, self.settings.strategy.htf_bars) if symbol else None
        if frame is not None and frame.empty:
            frame = None
        if frame is None:
            self._log_throttled("dxy", logging.INFO, "DXY data unavailable (%s) — DXY filter skipped",
                                self.settings.strategy.dxy_symbol, interval=1800)
        self._dxy_cache = (time.monotonic(), frame)
        return frame

    # ------------------------------------------------------------- signals --
    def _handle_signal(self, sig: TradeSignal, symbol: str, spec: SymbolSpec | None,
                       tick: Tick | None, now: datetime) -> None:
        signal_id = sig.signal_id
        existing = self.db.get_signal(signal_id)
        if existing is not None and existing["status"] in FINAL_SIGNAL_STATUSES:
            return
        if existing is None:
            self.db.insert_signal(sig.to_record())
            log.info("Setup detected: %s %s %s [%s] entry %.5g SL %.5g score %.1f (%s)", sig.symbol,
                     sig.direction, sig.strategy, sig.order_type, sig.entry, sig.stop_loss,
                     sig.score, sig.grade)
            if str(sig.grade).upper() in ("A+", "A"):
                self._emit("signal", f"{sig.grade} {sig.direction} setup — {sig.symbol}",
                           f"{sig.strategy} · score {sig.score:.1f}", "info", sig.symbol)
        decision = self._gate_signal(sig, symbol, spec, tick, now)
        if decision is not None:
            status, reason = decision
            if self._signal_reasons.get(signal_id) != reason:
                self._signal_reasons[signal_id] = reason
                self.db.update_signal(signal_id, status, reason)
                log.info("Signal %s %s %s: %s", sig.symbol, sig.direction, status, reason)
            return
        assert spec is not None and tick is not None
        if self.runtime.execution_mode == "signal_only":
            self._broadcast_signal_only(sig, symbol, spec, tick)
            return
        lock = self.live_lock_reason()
        if lock:
            if self._signal_reasons.get(signal_id) != "live-lock":
                self._signal_reasons[signal_id] = "live-lock"
                self.db.update_signal(signal_id, "SKIPPED", "real account: automated trading locked (ALLOW_LIVE_TRADING=false)")
            return
        self._execute_signal(sig, symbol, spec, tick, now)

    def _gate_signal(self, sig: TradeSignal, symbol: str, spec: SymbolSpec | None,
                     tick: Tick | None, now: datetime) -> tuple[str, str] | None:
        risk, runtime = self.settings.risk, self.runtime
        if sig.setup not in runtime.enabled_strategies:
            return "REJECTED", "strategy disabled"
        if now > sig.valid_until:
            return "EXPIRED", "setup expired"
        if sig.score < self.settings.strategy.min_score_to_trade:
            return "REJECTED", f"score {sig.score:.1f} below {self.settings.strategy.min_score_to_trade:.1f}"
        if runtime.require_killzone and not (sig.factors.get("killzone") or {}).get("ok"):
            return "REJECTED", "outside killzone"
        if spec is None or tick is None:
            return "SKIPPED", "no market data"
        if not spec.trade_allowed:
            return "REJECTED", "symbol not tradeable"
        if not runtime.bot_enabled:
            return "SKIPPED", "bot paused"
        drawdown = self._get_state("drawdown") or {}
        if drawdown.get("halted"):
            return "SKIPPED", "daily loss circuit breaker active"
        if runtime.news_auto_pause:
            blackout = self.news.blackout_status(sig.symbol, now)
            if blackout.active:
                return "SKIPPED", f"news blackout: {blackout.describe()}"
        if runtime.execution_mode == "auto":
            magic = self.settings.mt5.magic
            with self._state_lock:
                positions = [p for p in self._positions_cache if p.magic == magic]
                orders = [o for o in self._orders_cache if o.magic == magic]
            # The broker cache refreshes once per protector cycle; the journal is written
            # synchronously on execution, so it also covers orders placed earlier in this scan.
            journal = self.db.get_active_trades(self.mode)
            on_symbol = max(
                sum(1 for p in positions if p.symbol == symbol) + sum(1 for o in orders if o.symbol == symbol),
                sum(1 for t in journal if t["broker_symbol"] == symbol))
            if on_symbol >= risk.max_positions_per_symbol:
                return "SKIPPED", "max positions for symbol reached"
            if max(len(positions) + len(orders), len(journal)) >= risk.max_open_positions:
                return "SKIPPED", "max open positions reached"
            opposite = any(p.symbol == symbol and p.direction != sig.direction for p in positions) or any(
                t["broker_symbol"] == symbol and t["direction"] != sig.direction for t in journal)
            if not risk.allow_hedging and opposite:
                return "SKIPPED", "opposite position open (hedging disabled)"
            if self.db.count_trades_since(self.dd_guard.day_start_utc(now), self.mode) >= risk.max_trades_per_day:
                return "SKIPPED", "daily trade limit reached"
            last = self.db.last_closed_trade(sig.symbol, self.mode)
            if last and (last.get("pnl") or 0) < 0 and risk.loss_cooldown_minutes > 0:
                closed_at = parse_iso(last.get("closed_at"))
                if closed_at and now - closed_at < timedelta(minutes=risk.loss_cooldown_minutes):
                    return "SKIPPED", "cool-down after a losing trade"
        max_spread = symbol_value(risk.max_spread_points, sig.symbol, risk.default_max_spread_points)
        spread = tick.spread_points(spec.point)
        if max_spread > 0 and spread > max_spread:
            return "SKIPPED", f"spread {spread:.0f} > {max_spread:.0f} pts"
        return None

    def _size(self, symbol: str, spec: SymbolSpec, direction: str, entry: float, stop: float,
              risk_percent: float, account: AccountInfo):
        assert self.broker is not None
        return calculate_position_size(
            account.equity, risk_percent, entry, stop, tick_size=spec.tick_size,
            tick_value=spec.tick_value, volume_min=spec.volume_min, volume_max=spec.volume_max,
            volume_step=spec.volume_step,
            loss_per_lot=self.broker.calc_loss_per_lot(symbol, direction, entry, stop),
            max_risk_percent=self.settings.risk.max_risk_percent,
            allow_min_lot=self.settings.risk.allow_min_lot_override)

    def _signal_payload(self, sig: TradeSignal, spec: SymbolSpec, *, entry: float, tp1: float,
                        tp2: float, order_type: str, status: str, lots: float | None = None,
                        risk_percent: float | None = None, risk_amount: float | None = None) -> dict[str, Any]:
        return {"signal_id": sig.signal_id, "symbol": sig.symbol, "direction": sig.direction,
                "strategy": sig.strategy, "timeframe": sig.timeframe, "entry": entry,
                "stop_loss": sig.stop_loss, "tp1": tp1, "tp2": tp2, "rr": self.settings.risk.tp2_rr,
                "tp1_rr": self.settings.risk.tp1_rr, "order_type": order_type, "lots": lots,
                "risk_percent": risk_percent, "risk_amount": risk_amount, "score": sig.score,
                "grade": sig.grade, "confluences": sig.confluences, "digits": spec.digits,
                "pip_size": pip_size_for(sig.symbol, spec.point, spec.digits),
                "created_at": utc_now(), "status": status}

    def _execute_signal(self, sig: TradeSignal, symbol: str, spec: SymbolSpec, tick: Tick,
                        now: datetime) -> None:
        broker = self.broker
        assert broker is not None
        account = self._account_cache or broker.get_account()
        if account is None:
            self.db.update_signal(sig.signal_id, "SKIPPED", "account unavailable")
            return
        risk = self.settings.risk
        sign = 1.0 if sig.direction == "BUY" else -1.0
        market = sig.order_type == "MARKET"
        entry = (tick.ask if sig.direction == "BUY" else tick.bid) if market else sig.entry
        distance = (entry - sig.stop_loss) * sign
        if distance <= 0:
            self.db.update_signal(sig.signal_id, "REJECTED", "price moved through the stop")
            return
        tp1 = spec.normalize_price(entry + sign * distance * risk.tp1_rr)
        tp2 = spec.normalize_price(entry + sign * distance * risk.tp2_rr)
        size = self._size(symbol, spec, sig.direction, entry, sig.stop_loss, self.runtime.risk_percent,
                          account)
        if not size.valid:
            self.db.update_signal(sig.signal_id, "REJECTED", f"position size: {size.reason}")
            log.warning("Signal %s %s rejected: %s", sig.symbol, sig.direction, size.reason)
            return
        comment = f"QT {sig.setup[:12]} {sig.grade}"
        max_spread = symbol_value(risk.max_spread_points, sig.symbol, risk.default_max_spread_points)
        if market:
            result = broker.place_market_order(symbol, sig.direction, size.lots, sl=sig.stop_loss,
                                               tp=tp2, comment=comment,
                                               max_spread_points=max_spread or None)
        else:
            result = broker.place_pending_order(symbol, sig.direction, "LIMIT", entry, size.lots,
                                                sl=sig.stop_loss, tp=tp2, comment=comment)
        if not result.success:
            failures = self._signal_failures.get(sig.signal_id, 0) + 1
            self._signal_failures[sig.signal_id] = failures
            status = "REJECTED" if failures >= 2 else "SKIPPED"
            self.db.update_signal(sig.signal_id, status, f"order failed: {result.message}")
            log.error("Order for %s %s failed (%s/2): %s", sig.symbol, sig.direction, failures,
                      result.message)
            self.telegram.alert_admin(format_status_alert(
                f"Order failed — {sig.symbol} {sig.direction}", result.message, "⚠️"),
                dedupe_key=f"orderfail:{sig.signal_id}:{failures}")
            return
        fill_price = float(result.price or entry)
        trade_id = self.db.insert_trade(
            signal_id=sig.signal_id, mode=broker.mode, symbol=sig.symbol, broker_symbol=symbol,
            direction=sig.direction, order_type=sig.order_type, strategy=sig.strategy,
            setup=sig.setup, timeframe=sig.timeframe, status="OPEN" if market else "PENDING",
            order_ticket=result.order_ticket,
            position_ticket=result.position_ticket if market else None,
            magic=self.settings.mt5.magic, volume=size.lots, volume_open=size.lots,
            entry_price=entry, fill_price=fill_price if market else None,
            sl_initial=sig.stop_loss, sl_current=sig.stop_loss, tp1=tp1, tp2=tp2,
            risk_amount=round(size.actual_risk, 2), risk_percent=round(size.actual_risk_percent, 3),
            rr_planned=risk.tp2_rr, score=sig.score, grade=sig.grade,
            confluences=sig.confluences, valid_until=None if market else sig.valid_until,
            opened_at=now if market else None)
        if market and result.position_ticket:
            self._register_managed(result.position_ticket, symbol, sig.direction, fill_price,
                                   sig.stop_loss, tp1, tp2, trade_id)
        self.db.update_signal(sig.signal_id, "EXECUTED",
                              f"{'OPEN' if market else 'PENDING'} #{result.order_ticket}")
        log.info("EXECUTED %s %s %s %.2f lots @ %.5g (SL %.5g TP1 %.5g TP2 %.5g) risk %.2f%%",
                 sig.order_type, sig.direction, sig.symbol, size.lots, fill_price, sig.stop_loss,
                 tp1, tp2, size.actual_risk_percent)
        self._emit("trade", f"{'Executed' if market else 'Order placed'} {sig.direction} {sig.symbol}",
                   f"{'MARKET' if market else 'LIMIT'} {size.lots:g} lots @ {fill_price:.{spec.digits}f} · "
                   f"risk {size.actual_risk_percent:.2f}%", "success" if market else "info", sig.symbol)
        if self.settings.telegram.broadcast_executed:
            payload = self._signal_payload(sig, spec, entry=fill_price if market else entry, tp1=tp1,
                                           tp2=tp2, order_type="MARKET" if market else "LIMIT",
                                           status="EXECUTED",
                                           lots=size.lots, risk_percent=size.actual_risk_percent,
                                           risk_amount=size.actual_risk)
            self.telegram.broadcast_trade_signal(
                payload, dedupe_key=f"signal:{sig.signal_id}",
                on_sent=lambda res, tid=trade_id: self.db.update_trade(tid, telegram_message_id=res.message_id))

    def _broadcast_signal_only(self, sig: TradeSignal, symbol: str, spec: SymbolSpec, tick: Tick) -> None:
        if sig.score < self.settings.strategy.a_plus_score or not self.settings.telegram.broadcast_a_plus:
            self.db.update_signal(sig.signal_id, "REJECTED", "signal-only mode: below A+ threshold")
            return
        account = self._account_cache
        lots = risk_amount = risk_pct = None
        if account is not None:
            size = self._size(symbol, spec, sig.direction, sig.entry, sig.stop_loss,
                              self.runtime.risk_percent, account)
            if size.valid:
                lots, risk_amount, risk_pct = size.lots, size.actual_risk, size.actual_risk_percent
        payload = self._signal_payload(sig, spec, entry=sig.entry, tp1=sig.tp1, tp2=sig.tp2,
                                       order_type=sig.order_type, status="SIGNAL", lots=lots,
                                       risk_percent=risk_pct, risk_amount=risk_amount)
        sent = self.telegram.broadcast_trade_signal(payload, dedupe_key=f"signal:{sig.signal_id}")
        self.db.update_signal(sig.signal_id, "BROADCAST",
                              "A+ setup broadcast" if sent else "A+ setup (Telegram not configured)")
        log.info("A+ setup %s %s %s (signal-only mode)", sig.symbol, sig.direction,
                 "broadcast" if sent else "logged")

    def _register_managed(self, ticket: int, symbol: str, direction: str, entry: float,
                          initial_sl: float | None, tp1: float | None, tp2: float | None,
                          trade_id: int | None) -> None:
        with self._state_lock:
            self._managed[ticket] = ManagedTradeState(ticket, symbol, direction, entry, initial_sl,
                                                      tp1, tp2, trade_id)
            if self._known_positions is not None:
                self._known_positions.add(ticket)
