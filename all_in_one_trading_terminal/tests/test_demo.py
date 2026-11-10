"""Demo mode: credential isolation, synthetic live feed and the offline sample calendar."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pandas as pd

import demo
from config import load_settings
from history import default_source

UTC = timezone.utc


def test_demo_environment_never_uses_real_credentials(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:real-token")
    monkeypatch.setenv("TELEGRAM_CHANNEL_ID", "@real_vip")
    monkeypatch.setenv("MT5_LOGIN", "5551234")
    monkeypatch.setenv("MT5_PASSWORD", "hunter2")
    monkeypatch.setenv("BROKER_MODE", "mt5")
    monkeypatch.setenv("ALLOW_LIVE_TRADING", "true")
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("LOG_DIR", str(tmp_path / "logs"))
    env = demo.demo_environment()
    for key, value in demo.SAFE_ENV.items():
        assert env[key] == value
    assert env["DATA_DIR"] == str(tmp_path / "data" / "demo")
    settings = load_settings(env)
    assert settings.broker_mode == "paper" and settings.app.demo_mode
    assert not settings.telegram.bot_token and settings.mt5.login is None and not settings.mt5.allow_live_trading
    assert default_source(settings, "XAUUSD") == "synthetic"


def test_demo_reset_only_deletes_the_demo_folder(monkeypatch, tmp_path):
    real = tmp_path / "data"
    (real / "demo").mkdir(parents=True)
    (real / "terminal.db").write_text("real journal")
    (real / "demo" / "terminal.db").write_text("demo journal")
    monkeypatch.setenv("DATA_DIR", str(real))
    demo.demo_environment(reset=True)
    assert (real / "terminal.db").read_text() == "real journal"
    assert not (real / "demo").exists()


def test_synthetic_live_feed_serves_stable_history_and_a_live_candle(settings):
    feed = demo.SyntheticLiveFeed(settings)
    source = settings.paper.data_sources["BTCUSD"] if "BTCUSD" in settings.paper.data_sources else "binance:BTCUSDT"
    m5 = feed.get_rates(source, "M5", 300)
    assert len(m5) == 300 and m5.index.is_monotonic_increasing
    assert m5.index[-1] <= pd.Timestamp(datetime.now(UTC)) and m5.index[-1] > pd.Timestamp(datetime.now(UTC) - timedelta(minutes=10))
    again = feed.get_rates(source, "M5", 300)
    pd.testing.assert_frame_equal(m5.iloc[:-1], again.iloc[:-1])  # history is stable; only the live bar moves
    h1 = feed.get_rates(source, "H1", 50)
    assert len(h1) == 50 and (h1.index.minute == 0).all()
    bid, ask, stamp = feed.get_quote(source)
    assert bid == ask and bid > 0 and stamp.tzinfo is not None
    assert abs(bid - float(m5["close"].iloc[-1])) / bid < 0.02


def test_demo_calendar_works_offline(settings, tmp_path):
    calendar = demo.DemoCalendar(settings.news, tmp_path / "cache")
    assert calendar.refresh(force=True)
    events = calendar.events()
    assert len(events) == len(demo.DemoCalendar.SAMPLE)
    assert {e.impact for e in events} >= {"High", "Medium"}
    now = datetime.now(UTC)
    assert any(e.time_utc and e.time_utc > now for e in events) and any(e.time_utc and e.time_utc < now for e in events)
