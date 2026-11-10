"""Historical data: CSV formats, resampling, safety of file names, remote pagination, synthetic market."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import numpy as np
import pandas as pd
import pytest

import history as hi

UTC = timezone.utc


def mt5_export(rows: int = 120, start: datetime = datetime(2024, 1, 2)) -> str:
    lines = ["<DATE>\t<TIME>\t<OPEN>\t<HIGH>\t<LOW>\t<CLOSE>\t<TICKVOL>\t<VOL>\t<SPREAD>"]
    for i in range(rows):
        t = start + timedelta(minutes=5 * i)
        price = 2050 + i * 0.1
        lines.append(f"{t:%Y.%m.%d}\t{t:%H:%M:%S}\t{price:.2f}\t{price + 1:.2f}\t{price - 1:.2f}\t{price + 0.5:.2f}\t{100 + i}\t0\t20")
    return "\n".join(lines)


def test_parse_mt5_export_applies_server_offset_and_tick_volume():
    frame = hi.parse_csv(mt5_export().encode(), utc_offset_hours=2)
    assert frame.index[0] == pd.Timestamp("2024-01-01 22:00", tz=UTC)  # 00:00 server (UTC+2)
    assert hi.infer_timeframe(frame) == "M5"
    assert frame["volume"].iloc[3] == 103
    assert list(frame.columns) == list(hi.OHLCV)


@pytest.mark.parametrize("text, first", [
    ("time,open,high,low,close,Volume\n" + "\n".join(f"{1704153600 + i * 300},1,2,0.5,1.5,{i}" for i in range(60)),
     "2024-01-02 00:00"),
    ("Gmt time,Open,High,Low,Close,Volume\n" + "\n".join(
        f"02.01.2024 {h:02d}:{m:02d}:00.000 GMT+0200,1.1,1.2,1.0,1.15,10" for h in range(5) for m in range(0, 60, 5)),
     "2024-01-01 22:00"),
    ("Date,Open,High,Low,Close\n" + "\n".join(f"2024-01-02T{h:02d}:00:00Z,1,1.2,0.9,1.1" for h in range(24)),
     "2024-01-02 00:00"),
    ("date;time;o;h;l;c\n" + "\n".join(f"2024-01-03;{h:02d}:00;5;6;4;5.5" for h in range(10)), "2024-01-03 00:00"),
])
def test_parse_common_csv_layouts(text, first):
    frame = hi.parse_csv(text.encode())
    assert frame.index[0] == pd.Timestamp(first, tz=UTC)
    assert (frame["high"] >= frame[["open", "close"]].max(axis=1)).all()


def test_parse_csv_rejects_garbage():
    with pytest.raises(hi.HistoryError, match="missing column"):
        hi.parse_csv(b"a,b,c\n1,2,3\n")
    with pytest.raises(hi.HistoryError, match="empty"):
        hi.parse_csv(b"   ")
    with pytest.raises(hi.HistoryError, match="time"):
        hi.parse_csv(b"time,open,high,low,close\nnot-a-date,1,2,0,1\nalso-bad,1,2,0,1\n")


def test_resample_utc_and_ny_close_alignment():
    index = pd.date_range("2024-01-08 00:00", periods=12 * 24 * 3, freq="5min", tz=UTC, name="time")
    frame = pd.DataFrame({"open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "volume": 1.0}, index=index)
    h4_utc = hi.resample(frame, "H4")
    assert h4_utc.index[1] - h4_utc.index[0] == pd.Timedelta(hours=4)
    assert h4_utc.index[0].hour == 0 and h4_utc["volume"].iloc[0] == 48
    d1 = hi.resample(frame, "D1", align="ny_close")
    ny = d1.index.tz_convert("America/New_York")
    assert all(t.hour == 17 for t in ny)  # daily candles open at 17:00 New York (5 pm close)
    h4 = hi.resample(frame, "H4", align="ny_close")
    assert sorted({t.hour for t in h4.index.tz_convert("America/New_York")}) == [1, 5, 9, 13, 17, 21]


def test_filename_guess_and_csv_path_safety(tmp_path):
    assert hi.guess_symbol_timeframe("XAUUSDm_M5_202401020000_202403292355.csv") == ("XAUUSD", "M5")
    assert hi.guess_symbol_timeframe("btcusdt-h1.csv") == ("BTCUSD", "H1")
    assert hi.guess_symbol_timeframe("random.csv") == (None, None)
    (tmp_path / "ok.csv").write_text("x")
    assert hi.csv_path(tmp_path, "ok.csv") == (tmp_path / "ok.csv").resolve()
    for bad in ("../ok.csv", "..\\ok.csv", "/etc/passwd", ".hidden.csv", "ok.exe", "", "missing.csv"):
        with pytest.raises(hi.HistoryError):
            hi.csv_path(tmp_path, bad)
    assert hi.safe_filename("../../evil name!.csv") == "evil_name_.csv"
    assert hi.safe_filename("data") == "data.csv"


def test_save_upload_validates_and_lists(tmp_path):
    info = hi.save_csv_upload(tmp_path, "XAUUSD_M5.csv", mt5_export(200))
    assert info["bars"] == 200 and info["symbol"] == "XAUUSD" and info["timeframe"] == "M5"
    listed = hi.list_csv_files(tmp_path)
    assert [row["name"] for row in listed] == ["XAUUSD_M5.csv"]
    with pytest.raises(hi.HistoryError, match="at least"):
        hi.save_csv_upload(tmp_path, "tiny.csv", mt5_export(10))
    with pytest.raises(hi.HistoryError, match="larger"):
        hi.save_csv_upload(tmp_path, "big.csv", mt5_export(200), max_bytes=100)
    assert not (tmp_path / "tiny.csv").exists()


def test_load_history_csv_resamples_lower_timeframes(settings):
    folder = hi.history_dir(settings)
    folder.mkdir(parents=True, exist_ok=True)
    index = pd.date_range("2024-01-08", periods=600, freq="1min", tz=UTC)
    m1 = pd.DataFrame({"time": index.strftime("%Y-%m-%d %H:%M:%S"), "open": 1.0, "high": 1.5, "low": 0.5,
                       "close": 1.2, "volume": 2.0})
    m1.to_csv(folder / "EURUSD_M1.csv", index=False)
    frame = hi.load_history("csv:EURUSD_M1.csv", "EURUSD", "M5", datetime(2024, 1, 8, tzinfo=UTC),
                            datetime(2024, 1, 9, tzinfo=UTC), settings=settings)
    assert hi.infer_timeframe(frame) == "M5" and len(frame) == 120 and frame["volume"].iloc[0] == 10.0
    same = hi.load_history("csv:EURUSD_M1.csv", "EURUSD", "M1", datetime(2024, 1, 8, tzinfo=UTC),
                           datetime(2024, 1, 9, tzinfo=UTC), settings=settings)
    assert len(same) == 600
    hourly = hi.resample(frame, "H1")
    hourly.reset_index().assign(time=lambda d: d["time"].dt.strftime("%Y-%m-%d %H:%M")).to_csv(folder / "EURUSD_H1.csv", index=False)
    with pytest.raises(hi.HistoryError, match="holds H1"):
        hi.load_history("csv:EURUSD_H1.csv", "EURUSD", "M5", datetime(2024, 1, 8, tzinfo=UTC),
                        datetime(2024, 1, 9, tzinfo=UTC), settings=settings)
    with pytest.raises(hi.HistoryError, match="after the start"):
        hi.load_history("synthetic", "EURUSD", "M5", datetime(2024, 1, 9, tzinfo=UTC),
                        datetime(2024, 1, 8, tzinfo=UTC), settings=settings)
    with pytest.raises(hi.HistoryError, match="unknown data source"):
        hi.parse_source("ftp:somewhere")


def test_binance_history_is_paginated():
    start = datetime(2024, 1, 1, tzinfo=UTC)
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        calls.append(params)
        begin = int(params["startTime"])
        end = int(params["endTime"])
        rows = []
        t = -(-begin // 300_000) * 300_000  # Binance returns klines on the interval grid
        while t <= end and len(rows) < 1000:
            rows.append([t, "1", "2", "0.5", "1.5", "10"])
            t += 300_000
        return httpx.Response(200, json=rows)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    frame = hi.fetch_binance("BTCUSDT", "M5", start, start + timedelta(days=5), client=client, pause=0)
    assert len(frame) == 5 * 288
    assert len(calls) == 2 and calls[1]["startTime"] != calls[0]["startTime"]
    assert frame.index[-1] < pd.Timestamp(start + timedelta(days=5))


def test_yahoo_history_range_limit_and_parse():
    with pytest.raises(hi.HistoryError, match="only keeps"):
        hi.fetch_yahoo("GC=F", "M5", datetime(2020, 1, 1, tzinfo=UTC), datetime(2020, 2, 1, tzinfo=UTC))
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    stamps = [int((now - timedelta(minutes=5 * (50 - i))).timestamp()) for i in range(50)]

    def handler(request: httpx.Request) -> httpx.Response:
        body = {"chart": {"result": [{"timestamp": stamps, "indicators": {"quote": [{
            "open": [1.0] * 50, "high": [2.0] * 50, "low": [0.5] * 50, "close": [1.5] * 49 + [None], "volume": [5] * 50}]}}],
            "error": None}}
        return httpx.Response(200, content=json.dumps(body))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    frame = hi.fetch_yahoo("GC=F", "M5", now - timedelta(days=1), now + timedelta(minutes=1), client=client)
    assert len(frame) == 49  # the bar without a close is dropped


def test_synthetic_market_is_deterministic_and_closed_on_weekends():
    start, end = datetime(2024, 1, 5, tzinfo=UTC), datetime(2024, 1, 9, tzinfo=UTC)
    a = hi.synthetic_ohlcv("XAUUSD", "M5", start, end, seed=3)
    b = hi.synthetic_ohlcv("XAUUSD", "M5", start, end, seed=3)
    c = hi.synthetic_ohlcv("XAUUSD", "M5", start, end, seed=4)
    pd.testing.assert_frame_equal(a, b)
    assert not np.allclose(a["close"].to_numpy(), c["close"].to_numpy()[:len(a)])
    saturday = a[(a.index >= pd.Timestamp("2024-01-06 12:00", tz=UTC)) & (a.index < pd.Timestamp("2024-01-07 12:00", tz=UTC))]
    assert saturday.empty
    crypto = hi.synthetic_ohlcv("BTCUSD", "M5", start, end, seed=3)
    assert len(crypto) == 4 * 288
    assert (a["high"] >= a["low"]).all() and (a["volume"] > 0).all()


def test_default_source_follows_the_paper_feed(settings):
    assert hi.default_source(settings, "XAUUSD").startswith("yahoo:")
    assert hi.default_source(settings, "UNKNOWN") == "synthetic"
