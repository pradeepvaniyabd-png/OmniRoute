"""
backtest_engine.py — Event-driven backtester that replays the live trading logic.

Pipeline
  1. Signals — ``QuantStrategyEngine.analyze()`` runs at every closed LTF bar exactly like the
     live scanner (same multi-timeframe windows, ``now`` = bar close, bid/ask = next open ±
     half spread).  Bars are analysed in parallel worker processes (``BACKTEST_WORKERS``) with
     a single-process fallback.
  2. Execution — a bar-by-bar simulation applies the live gates (setup, expiry, score,
     killzone, position limits, hedging, daily trade limit, loss cool-down, spread, daily-loss
     circuit breaker), ``calculate_position_size``, market / limit fills with spread, slippage
     and commission, and the live ``PositionProtector`` (TP1 partial, breakeven, trailing).
  3. Report — the live journal analytics (``analytics.build_report``) plus grade / setup /
     exit breakdowns, the signal funnel and a Monte Carlo risk study.

Intrabar path: every candle is walked open → adverse extreme → favourable extreme → close
for the open exposure ("worst case first"), so a candle that touches both the stop and the
target is booked as a loss.  News blackouts are not simulated (no historical calendar).
"""

from __future__ import annotations

import logging
import math
import multiprocessing
import os
import pickle
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Mapping, MutableMapping, Sequence
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from analytics import breakdown, build_report
from broker_types import PositionInfo, SymbolSpec, Tick
from config import (
    STRATEGY_CODES,
    TIMEFRAME_MINUTES,
    ConfigError,
    RiskSettings,
    Settings,
    StrategySettings,
    canonical_symbol,
    paper_spec_for,
    pip_size_for,
    symbol_value,
    timeframe_delta,
)
from history import (
    YAHOO_MAX_DAYS,
    HistoryError,
    as_utc,
    default_source,
    describe_frame,
    guess_symbol_timeframe,
    history_dir,
    list_csv_files,
    load_history,
    parse_source,
    resample,
)
from quant_strategy_engine import (
    MIN_BARS,
    QuantStrategyEngine,
    TradeSignal,
    calculate_position_size,
    compute_atr,
    detect_swings,
)
from risk_management import ManagedTradeState, PositionProtector

log = logging.getLogger("backtest")

UTC = timezone.utc
FINAL_STATUSES = frozenset({"EXECUTED", "REJECTED", "EXPIRED"})
MIN_PARALLEL_BARS = 600
MAX_SIM_BARS = 600_000
MAX_TRADES_IN_RESULT = 5000
EQUITY_POINTS = 1500
APPROX_USD_RATES = {"EUR": 1.08, "GBP": 1.27, "AUD": 0.66, "NZD": 0.61, "CAD": 0.73, "CHF": 1.12,
                    "JPY": 0.0066, "XAU": 2350.0, "XAG": 28.0}
CRYPTO_BASES = ("BTC", "ETH", "SOL", "XRP", "BNB", "ADA", "DOGE", "LTC")


class BacktestError(RuntimeError):
    """The backtest cannot run (bad parameters, no data …)."""


class BacktestCancelled(RuntimeError):
    """Raised inside a run when the user cancelled it."""


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class BacktestConfig:
    symbol: str
    start: datetime
    end: datetime
    source: str
    starting_balance: float
    strategy: StrategySettings
    risk: RiskSettings
    ltf: str
    mtf: str
    htf: str
    spread_points: float
    slippage_points: float = 0.0
    commission_per_lot: float = 0.0
    quote_to_usd: float | None = None
    monte_carlo_runs: int = 1000
    seed: int = 7
    align: str = "auto"  # auto | utc | ny_close
    csv_utc_offset_hours: float = 0.0
    dxy_source: str = "auto"  # auto | none | <source>
    workers: int = 0
    params: dict[str, Any] = field(default_factory=dict)

    @property
    def is_crypto(self) -> bool:
        return self.symbol.startswith(CRYPTO_BASES)

    def to_params(self) -> dict[str, Any]:
        """Effective parameters (stored with the run, shown in the Lab)."""
        r, s = self.risk, self.strategy
        return {
            "symbol": self.symbol, "source": self.source, "start": self.start.isoformat(),
            "end": self.end.isoformat(), "timeframes": f"{self.htf}/{self.mtf}/{self.ltf}",
            "starting_balance": self.starting_balance, "risk_percent": r.risk_percent,
            "max_risk_percent": r.max_risk_percent, "max_daily_loss_percent": r.max_daily_loss_percent,
            "setups": list(s.enabled), "min_score": s.min_score_to_trade,
            "require_killzone": s.require_killzone, "allow_counter_htf": s.allow_counter_htf,
            "tp1_rr": r.tp1_rr, "tp2_rr": r.tp2_rr, "tp1_close_percent": r.tp1_close_percent,
            "breakeven_trigger_r": r.breakeven_trigger_r, "trailing_start_r": r.trailing_start_r,
            "trailing_mode": r.trailing_mode, "trailing_atr_mult": r.trailing_atr_mult,
            "max_open_positions": r.max_open_positions, "max_positions_per_symbol": r.max_positions_per_symbol,
            "max_trades_per_day": r.max_trades_per_day, "allow_hedging": r.allow_hedging,
            "loss_cooldown_minutes": r.loss_cooldown_minutes, "spread_points": self.spread_points,
            "slippage_points": self.slippage_points, "commission_per_lot": self.commission_per_lot,
            "monte_carlo_runs": self.monte_carlo_runs, "seed": self.seed, "align": self.align,
            "csv_utc_offset_hours": self.csv_utc_offset_hours, "dxy_source": self.dxy_source,
        }


def _parse_moment(value: Any, name: str, end_of_day: bool = False) -> datetime:
    if isinstance(value, datetime):
        return as_utc(value)
    text = str(value or "").strip()
    if not text:
        raise ConfigError(f"{name} is required (YYYY-MM-DD)")
    try:
        moment = as_utc(text)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{name} '{text}' is not a valid date (YYYY-MM-DD)") from exc
    if end_of_day and len(text) <= 10:
        moment += timedelta(days=1)  # an end *date* includes that whole day
    return moment


def _number(params: Mapping[str, Any], key: str, default: float, lo: float, hi: float,
            cast: Callable[[Any], Any] = float) -> Any:
    raw = params.get(key)
    if raw is None or raw == "":
        return cast(default)
    try:
        value = cast(raw)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{key} must be a number") from exc
    if isinstance(value, float) and not math.isfinite(value):
        raise ConfigError(f"{key} must be a finite number")
    if value < lo or value > hi:
        raise ConfigError(f"{key} must be between {lo:g} and {hi:g}")
    return value


