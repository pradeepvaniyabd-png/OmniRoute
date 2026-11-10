"""
broker_types.py — Broker data types, errors and the BrokerAdapter interface.
"""

from __future__ import annotations

import logging
import math
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

import pandas as pd

from config import (
    Settings,
    pip_size_for,
)

log = logging.getLogger("execution")

UTC = timezone.utc
OHLCV = ["open", "high", "low", "close", "volume"]


class BrokerError(RuntimeError):
    """A broker call failed in a way the caller must not interpret as 'no data'."""


class BrokerUnavailableError(BrokerError):
    """The requested broker backend cannot be used on this machine."""


class MarketDataError(RuntimeError):
    """Public market data could not be fetched."""


# --------------------------------------------------------------------------- #
# Data transfer objects
# --------------------------------------------------------------------------- #
def volume_decimals(step: float) -> int:
    text = f"{step:.10f}".rstrip("0")
    return len(text.split(".")[1]) if "." in text else 0


def empty_rates() -> pd.DataFrame:
    return pd.DataFrame(columns=OHLCV, dtype="float64",
                        index=pd.DatetimeIndex([], tz="UTC", name="time"))


@dataclass(frozen=True)
class SymbolSpec:
    name: str
    digits: int
    point: float
    tick_size: float
    tick_value: float
    contract_size: float
    volume_min: float
    volume_max: float
    volume_step: float
    stops_level: int = 0
    freeze_level: int = 0
    filling_mode: int = 0
    currency_base: str = ""
    currency_profit: str = "USD"
    trade_allowed: bool = True
    description: str = ""

    def normalize_price(self, price: float) -> float:
        step = self.tick_size or self.point
        if step <= 0:
            return round(float(price), self.digits)
        return round(round(float(price) / step) * step, self.digits)

    def normalize_volume(self, volume: float) -> float:
        step = self.volume_step or 0.01
        lots = math.floor(float(volume) / step + 1e-9) * step
        return round(min(max(lots, 0.0), self.volume_max), volume_decimals(step))

    @property
    def pip_size(self) -> float:
        return pip_size_for(self.name, self.point, self.digits)


@dataclass(frozen=True)
class Tick:
    symbol: str
    time_utc: datetime
    bid: float
    ask: float

    @property
    def spread(self) -> float:
        return max(0.0, self.ask - self.bid)

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0

    def spread_points(self, point: float) -> float:
        return self.spread / point if point > 0 else 0.0


@dataclass(frozen=True)
class AccountInfo:
    login: int
    server: str
    name: str
    currency: str
    balance: float
    equity: float
    profit: float
    margin: float
    free_margin: float
    margin_level: float
    leverage: int
    trade_allowed: bool
    company: str = ""
    trade_mode: str = ""  # PAPER | DEMO | CONTEST | REAL | UNKNOWN

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PositionInfo:
    ticket: int
    identifier: int
    symbol: str
    direction: str
    volume: float
    price_open: float
    sl: float | None
    tp: float | None
    price_current: float
    profit: float
    swap: float
    time_utc: datetime
    magic: int
    comment: str

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["time_utc"] = self.time_utc.isoformat()
        return data


@dataclass(frozen=True)
class PendingOrderInfo:
    ticket: int
    symbol: str
    direction: str
    kind: str  # LIMIT | STOP | STOP_LIMIT
    volume: float
    price: float
    sl: float | None
    tp: float | None
    time_utc: datetime
    magic: int
    comment: str

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["time_utc"] = self.time_utc.isoformat()
        return data


@dataclass(frozen=True)
class OrderResult:
    success: bool
    retcode: int = 0
    message: str = ""
    order_ticket: int | None = None
    position_ticket: int | None = None
    price: float | None = None
    volume: float | None = None


@dataclass(frozen=True)
class ClosedPositionSummary:
    ticket: int
    symbol: str
    direction: str
    volume: float
    price_open: float
    price_close: float
    close_time_utc: datetime
    profit: float
    reason: str  # TP | SL | STOP_OUT | MANUAL | EXPERT | CLOSED


