"""
worker_news.py — Forex Factory refresh, digest, pre-news warnings and news locks.

Mixed into ``background_worker.TradingWorker``; relies on the state created in its
``__init__`` (settings, db, broker, telegram, news, locks and caches).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any


from config import (
    IST,
)
from database import to_iso
from forex_factory_engine import BlackoutStatus
from telegram_broadcaster import (
    format_status_alert,
)

from worker_common import FINAL_SIGNAL_STATUSES, UTC, log, utc_now  # noqa: F401


class NewsMixin:
    # ---------------------------------------------------------------- news --
    def _news_cycle(self) -> None:
        now = utc_now()
        self.news.refresh_if_due(now)
        self._maybe_send_digest(now)
        self._maybe_send_warnings(now)
        self._update_news_locks(now)
        self._set_state(news=self.news.status())

    def _maybe_send_digest(self, now: datetime) -> None:
        cfg = self.settings.news
        if not cfg.digest_enabled or not self.telegram.configured or not self.news.events():
            return
        now_ist = now.astimezone(IST)
        digest_at = datetime.combine(now_ist.date(), cfg.digest_time_ist, tzinfo=IST)
        if not digest_at <= now_ist <= digest_at + timedelta(hours=cfg.digest_grace_hours):
            return
        key = f"news_digest:{now_ist.date().isoformat()}"
        if self.db.broadcast_exists(key):
            return
        events = self.news.today_events(now, IST, currencies=cfg.alert_currencies,
                                        impacts=cfg.alert_impacts)
        if self.telegram.broadcast_news_digest(events, now_ist.strftime("%a, %d %b %Y"), dedupe_key=key):
            log.info("Morning news digest queued (%s high-impact events)", len(events))

    def _maybe_send_warnings(self, now: datetime) -> None:
        if not self.telegram.configured:
            return
        for event, seconds in self.news.warning_candidates(now):
            key = f"news_warning:{event.event_id}"
            if self.db.broadcast_exists(key):
                continue
            affected = self.news.affected_symbols(event, self.settings.symbols)
            if self.telegram.broadcast_news_warning(event, seconds / 60.0, affected,
                                                    tier1=self.news.is_tier1(event),
                                                    blackout_minutes=self.settings.news.blackout_before_min,
                                                    dedupe_key=key):
                log.warning("Pre-news warning queued: %s %s in %.0f min", event.currency, event.title,
                            seconds / 60.0)
                self._emit("news", f"{event.currency} news in {seconds / 60.0:.0f} min", event.title,
                           "warning")

    def _update_news_locks(self, now: datetime) -> None:
        locks: dict[str, Any] = {}
        for canonical in self.settings.symbols:
            status = self.news.blackout_status(canonical, now)
            event = status.event
            locks[canonical] = {"active": status.active, "label": status.describe(),
                                "phase": status.phase, "seconds": status.seconds_to_event,
                                "ends_at": to_iso(status.ends_at),
                                "event": event.title if event else None,
                                "currency": event.currency if event else None}
            previous = self._news_lock_state.get(canonical, False)
            if status.active and not previous:
                log.warning("NEWS LOCK ON %s — %s", canonical, status.describe())
                self._emit("news", f"News lock ON — {canonical}", status.describe(), "warning", canonical)
                if self.runtime.news_auto_pause and self.settings.telegram.admin_news_lock_alerts and event:
                    self.telegram.alert_admin(
                        format_status_alert(f"News lock ON — {canonical}", status.describe(), "🔒"),
                        dedupe_key=f"newslock:{canonical}:{event.event_id}")
            elif not status.active and previous:
                log.info("NEWS LOCK OFF %s — trading window reopened", canonical)
                self._emit("news", f"News lock OFF — {canonical}", "trading window reopened", "info",
                           canonical)
            self._news_lock_state[canonical] = status.active
            if status.active and status.phase == "PRE" and self.runtime.news_auto_pause:
                self._apply_news_position_action(canonical, status)
        self._set_state(news_locks=locks)
        self._update_bot_status()

    def _apply_news_position_action(self, canonical: str, status: BlackoutStatus) -> None:
        action = self.settings.news.action_on_open_positions
        broker = self.broker
        if action == "none" or broker is None or status.event is None:
            return
        if status.seconds_to_event is None or status.seconds_to_event > self.settings.news.pre_action_minutes * 60:
            return
        symbol = self._broker_symbols.get(canonical)
        if not symbol:
            return
        magic = self.settings.mt5.magic
        with self._state_lock:
            positions = [p for p in self._positions_cache if p.symbol == symbol]
        for position in positions:
            if position.magic != magic and not self.settings.risk.manage_manual_positions:
                continue
            managed = self._managed.get(position.ticket)
            key = status.event.event_id
            if managed is not None and key in managed.news_actions:
                continue
            if action == "close":
                self._close_reasons[position.ticket] = "NEWS"
                result = broker.close_position(position.ticket, comment="news protection")
                log.warning("News protection close #%s %s: %s", position.ticket, position.symbol,
                            "OK" if result.success else result.message)
            elif action == "breakeven" and position.profit > 0:
                self.move_to_breakeven(position.ticket, source="news protection")
            if managed is not None:
                managed.news_actions.add(key)