def _flag(params: Mapping[str, Any], key: str, default: bool) -> bool:
    raw = params.get(key)
    if raw is None or raw == "":
        return bool(default)
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def build_config(settings: Settings, params: Mapping[str, Any]) -> BacktestConfig:
    """Validate request parameters and merge them over the terminal's settings."""
    params = dict(params or {})
    symbol = canonical_symbol(params.get("symbol") or (settings.symbols[0] if settings.symbols else ""))
    if not symbol:
        raise ConfigError("symbol is required")
    if not paper_spec_for(symbol).get("tradeable", True):
        raise ConfigError(f"{symbol} is an index and cannot be traded")
    start = _parse_moment(params.get("start"), "start")
    end = _parse_moment(params.get("end"), "end", end_of_day=True)
    now = datetime.now(UTC)
    end = min(end, now)
    if end <= start:
        raise ConfigError("the end date must be after the start date")
    ltf_minutes = TIMEFRAME_MINUTES[settings.ltf]
    if (end - start) / timedelta(minutes=ltf_minutes) > MAX_SIM_BARS:
        raise ConfigError(f"range too long for {settings.ltf} bars — max {MAX_SIM_BARS:,} candles")
    source = str(params.get("source") or default_source(settings, symbol)).strip()
    try:
        parse_source(source)
    except HistoryError as exc:
        raise ConfigError(str(exc)) from exc

    setups = params.get("setups")
    if setups is None or setups == []:
        enabled = tuple(settings.strategy.enabled)
    else:
        if isinstance(setups, str):
            setups = [part.strip() for part in setups.split(",")]
        enabled = tuple(dict.fromkeys(str(code) for code in setups if code))
        unknown = [code for code in enabled if code not in STRATEGY_CODES]
        if unknown:
            raise ConfigError(f"unknown setup(s) {', '.join(unknown)} ({', '.join(STRATEGY_CODES)})")
    if not enabled:
        raise ConfigError("enable at least one setup")
    base_strategy = settings.strategy
    min_score = _number(params, "min_score", base_strategy.min_score_to_trade, 0.0, 10.0)
    strategy = replace(
        base_strategy, enabled=enabled, min_score_to_trade=min_score,
        a_plus_score=max(min_score, base_strategy.a_plus_score),
        require_killzone=_flag(params, "require_killzone", base_strategy.require_killzone),
        allow_counter_htf=_flag(params, "allow_counter_htf", base_strategy.allow_counter_htf))

    r = settings.risk
    risk_percent = _number(params, "risk_percent", r.risk_percent, 0.01, 10.0)
    tp1 = _number(params, "tp1_rr", r.tp1_rr, 0.1, 20.0)
    tp2 = _number(params, "tp2_rr", r.tp2_rr, 0.2, 50.0)
    if tp2 < tp1:
        raise ConfigError("tp2_rr must be at least tp1_rr")
    trailing_mode = str(params.get("trailing_mode") or r.trailing_mode).lower()
    if trailing_mode not in ("atr", "points", "structure"):
        raise ConfigError("trailing_mode must be atr, points or structure")
    risk = replace(
        r, risk_percent=risk_percent, max_risk_percent=max(r.max_risk_percent, risk_percent),
        max_daily_loss_percent=_number(params, "max_daily_loss_percent", r.max_daily_loss_percent, 0.1, 100.0),
        max_open_positions=_number(params, "max_open_positions", r.max_open_positions, 1, 100, int),
        max_positions_per_symbol=_number(params, "max_positions_per_symbol", r.max_positions_per_symbol, 1, 100, int),
        max_trades_per_day=_number(params, "max_trades_per_day", r.max_trades_per_day, 1, 1000, int),
        allow_hedging=_flag(params, "allow_hedging", r.allow_hedging),
        loss_cooldown_minutes=_number(params, "loss_cooldown_minutes", r.loss_cooldown_minutes, 0, 100_000, int),
        tp1_rr=tp1, tp2_rr=tp2,
        tp1_close_percent=_number(params, "tp1_close_percent", r.tp1_close_percent, 0.0, 100.0),
        breakeven_trigger_r=_number(params, "breakeven_trigger_r", r.breakeven_trigger_r, 0.0, 50.0),
        trailing_start_r=_number(params, "trailing_start_r", r.trailing_start_r, 0.0, 50.0),
        trailing_mode=trailing_mode,
        trailing_atr_mult=_number(params, "trailing_atr_mult", r.trailing_atr_mult, 0.1, 20.0))

    default_spread = float(settings.paper.spread_points.get(symbol, paper_spec_for(symbol)["spread_points"]))
    align = str(params.get("align") or "auto").lower()
    if align not in ("auto", "utc", "ny_close"):
        raise ConfigError("align must be auto, utc or ny_close")
    quote_rate = params.get("quote_to_usd")
    workers_default = getattr(settings.app, "backtest_workers", 0)
    return BacktestConfig(
        symbol=symbol, start=start, end=end, source=source,
        starting_balance=_number(params, "starting_balance", settings.paper.starting_balance, 100.0, 1e9),
        strategy=strategy, risk=risk, ltf=settings.ltf, mtf=settings.mtf, htf=settings.htf,
        spread_points=_number(params, "spread_points", default_spread, 0.0, 1e6),
        slippage_points=_number(params, "slippage_points", 0.0, 0.0, 1e5),
        commission_per_lot=_number(params, "commission_per_lot", settings.paper.commission_per_lot, 0.0, 1000.0),
        quote_to_usd=None if quote_rate in (None, "") else _number(params, "quote_to_usd", 1.0, 1e-9, 1e9),
        monte_carlo_runs=_number(params, "monte_carlo_runs", 1000, 0, 20_000, int),
        seed=_number(params, "seed", 7, 0, 2**31 - 1, int), align=align,
        csv_utc_offset_hours=_number(params, "csv_utc_offset_hours", 0.0, -14.0, 14.0),
        dxy_source=str(params.get("dxy_source") or "auto").strip(),
        workers=_number(params, "workers", workers_default, 0, 64, int),
        params={k: v for k, v in params.items() if k not in ("workers",)})


def resolve_workers(requested: int, bars: int) -> int:
    if bars < MIN_PARALLEL_BARS:
        return 1
    if requested and requested > 0:
        return max(1, min(int(requested), 64))
    return max(1, min(8, (os.cpu_count() or 2) - 1))


def warmup_span(cfg: BacktestConfig) -> timedelta:
    """History needed before ``start`` so every timeframe window is full on the first bar."""
    s = cfg.strategy
    minutes = max(s.ltf_bars * TIMEFRAME_MINUTES[cfg.ltf], s.mtf_bars * TIMEFRAME_MINUTES[cfg.mtf],
                  s.htf_bars * TIMEFRAME_MINUTES[cfg.htf], 60 * TIMEFRAME_MINUTES[s.crt_timeframe],
                  200 * TIMEFRAME_MINUTES[s.time_candle_timeframe])
    days = minutes / 1440.0 * (1.0 if cfg.is_crypto else 7.0 / 5.0) + 3.0
    return timedelta(days=min(150.0, days))


# --------------------------------------------------------------------------- #
# Signal generation (phase 1)
# --------------------------------------------------------------------------- #
class SignalScanner:
    """Replays the live scanner on historical windows (one analysis per closed LTF bar)."""

    def __init__(self, symbol: str, base: pd.DataFrame, frames: Mapping[str, pd.DataFrame],
                 dxy: pd.DataFrame | None, strategy: StrategySettings, risk: RiskSettings,
                 ltf: str, mtf: str, htf: str, half_spread: float):
        self.symbol = symbol
        self.engine = QuantStrategyEngine(strategy, risk, ltf, mtf, htf)
        self.base = base
        self.frames = dict(frames)
        self.dxy = dxy
        self.ltf, self.mtf, self.htf = ltf, mtf, htf
        self.half = half_spread
        s = strategy
        counts: dict[str, int] = {}
        counts[mtf] = s.mtf_bars
        counts[htf] = s.htf_bars
        counts.setdefault(s.crt_timeframe, 60)
        if "time_candle_breakout" in s.enabled:
            counts.setdefault(s.time_candle_timeframe, 200)
        self.counts = counts
        self.ltf_count = s.ltf_bars
        self.crt_tf = s.crt_timeframe
        self.tc_tf = s.time_candle_timeframe if "time_candle_breakout" in s.enabled else None
        self.opens = base["open"].to_numpy(dtype=float)
        self.close_ns = (base.index + timeframe_delta(ltf)).as_unit("ns").asi8
        self.frame_close_ns = {tf: (frame.index + timeframe_delta(tf)).as_unit("ns").asi8
                               for tf, frame in self.frames.items()}
        self.dxy_close_ns = ((dxy.index + timeframe_delta(htf)).as_unit("ns").asi8
                             if dxy is not None and not dxy.empty else None)

    def _window(self, frame: pd.DataFrame, closes: np.ndarray, now_ns: int, count: int) -> pd.DataFrame:
        # the live feed returns ``count`` bars including the forming one → count-1 closed bars
        end = int(np.searchsorted(closes, now_ns, side="right"))
        return frame.iloc[max(0, end - max(1, count - 1)):end]

    def frame_for(self, tf: str, now_ns: int) -> pd.DataFrame:
        if tf == self.ltf and tf not in self.frames:
            end = int(np.searchsorted(self.close_ns, now_ns, side="right"))
            return self.base.iloc[max(0, end - max(1, self.counts.get(tf, self.ltf_count) - 1)):end]
        return self._window(self.frames[tf], self.frame_close_ns[tf], now_ns, self.counts.get(tf, 200))

    def scan(self, i: int) -> list[TradeSignal]:
        if i + 1 >= len(self.base):
            return []
        now_ns = int(self.close_ns[i])
        now = pd.Timestamp(now_ns, unit="ns", tz=UTC).to_pydatetime()
        ltf_window = self.base.iloc[max(0, i + 1 - max(1, self.ltf_count - 1)):i + 1]
        mtf_window = self.frame_for(self.mtf, now_ns)
        htf_window = self.frame_for(self.htf, now_ns)
        crt_window = self.frame_for(self.crt_tf, now_ns)
        tc_window = self.frame_for(self.tc_tf, now_ns) if self.tc_tf else None
        dxy_window = None
        if self.dxy_close_ns is not None:
            dxy_window = self._window(self.dxy, self.dxy_close_ns, now_ns, self.engine.cfg.htf_bars)
        next_open = float(self.opens[i + 1])
        analysis = self.engine.analyze(
            self.symbol, ltf_window, mtf_window, htf_window, crt_df=crt_window,
            time_candle_df=tc_window, dxy_df=dxy_window, now=now,
            bid=next_open - self.half, ask=next_open + self.half)
        return analysis.signals


