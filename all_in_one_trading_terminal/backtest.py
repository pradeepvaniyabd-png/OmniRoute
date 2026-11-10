"""
backtest.py — Command-line Strategy Lab.

Examples
    python backtest.py --symbol XAUUSD --source csv:XAUUSD_M5.csv --start 2024-01-01 --end 2024-06-30
    python backtest.py --symbol BTCUSD --source binance:BTCUSDT --start 2024-03-01 --end 2024-05-31 --risk 0.5
    python backtest.py --symbol XAUUSD --source synthetic --start 2024-01-01 --end 2024-01-31 --save

``--save`` stores the run in the terminal database so it appears on the Strategy Lab page.
Exit codes: 0 = finished, 1 = the backtest failed, 2 = invalid arguments / configuration.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path
from typing import Any

from backtest_engine import BacktestCancelled, BacktestError, Backtester, build_config
from config import ConfigError, get_settings, setup_logging
from history import HistoryError


def _fmt(value: Any, digits: int = 2, suffix: str = "") -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:,.{digits}f}{suffix}"
    return f"{value}{suffix}"


def print_report(result: dict[str, Any]) -> None:
    s, stats, mc = result["summary"], result["stats"], result["monte_carlo"]
    rows = [
        ("Symbol / source", f"{s['symbol']} · {s['source']}"),
        ("Period", f"{s['start'][:10]} → {s['end'][:10]}  ({result['data']['bars_simulated']:,} bars)"),
        ("Trades", _fmt(stats.get("total_trades"))),
        ("Net profit", _fmt(stats.get("net_profit")) + f"  ({_fmt(stats.get('return_pct'), 2, '%')})"),
        ("Win rate", _fmt(stats.get("win_rate"), 1, "%")),
        ("Profit factor", _fmt(stats.get("profit_factor"), 2)),
        ("Expectancy", _fmt(stats.get("avg_r"), 3, " R")),
        ("Max drawdown", _fmt(stats.get("max_dd_pct"), 2, "%")),
        ("Sharpe / Sortino", f"{_fmt(stats.get('sharpe'))} / {_fmt(stats.get('sortino'))}"),
        ("Circuit-breaker days", _fmt(stats.get("breaker_days"))),
    ]
    if mc.get("available"):
        rows += [("Monte Carlo median return", _fmt(mc["final_return_pct"]["p50"], 2, "%")),
                 ("Monte Carlo 95% max DD", _fmt(mc["max_drawdown_pct"]["p95"], 2, "%")),
                 ("Probability of profit", _fmt(mc["prob_profit"], 1, "%"))]
    width = max(len(label) for label, _ in rows)
    print()
    for label, value in rows:
        print(f"  {label:<{width}}  {value}")
    if result["by_grade"]:
        print("\n  By grade:")
        for row in result["by_grade"]:
            print(f"    {row['key']:<4} {row['trades']:>4} trades  win {row['win_rate']:>6.1f}%  "
                  f"P&L {row['pnl']:>11,.2f}  avg {row['avg_r']:+.2f}R")
    for note in result["notes"]:
        print(f"\n  ! {note}")
    timing = result["timing"]
    print(f"\n  Finished in {timing['total_s']:.1f}s (scan {timing['scan_s']:.1f}s on {timing['workers']} "
          f"process{'es' if timing['workers'] > 1 else ''}).\n")


def write_trades_csv(path: Path, trades: list[dict[str, Any]]) -> None:
    columns = ["opened_at", "closed_at", "symbol", "direction", "order_type", "setup", "grade", "score",
               "volume", "fill_price", "sl_initial", "tp1", "tp2", "exit_price", "close_reason", "pnl",
               "r_multiple", "pips", "mae_r", "mfe_r", "bars_held"]
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(trades)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Backtest the SMC/ICT strategy with the live trading rules")
    parser.add_argument("--symbol", required=True, help="e.g. XAUUSD")
    parser.add_argument("--source", help="csv:<file> | mt5 | binance:<pair> | yahoo:<ticker> | synthetic[:seed]")
    parser.add_argument("--start", required=True, help="YYYY-MM-DD")
    parser.add_argument("--end", required=True, help="YYYY-MM-DD (inclusive)")
    parser.add_argument("--balance", type=float, help="starting balance (default PAPER_STARTING_BALANCE)")
    parser.add_argument("--risk", type=float, help="risk per trade %% (default RISK_PERCENT)")
    parser.add_argument("--setups", help="comma list: sweep_mss_fvg,order_block,time_candle_breakout")
    parser.add_argument("--min-score", type=float)
    parser.add_argument("--no-killzone", action="store_true", help="trade outside killzones too")
    parser.add_argument("--spread", type=float, help="spread in points")
    parser.add_argument("--slippage", type=float, help="slippage in points per fill")
    parser.add_argument("--commission", type=float, help="commission per lot (round turn)")
    parser.add_argument("--csv-offset", type=float, help="UTC offset of naive CSV times, e.g. 2 for MT5 server time")
    parser.add_argument("--workers", type=int, help="signal-scan processes (0 = auto)")
    parser.add_argument("--json", type=Path, help="write the full result to this JSON file")
    parser.add_argument("--trades-csv", type=Path, help="write the trade list to this CSV file")
    parser.add_argument("--save", action="store_true", help="store the run for the Strategy Lab page")
    args = parser.parse_args(argv)
    params: dict[str, Any] = {"symbol": args.symbol, "start": args.start, "end": args.end}
    for key, value in (("source", args.source), ("starting_balance", args.balance), ("risk_percent", args.risk),
                       ("setups", args.setups), ("min_score", args.min_score), ("spread_points", args.spread),
                       ("slippage_points", args.slippage), ("commission_per_lot", args.commission),
                       ("csv_utc_offset_hours", args.csv_offset), ("workers", args.workers)):
        if value is not None:
            params[key] = value
    if args.no_killzone:
        params["require_killzone"] = False
    try:
        settings = get_settings()
        cfg = build_config(settings, params)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    setup_logging(settings)
    last = {"pct": -10.0}

    def progress(phase: str, pct: float, message: str) -> None:
        if pct - last["pct"] >= 5 or pct >= 100:
            last["pct"] = pct
            print(f"\r  [{pct:5.1f}%] {message:<70}", end="", flush=True)

    db = None
    run_id = None
    try:
        if args.save:
            from database import Database

            db = Database(settings.app.db_path)
            run_id = db.insert_backtest(cfg.symbol, cfg.source, cfg.start, cfg.end, cfg.to_params())
        try:
            result = Backtester(settings, cfg, progress=progress).run()
        except KeyboardInterrupt:
            print("\n  Cancelled.")
            if db is not None and run_id is not None:
                db.finish_backtest(run_id, "CANCELLED", error="cancelled from the command line")
            return 1
        except (BacktestError, HistoryError, BacktestCancelled) as exc:
            print(f"\n  Backtest failed: {exc}", file=sys.stderr)
            if db is not None and run_id is not None:
                db.finish_backtest(run_id, "FAILED", error=str(exc))
            return 1
        print()
        if db is not None and run_id is not None:
            db.finish_backtest(run_id, "DONE", summary=result["summary"], result=result)
            print(f"  Saved as run #{run_id} — open the Strategy Lab page to explore it.")
    finally:
        if db is not None:
            db.close()
    print_report(result)
    if args.json:
        args.json.write_text(json.dumps(result, indent=1, default=str), encoding="utf-8")
        print(f"  Full result written to {args.json}")
    if args.trades_csv:
        write_trades_csv(args.trades_csv, result["trades"])
        print(f"  Trades written to {args.trades_csv}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
