"""
backtest_service.py — Runs Strategy Lab backtests in the background for the web API.

One run at a time (a backtest saturates the CPU); progress, ETA and cancellation are kept
in memory, results in the ``backtests`` table.  Also evaluates the go-live readiness
checklist from the backtests, the forward-test journal and the current settings.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Callable, Iterator, Mapping, MutableMapping

from backtest_engine import (
    BacktestCancelled,
    BacktestError,
    Backtester,
    build_config,
    resolve_workers,
)
from config import STRATEGY_CODES, ConfigError, Settings, canonical_symbol, paper_spec_for
from database import compute_performance, parse_iso
from history import (
    YAHOO_MAX_DAYS,
    HistoryError,
    default_source,
    history_dir,
    list_csv_files,
    save_csv_upload,
)
from quant_strategy_engine import QuantStrategyEngine

log = logging.getLogger("backtest")

UTC = timezone.utc
KEEP_RUNS = 200
CACHE_SIZE = 4


class BacktestBusy(RuntimeError):
    """Another backtest is still running."""


class _LruCache(MutableMapping[str, Any]):
    """Thread-safe LRU for signal scans (re-running with new risk settings is then instant)."""

    def __init__(self, size: int = CACHE_SIZE):
        self.size = size
        self._data: OrderedDict[str, Any] = OrderedDict()
        self._lock = threading.Lock()

    def __getitem__(self, key: str) -> Any:
        with self._lock:
            value = self._data[key]
            self._data.move_to_end(key)
            return value

    def __setitem__(self, key: str, value: Any) -> None:
        with self._lock:
            self._data[key] = value
            self._data.move_to_end(key)
            while len(self._data) > self.size:
                self._data.popitem(last=False)

    def __delitem__(self, key: str) -> None:
        with self._lock:
            del self._data[key]

    def __iter__(self) -> Iterator[str]:
        with self._lock:
            return iter(list(self._data))

    def __len__(self) -> int:
        return len(self._data)


class _Job:
    def __init__(self, run_id: int, symbol: str, source: str):
        self.id = run_id
        self.symbol = symbol
        self.source = source
        self.cancel = threading.Event()
        self.started = time.monotonic()
        self.started_at = datetime.now(UTC)
        self.phase = "queued"
        self.pct = 0.0
        self.message = "Starting…"
        self.thread: threading.Thread | None = None

    def update(self, phase: str, pct: float, message: str) -> None:
        self.phase, self.pct, self.message = phase, float(pct), message

    def snapshot(self) -> dict[str, Any]:
        elapsed = time.monotonic() - self.started
        eta = None
        if 12.0 <= self.pct < 100.0 and elapsed > 3.0:
            eta = round(elapsed / self.pct * (100.0 - self.pct), 1)
        return {"id": self.id, "symbol": self.symbol, "source": self.source, "phase": self.phase,
                "pct": round(self.pct, 1), "message": self.message,
                "started_at": self.started_at.isoformat(timespec="seconds"),
                "elapsed_s": round(elapsed, 1), "eta_s": eta, "cancelling": self.cancel.is_set()}


class BacktestService:
    def __init__(self, settings: Settings, db: Any, *, history_broker: Callable[[], Any] | None = None,
                 runtime_info: Callable[[], Mapping[str, Any]] | None = None):
        self.settings = settings
        self.db = db
        self._history_broker = history_broker or (lambda: None)
        self._runtime_info = runtime_info or (lambda: {})
        self._lock = threading.Lock()
        self._job: _Job | None = None
        self._cache = _LruCache()
        try:
            stale = db.fail_stale_backtests()
            if stale:
                log.warning("Marked %s interrupted backtest(s) as failed", stale)
        except Exception:  # noqa: BLE001 - the Lab must never stop the terminal from starting
            log.exception("Could not clean up stale backtests")

    # ------------------------------------------------------------ jobs --
    def running(self) -> dict[str, Any] | None:
        job = self._job
        if job is None or job.thread is None or not job.thread.is_alive():
            return None
        return job.snapshot()

    def start(self, params: Mapping[str, Any]) -> dict[str, Any]:
        cfg = build_config(self.settings, params)  # ConfigError → HTTP 422
        with self._lock:
            current = self.running()
            if current is not None:
                raise BacktestBusy(f"backtest #{current['id']} is still running — wait for it or cancel it")
            run_id = self.db.insert_backtest(cfg.symbol, cfg.source, cfg.start, cfg.end, cfg.to_params())
            job = _Job(run_id, cfg.symbol, cfg.source)
            job.thread = threading.Thread(target=self._run, args=(job, cfg), name=f"backtest-{run_id}",
                                          daemon=True)
            self._job = job
            job.thread.start()
        log.info("Backtest #%s started: %s %s %s → %s", run_id, cfg.symbol, cfg.source,
                 cfg.start.date(), cfg.end.date())
        return {"id": run_id, "status": "RUNNING", "progress": job.snapshot()}

    def _broker_for(self, source: str) -> tuple[Any, bool]:
        if not source.lower().startswith("mt5"):
            return None, False
        shared = self._history_broker()
        if shared is not None:
            return shared, False
        from mt5_broker import MT5_AVAILABLE, MT5Broker

        if not MT5_AVAILABLE:
            return None, False
        return MT5Broker(self.settings, self.db), True

    def _run(self, job: _Job, cfg: Any) -> None:
        broker, temporary = None, False
        try:
            broker, temporary = self._broker_for(cfg.source)
            result = Backtester(self.settings, cfg, progress=job.update, cancelled=job.cancel.is_set,
                                signal_cache=self._cache, mt5_broker=broker).run()
            self.db.finish_backtest(job.id, "DONE", summary=result["summary"], result=result)
            s = result["summary"]
            log.info("Backtest #%s done: %s trades, net %.2f (%.2f%%), PF %s, max DD %s%% in %.1fs",
                     job.id, s["trades"], s["net_profit"], s["return_pct"], s["profit_factor"],
                     s["max_dd_pct"], result["timing"]["total_s"])
        except BacktestCancelled:
            self.db.finish_backtest(job.id, "CANCELLED", error="cancelled by the user")
            log.info("Backtest #%s cancelled", job.id)
        except (BacktestError, HistoryError, ConfigError) as exc:
            self.db.finish_backtest(job.id, "FAILED", error=str(exc))
            log.warning("Backtest #%s failed: %s", job.id, exc)
        except Exception:  # noqa: BLE001 - report every crash on the run instead of losing it
            log.exception("Backtest #%s crashed", job.id)
            self.db.finish_backtest(job.id, "FAILED", error="internal error — details are on the Logs page")
        finally:
            if temporary and broker is not None:
                try:
                    broker.shutdown()
                except Exception:  # noqa: BLE001
                    log.debug("MT5 history connection close failed", exc_info=True)
            job.update("done", 100.0, "Finished")
            try:
                self.db.prune_backtests(KEEP_RUNS)
            except Exception:  # noqa: BLE001
                log.debug("Backtest pruning failed", exc_info=True)

    def cancel(self, run_id: int) -> bool:
        job = self._job
        if job is None or job.id != int(run_id) or self.running() is None:
            return False
        job.cancel.set()
        job.update(job.phase, job.pct, "Cancelling…")
        return True

    def wait(self, timeout: float | None = None) -> bool:
        """Block until the current run finishes (tests / shutdown). True when idle."""
        job = self._job
        if job is None or job.thread is None:
            return True
        job.thread.join(timeout)
        return not job.thread.is_alive()

    def shutdown(self, timeout: float = 15.0) -> None:
        job = self._job
        if job is not None and self.running() is not None:
            job.cancel.set()
            self.wait(timeout)

    # ------------------------------------------------------------ runs --
    def list(self, limit: int = 50, symbol: str | None = None) -> dict[str, Any]:
        items = self.db.list_backtests(limit=limit, symbol=canonical_symbol(symbol) if symbol else None)
        running = self.running()
        if running is not None:
            for item in items:
                if item["id"] == running["id"]:
                    item["progress"] = running
        return {"items": items, "running": running}

    def get(self, run_id: int) -> dict[str, Any] | None:
        row = self.db.get_backtest(run_id, with_result=True)
        if row is None:
            return None
        running = self.running()
        if running is not None and running["id"] == row["id"]:
            row["progress"] = running
        return row

    def delete(self, run_id: int) -> bool:
        running = self.running()
        if running is not None and running["id"] == int(run_id):
            raise BacktestBusy("cancel the run before deleting it")
        return self.db.delete_backtest(run_id)

    # --------------------------------------------------------- sources --
    def sources(self, symbol: str | None = None) -> dict[str, Any]:
        from mt5_broker import MT5_AVAILABLE, MT5_IMPORT_ERROR

        s = self.settings
        symbol = canonical_symbol(symbol) if symbol else (s.symbols[0] if s.symbols else "XAUUSD")
        r, st = s.risk, s.strategy
        setups = [{"code": code, "name": QuantStrategyEngine.SETUP_NAMES.get(code, code),
                   "enabled": code in st.enabled} for code in STRATEGY_CODES]
        spreads = {sym: float(s.paper.spread_points.get(sym, paper_spec_for(sym)["spread_points"]))
                   for sym in s.symbols}
        return {
            "symbol": symbol, "symbols": list(s.symbols), "ltf": s.ltf, "mtf": s.mtf, "htf": s.htf,
            "default_source": default_source(s, symbol),
            "feeds": {sym: s.paper.data_sources.get(sym) for sym in s.symbols},
            "csv": list_csv_files(history_dir(s)), "history_folder": "data/history",
            "mt5": {"available": bool(MT5_AVAILABLE), "connected": self._history_broker() is not None,
                    "reason": None if MT5_AVAILABLE else str(MT5_IMPORT_ERROR or "MetaTrader5 package not installed")},
            "yahoo_max_days": YAHOO_MAX_DAYS.get(s.ltf, 59), "setups": setups,
            "workers": resolve_workers(s.app.backtest_workers, 10**9),
            "defaults": {
                "starting_balance": s.paper.starting_balance, "risk_percent": r.risk_percent,
                "max_daily_loss_percent": r.max_daily_loss_percent, "tp1_rr": r.tp1_rr, "tp2_rr": r.tp2_rr,
                "tp1_close_percent": r.tp1_close_percent, "breakeven_trigger_r": r.breakeven_trigger_r,
                "trailing_start_r": r.trailing_start_r, "trailing_mode": r.trailing_mode,
                "trailing_atr_mult": r.trailing_atr_mult, "max_open_positions": r.max_open_positions,
                "max_positions_per_symbol": r.max_positions_per_symbol, "max_trades_per_day": r.max_trades_per_day,
                "allow_hedging": r.allow_hedging, "loss_cooldown_minutes": r.loss_cooldown_minutes,
                "min_score": st.min_score_to_trade, "require_killzone": st.require_killzone,
                "allow_counter_htf": st.allow_counter_htf, "commission_per_lot": s.paper.commission_per_lot,
                "spread_points": spreads, "slippage_points": 0.0, "monte_carlo_runs": 1000,
            },
        }

    def upload(self, filename: str, content: str, utc_offset_hours: float = 0.0) -> dict[str, Any]:
        info = save_csv_upload(history_dir(self.settings), filename, content,
                               utc_offset_hours=utc_offset_hours)
        log.info("History CSV imported: %s (%s bars, %s)", info["name"], info["bars"], info.get("timeframe"))
        return info

    # -------------------------------------------------------- readiness --
    def readiness(self) -> dict[str, Any]:
        return evaluate_readiness(self.settings, self.db, dict(self._runtime_info() or {}))


# --------------------------------------------------------------------------- #
# Go-live readiness checklist
# --------------------------------------------------------------------------- #
def _item(key: str, label: str, status: str, detail: str, critical: bool = True) -> dict[str, Any]:
    return {"key": key, "label": label, "status": status, "detail": detail, "critical": critical}


def _forward_stats(db: Any) -> dict[str, Any]:
    trades = [t for t in db.get_trades(limit=5000, status="CLOSED") if (t.get("setup") or "") != "manual"]
    times = sorted(t for t in (parse_iso(t.get("closed_at")) for t in trades) if t is not None)
    stats = compute_performance([float(t.get("pnl") or 0.0) for t in trades],
                                [t.get("r_multiple") for t in trades])
    pf = stats["profit_factor"]
    rs = [float(t["r_multiple"]) for t in trades if t.get("r_multiple") is not None]
    days = (times[-1] - times[0]).total_seconds() / 86400.0 if len(times) >= 2 else 0.0
    return {"trades": len(trades), "days": round(days, 1), "win_rate": stats["win_rate"],
            "profit_factor": None if isinstance(pf, float) and math.isinf(pf) else pf,
            "avg_r": round(sum(rs) / len(rs), 3) if rs else None,
            "modes": sorted({str(t.get("mode") or "?") for t in trades})}


def evaluate_readiness(settings: Settings, db: Any, runtime: Mapping[str, Any]) -> dict[str, Any]:
    runs = db.list_backtests(limit=100, status="DONE")
    real = [r for r in runs if r.get("summary") and not r["summary"].get("synthetic")]
    latest = real[0] if real else None
    summary = (latest or {}).get("summary") or {}
    items: list[dict[str, Any]] = []

    if latest is not None:
        items.append(_item("real_data", "Backtest on real market history", "pass",
                           f"Run #{latest['id']} · {latest['symbol']} · {latest.get('source')}"))
    elif runs:
        items.append(_item("real_data", "Backtest on real market history", "fail",
                           "Only synthetic runs so far — import MT5 / CSV history (Strategy Lab → Import CSV)."))
    else:
        items.append(_item("real_data", "Backtest on real market history", "todo",
                           "Run a backtest of at least 3 months on your broker's history."))

    if latest is not None:
        start, end = parse_iso(summary.get("start")), parse_iso(summary.get("end"))
        days = (end - start).days if start and end else 0
        trades = int(summary.get("trades") or 0)
        status = "pass" if trades >= 100 and days >= 90 else "warn" if trades >= 30 else "fail"
        items.append(_item("sample", "Enough trades to trust the numbers", status,
                           f"{trades} trades over {days} days (target: 100+ trades, 90+ days)."))
        pf = summary.get("profit_factor")
        exp = summary.get("expectancy_r") or 0.0
        pf_value = float(pf) if pf is not None else (math.inf if trades else 0.0)
        status = ("pass" if pf_value >= 1.3 and exp >= 0.10 else
                  "warn" if pf_value >= 1.1 and exp > 0 else "fail")
        items.append(_item("edge", "Positive edge after costs", status,
                           f"Profit factor {'∞' if pf is None and trades else pf} · expectancy {exp:+.2f}R "
                           "(target: PF ≥ 1.3, ≥ +0.10R)."))
        dd = float(summary.get("max_dd_pct") or 0.0)
        status = "pass" if dd <= 15 else "warn" if dd <= 25 else "fail"
        items.append(_item("drawdown", "Survivable drawdown", status,
                           f"Max drawdown {dd:.1f}% (target ≤ 15%)."))
        mc_dd, mc_profit = summary.get("mc_p95_dd"), summary.get("mc_prob_profit")
        if mc_dd is None or mc_profit is None:
            items.append(_item("monte_carlo", "Monte Carlo stress test", "todo",
                               "Needs 5+ trades with Monte Carlo enabled."))
        else:
            status = ("pass" if mc_dd <= 25 and mc_profit >= 75 else
                      "warn" if mc_profit >= 60 and mc_dd <= 35 else "fail")
            items.append(_item("monte_carlo", "Monte Carlo stress test", status,
                               f"{mc_profit:.0f}% of 1,000 reshuffles profitable · 95% worst drawdown "
                               f"{mc_dd:.1f}% (target ≥ 75% and ≤ 25%)."))
    else:
        for key, label in (("sample", "Enough trades to trust the numbers"), ("edge", "Positive edge after costs"),
                           ("drawdown", "Survivable drawdown"), ("monte_carlo", "Monte Carlo stress test")):
            items.append(_item(key, label, "todo", "Waiting for a backtest on real history."))

    forward = _forward_stats(db)
    if forward["trades"] == 0:
        items.append(_item("forward", "Forward test on paper / demo", "todo",
                           "Let the bot trade a paper or MT5 demo account for 4+ weeks."))
    else:
        status = ("pass" if forward["trades"] >= 20 and forward["days"] >= 28 else "warn")
        items.append(_item("forward", "Forward test on paper / demo", status,
                           f"{forward['trades']} closed bot trades over {forward['days']:.0f} days "
                           f"({', '.join(forward['modes'])}) — target 20+ trades over 4+ weeks."))
    if forward["trades"] >= 20 and latest is not None:
        fpf = forward["profit_factor"]
        fpf_value = float(fpf) if fpf is not None else math.inf
        gap = abs(float(forward["win_rate"]) - float(summary.get("win_rate") or 0.0))
        status = "pass" if fpf_value >= 1.0 and gap <= 15 else "warn" if fpf_value >= 0.8 else "fail"
        items.append(_item("consistency", "Forward results match the backtest", status,
                           f"Forward PF {'∞' if fpf is None else fpf} · win rate {forward['win_rate']:.0f}% vs "
                           f"backtest {float(summary.get('win_rate') or 0):.0f}% (gap ≤ 15 points)."))
    else:
        items.append(_item("consistency", "Forward results match the backtest", "todo",
                           "Needs 20+ forward-test trades and a real-data backtest."))

    r = settings.risk
    risk_now = float(runtime.get("risk_percent") or r.risk_percent)
    status = ("pass" if risk_now <= 1.0 and r.max_daily_loss_percent <= 5 and r.max_open_positions <= 5 else
              "warn" if risk_now <= 2.0 and r.max_daily_loss_percent <= 10 else "fail")
    items.append(_item("risk", "Conservative risk settings", status,
                       f"Risk {risk_now:g}% per trade · daily loss limit {r.max_daily_loss_percent:g}% · "
                       f"max {r.max_open_positions} positions (target ≤ 1%, ≤ 5%, ≤ 5)."))
    news_on = bool(runtime.get("news_auto_pause", settings.news.filter_enabled))
    items.append(_item("news", "News kill-switch on", "pass" if news_on else "warn",
                       "Trading pauses around high-impact news." if news_on else
                       "News auto-pause is off — high-impact releases can blow through stops.", critical=False))
    telegram_on = bool(runtime.get("telegram_configured"))
    items.append(_item("alerts", "Alerts reach your phone", "pass" if telegram_on else "warn",
                       "Telegram admin alerts are configured." if telegram_on else
                       "Set up Telegram so breaker / panic / error alerts reach you.", critical=False))

    critical = [i for i in items if i["critical"]]
    ready = all(i["status"] == "pass" for i in critical)
    live_unlocked = bool(settings.mt5.allow_live_trading)
    if live_unlocked and not ready:
        items.append(_item("live_lock", "Real-money lock", "fail",
                           "ALLOW_LIVE_TRADING=true before the checklist passed — set it back to false."))
    elif live_unlocked:
        items.append(_item("live_lock", "Real-money lock", "pass",
                           "Real-money auto-trading is enabled. Start with the smallest size.", critical=False))
    else:
        items.append(_item("live_lock", "Real-money lock", "pass",
                           "Locked: real accounts cannot auto-trade until ALLOW_LIVE_TRADING=true.", critical=False))
    weights = {"pass": 1.0, "warn": 0.5}
    score = round(sum(weights.get(i["status"], 0.0) for i in items) / len(items) * 100)
    failed = any(i["status"] == "fail" for i in critical)
    verdict = ("Ready for a small live account" if ready else
               "Not ready — fix the failed checks" if failed else "Keep testing")
    return {"ready": ready, "score": score, "verdict": verdict, "items": items,
            "backtest": {"id": latest["id"], **summary} if latest else None, "forward": forward}