_SCANNER: SignalScanner | None = None


def _lower_priority() -> None:
    """Scan workers yield the CPU to the live trading engine running in the main process."""
    try:
        if os.name == "nt":
            import ctypes

            below_normal = 0x00004000
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), below_normal)
        else:
            os.nice(10)
    except (OSError, AttributeError, ValueError):
        pass


def _pool_init(scanner: SignalScanner) -> None:
    global _SCANNER
    _SCANNER = scanner
    _lower_priority()
    logging.getLogger().setLevel(logging.WARNING)


def _pool_scan(positions: list[int]) -> list[tuple[int, list[TradeSignal]]]:
    if _SCANNER is None:
        raise RuntimeError("scanner not initialised in worker")
    return [(i, _SCANNER.scan(i)) for i in positions]


def scan_signals(scanner: SignalScanner, positions: Sequence[int], workers: int,
                 progress: Callable[[float], None], cancelled: Callable[[], bool]) -> dict[int, list[TradeSignal]]:
    """Signals per LTF bar index; parallel when it pays off, single process otherwise."""
    results: dict[int, list[TradeSignal]] = {}
    todo = list(positions)
    total = len(todo)
    if not total:
        progress(1.0)
        return results
    done = 0
    if workers > 1 and total >= MIN_PARALLEL_BARS:
        chunks = [chunk.tolist() for chunk in np.array_split(np.asarray(todo), min(total, workers * 8)) if len(chunk)]
        remaining = set(range(len(chunks)))
        pool: ProcessPoolExecutor | None = None
        try:
            pool = ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context("spawn"),
                                       initializer=_pool_init, initargs=(scanner,))
            futures = {pool.submit(_pool_scan, chunk): k for k, chunk in enumerate(chunks)}
            for future in as_completed(futures):
                if cancelled():
                    raise BacktestCancelled("cancelled")
                for i, signals in future.result():
                    results[i] = signals
                k = futures[future]
                remaining.discard(k)
                done += len(chunks[k])
                progress(done / total)
            pool.shutdown(wait=True)
            return results
        except BacktestCancelled:
            if pool is not None:
                pool.shutdown(wait=False, cancel_futures=True)
            raise
        except (BrokenProcessPool, OSError, pickle.PicklingError, ImportError, AttributeError, EOFError) as exc:
            log.warning("Parallel signal scan unavailable (%s) — continuing in one process", exc)
            if pool is not None:
                pool.shutdown(wait=False, cancel_futures=True)
            todo = [i for k in sorted(remaining) for i in chunks[k]]
    for i in todo:
        if cancelled():
            raise BacktestCancelled("cancelled")
        results[i] = scanner.scan(i)
        done += 1
        if done % 25 == 0:
            progress(done / total)
    progress(1.0)
    return results


def killzone_mask(close_index: pd.DatetimeIndex, strategy: StrategySettings) -> np.ndarray:
    """``True`` where a bar closing at that time is inside a killzone (as ``active_killzones``)."""
    local = close_index.tz_convert(ZoneInfo(strategy.killzone_timezone))
    seconds = local.hour * 3600 + local.minute * 60 + local.second
    mask = np.zeros(len(close_index), dtype=bool)
    for window in strategy.killzones:
        start = window.start.hour * 3600 + window.start.minute * 60 + window.start.second
        end = window.end.hour * 3600 + window.end.minute * 60 + window.end.second
        inside = ((seconds >= start) & (seconds < end)) if start <= end else ((seconds >= start) | (seconds < end))
        mask |= np.asarray(inside, dtype=bool)
    return mask


def bars_to_scan(base: pd.DataFrame, first: int, last: int, cfg: BacktestConfig) -> list[int]:
    """LTF bars whose close can produce a tradeable signal.

    With the killzone filter on, a signal is only accepted when its anchor bar closed inside
    a killzone and it is still valid (anchor close + SETUP_EXPIRY_BARS), so bars more than
    ``setup_expiry_bars`` after every killzone can be skipped without changing any trade.
    """
    last = min(last, len(base) - 2)  # a signal needs the next bar's open to execute
    if last < first:
        return []
    if not cfg.strategy.require_killzone:
        return list(range(first, last + 1))
    closes = base.index + timeframe_delta(cfg.ltf)
    kz = killzone_mask(closes, cfg.strategy).astype(np.int64)
    span = max(0, int(cfg.strategy.setup_expiry_bars))
    cumulative = np.concatenate(([0], np.cumsum(kz)))
    idx = np.arange(len(base))
    lo = np.maximum(0, idx - span)
    recent = cumulative[idx + 1] - cumulative[lo]
    return [int(i) for i in range(first, last + 1) if recent[i] > 0]


# --------------------------------------------------------------------------- #
# Simulation (phase 2)
# --------------------------------------------------------------------------- #
@dataclass
class SimPosition:
    id: int
    sig: TradeSignal
    direction: str
    order_type: str
    entry: float
    fill: float
    opened_at: datetime
    volume: float
    volume_open: float
    sl: float
    initial_sl: float
    tp1: float
    tp2: float
    risk_amount: float
    risk_percent: float
    commission: float
    state: ManagedTradeState
    realized: float = 0.0
    partial_volume: float = 0.0
    events: list[str] = field(default_factory=list)
    mae_r: float = 0.0
    mfe_r: float = 0.0
    bar_opened: int = 0

    @property
    def sign(self) -> float:
        return 1.0 if self.direction == "BUY" else -1.0


@dataclass
class SimOrder:
    id: int
    sig: TradeSignal
    direction: str
    kind: str  # MARKET (queued for next open) | LIMIT
    entry: float
    sl: float
    tp1: float
    tp2: float
    volume: float
    risk_amount: float
    risk_percent: float
    placed_at: datetime
    valid_until: datetime | None

    @property
    def sign(self) -> float:
        return 1.0 if self.direction == "BUY" else -1.0


