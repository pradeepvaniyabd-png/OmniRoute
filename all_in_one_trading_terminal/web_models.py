"""
web_models.py — Validated request bodies for the web API.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from config import (
    EXECUTION_MODES,
    STRATEGY_CODES,
)


# --------------------------------------------------------------------------- #
# Request bodies
# --------------------------------------------------------------------------- #
class Body(BaseModel):
    model_config = {"extra": "forbid", "str_strip_whitespace": True}


class LoginBody(Body):
    password: str = Field(min_length=1, max_length=256)


class EmptyBody(Body):
    pass


class TradeBody(Body):
    symbol: str = Field(min_length=2, max_length=24)
    direction: Literal["BUY", "SELL"]
    order_kind: Literal["MARKET", "LIMIT", "STOP"] = "MARKET"
    entry_price: float | None = Field(None, gt=0)
    risk_percent: float = Field(gt=0, le=10)
    sl_mode: Literal["atr", "pips", "structure"] = "atr"
    sl_value: float = Field(1.5, ge=0, le=1_000_000)
    tp1_rr: float | None = Field(None, gt=0, le=50)
    tp2_rr: float | None = Field(None, gt=0, le=100)
    override_news: bool = False

    @field_validator("direction", "order_kind", mode="before")
    @classmethod
    def _upper(cls, value: Any) -> Any:
        return value.upper() if isinstance(value, str) else value

    @field_validator("sl_mode", mode="before")
    @classmethod
    def _lower(cls, value: Any) -> Any:
        return value.lower() if isinstance(value, str) else value


class ModifyBody(Body):
    sl: float | None = Field(None, gt=0)
    tp: float | None = Field(None, gt=0)


class RiskBody(Body):
    risk_percent: float = Field(gt=0, le=10)


class ModeBody(Body):
    mode: Literal[EXECUTION_MODES]  # type: ignore[valid-type]


class ToggleBody(Body):
    enabled: bool


class StrategiesBody(Body):
    strategies: list[str] = Field(min_length=1, max_length=len(STRATEGY_CODES))

    @field_validator("strategies")
    @classmethod
    def _known(cls, value: list[str]) -> list[str]:
        unknown = sorted(set(value) - set(STRATEGY_CODES))
        if unknown:
            raise ValueError(f"unknown strategies: {', '.join(unknown)}")
        return list(dict.fromkeys(value))


class TelegramBody(Body):
    token: str | None = Field(None, max_length=200)
    channel: str | None = Field(None, max_length=128)
    admin: str | None = Field(None, max_length=128)


class ConfirmBody(Body):
    confirm: Literal[True]


class ResetBody(Body):
    confirm: Literal[True]
    balance: float | None = Field(None, gt=0, le=1_000_000_000)
    clear_history: bool = False


class BacktestBody(Body):
    """Strategy Lab run request. Omitted fields fall back to the terminal's .env settings."""

    symbol: str = Field(min_length=2, max_length=24)
    source: str | None = Field(None, max_length=200)
    start: str = Field(min_length=8, max_length=32)
    end: str = Field(min_length=8, max_length=32)
    starting_balance: float | None = Field(None, ge=100, le=1_000_000_000)
    risk_percent: float | None = Field(None, gt=0, le=10)
    setups: list[str] | None = Field(None, max_length=len(STRATEGY_CODES))
    min_score: float | None = Field(None, ge=0, le=10)
    require_killzone: bool | None = None
    allow_counter_htf: bool | None = None
    tp1_rr: float | None = Field(None, ge=0.1, le=20)
    tp2_rr: float | None = Field(None, ge=0.2, le=50)
    tp1_close_percent: float | None = Field(None, ge=0, le=100)
    breakeven_trigger_r: float | None = Field(None, ge=0, le=50)
    trailing_start_r: float | None = Field(None, ge=0, le=50)
    trailing_mode: Literal["atr", "points", "structure"] | None = None
    trailing_atr_mult: float | None = Field(None, ge=0.1, le=20)
    max_daily_loss_percent: float | None = Field(None, ge=0.1, le=100)
    max_open_positions: int | None = Field(None, ge=1, le=100)
    max_positions_per_symbol: int | None = Field(None, ge=1, le=100)
    max_trades_per_day: int | None = Field(None, ge=1, le=1000)
    allow_hedging: bool | None = None
    loss_cooldown_minutes: int | None = Field(None, ge=0, le=100_000)
    spread_points: float | None = Field(None, ge=0, le=1_000_000)
    slippage_points: float | None = Field(None, ge=0, le=100_000)
    commission_per_lot: float | None = Field(None, ge=0, le=1000)
    quote_to_usd: float | None = Field(None, gt=0, le=1_000_000_000)
    monte_carlo_runs: int | None = Field(None, ge=0, le=20_000)
    seed: int | None = Field(None, ge=0, le=2**31 - 1)
    align: Literal["auto", "utc", "ny_close"] | None = None
    csv_utc_offset_hours: float | None = Field(None, ge=-14, le=14)
    dxy_source: str | None = Field(None, max_length=200)

    @field_validator("setups")
    @classmethod
    def known_setups(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        unknown = [code for code in value if code not in STRATEGY_CODES]
        if unknown:
            raise ValueError(f"unknown setup(s): {', '.join(unknown)}")
        if not value:
            raise ValueError("enable at least one setup")
        return list(dict.fromkeys(value))

    def params(self) -> dict[str, Any]:
        return {key: value for key, value in self.model_dump().items() if value is not None}


class HistoryUploadBody(Body):
    filename: str = Field(min_length=1, max_length=120)
    content: str = Field(min_length=1, max_length=64 * 1024 * 1024)
    utc_offset_hours: float = Field(0.0, ge=-14, le=14)