# --------------------------------------------------------------------------- #
# Broker interface
# --------------------------------------------------------------------------- #
class BrokerAdapter(ABC):
    mode = "BASE"

    def __init__(self, settings: Settings):
        self.settings = settings
        self.last_error: str | None = None

    # lifecycle ---------------------------------------------------------------
    @abstractmethod
    def connect(self) -> bool: ...

    @abstractmethod
    def shutdown(self) -> None: ...

    @abstractmethod
    def ensure_connected(self) -> bool: ...

    @abstractmethod
    def is_connected(self) -> bool: ...

    @abstractmethod
    def ping_ms(self) -> float | None: ...

    # market data -------------------------------------------------------------
    @abstractmethod
    def resolve_symbol(self, canonical: str) -> str | None: ...

    @abstractmethod
    def get_symbol_spec(self, symbol: str) -> SymbolSpec | None: ...

    @abstractmethod
    def get_tick(self, symbol: str) -> Tick | None: ...

    @abstractmethod
    def get_rates(self, symbol: str, timeframe: str, count: int) -> pd.DataFrame: ...

    # account -----------------------------------------------------------------
    @abstractmethod
    def get_account(self) -> AccountInfo | None: ...

    @abstractmethod
    def get_positions(self, symbol: str | None = None) -> list[PositionInfo]: ...

    @abstractmethod
    def get_pending_orders(self, symbol: str | None = None) -> list[PendingOrderInfo]: ...

    # trading -----------------------------------------------------------------
    @abstractmethod
    def place_market_order(self, symbol: str, direction: str, volume: float,
                           sl: float | None = None, tp: float | None = None, comment: str = "",
                           max_spread_points: float | None = None) -> OrderResult: ...

    @abstractmethod
    def place_pending_order(self, symbol: str, direction: str, kind: str, price: float,
                            volume: float, sl: float | None = None, tp: float | None = None,
                            comment: str = "") -> OrderResult: ...

    @abstractmethod
    def modify_position(self, ticket: int, sl: float | None = None,
                        tp: float | None = None) -> OrderResult: ...

    @abstractmethod
    def close_position(self, ticket: int, volume: float | None = None,
                       comment: str = "") -> OrderResult: ...

    @abstractmethod
    def cancel_order(self, ticket: int) -> OrderResult: ...

    @abstractmethod
    def get_closed_position_summary(self, ticket: int) -> ClosedPositionSummary | None: ...

    @abstractmethod
    def calc_profit(self, symbol: str, direction: str, volume: float, price_open: float,
                    price_close: float) -> float | None: ...

    # shared helpers -------------------------------------------------------------
    def process_market(self) -> None:  # noqa: B027 - optional hook, intentionally a no-op
        """Hook for simulated brokers to trigger SL/TP/pending orders (no-op for MT5)."""

    def calc_loss_per_lot(self, symbol: str, direction: str, entry: float,
                          stop: float) -> float | None:
        value = self.calc_profit(symbol, direction, 1.0, entry, stop)
        return abs(value) if value is not None and value != 0 else None

    def close_all_positions(self, magic: int | None = None, comment: str = "close all",
                            symbol: str | None = None) -> list[tuple[int, OrderResult]]:
        results = []
        for position in self.get_positions(symbol):
            if magic is None or position.magic == magic:
                results.append((position.ticket, self.close_position(position.ticket, comment=comment)))
        return results

    def cancel_all_orders(self, magic: int | None = None,
                          symbol: str | None = None) -> list[tuple[int, OrderResult]]:
        results = []
        for order in self.get_pending_orders(symbol):
            if magic is None or order.magic == magic:
                results.append((order.ticket, self.cancel_order(order.ticket)))
        return results

    def status(self) -> dict[str, Any]:
        return {"mode": self.mode, "connected": self.is_connected(), "ping_ms": self.ping_ms(),
                "last_error": self.last_error}

    @staticmethod
    def validate_stops(direction: str, sl: float | None, tp: float | None, bid: float, ask: float,
                       spec: SymbolSpec) -> str | None:
        """SL/TP must sit on the correct side of the closing price, beyond the stops level."""
        gap = spec.stops_level * spec.point
        if direction == "BUY":
            if sl and sl >= bid - gap:
                return f"SL {sl} must be below bid {bid} - stops level"
            if tp and tp <= bid + gap:
                return f"TP {tp} must be above bid {bid} + stops level"
        else:
            if sl and sl <= ask + gap:
                return f"SL {sl} must be above ask {ask} + stops level"
            if tp and tp >= ask - gap:
                return f"TP {tp} must be below ask {ask} - stops level"
        return None