class Simulator:
    """Bar-by-bar replay of the worker's execution, protection and risk rules."""

    def __init__(self, cfg: BacktestConfig, base: pd.DataFrame, signals: Mapping[int, list[TradeSignal]],
                 first: int, last: int, notes: list[str]):
        self.cfg = cfg
        self.base = base
        self.signals = signals
        self.first, self.last = first, last
        self.notes = notes
        self.symbol = cfg.symbol
        spec = paper_spec_for(cfg.symbol)
        self.digits = int(spec["digits"])
        self.point = 10.0 ** -self.digits
        self.contract = float(spec["contract_size"])
        self.base_ccy, self.quote_ccy = str(spec["base"]), str(spec["quote"])
        self.spec = SymbolSpec(name=cfg.symbol, digits=self.digits, point=self.point, tick_size=self.point,
                               tick_value=self.point * self.contract, contract_size=self.contract,
                               volume_min=float(spec["volume_min"]), volume_max=float(spec["volume_max"]),
                               volume_step=float(spec["volume_step"]), currency_base=self.base_ccy,
                               currency_profit=self.quote_ccy, description="Backtest")
        self.half = cfg.spread_points * self.point / 2.0
        self.slip = cfg.slippage_points * self.point
        self.protector = PositionProtector(cfg.risk)
        self.risk = cfg.risk
        self.ltf_delta = timeframe_delta(cfg.ltf)
        # plain Python floats: faster scalar maths and JSON-safe results
        self.opens = base["open"].to_numpy(dtype=float).tolist()
        self.highs = base["high"].to_numpy(dtype=float).tolist()
        self.lows = base["low"].to_numpy(dtype=float).tolist()
        self.closes = base["close"].to_numpy(dtype=float).tolist()
        self.times = list(base.index.to_pydatetime())
        self.atr = compute_atr(base, cfg.strategy.atr_period).tolist()
        tz = ZoneInfo(cfg.risk.daily_reset_timezone)
        shifted = base.index.tz_convert(tz) - pd.Timedelta(hours=cfg.risk.daily_reset_hour)
        self.trading_days = [d.isoformat() for d in shifted.date]
        self.max_spread = symbol_value(cfg.risk.max_spread_points, cfg.symbol, cfg.risk.default_max_spread_points)
        self._swings_ready = False
        # account / book
        self.balance = cfg.starting_balance
        self.positions: list[SimPosition] = []
        self.orders: list[SimOrder] = []
        self.queued: list[SimOrder] = []
        self.trades: list[dict[str, Any]] = []
        self.equity_points: list[tuple[datetime, float, float]] = []
        self.ledger: dict[str, dict[str, Any]] = {}
        self.breaker_days: list[dict[str, Any]] = []
        self.counters: Counter[str] = Counter()
        self.next_id = 1
        self.bar = first
        self.day: str | None = None
        self.day_equity = self.day_balance = cfg.starting_balance
        self.halted = False
        self.trades_today = 0
        self.last_loss_at: datetime | None = None
        self.bars_in_market = 0
        self._warned_conversion = False

    # ------------------------------------------------------------ money --
    def conversion(self, price: float) -> float:
        if self.quote_ccy == "USD":
            return 1.0
        if self.base_ccy == "USD":
            return 1.0 / price if price > 0 else 0.0
        if self.cfg.quote_to_usd:
            return float(self.cfg.quote_to_usd)
        if not self._warned_conversion:
            self._warned_conversion = True
            self.notes.append(f"{self.quote_ccy}→USD converted at an approximate fixed rate "
                              f"({APPROX_USD_RATES.get(self.quote_ccy, 1.0)}); set quote_to_usd for accuracy.")
        return APPROX_USD_RATES.get(self.quote_ccy, 1.0)

    def profit(self, direction: str, volume: float, entry: float, exit_price: float) -> float:
        sign = 1.0 if direction == "BUY" else -1.0
        return (exit_price - entry) * sign * self.contract * volume * self.conversion(exit_price)

    def exit_quote(self, direction: str, mid: float) -> float:
        return mid - self.half if direction == "BUY" else mid + self.half

    def equity(self, mid: float) -> float:
        return self.balance + sum(self.profit(p.direction, p.volume_open, p.fill, self.exit_quote(p.direction, mid))
                                  for p in self.positions)

    # ------------------------------------------------------------- loop --
    def run(self, cancelled: Callable[[], bool], progress: Callable[[float], None]) -> None:
        total = max(1, self.last - self.first + 1)
        for i in range(self.first, self.last + 1):
            if (i - self.first) % 2000 == 0:
                if cancelled():
                    raise BacktestCancelled("cancelled")
                progress((i - self.first) / total)
            self.bar = i
            t_open = self.times[i]
            o, h, lo, c = self.opens[i], self.highs[i], self.lows[i], self.closes[i]
            self._roll_day(i, o)
            for order in self.queued:
                self._open_position(order, self._market_fill(order, o), t_open, i, order.entry)
            self.queued = []
            self._expire_orders(t_open)
            if self.positions or self.orders:
                self.bars_in_market += bool(self.positions)
                self._walk_bar(i, o, h, lo, c)
            elif not self.halted:
                self._check_breaker(o, o, t_open)
            t_close = t_open + self.ltf_delta
            self.equity_points.append((t_close, round(self.equity(c), 2), round(self.balance, 2)))
            self._on_signals(i, t_close)
        self._finish()
        progress(1.0)

    def _roll_day(self, i: int, mid: float) -> None:
        day = self.trading_days[i]
        if day != self.day:
            self.day = day
            self.day_equity = self.equity(mid)
            self.day_balance = self.balance
            self.halted = False
            self.trades_today = 0

    def _expire_orders(self, now: datetime) -> None:
        keep = []
        for order in self.orders:
            if order.valid_until is not None and now >= order.valid_until:
                self.counters["orders_expired"] += 1
                self._ledger_note(order.sig.signal_id, "order expired unfilled")
            else:
                keep.append(order)
        self.orders = keep

    # ------------------------------------------------------- intrabar --
    def _walk_bar(self, i: int, o: float, h: float, lo: float, c: float) -> None:
        exposure = sum(p.sign * p.volume_open for p in self.positions) + sum(od.sign * od.volume for od in self.orders)
        path = (o, lo, h, c) if exposure >= 0 else (o, h, lo, c)
        t_open = self.times[i]
        for k in range(3):
            when = t_open + self.ltf_delta * (k + 1) / 3
            self._segment(path[k], path[k + 1], when)
            if not self.positions and not self.orders:
                break

    def _hit(self, p: float, b: float, trigger: float, below: bool) -> float | None:
        if below:
            if p <= trigger:
                return p
            return trigger if b <= trigger else None
        if p >= trigger:
            return p
        return trigger if b >= trigger else None

    def _next_event(self, p: float, b: float) -> tuple[float, int, str, Any] | None:
        best: tuple[float, int, float, str, Any] | None = None

        def consider(price: float | None, priority: int, kind: str, item: Any) -> None:
            nonlocal best
            if price is None:
                return
            key = (abs(price - p), priority)
            if best is None or key < (best[0], best[1]):
                best = (key[0], priority, price, kind, item)

        for pos in self.positions:
            if pos.direction == "BUY":
                consider(self._hit(p, b, pos.sl + self.half, True), 0, "sl", pos)
                if not pos.state.tp1_hit and pos.tp1:
                    consider(self._hit(p, b, pos.tp1 + self.half, False), 2, "tp1", pos)
                consider(self._hit(p, b, pos.tp2 + self.half, False), 3, "tp2", pos)
            else:
                consider(self._hit(p, b, pos.sl - self.half, False), 0, "sl", pos)
                if not pos.state.tp1_hit and pos.tp1:
                    consider(self._hit(p, b, pos.tp1 - self.half, True), 2, "tp1", pos)
                consider(self._hit(p, b, pos.tp2 - self.half, True), 3, "tp2", pos)
        for order in self.orders:
            if order.direction == "BUY":
                consider(self._hit(p, b, order.entry - self.half, True), 1, "fill", order)
            else:
                consider(self._hit(p, b, order.entry + self.half, False), 1, "fill", order)
        if best is None:
            return None
        return best[2], best[1], best[3], best[4]

    def _segment(self, a: float, b: float, when: datetime) -> None:
        p = a
        for _ in range(64):
            event = self._next_event(p, b)
            target = event[0] if event is not None else b
            if self._check_breaker(p, target, when):
                return
            if event is None:
                break
            price, _, kind, item = event
            p = price
            if kind == "sl":
                self._stop_out(item, p, when)
            elif kind == "tp2":
                self._take_profit(item, p, when)
            elif kind == "tp1":
                self._tp1(item, p, when)
            else:
                self._fill_limit(item, p, when)
        for pos in list(self.positions):
            self._track_excursion(pos, b)
            self._protect(pos, b, when)

    # --------------------------------------------------------- breaker --
    def _limit_equity(self) -> float:
        reference = {"equity": self.day_equity, "balance": self.day_balance,
                     "max": max(self.day_equity, self.day_balance)}.get(self.risk.daily_loss_reference, self.day_equity)
        return reference * (1.0 - self.risk.max_daily_loss_percent / 100.0)

    def _check_breaker(self, p: float, target: float, when: datetime) -> bool:
        if self.halted or self.risk.max_daily_loss_percent <= 0:
            return False
        limit = self._limit_equity()
        if self.equity(p) <= limit:
            breach = p
        elif self.positions and self.equity(target) <= limit:
            lo_price, hi_price = p, target  # equity is monotonic between events
            for _ in range(40):
                mid = (lo_price + hi_price) / 2.0
                if self.equity(mid) <= limit:
                    hi_price = mid
                else:
                    lo_price = mid
            breach = hi_price
        else:
            return False
        self._trip_breaker(breach, when)
        return True

    def _trip_breaker(self, mid: float, when: datetime) -> None:
        self.halted = True
        equity = self.equity(mid)
        self.breaker_days.append({"day": self.day, "time": when.isoformat(), "equity": round(equity, 2),
                                  "limit_pct": self.risk.max_daily_loss_percent})
        for pos in list(self.positions):
            price = self.exit_quote(pos.direction, mid) - pos.sign * self.slip
            self._close(pos, price, when, "CIRCUIT_BREAKER")
        for order in self.orders + self.queued:
            self._ledger_note(order.sig.signal_id, "order cancelled by the circuit breaker")
        self.counters["orders_cancelled"] += len(self.orders) + len(self.queued)
        self.orders, self.queued = [], []

    # ------------------------------------------------------------ fills --
    def _market_fill(self, order: SimOrder, mid: float) -> float:
        quote = mid + self.half if order.direction == "BUY" else mid - self.half
        return quote + order.sign * self.slip

    def _fill_limit(self, order: SimOrder, mid: float, when: datetime) -> None:
        self.orders.remove(order)
        trigger = order.entry - self.half if order.direction == "BUY" else order.entry + self.half
        if order.direction == "BUY":
            price = order.entry if mid >= trigger - 1e-12 else min(order.entry, mid + self.half)
        else:
            price = order.entry if mid <= trigger + 1e-12 else max(order.entry, mid - self.half)
        self.counters["orders_filled"] += 1
        self._open_position(order, price, when, self.bar, order.entry)

    def _open_position(self, order: SimOrder, fill: float, when: datetime, bar: int, entry: float) -> None:
        commission = float(self.cfg.commission_per_lot * order.volume)
        fill, entry = float(fill), float(entry)
        self.balance -= commission
        pos = SimPosition(
            id=order.id, sig=order.sig, direction=order.direction, order_type=order.kind,
            entry=entry, fill=fill, opened_at=when, volume=order.volume, volume_open=order.volume,
            sl=order.sl, initial_sl=order.sl, tp1=order.tp1, tp2=order.tp2,
            risk_amount=order.risk_amount, risk_percent=order.risk_percent, commission=commission,
            state=ManagedTradeState(order.id, self.symbol, order.direction, fill, order.sl, order.tp1,
                                    order.tp2, order.id), bar_opened=bar)
        self.positions.append(pos)

    # ------------------------------------------------------------ exits --
    def _stop_out(self, pos: SimPosition, mid: float, when: datetime) -> None:
        trigger = pos.sl + self.half if pos.direction == "BUY" else pos.sl - self.half
        crossed = abs(mid - trigger) <= 1e-12 * max(1.0, abs(trigger))
        price = pos.sl if crossed else self.exit_quote(pos.direction, mid)
        price -= pos.sign * self.slip
        if pos.state.trailing_active:
            reason = "TRAIL"
        elif pos.state.be_moved:
            reason = "BE"
        else:
            reason = "SL"
        self._close(pos, price, when, reason)

    def _take_profit(self, pos: SimPosition, mid: float, when: datetime) -> None:
        quote = self.exit_quote(pos.direction, mid)
        price = pos.tp2 if (quote - pos.tp2) * pos.sign <= 1e-12 * max(1.0, abs(pos.tp2)) else quote
        self._close(pos, price, when, "TP")

    def _tp1(self, pos: SimPosition, mid: float, when: datetime) -> None:
        if pos.direction == "BUY":
            bid = max(pos.tp1, mid - self.half)
            tick = Tick(self.symbol, when, bid, bid + 2 * self.half)
        else:
            ask = min(pos.tp1, mid + self.half)
            tick = Tick(self.symbol, when, ask - 2 * self.half, ask)
        self._track_excursion(pos, mid)
        self._protect(pos, mid, when, tick)
        pos.state.tp1_hit = True  # the protector books TP1 once per position

    def _close(self, pos: SimPosition, price: float, when: datetime, reason: str) -> None:
        price = float(price)
        gross = self.profit(pos.direction, pos.volume_open, pos.fill, price)
        self.balance += gross
        pos.realized += gross
        self.positions.remove(pos)
        net = pos.realized - pos.commission
        sig = pos.sig
        pip = pip_size_for(self.symbol, self.point, self.digits)
        r_multiple = net / pos.risk_amount if pos.risk_amount > 0 else None
        self.trades.append({
            "id": pos.id, "signal_id": sig.signal_id, "symbol": self.symbol, "direction": pos.direction,
            "order_type": pos.order_type, "strategy": sig.strategy, "setup": sig.setup,
            "timeframe": sig.timeframe, "grade": sig.grade, "score": sig.score,
            "confluences": list(sig.confluences), "status": "CLOSED", "volume": pos.volume,
            "entry_price": round(pos.entry, self.digits), "fill_price": round(pos.fill, self.digits),
            "exit_price": round(price, self.digits), "sl_initial": round(pos.initial_sl, self.digits),
            "sl_final": round(pos.sl, self.digits), "tp1": round(pos.tp1, self.digits),
            "tp2": round(pos.tp2, self.digits), "tp1_hit": pos.state.tp1_hit,
            "be_moved": pos.state.be_moved, "trailing_active": pos.state.trailing_active,
            "partial_pnl": round(pos.realized - gross, 2), "commission": round(pos.commission, 2),
            "pnl": round(net, 2), "pips": round((price - pos.fill) * pos.sign / pip, 1) if pip else None,
            "r_multiple": round(r_multiple, 3) if r_multiple is not None else None,
            "risk_amount": round(pos.risk_amount, 2), "risk_percent": round(pos.risk_percent, 3),
            "opened_at": pos.opened_at.isoformat(), "closed_at": when.isoformat(),
            "close_reason": reason, "mae_r": round(pos.mae_r, 2), "mfe_r": round(pos.mfe_r, 2),
            "bars_held": max(0, self.bar - pos.bar_opened + 1),
            "killzones": list(sig.meta.get("killzones") or []), "events": list(pos.events),
        })
        if net < 0:
            self.last_loss_at = when

    def _track_excursion(self, pos: SimPosition, mid: float) -> None:
        risk = abs(pos.fill - pos.initial_sl)
        if risk <= 0:
            return
        progress = (self.exit_quote(pos.direction, mid) - pos.fill) * pos.sign / risk
        pos.mae_r = min(pos.mae_r, progress)
        pos.mfe_r = max(pos.mfe_r, progress)

    # -------------------------------------------------------- protector --
    def _structure_level(self, direction: str, price: float, bar: int) -> float | None:
        if not self._swings_ready:
            swings = detect_swings(self.base, self.cfg.strategy.swing_left, self.cfg.strategy.swing_right)
            self._swing_lows = [(s.confirmed_pos, s.price) for s in swings if s.kind == "low"]
            self._swing_highs = [(s.confirmed_pos, s.price) for s in swings if s.kind == "high"]
            self._swings_ready = True
        pool = self._swing_lows if direction == "BUY" else self._swing_highs
        found: list[float] = []
        for confirmed, level in reversed(pool):
            if confirmed > bar:
                continue
            if (level < price) if direction == "BUY" else (level > price):
                found.append(level)
                if len(found) == 5:
                    break
        if not found:
            return None
        buffer = self.cfg.strategy.sl_buffer_atr * float(self.atr[bar])
        return max(found) - buffer if direction == "BUY" else min(found) + buffer

    def _protect(self, pos: SimPosition, mid: float, when: datetime, tick: Tick | None = None) -> None:
        if pos not in self.positions:
            return
        tick = tick or Tick(self.symbol, when, mid - self.half, mid + self.half)
        info = PositionInfo(ticket=pos.id, identifier=pos.id, symbol=self.symbol, direction=pos.direction,
                            volume=pos.volume_open, price_open=pos.fill, sl=pos.sl, tp=pos.tp2,
                            price_current=mid, profit=0.0, swap=0.0, time_utc=pos.opened_at, magic=0,
                            comment="")
        prev = max(0, self.bar - 1)
        atr = float(self.atr[prev]) if self.atr[prev] > 0 else None
        structure = None
        if self.risk.trailing_mode == "structure":
            structure = self._structure_level(pos.direction, tick.bid if pos.direction == "BUY" else tick.ask, prev)
        decision = self.protector.evaluate(pos.state, info, tick, self.spec, atr, structure)
        price = tick.bid if pos.direction == "BUY" else tick.ask
        if decision.mark_tp1 and not pos.state.tp1_hit:
            volume = decision.partial_close_volume
            if volume:
                exit_price = price - pos.sign * self.slip
                gross = self.profit(pos.direction, volume, pos.fill, exit_price)
                self.balance += gross
                pos.realized += gross
                pos.volume_open = round(pos.volume_open - volume, 6)
                pos.partial_volume += volume
            pos.state.tp1_hit = True
            pos.events.append("TP1")
        if decision.new_sl is not None:
            pos.sl = decision.new_sl
            for event in decision.events:
                if event == "BREAKEVEN" and not pos.state.be_moved:
                    pos.events.append("BE")
                elif event == "TRAILING_ON" and not pos.state.trailing_active:
                    pos.events.append("TRAIL")
            pos.state.be_moved = pos.state.be_moved or decision.mark_be
            pos.state.trailing_active = pos.state.trailing_active or decision.mark_trailing
        elif decision.mark_be and not pos.state.be_moved:
            pos.state.be_moved = True

    # ---------------------------------------------------------- signals --
    def _ledger_note(self, signal_id: str, note: str) -> None:
        entry = self.ledger.get(signal_id)
        if entry is not None:
            entry["note"] = note

    def _mark(self, sig: TradeSignal, status: str, reason: str) -> None:
        entry = self.ledger[sig.signal_id]
        entry["status"], entry["reason"] = status, reason

    def _on_signals(self, i: int, now: datetime) -> None:
        for sig in self.signals.get(i, ()):
            entry = self.ledger.get(sig.signal_id)
            if entry is not None and entry["status"] in FINAL_STATUSES:
                continue
            if entry is None:
                self.ledger[sig.signal_id] = {"status": "NEW", "reason": "", "grade": sig.grade,
                                              "setup": sig.setup, "direction": sig.direction,
                                              "score": sig.score, "time": now.isoformat()}
            decision = self._gate(sig, now)
            if decision is not None:
                self._mark(sig, *decision)
                continue
            self._execute(sig, i, now)

    def _gate(self, sig: TradeSignal, now: datetime) -> tuple[str, str] | None:
        s, r = self.cfg.strategy, self.risk
        if sig.setup not in s.enabled:
            return "REJECTED", "strategy disabled"
        if now > sig.valid_until:
            return "EXPIRED", "setup expired"
        if sig.score < s.min_score_to_trade:
            return "REJECTED", f"score below {s.min_score_to_trade:.1f}"
        if s.require_killzone and not (sig.factors.get("killzone") or {}).get("ok"):
            return "REJECTED", "outside killzone"
        if self.halted:
            return "SKIPPED", "daily loss circuit breaker active"
        book = ([(p.direction, 1) for p in self.positions] + [(o.direction, 1) for o in self.orders]
                + [(o.direction, 1) for o in self.queued])
        if len(book) >= r.max_positions_per_symbol:
            return "SKIPPED", "max positions for symbol reached"
        if len(book) >= r.max_open_positions:
            return "SKIPPED", "max open positions reached"
        if not r.allow_hedging and any(direction != sig.direction for direction, _ in book):
            return "SKIPPED", "opposite position open (hedging disabled)"
        if self.trades_today >= r.max_trades_per_day:
            return "SKIPPED", "daily trade limit reached"
        if (r.loss_cooldown_minutes > 0 and self.last_loss_at is not None
                and now - self.last_loss_at < timedelta(minutes=r.loss_cooldown_minutes)):
            return "SKIPPED", "cool-down after a losing trade"
        if self.max_spread > 0 and self.cfg.spread_points > self.max_spread:
            return "SKIPPED", f"spread {self.cfg.spread_points:.0f} > {self.max_spread:.0f} pts"
        return None

    def _execute(self, sig: TradeSignal, i: int, now: datetime) -> None:
        r = self.risk
        sign = 1.0 if sig.direction == "BUY" else -1.0
        market = sig.order_type == "MARKET"
        entry = sig.entry
        distance = (entry - sig.stop_loss) * sign
        if distance <= 0:
            self._mark(sig, "REJECTED", "price moved through the stop")
            return
        tp1 = self.spec.normalize_price(entry + sign * distance * r.tp1_rr)
        tp2 = self.spec.normalize_price(entry + sign * distance * r.tp2_rr)
        equity = self.equity(self.closes[i])
        loss_per_lot = abs(self.profit(sig.direction, 1.0, entry, sig.stop_loss)) or None
        size = calculate_position_size(
            equity, r.risk_percent, entry, sig.stop_loss, tick_size=self.point,
            tick_value=self.point * self.contract * self.conversion(entry), volume_min=self.spec.volume_min,
            volume_max=self.spec.volume_max, volume_step=self.spec.volume_step, loss_per_lot=loss_per_lot,
            max_risk_percent=r.max_risk_percent, allow_min_lot=r.allow_min_lot_override)
        if not size.valid:
            self._mark(sig, "REJECTED", f"position size: {size.reason}")
            return
        order = SimOrder(id=self.next_id, sig=sig, direction=sig.direction, kind="MARKET" if market else "LIMIT",
                         entry=entry, sl=sig.stop_loss, tp1=tp1, tp2=tp2, volume=size.lots,
                         risk_amount=size.actual_risk, risk_percent=size.actual_risk_percent,
                         placed_at=now, valid_until=None if market else sig.valid_until)
        self.next_id += 1
        self.trades_today += 1
        if market:
            self.queued.append(order)
            self.counters["market_orders"] += 1
        else:
            self.orders.append(order)
            self.counters["limit_orders"] += 1
        self._mark(sig, "EXECUTED", "market order" if market else "limit order placed")

    # ----------------------------------------------------------- finish --
    def _finish(self) -> None:
        if not self.times:
            return
        i = min(self.last, len(self.times) - 1)
        when = self.times[i] + self.ltf_delta
        mid = self.closes[i]
        for pos in list(self.positions):
            self._close(pos, self.exit_quote(pos.direction, mid), when, "END")
        if self.orders or self.queued:
            self.counters["orders_cancelled"] += len(self.orders) + len(self.queued)
        self.orders, self.queued = [], []
        if self.equity_points:
            self.equity_points[-1] = (self.equity_points[-1][0], round(self.balance, 2), round(self.balance, 2))


