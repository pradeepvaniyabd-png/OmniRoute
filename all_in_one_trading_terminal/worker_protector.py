"""
worker_protector.py — Broker watchdog, position protection, journal reconciliation and closes.

Mixed into ``background_worker.TradingWorker``; relies on the state created in its
``__init__`` (settings, db, broker, telegram, news, locks and caches).
"""

from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Any


from config import (
    pip_size_for,
)
from database import parse_iso
from mt5_execution_engine import (
    AccountInfo,
    BrokerError,
    ClosedPositionSummary,
    DrawdownStatus,
    ManagedTradeState,
    PendingOrderInfo,
    PositionInfo,
    ProtectionDecision,
    SymbolSpec,
    Tick,
)

from worker_common import FINAL_SIGNAL_STATUSES, UTC, log, utc_now  # noqa: F401


class ProtectorMixin:
    # ----------------------------------------------------------- protector --
    def _protect_cycle(self) -> None:
        broker = self.broker
        if broker is None:
            self._set_state(broker_connected=False, broker_error=self.broker_error)
            self._update_bot_status()
            return
        connected = broker.ensure_connected()
        self._set_state(broker_connected=connected, ping_ms=broker.ping_ms() if connected else None,
                        broker_error=None if connected else (broker.last_error or "broker offline"))
        if connected != self._was_connected:
            if connected:
                self._emit("broker", "Broker connected", f"{broker.mode} account online", "success")
            else:
                self._emit("broker", "Broker disconnected",
                           broker.last_error or "connection lost — reconnecting", "danger")
            self._was_connected = connected
        if not connected:
            self._update_bot_status()
            return
        now = utc_now()
        broker.process_market()
        account = broker.get_account()
        if account is None:
            self._set_state(broker_error="account information unavailable")
            self._update_bot_status()
            return
        drawdown = self.dd_guard.update(account, now)
        if drawdown.breached and not drawdown.halted:
            self._trigger_circuit_breaker(drawdown, account)
            drawdown = self.dd_guard.update(account, now)
        positions = broker.get_positions()
        orders = broker.get_pending_orders()
        with self._state_lock:
            self._positions_cache, self._orders_cache, self._account_cache = positions, orders, account
        if not self._startup_reconciled:
            self._reconcile_journal(positions, orders, now)
            self._startup_reconciled = True
        self._reconcile_pending(orders, positions, now)
        self._manage_positions(positions)
        self._detect_closed(positions, now)
        if time.monotonic() - self._last_equity_log >= 60.0:
            self.db.log_equity(broker.mode, account.balance, account.equity, account.profit,
                               account.margin, account.free_margin, drawdown.drawdown_pct)
            self._last_equity_log = time.monotonic()
        magic = self.settings.mt5.magic
        rows = []
        for position in positions:
            row = position.to_dict()
            managed = self._managed.get(position.ticket)
            row.update({"canonical": self._canonical_for(position.symbol),
                        "bot": position.magic == magic,
                        "initial_sl": managed.initial_sl if managed else None,
                        "tp1": managed.tp1 if managed else None,
                        "be_moved": bool(managed and managed.be_moved),
                        "tp1_hit": bool(managed and managed.tp1_hit),
                        "trailing": bool(managed and managed.trailing_active)})
            rows.append(row)
        drawdown_state = drawdown.to_dict()
        drawdown_state["realized_today"] = round(
            self.db.realized_pnl_since(self.dd_guard.day_start_utc(now), broker.mode), 2)
        self._set_state(account=account.to_dict(), drawdown=drawdown_state, positions=rows, live_lock=self.live_lock_reason(),
                        orders=[{**o.to_dict(), "canonical": self._canonical_for(o.symbol)} for o in orders],
                        last_protect_at=now.isoformat(timespec="seconds"))
        self._update_bot_status()
        self._refresh_quotes()

    def _trigger_circuit_breaker(self, drawdown: DrawdownStatus, account: AccountInfo) -> None:
        broker = self.broker
        assert broker is not None
        reason = (f"Daily loss {drawdown.drawdown_pct:.2f}% reached the "
                  f"{drawdown.limit_pct:.2f}% limit")
        log.critical("CIRCUIT BREAKER: %s — closing exposure and halting until next trading day", reason)
        self._emit("risk", "Circuit breaker triggered", f"{reason} — trading halted for the day", "danger")
        self.dd_guard.halt(drawdown.trading_day, reason)
        magic = None if self.settings.risk.circuit_breaker_scope == "all" else self.settings.mt5.magic
        cancelled = closed = failed = 0
        try:
            cancelled = sum(1 for _, res in broker.cancel_all_orders(magic) if res.success)
            for position in broker.get_positions():
                if magic is not None and position.magic != magic:
                    continue
                self._close_reasons[position.ticket] = "CIRCUIT_BREAKER"
                result = broker.close_position(position.ticket, comment="circuit breaker")
                closed += int(result.success)
                failed += int(not result.success)
                if not result.success:
                    log.error("Breaker could not close #%s: %s", position.ticket, result.message)
        except BrokerError as exc:
            log.error("Circuit breaker broker error: %s", exc)
        self.telegram.emergency(
            "DAILY DRAWDOWN CIRCUIT BREAKER TRIPPED",
            [reason, f"Equity {account.equity:,.2f} vs day reference {drawdown.reference:,.2f}",
             f"Closed {closed} position(s), cancelled {cancelled} order(s), failures {failed}",
             "Automated trading disabled until the next trading day."],
            also_channel=self.settings.risk.circuit_breaker_alert_channel,
            dedupe_key=f"breaker:{drawdown.trading_day}")

    def _reconcile_journal(self, positions: list[PositionInfo], orders: list[PendingOrderInfo],
                           now: datetime) -> None:
        """Align OPEN/PENDING journal rows with the broker after a restart."""
        assert self.broker is not None
        open_tickets = {p.ticket: p for p in positions}
        order_tickets = {o.ticket for o in orders}
        for trade in self.db.get_active_trades(self.mode):
            if trade["status"] == "OPEN":
                ticket = trade.get("position_ticket")
                if ticket in open_tickets:
                    self._managed[ticket] = ManagedTradeState(
                        ticket, trade["broker_symbol"], trade["direction"],
                        float(trade.get("fill_price") or trade["entry_price"]),
                        trade.get("sl_initial"), trade.get("tp1"), trade.get("tp2"), trade["id"],
                        bool(trade.get("be_moved")), bool(trade.get("tp1_hit")),
                        bool(trade.get("trailing_active")))
                    continue
                summary = self.broker.get_closed_position_summary(ticket) if ticket else None
                if summary is not None:
                    self._finalize_closed(ticket, trade, summary, broadcast=False)
                else:
                    self.db.update_trade(trade["id"], status="CLOSED", close_reason="UNKNOWN",
                                         closed_at=now, notes="closed while terminal was offline")
            elif trade["status"] == "PENDING" and trade.get("order_ticket") not in order_tickets:
                continue  # handled by _reconcile_pending (fill / cancel detection)
        log.info("Journal reconciled: %s managed open trade(s)", len(self._managed))

    def _reconcile_pending(self, orders: list[PendingOrderInfo], positions: list[PositionInfo],
                           now: datetime) -> None:
        broker = self.broker
        assert broker is not None
        order_tickets = {o.ticket for o in orders}
        by_ticket: dict[int, PositionInfo] = {}
        for position in positions:
            by_ticket[position.ticket] = position
            by_ticket.setdefault(position.identifier, position)
        for trade in self.db.get_active_trades(self.mode):
            if trade["status"] != "PENDING" or not trade.get("order_ticket"):
                continue
            ticket = int(trade["order_ticket"])
            reply_to = trade.get("telegram_message_id")
            spec = broker.get_symbol_spec(trade["broker_symbol"])
            digits = spec.digits if spec else 5
            if ticket in order_tickets:
                valid_until = parse_iso(trade.get("valid_until"))
                if valid_until and now > valid_until:
                    result = broker.cancel_order(ticket)
                    if result.success:
                        self.db.update_trade(trade["id"], status="CANCELLED", close_reason="EXPIRED",
                                             closed_at=now, notes="limit order expired unfilled")
                        log.info("Pending %s %s #%s expired and was cancelled", trade["symbol"],
                                 trade["direction"], ticket)
                        self._emit("trade", f"Order expired — {trade['symbol']}",
                                   f"{trade['direction']} #{ticket} cancelled unfilled", "warning",
                                   trade["symbol"])
                        self._announce_update(trade, "PENDING_CANCELLED", {
                            "symbol": trade["symbol"], "direction": trade["direction"],
                            "digits": digits, "ticket": ticket,
                            "reason": "Entry not reached before the setup expired — order cancelled."},
                            reply_to=reply_to, dedupe_key=f"pending-cancel:{ticket}")
                continue
            position = by_ticket.get(ticket)
            if position is not None:
                self.db.update_trade(trade["id"], status="OPEN", position_ticket=position.ticket,
                                     fill_price=position.price_open, opened_at=position.time_utc,
                                     volume_open=position.volume)
                self._register_managed(position.ticket, position.symbol, position.direction,
                                       position.price_open, trade.get("sl_initial"), trade.get("tp1"),
                                       trade.get("tp2"), trade["id"])
                log.info("Pending %s %s #%s filled @ %s", trade["symbol"], trade["direction"], ticket,
                         position.price_open)
                self._emit("trade", f"Order filled — {trade['symbol']}",
                           f"{trade['direction']} #{position.ticket} @ {position.price_open}", "success",
                           trade["symbol"])
                self._announce_update(trade, "PENDING_FILLED", {
                    "symbol": trade["symbol"], "direction": trade["direction"], "digits": digits,
                    "price": position.price_open, "sl": position.sl, "tp": position.tp,
                    "ticket": position.ticket, "strategy": trade.get("strategy")},
                    reply_to=reply_to, dedupe_key=f"pending-fill:{ticket}")
                continue
            summary = broker.get_closed_position_summary(ticket)
            if summary is not None:
                self.db.update_trade(trade["id"], status="OPEN", position_ticket=ticket,
                                     fill_price=summary.price_open)
                self._finalize_closed(ticket, self.db.get_trade(trade["id"]), summary)
            else:
                self.db.update_trade(trade["id"], status="CANCELLED", close_reason="CANCELLED",
                                     closed_at=now, notes="order removed outside the bot")
                log.info("Pending order #%s disappeared without a fill — marked cancelled", ticket)

    def _manage_positions(self, positions: list[PositionInfo]) -> None:
        broker = self.broker
        assert broker is not None
        magic = self.settings.mt5.magic
        for position in positions:
            managed = self._managed.get(position.ticket)
            if managed is None:
                if position.magic != magic and not self.settings.risk.manage_manual_positions:
                    continue
                trade = self.db.get_trade_by_position(position.ticket, self.mode)
                if trade is not None:
                    managed = ManagedTradeState(
                        position.ticket, position.symbol, position.direction,
                        float(trade.get("fill_price") or trade["entry_price"]), trade.get("sl_initial"),
                        trade.get("tp1"), trade.get("tp2"), trade["id"], bool(trade.get("be_moved")),
                        bool(trade.get("tp1_hit")), bool(trade.get("trailing_active")))
                else:
                    managed = ManagedTradeState(position.ticket, position.symbol, position.direction,
                                                position.price_open, position.sl, None, position.tp)
                with self._state_lock:
                    self._managed[position.ticket] = managed
            tick = broker.get_tick(position.symbol)
            spec = broker.get_symbol_spec(position.symbol)
            if tick is None or spec is None:
                continue
            with self._state_lock:
                analysis = self._analysis.get(self._canonical_for(position.symbol))
            atr = analysis.atr if analysis is not None and analysis.atr > 0 else None
            structure = None
            if analysis is not None and analysis.features is not None and \
                    self.settings.risk.trailing_mode == "structure":
                structure = self.strategy.structure_stop(
                    analysis.features, position.direction,
                    tick.bid if position.direction == "BUY" else tick.ask)
            decision = self.protector.evaluate(managed, position, tick, spec, atr, structure)
            if decision.events or decision.new_sl is not None or decision.mark_be:
                self._apply_decision(managed, position, decision, tick, spec)

    def _update_payload(self, managed: ManagedTradeState, position: PositionInfo,
                        spec: SymbolSpec, trade: dict[str, Any] | None) -> dict[str, Any]:
        canonical = self._canonical_for(position.symbol)
        return {"symbol": canonical, "direction": position.direction, "entry": managed.entry,
                "digits": spec.digits, "pip_size": pip_size_for(canonical, spec.point, spec.digits),
                "ticket": position.ticket, "strategy": (trade or {}).get("strategy"),
                "time": utc_now()}

    def _apply_decision(self, managed: ManagedTradeState, position: PositionInfo,
                        decision: ProtectionDecision, tick: Tick, spec: SymbolSpec) -> None:
        broker = self.broker
        assert broker is not None
        trade = self.db.get_trade(managed.trade_id) if managed.trade_id else None
        reply_to = (trade or {}).get("telegram_message_id")
        base = self._update_payload(managed, position, spec, trade)
        price = tick.bid if position.direction == "BUY" else tick.ask
        if decision.mark_tp1 and not managed.tp1_hit:
            closed_volume = partial_pnl = None
            if decision.partial_close_volume:
                result = broker.close_position(position.ticket, decision.partial_close_volume, "TP1 partial")
                if result.success:
                    closed_volume = result.volume or decision.partial_close_volume
                    partial_pnl = broker.calc_profit(position.symbol, position.direction, closed_volume,
                                                     managed.entry, result.price or price)
                else:
                    log.warning("TP1 partial close failed for #%s: %s", position.ticket, result.message)
            managed.tp1_hit = True
            if trade is not None:
                self.db.update_trade(trade["id"], tp1_hit=True,
                                     volume_open=round(position.volume - (closed_volume or 0.0), 4),
                                     partial_pnl=round(float(trade.get("partial_pnl") or 0.0)
                                                       + float(partial_pnl or 0.0), 2))
            log.info("TP1 hit on %s #%s (%s)", position.symbol, position.ticket,
                     f"closed {closed_volume} lots" if closed_volume else "no partial")
            self._emit("trade", f"TP1 hit — {position.symbol}",
                       f"#{position.ticket} " + (f"closed {closed_volume:g} lots" if closed_volume
                                                 else "no partial close"), "success",
                       self._canonical_for(position.symbol))
            self.telegram.broadcast_trade_update(
                "TP1_HIT", {**base, "price": price, "closed_volume": closed_volume, "pnl": partial_pnl},
                reply_to=reply_to, dedupe_key=f"tp1:{position.ticket}")
        if decision.new_sl is not None:
            result = broker.modify_position(position.ticket, sl=decision.new_sl)
            if not result.success:
                self._log_throttled(f"modify-{position.ticket}", logging.WARNING,
                                    "SL update for #%s failed: %s", position.ticket, result.message)
                return
            for event in decision.events:
                if event == "BREAKEVEN" and not managed.be_moved:
                    log.info("SL moved to breakeven on %s #%s -> %s", position.symbol,
                             position.ticket, decision.new_sl)
                    self._emit("trade", f"Breakeven — {position.symbol}",
                               f"#{position.ticket} SL → {decision.new_sl}", "info",
                               self._canonical_for(position.symbol))
                    self.telegram.broadcast_trade_update(
                        "BREAKEVEN", {**base, "sl": decision.new_sl}, reply_to=reply_to,
                        dedupe_key=f"be:{position.ticket}")
                elif event == "TRAILING_ON" and not managed.trailing_active:
                    log.info("Trailing stop activated on %s #%s -> %s", position.symbol,
                             position.ticket, decision.new_sl)
                    self._emit("trade", f"Trailing stop on — {position.symbol}",
                               f"#{position.ticket} SL → {decision.new_sl}", "info",
                               self._canonical_for(position.symbol))
                    self.telegram.broadcast_trade_update(
                        "TRAILING_ON", {**base, "sl": decision.new_sl}, reply_to=reply_to,
                        dedupe_key=f"trail:{position.ticket}")
                elif event == "TRAIL_UPDATE":
                    log.info("Trailing SL %s #%s -> %s", position.symbol, position.ticket,
                             decision.new_sl)
                    if self.settings.telegram.broadcast_trail_steps:
                        self.telegram.broadcast_trade_update(
                            "TRAIL_UPDATE", {**base, "sl": decision.new_sl}, reply_to=reply_to)
            managed.be_moved = managed.be_moved or decision.mark_be
            managed.trailing_active = managed.trailing_active or decision.mark_trailing
            if trade is not None:
                self.db.update_trade(trade["id"], sl_current=decision.new_sl,
                                     be_moved=managed.be_moved, trailing_active=managed.trailing_active)
        elif decision.mark_be and not managed.be_moved:
            managed.be_moved = True
            if trade is not None:
                self.db.update_trade(trade["id"], be_moved=True)

    def _detect_closed(self, positions: list[PositionInfo], now: datetime) -> None:
        broker = self.broker
        assert broker is not None
        current = {p.ticket for p in positions}
        with self._state_lock:
            if self._known_positions is None:
                self._known_positions = set(current)
                return
            gone = (self._known_positions | set(self._closing_retries)) - current
        for ticket in gone:
            summary = broker.get_closed_position_summary(ticket)
            trade = self.db.get_trade_by_position(ticket, self.mode)
            if summary is None:
                attempts = self._closing_retries.get(ticket, 0) + 1
                self._closing_retries[ticket] = attempts
                if attempts >= 60:
                    self._closing_retries.pop(ticket, None)
                    self._managed.pop(ticket, None)
                    if trade is not None and trade["status"] == "OPEN":
                        self.db.update_trade(trade["id"], status="CLOSED", close_reason="UNKNOWN",
                                             closed_at=now, notes="closing deal not found in history")
                    log.warning("Position #%s closed but its history is unavailable", ticket)
                continue
            self._closing_retries.pop(ticket, None)
            self._finalize_closed(ticket, trade, summary)
        with self._state_lock:
            self._known_positions = set(current)

    def _finalize_closed(self, ticket: int, trade: dict[str, Any] | None,
                         summary: ClosedPositionSummary, broadcast: bool = True) -> None:
        reason = self._close_reasons.pop(ticket, None) or summary.reason
        with self._state_lock:
            self._managed.pop(ticket, None)
        if trade is None:
            log.info("Untracked position #%s %s closed (%s) P&L %.2f", ticket, summary.symbol,
                     reason, summary.profit)
            return
        if trade["status"] == "CLOSED":
            return
        entry = float(trade.get("fill_price") or trade["entry_price"])
        sign = 1.0 if trade["direction"] == "BUY" else -1.0
        pip = pip_size_for(trade["symbol"])
        pips = (summary.price_close - entry) * sign / pip if pip else None
        risk_amount = float(trade.get("risk_amount") or 0.0)
        r_multiple = summary.profit / risk_amount if risk_amount > 0 else None
        self.db.update_trade(trade["id"], status="CLOSED", exit_price=summary.price_close,
                             pnl=summary.profit, pips=round(pips, 1) if pips is not None else None,
                             r_multiple=round(r_multiple, 2) if r_multiple is not None else None,
                             close_reason=reason, closed_at=summary.close_time_utc, volume_open=0.0)
        log.info("CLOSED %s %s #%s @ %s (%s) P&L %.2f | %s pips | %sR", trade["symbol"],
                 trade["direction"], ticket, summary.price_close, reason, summary.profit,
                 f"{pips:.1f}" if pips is not None else "-",
                 f"{r_multiple:.2f}" if r_multiple is not None else "-")
        self._emit("trade", f"Closed {trade['symbol']} {summary.profit:+.2f}",
                   f"{trade['direction']} #{ticket} · {reason}"
                   + (f" · {r_multiple:+.2f}R" if r_multiple is not None else ""),
                   "success" if summary.profit >= 0 else "danger", trade["symbol"])
        manual = trade.get("setup") == "manual"
        if broadcast and (not manual or self.settings.telegram.broadcast_manual):
            spec = self.broker.get_symbol_spec(trade["broker_symbol"]) if self.broker else None
            self.telegram.broadcast_trade_update("CLOSED", {
                "symbol": trade["symbol"], "direction": trade["direction"], "entry": entry,
                "price": summary.price_close, "pnl": summary.profit, "pips": pips,
                "r_multiple": r_multiple, "reason": reason, "digits": spec.digits if spec else 5,
                "ticket": ticket, "strategy": trade.get("strategy"), "time": summary.close_time_utc},
                reply_to=trade.get("telegram_message_id"), dedupe_key=f"close:{ticket}")

    def _update_bot_status(self) -> None:
        with self._state_lock:
            drawdown = self._state.get("drawdown") or {}
            locked = [s for s, info in (self._state.get("news_locks") or {}).items() if info.get("active")]
            if not self._state.get("broker_connected"):
                status, reason = "DISCONNECTED", self._state.get("broker_error") or "broker offline"
            elif drawdown.get("halted"):
                status, reason = "HALTED", drawdown.get("halt_reason") or "daily loss limit"
            elif self._state.get("live_lock"):
                status, reason = "LIVE LOCKED", self._state["live_lock"]
            elif not self.runtime.bot_enabled:
                status, reason = "PAUSED", "press Start to enable trading"
            elif self.runtime.news_auto_pause and locked:
                status, reason = "NEWS LOCKED", ", ".join(locked)
            else:
                status = "RUNNING"
                reason = "auto-execution" if self.runtime.execution_mode == "auto" else "signal-only mode"
            self._state["bot_status"], self._state["status_reason"] = status, reason
