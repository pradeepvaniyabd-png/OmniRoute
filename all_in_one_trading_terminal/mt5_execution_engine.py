"""
mt5_execution_engine.py — Broker execution layer + automated position protector.

BrokerAdapter implementations
-----------------------------
* ``MT5Broker``  — official ``MetaTrader5`` package: reconnect with back-off, broker
  symbol resolution (suffixes/aliases), server-clock -> UTC conversion, spread filter,
  stop-level validation, ``order_check`` pre-flight, filling-mode fallback and requote
  retries, partial closes and closed-position P&L from deal history.
* ``PaperBroker`` — simulated account on public market data (Binance / Yahoo Finance):
  real bid/ask marking, SL/TP/pending-order triggering, margin, commission, persistent
  state.  Lets the full terminal run (and be forward-tested) without a live account.

Risk guards (pure decision logic, executed by the background worker)
--------------------------------------------------------------------
* ``PositionProtector``  — TP1 partial close, auto-breakeven at 1R, ATR / points /
  structure trailing stop after 1.5R (never loosens a stop, respects stop/freeze levels).
* ``DailyDrawdownGuard`` — realised + floating daily loss vs MAX_DAILY_LOSS_PERCENT.
"""

from __future__ import annotations

from typing import Any

from broker_types import (  # noqa: F401 - public re-exports
    OHLCV,
    AccountInfo,
    BrokerAdapter,
    BrokerError,
    BrokerUnavailableError,
    ClosedPositionSummary,
    MarketDataError,
    OrderResult,
    PendingOrderInfo,
    PositionInfo,
    SymbolSpec,
    Tick,
    empty_rates,
    volume_decimals,
)
from config import Settings
from mt5_broker import MT5_AVAILABLE, MT5_IMPORT_ERROR, MT5Broker  # noqa: F401
from paper_broker import PaperBroker, PublicMarketDataFeed  # noqa: F401
from risk_management import (  # noqa: F401
    DailyDrawdownGuard,
    DrawdownStatus,
    ManagedTradeState,
    PositionProtector,
    ProtectionDecision,
)


__all__ = [
    "OHLCV", "AccountInfo", "BrokerAdapter", "BrokerError", "BrokerUnavailableError", "ClosedPositionSummary",
    "DailyDrawdownGuard", "DrawdownStatus", "MT5Broker", "MT5_AVAILABLE", "MT5_IMPORT_ERROR", "ManagedTradeState",
    "MarketDataError", "OrderResult", "PaperBroker", "PendingOrderInfo", "PositionInfo", "PositionProtector",
    "ProtectionDecision", "PublicMarketDataFeed", "SymbolSpec", "Tick", "create_broker", "empty_rates", "volume_decimals",
]


def create_broker(settings: Settings, db: Any = None) -> BrokerAdapter:
    if settings.broker_mode == "mt5":
        return MT5Broker(settings, db)
    return PaperBroker(settings, db)
