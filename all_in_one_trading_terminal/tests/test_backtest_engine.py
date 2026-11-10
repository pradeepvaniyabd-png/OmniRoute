"""Backtester: live-rule execution (fills, stops, TP1/BE, gaps, limits, breaker, gates), stats and orchestration."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

import backtest_engine as be
from config import ConfigError
from quant_strategy_engine import TradeSignal, active_killzones

UTC = timezone.utc
START = datetime(2024, 1, 8, 8, 0, tzinfo=UTC)  # Monday 08:00 UTC (13:30 IST)
FLAT = (2000.0, 2001.0, 1999.0, 2000.0)


def frame(bars, start: datetime = START) -> pd.DataFrame:
    index = pd.date_range(start, periods=len(bars), freq="5min", tz=UTC, name="time")
    data = pd.DataFrame(bars, columns=["open", "high", "low", "close"], index=index, dtype=float)
    data["volume"] = 100.0
    return data


def signal(bar: int, *, direction: str = "BUY", entry: float = 2000.0, stop: float = 1995.0,
           order_type: str = "MARKET", score: float = 8.0, grade: str = "A", killzone: bool = True,
           valid_bars: int = 6, setup: str = "sweep_mss_fvg", start: datetime = START, tag: int = 0) -> TradeSignal:
    anchor = start + timedelta(minutes=5 * bar) - timedelta(seconds=tag)  # tag → distinct signal ids
    close = start + timedelta(minutes=5 * (bar + 1))
    return TradeSignal(
        symbol="XAUUSD", direction=direction, strategy="Test setup", setup=setup, timeframe="H1/M15/M5",
        order_type=order_type, entry=entry, stop_loss=stop, tp1=0.0, tp2=0.0, tp1_rr=1.5, rr=3.0,
        score=score, grade=grade, confluences=["Test"],
        factors={"killzone": {"ok": killzone, "weight": 1.0, "label": "Killzone"}},
        anchor_time=anchor, created_at=close, valid_until=close + timedelta(minutes=5 * valid_bars), meta={})


def simulate(settings, bars, signals, start: datetime = START, **params):
    base = frame(bars, start)
    cfg = be.build_config(settings, {"symbol": "XAUUSD", "source": "synthetic", "start": "2024-01-08",
                                     "end": "2024-01-09", "spread_points": 0, "slippage_points": 0,
                                     "commission_per_lot": 0, "trailing_start_r": 40, **params})
    sim = be.Simulator(cfg, base, signals, 0, len(base) - 1, [])
    sim.run(lambda: False, lambda fraction: None)
    return sim


def statuses(sim) -> list[tuple[str, str]]:
    return [(entry["status"], entry["reason"]) for entry in sim.ledger.values()]


# ------------------------------------------------------------- execution --
def test_market_buy_stopped_out_is_minus_one_r(settings):
    sim = simulate(settings, [FLAT, (2000.0, 2000.5, 1994.0, 1995.0), FLAT], {0: [signal(0)]})
    [trade] = sim.trades
    assert trade["fill_price"] == 2000.0 and trade["volume"] == 0.2  # 1% of 10k / ($5 × 100)
    assert trade["exit_price"] == 1995.0 and trade["close_reason"] == "SL"
    assert trade["r_multiple"] == pytest.approx(-1.0) and trade["pnl"] == pytest.approx(-100.0)
    assert trade["opened_at"] == (START + timedelta(minutes=5)).isoformat()  # filled at the next open


def test_tp1_partial_then_tp2_books_two_and_a_quarter_r(settings):
    sim = simulate(settings, [FLAT, (2000.0, 2016.0, 1999.0, 2015.5), FLAT], {0: [signal(0)]})
    [trade] = sim.trades
    assert trade["close_reason"] == "TP" and trade["tp1_hit"] and trade["be_moved"]
    assert trade["pnl"] == pytest.approx(0.1 * 7.5 * 100 + 0.1 * 15 * 100)
    assert trade["r_multiple"] == pytest.approx(2.25)


def test_candle_touching_stop_and_target_counts_as_loss(settings):
    sim = simulate(settings, [FLAT, (2000.0, 2016.0, 1994.0, 2010.0), FLAT], {0: [signal(0)]})
    assert sim.trades[0]["close_reason"] == "SL" and sim.trades[0]["r_multiple"] == pytest.approx(-1.0)


def test_breakeven_after_tp1_keeps_the_partial_profit(settings):
    bars = [FLAT, (2000.0, 2008.0, 1999.0, 2006.0), (2006.0, 2006.5, 1999.5, 2001.0), FLAT]
    sim = simulate(settings, bars, {0: [signal(0)]})
    [trade] = sim.trades
    assert trade["close_reason"] == "BE"
    assert trade["exit_price"] == pytest.approx(2000.30)  # entry + 30-point breakeven buffer
    assert trade["pnl"] == pytest.approx(0.1 * 7.5 * 100 + 0.1 * 0.30 * 100)
    assert trade["events"][:2] == ["TP1", "BE"]


def test_trailing_stop_locks_profit_inside_a_reversal_candle(settings):
    bars = [FLAT, (2000.0, 2012.0, 1999.5, 2002.0), FLAT]
    sim = simulate(settings, bars, {0: [signal(0)]}, trailing_start_r=1.5, trailing_atr_mult=1.0)
    [trade] = sim.trades
    assert trade["close_reason"] == "TRAIL" and trade["pnl"] > 75  # TP1 partial + trailed runner


def test_gap_through_the_stop_fills_at_the_open(settings):
    bars = [FLAT, (2000.0, 2001.0, 1998.0, 1999.0), (1990.0, 1991.0, 1988.0, 1990.5), FLAT]
    sim = simulate(settings, bars, {0: [signal(0)]})
    [trade] = sim.trades
    assert trade["exit_price"] == 1990.0 and trade["r_multiple"] == pytest.approx(-2.0)


def test_spread_slippage_and_commission_are_charged(settings):
    sim = simulate(settings, [FLAT, (2000.0, 2000.5, 1994.0, 1995.0), FLAT], {0: [signal(0, entry=2000.1)]},
                   spread_points=20, slippage_points=10, commission_per_lot=7)
    [trade] = sim.trades
    assert trade["fill_price"] == pytest.approx(2000.0 + 0.10 + 0.10)  # ask + slippage
    assert trade["exit_price"] == pytest.approx(1995.0 - 0.10)  # stop + slippage
    assert trade["commission"] == pytest.approx(7 * trade["volume"])
    assert trade["r_multiple"] < -1.0


def test_limit_order_fills_on_pullback_or_expires(settings):
    limit = signal(0, entry=1998.0, stop=1993.0, order_type="LIMIT", valid_bars=2)
    unfilled = simulate(settings, [FLAT, (2000.0, 2001.0, 1999.0, 2000.0), (2000.0, 2001.0, 1998.5, 2000.0),
                                   (2000.0, 2001.0, 1990.0, 1999.0), FLAT], {0: [limit]})
    assert unfilled.trades == [] and unfilled.counters["orders_expired"] == 1
    filled = simulate(settings, [FLAT, (2000.0, 2001.0, 1997.0, 2000.0), FLAT, FLAT], {0: [limit]})
    [trade] = filled.trades
    assert trade["fill_price"] == 1998.0 and trade["order_type"] == "LIMIT" and trade["close_reason"] == "END"


def test_usd_base_pair_profit_is_converted(settings):
    base = frame([(150.0, 150.1, 149.9, 150.0)] * 3)
    cfg = be.build_config(settings, {"symbol": "USDJPY", "source": "synthetic", "start": "2024-01-08", "end": "2024-01-09"})
    sim = be.Simulator(cfg, base, {}, 0, 2, [])
    assert sim.profit("BUY", 0.1, 150.0, 150.5) == pytest.approx(0.5 * 100_000 * 0.1 / 150.5)


# ----------------------------------------------------------------- gates --
def test_position_limit_hedging_score_and_killzone_gates(settings):
    signals = {0: [signal(0), signal(0, tag=1), signal(0, direction="SELL", entry=2000, stop=2005, tag=2),
                   signal(0, score=4.0, grade="C", tag=3), signal(0, killzone=False, tag=4)]}
    sim = simulate(settings, [FLAT] * 4, signals, require_killzone=True)
    assert statuses(sim) == [("EXECUTED", "market order"), ("SKIPPED", "max positions for symbol reached"),
                             ("SKIPPED", "max positions for symbol reached"), ("REJECTED", "score below 6.5"),
                             ("REJECTED", "outside killzone")]
    hedged = simulate(settings, [FLAT] * 4, {0: [signal(0), signal(0, direction="SELL", entry=2000, stop=2005, tag=2)]},
                      max_positions_per_symbol=3)
    assert statuses(hedged)[1] == ("SKIPPED", "opposite position open (hedging disabled)")


def test_cooldown_daily_limit_and_spread_gates(settings):
    bars = [FLAT, (2000.0, 2000.5, 1994.0, 1995.0), FLAT, FLAT, FLAT]
    sim = simulate(settings, bars, {0: [signal(0)], 2: [signal(2, tag=1)]})
    assert statuses(sim)[1] == ("SKIPPED", "cool-down after a losing trade")
    limited = simulate(settings, bars, {0: [signal(0)], 2: [signal(2, tag=1)]}, loss_cooldown_minutes=0, max_trades_per_day=1)
    assert statuses(limited)[1] == ("SKIPPED", "daily trade limit reached")
    wide = simulate(settings, [FLAT] * 3, {0: [signal(0)]}, spread_points=100)
    assert statuses(wide) == [("SKIPPED", "spread 100 > 45 pts")]


def test_skipped_signal_is_retried_on_the_next_bar(settings):
    retry = signal(0, tag=1)
    bars = [FLAT, (2000.0, 2016.0, 1999.0, 2015.5), FLAT, FLAT]
    sim = simulate(settings, bars, {0: [signal(0), retry], 1: [retry]})
    assert sim.ledger[retry.signal_id]["status"] == "EXECUTED" and len(sim.trades) == 2


def test_circuit_breaker_closes_and_halts_until_the_next_trading_day(settings):
    start = datetime(2024, 1, 8, 17, 0, tzinfo=UTC)  # IST day rolls at 18:30 UTC (bar 18)
    bars = [FLAT, (2000.0, 2000.5, 1994.0, 1995.0), FLAT, (2000.0, 2000.5, 1994.0, 1995.0)] + [FLAT] * 20
    late = signal(19, start=start, tag=3)
    signals = {0: [signal(0, start=start)], 2: [signal(2, start=start, tag=1)], 3: [signal(3, start=start, tag=2)], 19: [late]}
    sim = simulate(settings, bars, signals, start=start, max_daily_loss_percent=1.5, loss_cooldown_minutes=0)
    assert [t["close_reason"] for t in sim.trades][:2] == ["SL", "CIRCUIT_BREAKER"]
    assert sim.trades[1]["pnl"] == pytest.approx(-50.0, abs=1.0)  # closed at the limit, not at the stop
    assert sim.breaker_days and sim.breaker_days[0]["limit_pct"] == 1.5
    assert list(sim.ledger.values())[2]["reason"] == "daily loss circuit breaker active"
    assert sim.ledger[late.signal_id]["status"] == "EXECUTED"


# ------------------------------------------------------------ statistics --
def test_monte_carlo_is_reproducible_and_bounded():
    rs = [1.5, -1.0, 2.0, -1.0, 0.5, -1.0, 3.0, -1.0, 1.0, -0.2]
    a = be.monte_carlo(rs, 1.0, runs=500, seed=3)
    assert a == be.monte_carlo(rs, 1.0, runs=500, seed=3)
    assert a["available"] and a["runs"] == 500 and sum(b["count"] for b in a["histogram"]) == 500
    q = a["final_return_pct"]
    assert q["p5"] <= q["p25"] <= q["p50"] <= q["p75"] <= q["p95"]
    assert 0 <= a["max_drawdown_pct"]["p50"] <= a["max_drawdown_pct"]["p95"]
    assert be.monte_carlo([1.0, 2.0, 1.5, 0.5, 1.0], 1.0, runs=100)["prob_profit"] == 100.0
    assert not be.monte_carlo([1.0, -1.0], 1.0)["available"]
    assert not be.monte_carlo(rs, 1.0, runs=0)["available"]


def test_build_config_validates_and_merges_settings(settings):
    cfg = be.build_config(settings, {"symbol": "xauusd", "start": "2024-01-01", "end": "2024-01-31", "risk_percent": 2.5})
    assert cfg.symbol == "XAUUSD" and cfg.end == datetime(2024, 2, 1, tzinfo=UTC)  # end date is inclusive
    assert cfg.risk.risk_percent == 2.5 and cfg.risk.max_risk_percent >= 2.5
    assert cfg.source.startswith("yahoo:") and cfg.spread_points == 20
    for bad, message in ((({"end": "2023-12-01"}), "after the start"), ({"setups": ["bogus"]}, "unknown setup"),
                         ({"tp1_rr": 3, "tp2_rr": 2}, "tp2_rr"), ({"source": "ftp:x"}, "unknown data source"),
                         ({"risk_percent": 50}, "risk_percent"), ({"start": "not-a-date"}, "valid date"),
                         ({"symbol": "DXY"}, "index")):
        with pytest.raises(ConfigError, match=message):
            be.build_config(settings, {"symbol": "XAUUSD", "start": "2024-01-01", "end": "2024-01-31", **bad})


def test_killzone_skip_matches_the_engine_definition(settings):
    cfg = be.build_config(settings, {"symbol": "XAUUSD", "start": "2024-01-08", "end": "2024-01-09",
                                     "require_killzone": True})
    index = pd.date_range("2024-01-08", periods=288, freq="5min", tz=UTC)
    base = pd.DataFrame({"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0}, index=index)
    picked = set(be.bars_to_scan(base, 0, 287, cfg))
    span = cfg.strategy.setup_expiry_bars
    closes = [t.to_pydatetime() + timedelta(minutes=5) for t in index]
    expected = {i for i in range(287) if any(active_killzones(closes[j], cfg.strategy.killzones, cfg.strategy.killzone_timezone)
                                             for j in range(max(0, i - span), i + 1))}
    assert picked == expected and 0 < len(picked) < 287
    relaxed = be.build_config(settings, {"symbol": "XAUUSD", "start": "2024-01-08", "end": "2024-01-09",
                                         "require_killzone": False})
    assert be.bars_to_scan(base, 0, 287, relaxed) == list(range(287))


# --------------------------------------------------------- orchestration --
@pytest.fixture(scope="module")
def synthetic_run(tmp_path_factory):
    from config import load_settings

    root = tmp_path_factory.mktemp("bt")
    settings = load_settings({"DATA_DIR": str(root / "data"), "LOG_DIR": str(root / "logs"), "BROKER_MODE": "paper",
                              "SYMBOLS": "XAUUSD", "TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHANNEL_ID": ""})
    cache: dict = {}
    params = {"symbol": "XAUUSD", "source": "synthetic:5", "start": "2024-02-05", "end": "2024-02-06", "workers": 1}
    phases = []
    first = be.Backtester(settings, be.build_config(settings, params), signal_cache=cache,
                          progress=lambda phase, pct, msg: phases.append((phase, pct))).run()
    second = be.Backtester(settings, be.build_config(settings, {**params, "risk_percent": 0.5}), signal_cache=cache).run()
    return settings, first, second, phases


def test_backtester_produces_a_complete_json_safe_report(synthetic_run):
    _, result, _, phases = synthetic_run
    for key in ("summary", "stats", "equity", "drawdown", "monthly", "by_grade", "by_setup", "by_exit", "funnel",
                "monte_carlo", "trades", "notes", "config", "data", "timing"):
        assert key in result
    json.dumps(result, allow_nan=False)  # strict JSON: no NaN / inf / numpy scalars
    assert result["summary"]["synthetic"] and any("SYNTHETIC" in note for note in result["notes"])
    assert result["data"]["warmup_bars"] > 0 and result["funnel"]["bars_scanned"] > 0
    assert phases[-1] == ("report", 100.0) and all(b[1] >= a[1] for a, b in zip(phases, phases[1:]))
    eq = result["equity"]
    assert eq[0]["ts"] < eq[-1]["ts"] and eq[-1]["equity"] == result["stats"]["final_equity"]


def test_repeat_run_reuses_the_signal_scan(synthetic_run):
    _, first, second, _ = synthetic_run
    assert second["timing"]["cached_scan"] and not first["timing"]["cached_scan"]
    assert second["funnel"]["signals"] == first["funnel"]["signals"]
    assert second["config"]["risk_percent"] == 0.5


def test_cancel_and_errors(synthetic_run):
    settings = synthetic_run[0]
    cfg = be.build_config(settings, {"symbol": "XAUUSD", "source": "synthetic", "start": "2024-02-05", "end": "2024-02-06"})
    with pytest.raises(be.BacktestCancelled):
        be.Backtester(settings, cfg, cancelled=lambda: True).run()
    weekend = be.build_config(settings, {"symbol": "XAUUSD", "source": "synthetic", "start": "2024-02-10T00:00",
                                         "end": "2024-02-10T12:00"})
    with pytest.raises((be.BacktestError, be.HistoryError)):
        be.Backtester(settings, weekend).run()


def test_resolve_workers_and_warmup(settings):
    assert be.resolve_workers(4, 100) == 1
    assert be.resolve_workers(3, 10_000) == 3
    assert 1 <= be.resolve_workers(0, 10_000) <= 8
    cfg = be.build_config(settings, {"symbol": "XAUUSD", "start": "2024-01-01", "end": "2024-01-31"})
    assert timedelta(days=10) < be.warmup_span(cfg) < timedelta(days=60)
    assert np.isfinite(be.downsample(list(range(5000)), 100)[-1])