# --------------------------------------------------------------------------- #
# Statistics
# --------------------------------------------------------------------------- #
def downsample(points: Sequence[Any], limit: int = EQUITY_POINTS) -> list[Any]:
    if len(points) <= limit:
        return list(points)
    step = len(points) / float(limit)
    picked = [points[int(k * step)] for k in range(limit)]
    picked[-1] = points[-1]
    return picked


def monte_carlo(r_multiples: Sequence[float], risk_percent: float, runs: int = 1000, seed: int = 7,
                thresholds: Iterable[float] = (10.0, 20.0, 30.0)) -> dict[str, Any]:
    """Bootstrap the trade sequence (R multiples × risk %) to see the spread of outcomes."""
    values = np.asarray([float(r) for r in r_multiples if r is not None and math.isfinite(float(r))])
    if runs <= 0:
        return {"available": False, "reason": "disabled"}
    if len(values) < 5:
        return {"available": False, "reason": "needs at least 5 closed trades"}
    rng = np.random.default_rng(seed)
    samples = rng.choice(values, size=(runs, len(values)), replace=True)
    growth = np.clip(1.0 + samples * risk_percent / 100.0, 0.0, None)
    curve = np.cumprod(growth, axis=1)
    final = (curve[:, -1] - 1.0) * 100.0
    peaks = np.maximum.accumulate(np.concatenate([np.ones((runs, 1)), curve], axis=1), axis=1)[:, 1:]
    max_dd = ((1.0 - curve / peaks) * 100.0).max(axis=1)
    losing = samples < 0
    streaks = np.zeros(runs, dtype=int)
    current = np.zeros(runs, dtype=int)
    for column in losing.T:
        current = np.where(column, current + 1, 0)
        streaks = np.maximum(streaks, current)

    def pct(arr: np.ndarray) -> dict[str, float]:
        return {f"p{q}": round(float(np.percentile(arr, q)), 2) for q in (5, 25, 50, 75, 95)}

    counts, edges = np.histogram(final, bins=24)
    return {
        "available": True, "runs": int(runs), "trades": int(len(values)), "risk_percent": risk_percent,
        "final_return_pct": pct(final), "max_drawdown_pct": pct(max_dd),
        "losing_streak": {"p50": int(np.percentile(streaks, 50)), "p95": int(np.percentile(streaks, 95))},
        "prob_profit": round(float((final > 0).mean() * 100.0), 1),
        "prob_drawdown_over": {f"{t:g}": round(float((max_dd >= t).mean() * 100.0), 1) for t in thresholds},
        "histogram": [{"from": round(float(edges[k]), 2), "to": round(float(edges[k + 1]), 2),
                       "count": int(counts[k])} for k in range(len(counts))],
    }


