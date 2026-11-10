"""
worker_controls.py — Operator controls: bot state, settings, manual trading and Telegram actions.

Mixed into ``background_worker.TradingWorker``; relies on the state created in its
``__init__`` (settings, db, broker, telegram, news, locks and caches).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any


from config import (
    IST,
    STRATEGY_CODES,
    pip_size_for,
)
from mt5_execution_engine import (
    BrokerError,
)
from quant_strategy_engine import (
    closed_bars,
    compute_atr,
    prepare_ohlcv,
)
from telegram_broadcaster import (
    SendResult,
    format_news_digest,
    format_status_alert,
    format_trade_signal,
)

from worker_common import FINAL_SIGNAL_STATUSES, UTC, log, utc_now  # noqa: F401


class ControlsMixin:
    # ------------------------------------------------------ dashboard API --
    def start_bot(self, source: str = "dashboard") -> str:
        lock = self.live_lock_reason()
        if lock:
            log.warning("Start refused (%s): %s", source, lock)
            self._emit("risk", "Live trading locked", lock, "danger")
            self._update_bot_status()
            return "LIVE LOCKED"
        self.runtime.bot_enabled = True
        self._update_bot_status()
        log.info("Bot STARTED (%s) — %s, risk %.2f%%", source, self.runtime.execution_mode,
                 self.runtime.risk_percent)
        self._emit("bot", "Bot started",
                   f"{self.runtime.execution_mode} · risk {self.runtime.risk_percent:.2f}%", "success")
        self.telegram.alert_admin(format_status_alert(
            "Bot started", f"Execution: {self.runtime.execution_mode} | Risk {self.runtime.risk_percent:.2f}%",
            "▶️"))
        return self._get_state("bot_status")

    def pause_bot(self, source: str = "dashboard") -> str:
        self.runtime.bot_enabled = False
        self._update_bot_status()
        log.info("Bot PAUSED (%s) — open positions stay protected", source)
        self._emit("bot", "Bot paused", "no new entries — open positions stay protected", "warning")
        self.telegram.alert_admin(format_status_alert(
            "Bot paused", "No new entries. Open positions remain managed.", "⏸️"))
        return self._get_state("bot_status")

    def panic_close_all(self, source: str = "dashboard") -> dict[str, Any]:
        self.runtime.bot_enabled = False
        broker = self.broker
        if broker is None:
            return {"ok": False, "closed": 0, "cancelled": 0, "failed": 0,
                    "errors": [self.broker_error or "broker unavailable"]}
        closed = cancelled = failed = 0
        errors: list[str] = []
        try:
            for _, result in broker.cancel_all_orders():
                cancelled += int(result.success)
            for position in broker.get_positions():
                self._close_reasons[position.ticket] = "PANIC"
                result = broker.close_position(position.ticket, comment="PANIC CLOSE")
                if result.success:
                    closed += 1
                else:
                    failed += 1
                    errors.append(f"{position.symbol} #{position.ticket}: {result.message}")
        except BrokerError as exc:
            errors.append(str(exc))
        log.critical("PANIC CLOSE by %s: closed %s, cancelled %s, failed %s", source, closed,
                     cancelled, failed)
        self._emit("risk", "Panic close executed",
                   f"closed {closed} · cancelled {cancelled} · failed {failed}", "danger")
        self.telegram.emergency("PANIC CLOSE EXECUTED",
                                [f"Closed {closed} position(s), cancelled {cancelled} order(s)",
                                 f"Failures: {failed}", "Bot paused."], also_channel=False)
        self._update_bot_status()
        return {"ok": failed == 0 and not errors, "closed": closed, "cancelled": cancelled,
                "failed": failed, "errors": errors}

    def set_risk_percent(self, value: float) -> float:
        self.runtime.risk_percent = round(min(max(float(value), 0.01),
                                              self.settings.risk.max_risk_percent), 2)
        self.runtime.save(self.db)
        log.info("Risk per trade set to %.2f%%", self.runtime.risk_percent)
        return self.runtime.risk_percent

    def set_execution_mode(self, mode: str) -> None:
        if mode not in ("auto", "signal_only"):
            raise ValueError("mode must be 'auto' or 'signal_only'")
        self.runtime.execution_mode = mode
        self.runtime.save(self.db)
        self._update_bot_status()
        log.info("Execution mode set to %s", mode)

    def set_news_auto_pause(self, enabled: bool) -> None:
        self.runtime.news_auto_pause = bool(enabled)
        self.runtime.save(self.db)
        self._update_bot_status()
        log.info("News auto-pause %s", "ENABLED" if enabled else "DISABLED")

    def set_require_killzone(self, enabled: bool) -> None:
        self.runtime.require_killzone = bool(enabled)
        self.runtime.save(self.db)
        log.info("Killzone requirement %s", "ON" if enabled else "OFF")

    def set_enabled_strategies(self, strategies: list[str]) -> None:
        chosen = [s for s in strategies if s in STRATEGY_CODES]
        if not chosen:
            raise ValueError("enable at least one strategy")
        self.runtime.enabled_strategies = chosen
        self.runtime.save(self.db)
        self.strategy = self._build_strategy()
        self._last_analyzed.clear()
        log.info("Enabled strategies: %s", ", ".join(chosen))

    def _atr_for(self, canonical: str, symbol: str) -> float | None:
        with self._state_lock:
            analysis = self._analysis.get(canonical)
        if analysis is not None and analysis.atr > 0:
            return analysis.atr
        if self.broker is None:
            return None
        frame = closed_bars(prepare_ohlcv(self.broker.get_rates(symbol, self.settings.ltf, 100)),
                            self.settings.ltf, utc_now())
        values = compute_atr(frame, self.settings.strategy.atr_period)
        return float(values[-1]) if len(values) else None

    def preview_manual_trade(self, canonical: str, direction: str, risk_percent: float,
                             sl_mode: str, sl_value: float, tp1_rr: float | None = None,
                             tp2_rr: float | None = None, order_kind: str = "MARKET",
                             entry_price: float | None = None) -> dict[str, Any]:
        broker = self.broker
        if broker is None:
            return {"ok": False, "error": self.broker_error or "broker unavailable"}
        symbol = self._broker_symbol(canonical)
        if not symbol:
            return {"ok": False, "error": f"{canonical} not available"}
        tick, spec = broker.get_tick(symbol), broker.get_symbol_spec(symbol)
        account = self._account_cache or broker.get_account()
        if tick is None or spec is None or account is None:
            return {"ok": False, "error": "market data / account unavailable"}
        direction = str(direction).upper()
        if direction not in ("BUY", "SELL"):
            return {"ok": False, "error": "direction must be BUY or SELL"}
        order_kind = str(order_kind or "MARKET").upper()
        if order_kind not in ("MARKET", "LIMIT", "STOP"):
            return {"ok": False, "error": "order type must be MARKET, LIMIT or STOP"}
        sign = 1.0 if direction == "BUY" else -1.0
        market = tick.ask if direction == "BUY" else tick.bid
        if order_kind == "MARKET":
            entry = market
        else:
            if not entry_price or float(entry_price) <= 0:
                return {"ok": False, "error": f"enter a {order_kind.lower()} price", "digits": spec.digits,
                        "market_price": market}
            entry = spec.normalize_price(float(entry_price))
            valid = {("BUY", "LIMIT"): entry < tick.ask, ("SELL", "LIMIT"): entry > tick.bid,
                     ("BUY", "STOP"): entry > tick.ask, ("SELL", "STOP"): entry < tick.bid}[(direction, order_kind)]
            if not valid:
                side = "below" if (direction, order_kind) in (("BUY", "LIMIT"), ("SELL", "STOP")) else "above"
                return {"ok": False, "error": f"{direction} {order_kind} price must be {side} the market "
                                              f"price {market:.{spec.digits}f}",
                        "digits": spec.digits, "market_price": market, "entry": entry}
        pip = pip_size_for(canonical, spec.point, spec.digits)
        atr = self._atr_for(canonical, symbol)
        if sl_mode == "atr":
            if not atr:
                return {"ok": False, "error": "ATR unavailable yet"}
            distance = atr * float(sl_value)
        elif sl_mode == "pips":
            distance = float(sl_value) * pip
        elif sl_mode == "structure":
            with self._state_lock:
                analysis = self._analysis.get(canonical)
            level = (self.strategy.structure_stop(analysis.features, direction, entry)
                     if analysis is not None and analysis.features is not None else None)
            if level is None:
                return {"ok": False, "error": "no confirmed swing level beyond price yet"}
            distance = (entry - level) * sign
        else:
            return {"ok": False, "error": f"unknown SL mode {sl_mode}"}
        if distance <= 0:
            return {"ok": False, "error": "stop distance must be positive"}
        tp1_rr = float(tp1_rr or self.settings.risk.tp1_rr)
        tp2_rr = float(tp2_rr or self.settings.risk.tp2_rr)
        stop = spec.normalize_price(entry - sign * distance)
        tp1 = spec.normalize_price(entry + sign * distance * tp1_rr)
        tp2 = spec.normalize_price(entry + sign * distance * tp2_rr)
        size = self._size(symbol, spec, direction, entry, stop, float(risk_percent), account)
        blackout = self.news.blackout_status(canonical)
        return {"ok": size.valid, "error": None if size.valid else size.reason, "symbol": canonical,
                "broker_symbol": symbol, "direction": direction, "entry": entry, "sl": stop,
                "tp1": tp1, "tp2": tp2, "tp1_rr": tp1_rr, "tp2_rr": tp2_rr, "lots": size.lots,
                "risk_amount": round(size.actual_risk, 2), "risk_percent": round(size.actual_risk_percent, 3),
                "spread_points": round(tick.spread_points(spec.point), 1), "digits": spec.digits,
                "sl_pips": round(distance / pip, 1) if pip else None, "atr": atr,
                "news_lock": blackout.active, "news_label": blackout.describe(),
                "order_kind": order_kind, "market_price": market}

    def manual_trade(self, canonical: str, direction: str, risk_percent: float, sl_mode: str,
                     sl_value: float, tp1_rr: float | None = None, tp2_rr: float | None = None,
                     override_news: bool = False, order_kind: str = "MARKET",
                     entry_price: float | None = None) -> dict[str, Any]:
        preview = self.preview_manual_trade(canonical, direction, risk_percent, sl_mode, sl_value,
                                            tp1_rr, tp2_rr, order_kind, entry_price)
        if not preview.get("ok"):
            return preview
        if (self._get_state("drawdown") or {}).get("halted"):
            return {"ok": False, "error": "Daily loss circuit breaker active — trading blocked until "
                                          "the next trading day"}
        if preview["news_lock"] and not override_news:
            return {"ok": False, "error": f"News blackout: {preview['news_label']} (tick override)"}
        if preview["order_kind"] != "MARKET":
            return self._place_manual_pending(canonical, preview)
        broker = self.broker
        assert broker is not None
        symbol = preview["broker_symbol"]
        result = broker.place_market_order(symbol, preview["direction"], preview["lots"],
                                           sl=preview["sl"], tp=preview["tp2"], comment="QT manual")
        if not result.success:
            log.error("Manual %s %s failed: %s", preview["direction"], canonical, result.message)
            return {"ok": False, "error": result.message}
        fill = float(result.price or preview["entry"])
        now = utc_now()
        trade_id = self.db.insert_trade(
            mode=broker.mode, symbol=canonical, broker_symbol=symbol, direction=preview["direction"],
            order_type="MARKET", strategy="Manual Execution", setup="manual",
            timeframe=self.settings.ltf, status="OPEN", order_ticket=result.order_ticket,
            position_ticket=result.position_ticket, magic=self.settings.mt5.magic,
            volume=preview["lots"], volume_open=preview["lots"], entry_price=preview["entry"],
            fill_price=fill, sl_initial=preview["sl"], sl_current=preview["sl"], tp1=preview["tp1"],
            tp2=preview["tp2"], risk_amount=preview["risk_amount"],
            risk_percent=preview["risk_percent"], rr_planned=preview["tp2_rr"],
            confluences=["Discretionary"], opened_at=now)
        if result.position_ticket:
            self._register_managed(result.position_ticket, symbol, preview["direction"], fill,
                                   preview["sl"], preview["tp1"], preview["tp2"], trade_id)
        log.info("MANUAL %s %s %.2f lots @ %s (SL %s TP %s)", preview["direction"], canonical,
                 preview["lots"], fill, preview["sl"], preview["tp2"])
        self._emit("trade", f"Manual {preview['direction']} {canonical}",
                   f"{preview['lots']:g} lots @ {fill:.{preview['digits']}f} · SL {preview['sl']} · TP {preview['tp2']}",
                   "success", canonical)
        self._broadcast_manual(canonical, preview, trade_id, fill, "MARKET", now)
        return {"ok": True, "ticket": result.position_ticket, "price": fill, "lots": preview["lots"]}

    def _broadcast_manual(self, canonical: str, preview: dict[str, Any], trade_id: int, entry: float,
                          order_type: str, now: datetime) -> None:
        if not self.settings.telegram.broadcast_manual or self.broker is None:
            return
        spec = self.broker.get_symbol_spec(preview["broker_symbol"])
        payload = {"symbol": canonical, "direction": preview["direction"],
                   "strategy": "Manual Execution (Discretionary)", "timeframe": self.settings.ltf,
                   "entry": entry, "stop_loss": preview["sl"], "tp1": preview["tp1"],
                   "tp2": preview["tp2"], "rr": preview["tp2_rr"], "tp1_rr": preview["tp1_rr"],
                   "order_type": order_type, "lots": preview["lots"],
                   "risk_percent": preview["risk_percent"], "risk_amount": preview["risk_amount"],
                   "digits": spec.digits if spec else preview["digits"],
                   "pip_size": pip_size_for(canonical), "created_at": now, "status": "EXECUTED"}
        self.telegram.broadcast_trade_signal(
            payload, on_sent=lambda res, tid=trade_id: self.db.update_trade(tid, telegram_message_id=res.message_id))

    def _announce_update(self, trade: dict[str, Any], kind: str, data: dict[str, Any], **kwargs: Any) -> None:
        """Trade-update broadcast that honours TELEGRAM_BROADCAST_MANUAL for discretionary trades."""
        if trade.get("setup") == "manual" and not self.settings.telegram.broadcast_manual:
            return
        self.telegram.broadcast_trade_update(kind, data, **kwargs)

    def _place_manual_pending(self, canonical: str, preview: dict[str, Any]) -> dict[str, Any]:
        broker = self.broker
        assert broker is not None
        symbol, kind = preview["broker_symbol"], preview["order_kind"]
        result = broker.place_pending_order(symbol, preview["direction"], kind, preview["entry"],
                                            preview["lots"], sl=preview["sl"], tp=preview["tp2"],
                                            comment="QT manual")
        if not result.success:
            log.error("Manual %s %s %s failed: %s", preview["direction"], kind, canonical, result.message)
            return {"ok": False, "error": result.message}
        trade_id = self.db.insert_trade(
            mode=broker.mode, symbol=canonical, broker_symbol=symbol, direction=preview["direction"],
            order_type=kind, strategy="Manual Execution", setup="manual", timeframe=self.settings.ltf,
            status="PENDING", order_ticket=result.order_ticket, magic=self.settings.mt5.magic,
            volume=preview["lots"], volume_open=preview["lots"], entry_price=preview["entry"],
            sl_initial=preview["sl"], sl_current=preview["sl"], tp1=preview["tp1"], tp2=preview["tp2"],
            risk_amount=preview["risk_amount"], risk_percent=preview["risk_percent"],
            rr_planned=preview["tp2_rr"], confluences=["Discretionary"])
        log.info("MANUAL %s %s %s %.2f lots @ %s (SL %s TP %s)", preview["direction"], kind, canonical,
                 preview["lots"], preview["entry"], preview["sl"], preview["tp2"])
        self._emit("trade", f"{preview['direction']} {kind} placed — {canonical}",
                   f"{preview['lots']:g} lots @ {preview['entry']:.{preview['digits']}f}", "info", canonical)
        self._broadcast_manual(canonical, preview, trade_id, preview["entry"], kind, utc_now())
        return {"ok": True, "pending": True, "order_ticket": result.order_ticket, "price": preview["entry"],
                "lots": preview["lots"]}

    def close_position_manual(self, ticket: int) -> dict[str, Any]:
        if self.broker is None:
            return {"ok": False, "error": "broker unavailable"}
        self._close_reasons[int(ticket)] = "MANUAL"
        result = self.broker.close_position(int(ticket), comment="dashboard close")
        log.info("Dashboard close #%s: %s", ticket, "OK" if result.success else result.message)
        if result.success:
            self._emit("trade", f"Close sent — #{ticket}", "position closed from the dashboard", "info")
        return {"ok": result.success, "error": None if result.success else result.message}

    def modify_position_manual(self, ticket: int, sl: float | None = None,
                               tp: float | None = None) -> dict[str, Any]:
        broker = self.broker
        if broker is None:
            return {"ok": False, "error": "broker unavailable"}
        if sl is None and tp is None:
            return {"ok": False, "error": "nothing to change"}
        for value in (sl, tp):
            if value is not None and float(value) <= 0:
                return {"ok": False, "error": "prices must be positive"}
        result = broker.modify_position(int(ticket), sl=sl, tp=tp)
        if not result.success:
            return {"ok": False, "error": result.message}
        trade = self.db.get_trade_by_position(int(ticket), self.mode)
        if trade is not None:
            changes: dict[str, Any] = {}
            if sl is not None:
                changes["sl_current"] = float(sl)
            if tp is not None:
                changes["tp2"] = float(tp)
            self.db.update_trade(trade["id"], **changes)
        managed = self._managed.get(int(ticket))
        if managed is not None and tp is not None:
            managed.tp2 = float(tp)
        log.info("Dashboard modify #%s: SL %s TP %s", ticket, sl, tp)
        self._emit("trade", f"Stops updated — #{ticket}", f"SL {sl if sl is not None else '—'} · "
                                                          f"TP {tp if tp is not None else '—'}", "info")
        return {"ok": True}

    def cancel_order_manual(self, ticket: int) -> dict[str, Any]:
        broker = self.broker
        if broker is None:
            return {"ok": False, "error": "broker unavailable"}
        result = broker.cancel_order(int(ticket))
        if not result.success:
            return {"ok": False, "error": result.message}
        trade = self.db.get_trade_by_order(int(ticket), self.mode)
        if trade is not None and trade["status"] == "PENDING":
            self.db.update_trade(trade["id"], status="CANCELLED", close_reason="MANUAL", closed_at=utc_now(),
                                 notes="cancelled from the dashboard")
        log.info("Dashboard cancel order #%s", ticket)
        self._emit("trade", f"Order cancelled — #{ticket}", "pending order removed", "warning")
        return {"ok": True}

    def move_to_breakeven(self, ticket: int, source: str = "dashboard") -> dict[str, Any]:
        broker = self.broker
        if broker is None:
            return {"ok": False, "error": "broker unavailable"}
        with self._state_lock:
            position = next((p for p in self._positions_cache if p.ticket == int(ticket)), None)
        if position is None:
            return {"ok": False, "error": f"position {ticket} not found"}
        tick, spec = broker.get_tick(position.symbol), broker.get_symbol_spec(position.symbol)
        if tick is None or spec is None:
            return {"ok": False, "error": "market data unavailable"}
        sign = 1.0 if position.direction == "BUY" else -1.0
        level = spec.normalize_price(position.price_open + sign * self.protector.breakeven_buffer(spec, tick))
        price = tick.bid if position.direction == "BUY" else tick.ask
        if (price - level) * sign <= 0:
            return {"ok": False, "error": "price has not cleared breakeven + buffer yet"}
        if position.sl is not None and (level - position.sl) * sign <= 0:
            return {"ok": False, "error": "stop is already at or beyond breakeven"}
        result = broker.modify_position(position.ticket, sl=level)
        if not result.success:
            return {"ok": False, "error": result.message}
        managed = self._managed.get(position.ticket)
        trade = self.db.get_trade_by_position(position.ticket, self.mode)
        if managed is not None:
            managed.be_moved = True
        if trade is not None:
            self.db.update_trade(trade["id"], sl_current=level, be_moved=True)
            payload = {"symbol": trade["symbol"], "direction": position.direction,
                       "entry": position.price_open, "sl": level, "digits": spec.digits,
                       "pip_size": pip_size_for(trade["symbol"], spec.point, spec.digits),
                       "ticket": position.ticket, "strategy": trade.get("strategy"), "time": utc_now()}
            self.telegram.broadcast_trade_update("BREAKEVEN", payload,
                                                 reply_to=trade.get("telegram_message_id"),
                                                 dedupe_key=f"be:{position.ticket}")
        log.info("Breakeven (%s) on #%s -> %s", source, position.ticket, level)
        self._emit("trade", f"Breakeven — {position.symbol}", f"#{position.ticket} SL → {level}", "info",
                   self._canonical_for(position.symbol))
        return {"ok": True, "sl": level}

    def send_test_signal(self) -> SendResult:
        canonical = self.settings.symbols[0]
        broker = self.broker
        symbol = self._broker_symbol(canonical) if broker else None
        tick = broker.get_tick(symbol) if broker and symbol else None
        spec = broker.get_symbol_spec(symbol) if broker and symbol else None
        atr = self._atr_for(canonical, symbol) if symbol else None
        digits = spec.digits if spec else 2
        entry = tick.ask if tick else 2350.00
        unit = (atr or entry * 0.001) * 1.5
        payload = {"symbol": canonical, "direction": "BUY", "strategy": "SMC Liquidity Sweep + MSS + FVG",
                   "timeframe": f"{self.settings.htf}/{self.settings.mtf}/{self.settings.ltf}",
                   "entry": entry, "stop_loss": entry - unit,
                   "tp1": entry + unit * self.settings.risk.tp1_rr,
                   "tp2": entry + unit * self.settings.risk.tp2_rr, "rr": self.settings.risk.tp2_rr,
                   "tp1_rr": self.settings.risk.tp1_rr, "order_type": "MARKET", "lots": 0.10,
                   "risk_percent": self.runtime.risk_percent, "risk_amount": None, "score": 8.6,
                   "grade": "A+", "confluences": ["SSL Sweep", "MSS", "FVG", "HTF Bullish", "London Killzone"],
                   "digits": digits, "pip_size": pip_size_for(canonical, spec.point if spec else None, digits),
                   "created_at": utc_now(), "status": "SIGNAL", "is_test": True}
        text = format_trade_signal(payload, self.settings.telegram.brand_name, self.mode)
        target = self.telegram.channel_id or self.telegram.admin_chat_id
        return self.telegram.send_now(target, text, "TEST")

    def broadcast_news_now(self) -> SendResult:
        now = utc_now()
        cfg = self.settings.news
        events = self.news.today_events(now, IST, currencies=cfg.alert_currencies,
                                        impacts=cfg.alert_impacts)
        text = format_news_digest(events, now.astimezone(IST).strftime("%a, %d %b %Y"),
                                  self.settings.telegram.brand_name)
        channel = self.telegram.channel_id if self.settings.telegram.news_to_channel else ""
        target = channel or self.telegram.admin_chat_id
        return self.telegram.send_now(target, text, "NEWS_DIGEST")

    def telegram_test_connection(self) -> dict[str, Any]:
        return self.telegram.test_connection()

    def update_telegram(self, token: str | None, channel: str | None, admin: str | None) -> None:
        self.telegram.update_credentials(token or None, channel, admin)

    def refresh_news(self) -> bool:
        return self.news.refresh(force=True)
