"""
background_worker.py — Multi-threaded trading daemon that syncs Bot, News and Telegram.

Threads
-------
scanner     every SCAN_INTERVAL_SECONDS: pull HTF/MTF/LTF candles, run the strategy on each
            newly closed LTF bar, gate signals (bot state, circuit breaker, news kill-switch,
            killzone, exposure limits, spread) and execute / broadcast them.
protector   every PROTECTOR_INTERVAL_SECONDS: broker watchdog + reconnect, account snapshot,
            daily-drawdown circuit breaker, TP1 partials / breakeven / trailing, pending-order
            fills & expiry, closed-trade P&L journaling, equity curve.
news        every NEWS_LOOP_SECONDS: Forex Factory refresh, morning digest, 15-min pre-news
            warnings, per-symbol news locks and optional pre-news position protection.
supervisor  restarts any loop thread that dies.
telegram    asyncio dispatcher thread owned by TelegramBroadcaster.

The web terminal (server.py) runs one worker per process; a file lock guarantees a single
trading worker per data directory. ``python background_worker.py`` runs the same engine headless
(VPS mode) — add ``--start`` to enable trading immediately.
"""

from __future__ import annotations

import argparse
import atexit
import copy
import logging
import os
import signal
import sys
import threading
import time
import traceback
from collections import deque
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import pandas as pd

from config import (
    STRATEGY_CODES,
    Settings,
    canonical_symbol,
    get_settings,
    setup_logging,
)
from database import Database
from forex_factory_engine import ForexFactoryEngine
from mt5_execution_engine import (
    AccountInfo,
    BrokerAdapter,
    BrokerError,
    BrokerUnavailableError,
    DailyDrawdownGuard,
    ManagedTradeState,
    PendingOrderInfo,
    PositionInfo,
    PositionProtector,
    create_broker,
)
from quant_strategy_engine import (
    FeatureSet,
    MarketAnalysis,
    QuantStrategyEngine,
    closed_bars,
    prepare_ohlcv,
)
from telegram_broadcaster import (
    TelegramBroadcaster,
    format_status_alert,
)

from worker_common import FINAL_SIGNAL_STATUSES, NOISY_LOGGERS, RUNTIME_KEY, UTC, log, utc_now  # noqa: F401
from worker_controls import ControlsMixin
from worker_news import NewsMixin
from worker_protector import ProtectorMixin
from worker_scanner import ScannerMixin
from worker_tools import WebToolsMixin


# --------------------------------------------------------------------------- #
# Infrastructure
# --------------------------------------------------------------------------- #
class WorkerLockError(RuntimeError):
    """Another trading worker already owns this data directory."""