def _ratio_stats(equity: pd.Series, periods_per_year: float) -> dict[str, float | None]:
    daily = equity.resample("1D").last().dropna()
    returns = daily.pct_change().dropna()
    if len(returns) < 5 or float(returns.std()) == 0.0:
        return {"sharpe": None, "sortino": None}
    sharpe = float(returns.mean() / returns.std() * math.sqrt(periods_per_year))
    downside = returns[returns < 0]
    sortino = (float(returns.mean() / downside.std() * math.sqrt(periods_per_year))
               if len(downside) > 1 and float(downside.std()) > 0 else None)
    return {"sharpe": round(sharpe, 2), "sortino": round(sortino, 2) if sortino is not None else None}


def build_result(cfg: BacktestConfig, sim: Simulator, base: pd.DataFrame, scanned: int,
                 timing: dict[str, float], notes: list[str], data_info: dict[str, Any]) -> dict[str, Any]:
    trades = sim.trades
    equity_points = [{"ts": ts.isoformat(), "equity": eq, "balance": bal} for ts, eq, bal in sim.equity_points]
    report = build_report(trades, equity_points, cfg.starting_balance, cfg.strategy.killzones,
                          cfg.strategy.killzone_timezone)
    stats = dict(report["stats"])
    final_equity = sim.balance
    net = final_equity - cfg.starting_balance
    days = max(1e-9, (cfg.end - cfg.start).total_seconds() / 86400.0)
    rs = [t["r_multiple"] for t in trades if t.get("r_multiple") is not None]
    curve = pd.Series([p[1] for p in sim.equity_points],
                      index=pd.DatetimeIndex([p[0] for p in sim.equity_points], tz=UTC)) if sim.equity_points else pd.Series(dtype=float)
    ratios = _ratio_stats(curve, 365.0 if cfg.is_crypto else 252.0) if len(curve) else {"sharpe": None, "sortino": None}
    years = days / 365.25
    cagr = ((final_equity / cfg.starting_balance) ** (1.0 / years) - 1.0) * 100.0 if years >= 0.25 and final_equity > 0 else None
    total_bars = max(1, sim.last - sim.first + 1)
    stats.update({
        "starting_balance": round(cfg.starting_balance, 2), "final_equity": round(final_equity, 2),
        "net_profit": round(net, 2), "return_pct": round(net / cfg.starting_balance * 100.0, 2),
        "cagr_pct": round(cagr, 2) if cagr is not None else None,
        "avg_r": round(float(np.mean(rs)), 3) if rs else 0.0,
        "median_r": round(float(np.median(rs)), 3) if rs else 0.0,
        "trades_per_week": round(len(trades) / (days / 7.0), 2) if days >= 1 else None,
        "exposure_pct": round(sim.bars_in_market / total_bars * 100.0, 1),
        "avg_bars_held": round(float(np.mean([t["bars_held"] for t in trades])), 1) if trades else None,
        "breaker_days": len(sim.breaker_days), **ratios,
    })
    drawdown = []
    peak = -math.inf
    for ts, eq, _ in sim.equity_points:
        peak = max(peak, eq)
        drawdown.append({"ts": ts.isoformat(), "dd_pct": round((eq - peak) / peak * 100.0, 3) if peak > 0 else 0.0})
    ledger = list(sim.ledger.values())
    statuses = Counter(entry["status"] for entry in ledger)
    reasons: dict[str, Counter[str]] = {"REJECTED": Counter(), "SKIPPED": Counter(), "EXPIRED": Counter()}
    for entry in ledger:
        if entry["status"] in reasons:
            reasons[entry["status"]][entry["reason"] or "—"] += 1
    by_grade_signals = Counter(entry["grade"] for entry in ledger)
    funnel = {
        "bars_scanned": scanned, "signals": len(ledger), "executed": statuses.get("EXECUTED", 0),
        "rejected": statuses.get("REJECTED", 0), "skipped": statuses.get("SKIPPED", 0),
        "expired": statuses.get("EXPIRED", 0), "market_orders": sim.counters["market_orders"],
        "limit_orders": sim.counters["limit_orders"], "limit_filled": sim.counters["orders_filled"],
        "orders_expired": sim.counters["orders_expired"], "orders_cancelled": sim.counters["orders_cancelled"],
        "reasons": {status: [{"reason": k, "count": v} for k, v in counter.most_common(12)]
                    for status, counter in reasons.items()},
        "signals_by_grade": dict(by_grade_signals),
    }
    setup_names = {code: QuantStrategyEngine.SETUP_NAMES.get(code, code) for code in STRATEGY_CODES}
    if len(trades) > MAX_TRADES_IN_RESULT:
        notes.append(f"Only the last {MAX_TRADES_IN_RESULT:,} of {len(trades):,} trades are listed.")
    mc = monte_carlo(rs, cfg.risk.risk_percent, cfg.monte_carlo_runs, cfg.seed)
    summary = {
        "symbol": cfg.symbol, "source": cfg.source, "start": cfg.start.isoformat(), "end": cfg.end.isoformat(),
        "trades": stats.get("total_trades", 0), "net_profit": stats["net_profit"], "return_pct": stats["return_pct"],
        "win_rate": stats.get("win_rate"), "profit_factor": stats.get("profit_factor"),
        "max_dd_pct": stats.get("max_dd_pct"), "expectancy_r": stats["avg_r"], "sharpe": stats.get("sharpe"),
        "final_equity": stats["final_equity"], "bars": data_info.get("bars_simulated"),
        "mc_p95_dd": (mc.get("max_drawdown_pct") or {}).get("p95") if mc.get("available") else None,
        "mc_prob_profit": mc.get("prob_profit") if mc.get("available") else None,
        "synthetic": parse_source(cfg.source)[0] == "synthetic",
        "risk_percent": cfg.risk.risk_percent, "setups": list(cfg.strategy.enabled),
    }
    return {
        "summary": summary, "stats": stats, "long": report["long"], "short": report["short"],
        "equity": downsample(equity_points), "drawdown": downsample(drawdown),
        "monthly": report["monthly"], "daily": report["daily"][-400:],
        "by_grade": breakdown(trades, lambda t: t.get("grade")),
        "by_setup": breakdown(trades, lambda t: setup_names.get(t.get("setup"), t.get("setup"))),
        "by_exit": breakdown(trades, lambda t: t.get("close_reason")),
        "by_session": report["by_session"], "by_hour": report["by_hour"], "by_weekday": report["by_weekday"],
        "funnel": funnel, "monte_carlo": mc, "breakers": sim.breaker_days[-100:],
        "trades": trades[-MAX_TRADES_IN_RESULT:], "notes": notes, "config": cfg.to_params(),
        "data": data_info, "timing": timing,
    }


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
ProgressFn = Callable[[str, float, str], None]


