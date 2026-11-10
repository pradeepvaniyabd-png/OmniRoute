"""
risk_management.py — PositionProtector (TP1 / breakeven / trailing) and DailyDrawdownGuard.
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from datetime import time as dtime
from typing import Any
from zoneinfo import ZoneInfo


from config import (
    RiskSettings,
    symbol_value,
)
from broker_types import (  # noqa: F401
    BrokerAdapter, BrokerError, BrokerUnavailableError, MarketDataError, SymbolSpec, Tick, AccountInfo, PositionInfo, PendingOrderInfo, OrderResult, ClosedPositionSummary, volume_decimals, empty_rates, OHLCV,
)

log = logging.getLogger("execution")

UTC = timezone.utc


# --------------------------------------------------------------------------- #
# Automated position protector
# --------------------------------------------------------------------------- #
@dataclass
class ManagedTradeState:
    ticket: int
    symbol: str
    direction: str
    entry: float
    initial_sl: float | None
    tp1: float | None
    tp2: float | None
    trade_id: int | None = None
    be_moved: bool = False
    tp1_hit: bool = False
    trailing_active: bool = False
    news_actions: set[str] = field(default_factory=set)


@dataclass
class ProtectionDecision:
    new_sl: float | None = None
    partial_close_volume: float | None = None
    events: list[str] = field(default_factory=list)
    mark_be: bool = False
    mark_trailing: bool = False
    mark_tp1: bool = False
    progress_r: float = 0.0


class PositionProtector:
    """TP1 partials, auto-breakeven and trailing stops — stops only ever tighten."""

    SL_EVENTS = ("BREAKEVEN", "TRAILING_ON", "TRAIL_UPDATE")

    def __init__(self, risk: RiskSettings):
        self.risk = risk

    def breakeven_buffer(self, spec: SymbolSpec, tick: Tick) -> float:
        points = symbol_value(self.risk.breakeven_buffer_points, spec.name, 0.0)
        return max(points * spec.point, tick.spread * 1.2)

    def trailing_distance(self, spec: SymbolSpec, atr: float | None) -> float | None:
        if self.risk.trailing_mode == "atr":
            return atr * self.risk.trailing_atr_mult if atr and atr > 0 else None
        if self.risk.trailing_mode == "points":
            points = symbol_value(self.risk.trailing_points, spec.name, 0.0)
            return points * spec.point if points > 0 else None
        return None

    def evaluate(self, state: ManagedTradeState, position: PositionInfo, tick: Tick,
                 spec: SymbolSpec, atr: float | None = None,
                 structure_level: float | None = None) -> ProtectionDecision:
        decision = ProtectionDecision()
        if not state.initial_sl or state.initial_sl <= 0:
            return decision
        risk_distance = abs(state.entry - state.initial_sl)
        if risk_distance <= 0:
            return decision
        sign = 1.0 if state.direction == "BUY" else -1.0
        price = tick.bid if state.direction == "BUY" else tick.ask
        progress = (price - state.entry) * sign / risk_distance
        decision.progress_r = progress
        current_sl = position.sl
        best = current_sl
        pending: list[str] = []

        def tighter(candidate: float, reference: float | None, min_step: float = 0.0) -> bool:
            return reference is None or (candidate - reference) * sign > min_step

        # TP1: book partial profits, then protect the runner
        if state.tp1 and not state.tp1_hit and (price - state.tp1) * sign >= 0:
            decision.events.append("TP1_HIT")
            decision.mark_tp1 = True
            fraction = self.risk.tp1_close_percent / 100.0
            if fraction > 0:
                lots = spec.normalize_volume(position.volume * fraction)
                if lots >= spec.volume_min and position.volume - lots >= spec.volume_min - 1e-9:
                    decision.partial_close_volume = lots

        # Auto-breakeven at BREAKEVEN_TRIGGER_R (or at TP1)
        if not state.be_moved and (progress >= self.risk.breakeven_trigger_r or decision.mark_tp1):
            be_level = state.entry + sign * self.breakeven_buffer(spec, tick)
            if current_sl is not None and not tighter(be_level, current_sl):
                decision.mark_be = True  # stop already at/through breakeven
            elif tighter(be_level, best):
                best = be_level
                pending.append("BREAKEVEN")

        # Dynamic trailing stop after TRAILING_START_R
        if progress >= self.risk.trailing_start_r:
            if self.risk.trailing_mode == "structure":
                candidate = structure_level
            else:
                distance = self.trailing_distance(spec, atr)
                candidate = price - sign * distance if distance else None
            if candidate is not None and (candidate - state.entry) * sign > 0:
                step = (atr or 0.0) * self.risk.trailing_min_step_atr
                if tighter(candidate, best, step if best is not None else 0.0):
                    best = candidate
                    pending = [e for e in pending if e != "BREAKEVEN"]
                    pending.append("TRAIL_UPDATE" if state.trailing_active else "TRAILING_ON")

        if pending and best is not None:
            gap = max(spec.stops_level, spec.freeze_level) * spec.point
            limit = price - sign * max(gap, spec.point)
            if (best - limit) * sign > 0:
                best = limit
            if tighter(best, current_sl) and (current_sl is None or abs(best - current_sl) >= spec.point / 2):
                decision.new_sl = spec.normalize_price(best)
                decision.events.extend(pending)
                if "BREAKEVEN" in pending or (best - state.entry) * sign > 0:
                    decision.mark_be = True
                if any(e in ("TRAILING_ON", "TRAIL_UPDATE") for e in pending):
                    decision.mark_trailing = True
        return decision


# --------------------------------------------------------------------------- #
# Daily drawdown circuit breaker
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class DrawdownStatus:
    trading_day: str
    start_equity: float
    start_balance: float
    reference: float
    equity: float
    drawdown_amount: float
    drawdown_pct: float
    limit_pct: float
    breached: bool
    halted: bool
    halt_reason: str | None

    @property
    def utilization(self) -> float:
        return min(1.0, self.drawdown_pct / self.limit_pct) if self.limit_pct > 0 else 0.0

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["utilization"] = self.utilization
        return data


class DailyDrawdownGuard:
    """Tracks start-of-day equity and the realised + floating loss against the daily limit."""

    def __init__(self, risk: RiskSettings, db: Any):
        self.risk = risk
        self.db = db
        self._tz = ZoneInfo(risk.daily_reset_timezone)
        self._last_write = 0.0

    def trading_day(self, now: datetime) -> str:
        local = now.astimezone(self._tz) - timedelta(hours=self.risk.daily_reset_hour)
        return local.date().isoformat()

    def day_start_utc(self, now: datetime) -> datetime:
        local = now.astimezone(self._tz)
        boundary = datetime.combine(local.date(), dtime(self.risk.daily_reset_hour, 0), tzinfo=self._tz)
        if local < boundary:
            boundary -= timedelta(days=1)
        return boundary.astimezone(UTC)

    def update(self, account: AccountInfo, now: datetime | None = None) -> DrawdownStatus:
        now = now or datetime.now(UTC)
        day = self.trading_day(now)
        row = self.db.get_daily_stats(day)
        if row is None or row.get("start_equity") is None:
            self.db.upsert_daily_stats(day, start_equity=account.equity, start_balance=account.balance,
                                       min_equity=account.equity, max_drawdown_pct=0.0, halted=False)
            row = self.db.get_daily_stats(day) or {}
            log.info("Trading day %s started — reference equity %.2f / balance %.2f", day,
                     account.equity, account.balance)
        start_equity = float(row.get("start_equity") or account.equity)
        start_balance = float(row.get("start_balance") or start_equity)
        reference = {"equity": start_equity, "balance": start_balance,
                     "max": max(start_equity, start_balance)}[self.risk.daily_loss_reference]
        drawdown = max(0.0, reference - account.equity)
        drawdown_pct = drawdown / reference * 100.0 if reference > 0 else 0.0
        worse = (drawdown_pct > float(row.get("max_drawdown_pct") or 0.0) + 0.01
                 or account.equity < float(row.get("min_equity") or math.inf))
        if worse and time.monotonic() - self._last_write > 15.0:
            self.db.upsert_daily_stats(
                day, min_equity=min(account.equity, float(row.get("min_equity") or math.inf)),
                max_drawdown_pct=max(drawdown_pct, float(row.get("max_drawdown_pct") or 0.0)))
            self._last_write = time.monotonic()
        limit = self.risk.max_daily_loss_percent
        return DrawdownStatus(day, start_equity, start_balance, reference, account.equity,
                              round(drawdown, 2), round(drawdown_pct, 3), limit,
                              drawdown_pct >= limit, bool(row.get("halted")), row.get("halt_reason"))

    def rebase(self, account: AccountInfo, now: datetime | None = None) -> None:
        """Restart today's baseline from the current account (after a paper-account reset)."""
        day = self.trading_day(now or datetime.now(UTC))
        self.db.upsert_daily_stats(day, start_equity=account.equity, start_balance=account.balance,
                                   min_equity=account.equity, max_drawdown_pct=0.0, halted=False,
                                   halted_at=None, halt_reason=None)
        self._last_write = 0.0

    def halt(self, trading_day: str, reason: str) -> None:
        self.db.upsert_daily_stats(trading_day, halted=True, halted_at=datetime.now(UTC),
                                   halt_reason=reason)