class SingleInstanceLock:
    """Exclusive, crash-safe OS file lock (released automatically if the process dies)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._handle: Any = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+", encoding="utf-8")
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise WorkerLockError(
                f"Another trading worker is already running for this data folder ({self.path}). "
                "Close the other dashboard / headless worker first.") from exc
        handle.seek(0)
        handle.truncate()
        handle.write(f"{os.getpid()}\n")
        handle.flush()
        self._handle = handle

    def release(self) -> None:
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            handle.close()


class MemoryLogHandler(logging.Handler):
    """Ring buffer for the dashboard + persistent copy of INFO+ records in SQLite."""

    def __init__(self, db: Database | None, capacity: int = 1500, db_level: int = logging.INFO):
        super().__init__(level=logging.DEBUG)
        self.records: deque[dict[str, Any]] = deque(maxlen=capacity)
        self.db = db
        self.db_level = db_level
        self._tls = threading.local()
        self._buffer_lock = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        if record.name.startswith(NOISY_LOGGERS) or getattr(self._tls, "busy", False):
            return
        self._tls.busy = True
        try:
            message = record.getMessage()
            if record.exc_info and record.exc_info[0] is not None:
                message += " | " + "".join(
                    traceback.format_exception_only(record.exc_info[0], record.exc_info[1])).strip()
            entry = {"ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="seconds"),
                     "level": record.levelname, "source": record.name, "message": message}
            with self._buffer_lock:
                self.records.append(entry)
            if self.db is not None and record.levelno >= self.db_level:
                self.db.insert_log(entry["ts"], entry["level"], entry["source"], entry["message"])
        except Exception:  # noqa: BLE001 - logging must never raise
            pass
        finally:
            self._tls.busy = False

    def tail(self, limit: int = 300, min_level: str | None = None) -> list[dict[str, Any]]:
        order = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "CRITICAL": 50}
        threshold = order.get((min_level or "DEBUG").upper(), 10)
        with self._buffer_lock:
            rows = [r for r in self.records if order.get(r["level"], 0) >= threshold]
        return list(reversed(rows[-limit:]))


@dataclass
class RuntimeConfig:
    """Operator toggles changed from the dashboard (persisted, except bot_enabled)."""

    bot_enabled: bool
    execution_mode: str
    risk_percent: float
    news_auto_pause: bool
    require_killzone: bool
    enabled_strategies: list[str]

    @classmethod
    def load(cls, db: Database, settings: Settings) -> "RuntimeConfig":
        stored = db.kv_get(RUNTIME_KEY) or {}
        risk = float(stored.get("risk_percent", settings.risk.risk_percent))
        strategies = [s for s in stored.get("enabled_strategies", list(settings.strategy.enabled))
                      if s in STRATEGY_CODES]
        mode = stored.get("execution_mode", settings.execution_mode)
        return cls(
            bot_enabled=bool(settings.auto_start_bot),
            execution_mode=mode if mode in ("auto", "signal_only") else settings.execution_mode,
            risk_percent=min(max(risk, 0.01), settings.risk.max_risk_percent),
            news_auto_pause=bool(stored.get("news_auto_pause", settings.news.filter_enabled)),
            require_killzone=bool(stored.get("require_killzone", settings.strategy.require_killzone)),
            enabled_strategies=strategies or list(settings.strategy.enabled))

    def save(self, db: Database) -> None:
        data = asdict(self)
        data.pop("bot_enabled", None)
        db.kv_set(RUNTIME_KEY, data)


# --------------------------------------------------------------------------- #
# Worker
# --------------------------------------------------------------------------- #
class TradingWorker(ScannerMixin, ProtectorMixin, NewsMixin, ControlsMixin, WebToolsMixin):
    """Owns the broker, strategy, news engine and Telegram broadcaster for one process."""

    def __init__(self, settings: Settings, db: Database, *, broker: BrokerAdapter | None = None,
                 telegram: TelegramBroadcaster | None = None, news: ForexFactoryEngine | None = None,
                 acquire_lock: bool = True):
        self.settings = settings
        self.db = db
        self.runtime = RuntimeConfig.load(db, settings)
        self._lock_guard = SingleInstanceLock(settings.app.lock_file) if acquire_lock else None
        self._state_lock = threading.RLock()
        self._stop = threading.Event()
        self._threads: dict[str, threading.Thread] = {}
        self._loops: dict[str, Callable[[], None]] = {}
        self._started = False
        self.log_handler = MemoryLogHandler(db)
        self.broker: BrokerAdapter | None = broker
        self.broker_error: str | None = None
        self.strategy = self._build_strategy()
        self.news = news or ForexFactoryEngine(settings.news, settings.app.cache_dir, db)
        mode_label = "PAPER" if settings.broker_mode == "paper" else "LIVE MT5"
        self.telegram = telegram or TelegramBroadcaster(settings.telegram, db, mode_label=mode_label,
                                                        currency=settings.paper.account_currency)
        self.protector = PositionProtector(settings.risk)
        self.dd_guard = DailyDrawdownGuard(settings.risk, db)

        self._analysis: dict[str, MarketAnalysis] = {}
        self._frames: dict[tuple[str, str], pd.DataFrame] = {}
        self._last_analyzed: dict[str, pd.Timestamp] = {}
        self._broker_symbols: dict[str, str] = {}
        self._managed: dict[int, ManagedTradeState] = {}
        self._known_positions: set[int] | None = None
        self._closing_retries: dict[int, int] = {}
        self._close_reasons: dict[int, str] = {}
        self._news_lock_state: dict[str, bool] = {}
        self._signal_reasons: dict[str, str] = {}
        self._signal_failures: dict[str, int] = {}
        self._dxy_cache: tuple[float, pd.DataFrame | None] = (0.0, None)
        self._chart_cache: dict[tuple[str, str], tuple[float, pd.DataFrame]] = {}
        self._feature_cache: dict[tuple[str, str], tuple[Any, FeatureSet | None]] = {}
        self._throttle: dict[str, float] = {}
        self._positions_cache: list[PositionInfo] = []
        self._orders_cache: list[PendingOrderInfo] = []
        self._account_cache: AccountInfo | None = None
        self._last_equity_log = 0.0
        self._last_quote_refresh = 0.0
        self._startup_reconciled = False
        self._events: deque[dict[str, Any]] = deque(maxlen=400)
        self._event_seq = 0
        self._event_lock = threading.Lock()
        self._was_connected: bool | None = None
        self._tool_cache: dict[tuple[Any, ...], tuple[float, Any]] = {}
        self._state: dict[str, Any] = {
            "started_at": None, "mode": "PAPER" if settings.broker_mode == "paper" else "MT5",
            "broker_connected": False, "broker_error": None, "ping_ms": None, "account": None,
            "drawdown": None, "positions": [], "orders": [], "bot_status": "STARTING",
            "status_reason": "", "news_locks": {}, "news": {}, "symbols": {},
            "last_scan_at": None, "last_protect_at": None,
        }

    # ------------------------------------------------------------- helpers --
    def _build_strategy(self) -> QuantStrategyEngine:
        strategy = replace(self.settings.strategy, enabled=tuple(self.runtime.enabled_strategies))
        return QuantStrategyEngine(strategy, self.settings.risk, self.settings.ltf,
                                   self.settings.mtf, self.settings.htf)

    def _set_state(self, **values: Any) -> None:
        with self._state_lock:
            self._state.update(values)

    def _get_state(self, key: str, default: Any = None) -> Any:
        with self._state_lock:
            return self._state.get(key, default)

    def _set_symbol_state(self, canonical: str, **values: Any) -> None:
        with self._state_lock:
            self._state["symbols"].setdefault(canonical, {}).update(values)

    def _emit(self, kind: str, title: str, detail: str = "", level: str = "info",
              symbol: str | None = None) -> None:
        """Queue a user-facing notification (web bell, toasts). Never raises."""
        try:
            with self._event_lock:
                self._event_seq += 1
                self._events.append({"id": self._event_seq,
                                     "ts": utc_now().isoformat(timespec="seconds"),
                                     "kind": kind, "level": level, "title": title,
                                     "detail": detail, "symbol": symbol})
        except Exception:  # noqa: BLE001 - notifications must never interrupt trading
            log.debug("event emit failed", exc_info=True)

    @property
    def last_event_id(self) -> int:
        with self._event_lock:
            return self._event_seq

    def events_since(self, last_id: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        with self._event_lock:
            items = [dict(event) for event in self._events if event["id"] > int(last_id)]
        return items[-max(1, int(limit)):]

    def _log_throttled(self, key: str, level: int, message: str, *args: Any,
                       interval: float = 60.0) -> None:
        now = time.monotonic()
        if now - self._throttle.get(key, 0.0) >= interval:
            self._throttle[key] = now
            log.log(level, message, *args)

    @property
    def mode(self) -> str:
        return self.broker.mode if self.broker is not None else self._state["mode"]

    def history_broker(self) -> Any:
        """An already-open MT5 connection the Strategy Lab may reuse for history (never shut it down).

        MetaTrader5's Python link is process-wide, so the Lab must share the worker's session
        instead of opening (and later closing) a second one.
        """
        broker = self.broker
        if broker is None:
            return None
        if getattr(broker, "mode", "") == "mt5":
            return broker
        feed = getattr(broker, "feed", None)
        getter = getattr(feed, "mt5_broker", None)
        return getter() if callable(getter) else None

    def _broker_symbol(self, canonical: str) -> str | None:
        name = self._broker_symbols.get(canonical)
        if name or self.broker is None:
            return name
        name = self.broker.resolve_symbol(canonical)
        if name:
            self._broker_symbols[canonical] = name
        return name

    def _canonical_for(self, broker_symbol: str) -> str:
        for canonical, name in self._broker_symbols.items():
            if name == broker_symbol:
                return canonical
        key = canonical_symbol(broker_symbol)
        for canonical in self.settings.symbols:
            if key.startswith(canonical):
                return canonical
        return key

    def live_lock_reason(self) -> str | None:
        """Real-money interlock: automated trading on a non-demo MT5 account needs ALLOW_LIVE_TRADING."""
        if self.settings.broker_mode != "mt5" or self.settings.mt5.allow_live_trading:
            return None
        with self._state_lock:
            account = self._account_cache
        if account is None:
            return None
        mode = (account.trade_mode or "UNKNOWN").upper()
        if mode in ("DEMO", "CONTEST", "PAPER"):
            return None
        return (f"{mode} money account detected — automated trading is locked. "
                "Set ALLOW_LIVE_TRADING=true in .env after a successful demo forward test.")

    # ----------------------------------------------------------- lifecycle --
    def start(self) -> None:
        if self._started:
            return
        if self._lock_guard is not None:
            self._lock_guard.acquire()
        root = logging.getLogger()
        if self.log_handler not in root.handlers:
            root.addHandler(self.log_handler)
        self._started = True
        self._stop.clear()
        self._set_state(started_at=utc_now().isoformat(timespec="seconds"))
        log.info("Trading worker starting — %s mode, symbols %s, %s/%s/%s",
                 self.settings.broker_mode.upper(), ",".join(self.settings.symbols),
                 self.settings.htf, self.settings.mtf, self.settings.ltf)
        try:
            self.db.prune_logs(self.settings.app.log_retention_days)
            self.db.prune_equity(180)
        except Exception:  # noqa: BLE001
            log.exception("Housekeeping failed")
        if self.broker is None:
            try:
                self.broker = create_broker(self.settings, self.db)
            except BrokerUnavailableError as exc:
                self.broker_error = str(exc)
                log.error("Broker unavailable: %s", exc)
        if self.broker is not None:
            try:
                self.broker.connect()
            except Exception:  # noqa: BLE001
                log.exception("Initial broker connection failed (will keep retrying)")
        self.telegram.start()
        self._loops = {"scanner": self._scan_loop, "protector": self._protect_loop,
                       "news": self._news_loop}
        for name, target in self._loops.items():
            self._spawn(name, target)
        self._spawn("supervisor", self._supervisor_loop)
        atexit.register(self.stop)
        self.telegram.alert_admin(format_status_alert(
            "Trading terminal online",
            f"Mode: {self.mode} | Symbols: {', '.join(self.settings.symbols)} | "
            f"Bot: {'RUNNING' if self.runtime.bot_enabled else 'PAUSED'}", "🟢"))

    def stop(self, timeout: float = 10.0) -> None:
        if not self._started:
            return
        log.info("Trading worker stopping")
        self._stop.set()
        current = threading.current_thread()
        for thread in list(self._threads.values()):
            if thread is not current and thread.is_alive():
                thread.join(timeout=timeout / max(1, len(self._threads)))
        try:
            self.telegram.stop(timeout=5.0)
        except Exception:  # noqa: BLE001
            log.exception("Telegram shutdown failed")
        if self.broker is not None:
            try:
                self.broker.shutdown()
            except Exception:  # noqa: BLE001
                log.exception("Broker shutdown failed")
        logging.getLogger().removeHandler(self.log_handler)
        if self._lock_guard is not None:
            self._lock_guard.release()
        self._started = False

    def _spawn(self, name: str, target: Callable[[], None]) -> None:
        thread = threading.Thread(target=self._run_guarded, args=(name, target), daemon=True,
                                  name=f"worker-{name}")
        self._threads[name] = thread
        thread.start()

    def _run_guarded(self, name: str, target: Callable[[], None]) -> None:
        try:
            target()
        except Exception:  # noqa: BLE001
            log.exception("%s thread crashed — supervisor will restart it", name)

    def _loop(self, interval: float, body: Callable[[], None], name: str) -> None:
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                body()
            except BrokerError as exc:
                self._log_throttled(f"{name}-broker", logging.WARNING, "%s cycle: broker error: %s",
                                    name, exc)
            except Exception:  # noqa: BLE001
                log.exception("%s cycle failed", name)
            self._stop.wait(max(0.05, started + interval - time.monotonic()))

    def _scan_loop(self) -> None:
        self._loop(self.settings.scan_interval_seconds, self._scan_cycle, "scanner")

    def _protect_loop(self) -> None:
        self._loop(self.settings.protector_interval_seconds, self._protect_cycle, "protector")

    def _news_loop(self) -> None:
        self._loop(self.settings.news_loop_seconds, self._news_cycle, "news")

    def _supervisor_loop(self) -> None:
        while not self._stop.wait(5.0):
            for name, target in self._loops.items():
                thread = self._threads.get(name)
                if thread is None or not thread.is_alive():
                    log.error("Thread %s is not alive — restarting", name)
                    self._spawn(name, target)

    # -------------------------------------------------------------- queries --
    def get_snapshot(self) -> dict[str, Any]:
        with self._state_lock:
            snapshot = copy.deepcopy(self._state)
        snapshot["runtime"] = asdict(self.runtime)
        snapshot["telegram"] = self.telegram.stats_snapshot()
        snapshot["settings"] = self.settings.public_summary()
        snapshot["now"] = utc_now().isoformat(timespec="seconds")
        snapshot["last_event_id"] = self.last_event_id
        return snapshot

    def get_analysis(self, canonical: str) -> MarketAnalysis | None:
        with self._state_lock:
            return self._analysis.get(canonical)

    def get_chart_data(self, canonical: str, timeframe: str,
                       bars: int) -> tuple[pd.DataFrame, FeatureSet | None]:
        """Latest candles (incl. the forming one) + SMC features on the closed candles."""
        key = (canonical, timeframe)
        with self._state_lock:
            frame = self._frames.get(key)
        if frame is None or frame.empty:
            cached = self._chart_cache.get(key)
            if cached is not None and time.monotonic() - cached[0] < 15.0:
                frame = cached[1]
            elif self.broker is not None and self._get_state("broker_connected"):
                symbol = self._broker_symbol(canonical)
                frame = self.broker.get_rates(symbol, timeframe, max(bars, 120)) if symbol else None
                if frame is not None:
                    self._chart_cache[key] = (time.monotonic(), frame)
        if frame is None or frame.empty:
            return prepare_ohlcv(None), None
        data = prepare_ohlcv(frame).tail(bars)
        closed = closed_bars(data, timeframe, utc_now())
        if len(closed) < 20:
            return data, None
        marker = closed.index[-1]
        cached_features = self._feature_cache.get(key)
        if cached_features is not None and cached_features[0] == marker:
            return data, cached_features[1]
        features = self.strategy.detect_features(closed)
        self._feature_cache[key] = (marker, features)
        return data, features

    def recent_logs(self, limit: int = 300, min_level: str | None = None) -> list[dict[str, Any]]:
        return self.log_handler.tail(limit, min_level)


# --------------------------------------------------------------------------- #
# Headless entry point
# --------------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Headless trading worker (no dashboard)")
    parser.add_argument("--start", action="store_true", help="enable automated trading immediately")
    args = parser.parse_args(argv)
    settings = get_settings()
    setup_logging(settings)
    db = Database(settings.app.db_path)
    worker = TradingWorker(settings, db)
    try:
        worker.start()
    except WorkerLockError as exc:
        log.error("%s", exc)
        db.close()
        return 2
    if args.start:
        worker.start_bot("headless --start")
    stop_event = threading.Event()

    def _shutdown(signum: int, _frame: Any) -> None:
        log.info("Signal %s received — shutting down", signum)
        stop_event.set()

    for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _shutdown)
            except (ValueError, OSError):
                pass
    log.info("Headless worker running (data: %s). Press Ctrl+C to stop.", Path(settings.app.data_dir))
    try:
        while not stop_event.wait(1.0):
            pass
    finally:
        worker.stop()
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