class Backtester:
    """Load data → scan signals → simulate → report.  ``run()`` is blocking."""

    def __init__(self, settings: Settings, cfg: BacktestConfig, *, progress: ProgressFn | None = None,
                 cancelled: Callable[[], bool] | None = None,
                 signal_cache: MutableMapping[str, Any] | None = None, mt5_broker: Any = None,
                 http_client: Any = None):
        self.settings = settings
        self.cfg = cfg
        self._progress = progress or (lambda phase, pct, message: None)
        self._cancelled = cancelled or (lambda: False)
        self.cache = signal_cache
        self.mt5_broker = mt5_broker
        self.http = http_client
        self.notes: list[str] = []

    def progress(self, phase: str, pct: float, message: str) -> None:
        self._progress(phase, max(0.0, min(100.0, pct)), message)

    def check(self) -> None:
        if self._cancelled():
            raise BacktestCancelled("cancelled")

    # ------------------------------------------------------------- data --
    def _fetch_start(self) -> datetime:
        start = self.cfg.start - warmup_span(self.cfg)
        kind = parse_source(self.cfg.source)[0]
        if kind == "yahoo":
            oldest = datetime.now(UTC) - timedelta(days=YAHOO_MAX_DAYS.get(self.cfg.ltf, 59) - 1)
            if start < oldest:
                start = oldest
        return start

    def load(self) -> tuple[pd.DataFrame, pd.DataFrame | None]:
        cfg = self.cfg
        self.progress("data", 2, f"Loading {cfg.ltf} history for {cfg.symbol} ({cfg.source})…")
        base = load_history(cfg.source, cfg.symbol, cfg.ltf, self._fetch_start(), cfg.end,
                            settings=self.settings, mt5_broker=self.mt5_broker, client=self.http,
                            csv_utc_offset_hours=cfg.csv_utc_offset_hours,
                            progress=lambda f: self.progress("data", 2 + 6 * f, "Downloading history…"),
                            cancelled=self._cancelled)
        self.check()
        dxy = None
        dxy_source = self._dxy_source()
        if cfg.strategy.dxy_filter and dxy_source:
            try:
                dxy = load_history(dxy_source, cfg.strategy.dxy_symbol, cfg.htf, self._fetch_start(), cfg.end,
                                   settings=self.settings, mt5_broker=self.mt5_broker, client=self.http,
                                   csv_utc_offset_hours=cfg.csv_utc_offset_hours)
            except HistoryError as exc:
                self.notes.append(f"DXY history unavailable ({exc}).")
                dxy = None
        return base, dxy

    def _dxy_source(self) -> str | None:
        spec = (self.cfg.dxy_source or "auto").strip()
        if spec.lower() in ("none", "off", ""):
            return None
        if spec.lower() != "auto":
            return spec
        kind = parse_source(self.cfg.source)[0]
        dxy_symbol = canonical_symbol(self.cfg.strategy.dxy_symbol)
        if kind in ("yahoo", "binance"):
            feed = self.settings.paper.data_sources.get(dxy_symbol, "")
            return feed if feed.startswith(("yahoo:", "binance:")) else "yahoo:DX-Y.NYB"
        if kind == "mt5":
            return f"mt5:{dxy_symbol}"
        if kind == "csv":
            for row in list_csv_files(history_dir(self.settings)):
                if guess_symbol_timeframe(row["name"])[0] == dxy_symbol:
                    return f"csv:{row['name']}"
        return None

    # -------------------------------------------------------------- run --
    def run(self) -> dict[str, Any]:
        cfg = self.cfg
        started = time.monotonic()
        base, dxy = self.load()
        if len(base) < MIN_BARS + 5:
            raise BacktestError(f"only {len(base)} {cfg.ltf} candles available — need more history")
        strategy = cfg.strategy
        if strategy.dxy_filter and dxy is None:
            if strategy.dxy_required:
                self.notes.append("DXY is REQUIRED in your settings but no DXY history was found — the "
                                  "backtest ignores that requirement (live trading would skip these trades).")
            else:
                self.notes.append("No DXY history — the DXY confluence point is not scored in this backtest.")
            strategy = replace(strategy, dxy_filter=False, dxy_required=False)
            self.cfg = cfg = replace(cfg, strategy=strategy)
        kind = parse_source(cfg.source)[0]
        if kind == "synthetic":
            self.notes.append("SYNTHETIC data — a random market for demos and testing. Results say nothing "
                              "about real performance; import MT5/CSV history for a real test.")
        self.notes.append("News blackouts are not simulated (no historical calendar) — live results "
                          "around red-folder news will differ.")
        align = cfg.align if cfg.align != "auto" else ("ny_close" if kind in ("mt5", "csv") else "utc")
        frames: dict[str, pd.DataFrame] = {}
        for tf in {cfg.mtf, cfg.htf, strategy.crt_timeframe, strategy.time_candle_timeframe}:
            if tf == cfg.ltf:
                frames[tf] = base
            elif TIMEFRAME_MINUTES[tf] > TIMEFRAME_MINUTES[cfg.ltf]:
                frames[tf] = resample(base, tf, align)
            else:
                raise BacktestError(f"{tf} is below the {cfg.ltf} base timeframe")
        start_ts = pd.Timestamp(cfg.start)
        end_ts = pd.Timestamp(cfg.end)
        closes = base.index + timeframe_delta(cfg.ltf)
        first = int(np.searchsorted(base.index, start_ts, side="left"))
        last = int(np.searchsorted(closes, end_ts, side="right")) - 1
        if last - first < 20:
            raise BacktestError("fewer than 20 candles inside the selected range")
        warm_bars = first
        if warm_bars < strategy.ltf_bars:
            self.notes.append(f"Only {warm_bars} warm-up candles before the start date (recommended "
                              f"{strategy.ltf_bars}+); the first days may differ from live.")
        if cfg.start < base.index[0].to_pydatetime():
            self.notes.append(f"History starts {base.index[0]:%Y-%m-%d} — later than the requested start.")
        point = 10.0 ** -int(paper_spec_for(cfg.symbol)["digits"])
        half = cfg.spread_points * point / 2.0
        max_spread = symbol_value(cfg.risk.max_spread_points, cfg.symbol, cfg.risk.default_max_spread_points)
        if max_spread > 0 and cfg.spread_points > max_spread:
            self.notes.append(f"Spread {cfg.spread_points:g} pts is above MAX_SPREAD {max_spread:g} pts — every "
                              "signal is skipped, exactly as live trading would.")
        positions = bars_to_scan(base, first, last, cfg)
        data_info = {"source": cfg.source, "timeframe": cfg.ltf, "align": align,
                     "bars_total": int(len(base)), "bars_simulated": int(last - first + 1),
                     "warmup_bars": int(warm_bars), "dxy": dxy is not None, **describe_frame(base)}
        self.check()
        load_s = time.monotonic() - started

        # phase 1 — signals
        scanner = SignalScanner(cfg.symbol, base, frames, dxy, strategy, cfg.risk, cfg.ltf, cfg.mtf, cfg.htf, half)
        key = self._cache_key(base, dxy, strategy, half, align)
        signals = self.cache.get(key) if self.cache is not None else None
        workers = resolve_workers(cfg.workers, len(positions))
        scan_started = time.monotonic()
        if signals is None:
            self.progress("signals", 10, f"Scanning {len(positions):,} candles for setups"
                          + (f" on {workers} cores…" if workers > 1 else "…"))
            signals = scan_signals(
                scanner, positions, workers,
                lambda f: self.progress("signals", 10 + 78 * f, f"Scanning candles for setups… {f * 100:.0f}%"),
                self._cancelled)
            if self.cache is not None:
                self.cache[key] = signals
        else:
            self.progress("signals", 88, "Re-using the signal scan of an identical earlier run…")
        scan_s = time.monotonic() - scan_started

        # phase 2 — execution
        self.check()
        self.progress("simulation", 89, "Simulating orders, stops and targets…")
        sim_started = time.monotonic()
        sim = Simulator(cfg, base, signals, first, last, self.notes)
        sim.run(self._cancelled, lambda f: self.progress("simulation", 89 + 8 * f, "Simulating trades…"))
        sim_s = time.monotonic() - sim_started
        self.progress("report", 97, "Building the report…")
        timing = {"load_s": round(load_s, 2), "scan_s": round(scan_s, 2), "sim_s": round(sim_s, 2),
                  "total_s": round(time.monotonic() - started, 2), "workers": workers,
                  "cached_scan": bool(scan_s < 0.05 and positions)}
        result = build_result(cfg, sim, base, len(positions), timing, self.notes, data_info)
        self.progress("report", 100, "Done")
        return result

    def _cache_key(self, base: pd.DataFrame, dxy: pd.DataFrame | None, strategy: StrategySettings,
                   half: float, align: str) -> str:
        cfg = self.cfg
        fingerprint = (cfg.symbol, cfg.source, cfg.ltf, cfg.mtf, cfg.htf, align, round(half, 12),
                       cfg.risk.tp1_rr, cfg.risk.tp2_rr, repr(strategy), len(base),
                       str(base.index[0]), str(base.index[-1]), float(base["close"].sum()),
                       None if dxy is None else (len(dxy), float(dxy["close"].sum())))
        return str(hash(fingerprint))


def run_backtest(settings: Settings, params: Mapping[str, Any], **kwargs: Any) -> dict[str, Any]:
    """Convenience wrapper: validate ``params`` and run synchronously."""
    cfg = build_config(settings, params)
    return Backtester(settings, cfg, **kwargs).run()


__all__ = [
    "BacktestCancelled", "BacktestConfig", "BacktestError", "Backtester", "SignalScanner", "Simulator",
    "bars_to_scan", "build_config", "build_result", "killzone_mask", "monte_carlo", "resolve_workers",
    "run_backtest", "scan_signals", "warmup_span", "asdict",
]
