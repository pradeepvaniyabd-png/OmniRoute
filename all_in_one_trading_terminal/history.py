"""
history.py — Historical candles for the Strategy Lab (backtester).

A *source* string selects where the candles come from:

    csv:<file>          a CSV in DATA_DIR/history — MT5 "Export bars", TradingView, Dukascopy
                        or any ``time,open,high,low,close[,volume]`` file
    mt5[:<symbol>]      the MetaTrader 5 terminal's own history (Windows, MT5 installed)
    binance:<pair>      Binance spot klines (crypto), fetched page by page
    yahoo:<ticker>      Yahoo Finance chart API (Yahoo keeps only ~60 days of 5-minute bars)
    synthetic[:<seed>]  a deterministic synthetic market — for demos and tests, NOT real prices

Everything returns the same frame shape as the live feeds: a UTC ``DatetimeIndex`` of bar
*open* times named ``time`` and float64 ``open/high/low/close/volume`` columns.
"""

from __future__ import annotations

import csv
import io
import logging
import math
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import quote

import httpx
import numpy as np
import pandas as pd

from config import (
    DEFAULT_PAPER_SPECS,
    NEW_YORK,
    TIMEFRAME_MINUTES,
    Settings,
    canonical_symbol,
    paper_spec_for,
)

log = logging.getLogger("history")

UTC = timezone.utc
OHLCV = ("open", "high", "low", "close", "volume")
SOURCE_KINDS = ("csv", "mt5", "binance", "yahoo", "synthetic")
CSV_SUFFIXES = (".csv", ".txt")
MAX_CSV_BYTES = 256 * 1024 * 1024
RESAMPLE_RULES = {"M1": "1min", "M5": "5min", "M15": "15min", "M30": "30min", "H1": "1h",
                  "H4": "4h", "D1": "1D"}
AGGREGATION = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
SYMBOL_TF_RE = re.compile(r"([A-Za-z]{3,12})[^A-Za-z0-9]*?(M1|M5|M15|M30|H1|H4|D1)(?![0-9])", re.I)
BINANCE_HOSTS = ("https://data-api.binance.vision", "https://api.binance.com")
YAHOO_HOSTS = ("https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com")
BINANCE_INTERVALS = {"M1": "1m", "M5": "5m", "M15": "15m", "M30": "30m", "H1": "1h", "H4": "4h",
                     "D1": "1d"}
YAHOO_INTERVALS = {"M1": "1m", "M5": "5m", "M15": "15m", "M30": "30m", "H1": "60m", "H4": "60m",
                   "D1": "1d"}
YAHOO_MAX_DAYS = {"M1": 7, "M5": 59, "M15": 59, "M30": 59, "H1": 729, "H4": 729, "D1": 36500}
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) TradingSuperTerminal/2.0"
TIME_COLUMNS = ("time", "datetime", "date_time", "timestamp", "gmt_time", "local_time",
                "open_time", "date")
VOLUME_COLUMNS = ("volume", "tickvol", "tick_volume", "tickvolume", "vol", "real_volume")
TIME_FORMATS = ("%Y.%m.%d %H:%M:%S", "%Y.%m.%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S",
                "%Y-%m-%d %H:%M", "%d.%m.%Y %H:%M:%S.%f", "%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M",
                "%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M", "%Y%m%d %H%M%S", "%Y%m%d %H:%M:%S",
                "%Y.%m.%d", "%Y-%m-%d")
OFFSET_TIME_FORMATS = ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d %H:%M:%S%z", "%d.%m.%Y %H:%M:%S.%f%z",
                       "%Y.%m.%d %H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z")


class HistoryError(RuntimeError):
    """Historical data could not be loaded (bad file, unreachable source, no bars in range)."""


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def empty_frame() -> pd.DataFrame:
    return pd.DataFrame({column: pd.Series(dtype="float64") for column in OHLCV},
                        index=pd.DatetimeIndex([], tz=UTC, name="time"))


def history_dir(settings: Settings) -> Path:
    return settings.app.data_dir / "history"


def parse_source(spec: str) -> tuple[str, str]:
    """``"binance:BTCUSDT"`` → ``("binance", "BTCUSDT")``; validates the kind."""
    kind, _, value = (spec or "").strip().partition(":")
    kind = kind.strip().lower()
    value = value.strip()
    if kind not in SOURCE_KINDS:
        raise HistoryError(f"unknown data source '{spec}' (use {', '.join(SOURCE_KINDS)})")
    if kind in ("csv", "binance", "yahoo") and not value:
        raise HistoryError(f"data source '{kind}' needs a value, e.g. {kind}:<name>")
    return kind, value


def timeframe_minutes(timeframe: str) -> int:
    try:
        return TIMEFRAME_MINUTES[timeframe.upper()]
    except KeyError as exc:
        raise HistoryError(f"unsupported timeframe {timeframe}") from exc


def as_utc(moment: datetime | str | pd.Timestamp) -> datetime:
    stamp = pd.Timestamp(moment)
    stamp = stamp.tz_localize(UTC) if stamp.tzinfo is None else stamp.tz_convert(UTC)
    return stamp.to_pydatetime()


def normalise_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """Sorted, de-duplicated, float64 OHLCV with a consistent high/low envelope."""
    if frame.empty:
        return empty_frame()
    out = frame.loc[:, list(OHLCV)].astype("float64")
    out = out[~out.index.duplicated(keep="last")].sort_index()
    out = out.dropna(subset=["open", "high", "low", "close"])
    out = out[(out[["open", "high", "low", "close"]] > 0).all(axis=1)]
    out["volume"] = out["volume"].fillna(0.0).clip(lower=0.0)
    out["high"] = out[["open", "high", "low", "close"]].max(axis=1)
    out["low"] = out[["open", "high", "low", "close"]].min(axis=1)
    out.index.name = "time"
    return out


def slice_range(frame: pd.DataFrame, start: datetime | None, end: datetime | None) -> pd.DataFrame:
    if frame.empty:
        return frame
    mask = np.ones(len(frame), dtype=bool)
    if start is not None:
        mask &= frame.index >= pd.Timestamp(as_utc(start))
    if end is not None:
        mask &= frame.index < pd.Timestamp(as_utc(end))
    return frame[mask]


def infer_timeframe(frame: pd.DataFrame) -> str | None:
    """The bar size of ``frame`` (median spacing), if it matches a known timeframe."""
    if len(frame) < 3:
        return None
    gaps = (frame.index[1:] - frame.index[:-1]).total_seconds().to_numpy() / 60.0
    gaps = gaps[gaps > 0]
    if not len(gaps):
        return None
    minutes = float(np.median(gaps))
    for name, size in TIMEFRAME_MINUTES.items():
        if abs(minutes - size) <= max(0.5, size * 0.02):
            return name
    return None


def resample(frame: pd.DataFrame, timeframe: str, align: str = "utc") -> pd.DataFrame:
    """Aggregate candles to ``timeframe``.

    ``align="ny_close"`` buckets H4 / D1 bars on a New York + 7h clock — the forex-broker
    convention (daily candle closes at 17:00 New York, DST-aware) that MT5 servers use.
    """
    rule = RESAMPLE_RULES.get(timeframe.upper())
    if rule is None:
        raise HistoryError(f"unsupported timeframe {timeframe}")
    if frame.empty:
        return empty_frame()
    if align == "ny_close" and timeframe.upper() in ("H4", "D1"):
        wall = frame.index.tz_convert(NEW_YORK).tz_localize(None) + pd.Timedelta(hours=7)
        starts = frame.index - (wall - wall.floor(rule))
        out = frame.groupby(starts).agg(AGGREGATION)
        out.index = pd.DatetimeIndex(out.index, name="time").tz_convert(UTC)
    else:
        out = frame.resample(rule, label="left", closed="left").agg(AGGREGATION)
    return normalise_frame(out.dropna(subset=["open"]))


# --------------------------------------------------------------------------- #
# CSV files
# --------------------------------------------------------------------------- #
def _clean_column(name: Any) -> str:
    text = str(name).strip().strip("<>").strip().lower()
    return re.sub(r"[^a-z0-9]+", "_", text).strip("_")


def _sniff_delimiter(sample: str) -> str:
    first = next((line for line in sample.splitlines() if line.strip()), "")
    counts = {delim: first.count(delim) for delim in ("\t", ";", ",", "|")}
    best = max(counts, key=counts.get)
    if counts[best]:
        return best
    try:
        return csv.Sniffer().sniff(sample[:4096]).delimiter
    except csv.Error:
        return ","


def _parse_times(values: pd.Series) -> pd.DatetimeIndex:
    if pd.api.types.is_numeric_dtype(values):
        numbers = pd.to_numeric(values, errors="coerce")
        top = float(numbers.abs().max() or 0.0)
        unit = "us" if top > 1e14 else "ms" if top > 1e11 else "s"
        return pd.DatetimeIndex(pd.to_datetime(numbers, unit=unit, utc=True, errors="coerce"))
    text = values.astype(str).str.strip()
    text = text.str.replace(r"\s*(GMT|UTC)\s*", "", regex=True).str.replace(r"Z$", "+00:00", regex=True)
    with_offset = bool(text.head(200).str.contains(r"[+-]\d{2}:?\d{2}$", regex=True).mean() > 0.5)
    formats = OFFSET_TIME_FORMATS if with_offset else TIME_FORMATS
    sample = text.head(200)
    for fmt in formats:
        if pd.to_datetime(sample, format=fmt, errors="coerce", utc=with_offset).notna().all():
            full = pd.to_datetime(text, format=fmt, errors="coerce", utc=with_offset)
            if full.notna().mean() >= 0.95:
                return pd.DatetimeIndex(full)
    for kwargs in ({"format": "ISO8601"}, {"format": "mixed"}, {"format": "mixed", "dayfirst": True}):
        try:
            parsed = pd.to_datetime(text, errors="coerce", utc=with_offset, **kwargs)
        except (TypeError, ValueError):
            continue
        if parsed.notna().mean() >= 0.95:
            return pd.DatetimeIndex(parsed)
    raise HistoryError("could not understand the time column — use e.g. 2024-01-31 13:05:00")


def parse_csv(source: str | Path | bytes | io.IOBase, utc_offset_hours: float = 0.0) -> pd.DataFrame:
    """Read candles from a CSV export.

    Handles MT5 "Export bars" (``<DATE> <TIME> <OPEN> … <TICKVOL>``, tab separated),
    TradingView / generic exports (``time,open,high,low,close,volume`` with ISO or epoch
    times) and Dukascopy (``Gmt time,Open,…``).  Naive times are taken to be in
    ``UTC + utc_offset_hours`` (MT5 exports use the broker's server time, usually +2/+3).
    """
    if isinstance(source, (str, Path)):
        path = Path(source)
        if not path.is_file():
            raise HistoryError(f"CSV file not found: {path.name}")
        if path.stat().st_size > MAX_CSV_BYTES:
            raise HistoryError(f"{path.name} is larger than {MAX_CSV_BYTES // (1024 * 1024)} MB")
        raw = path.read_bytes()
    elif isinstance(source, bytes):
        raw = source
    else:
        raw = source.read()
        raw = raw.encode("utf-8") if isinstance(raw, str) else raw
    text = raw.decode("utf-8-sig", errors="replace")
    if not text.strip():
        raise HistoryError("the CSV file is empty")
    delimiter = _sniff_delimiter(text[:8192])
    try:
        table = pd.read_csv(io.StringIO(text), sep=delimiter, engine="c", skipinitialspace=True,
                            on_bad_lines="skip", low_memory=False)
    except (pd.errors.ParserError, ValueError) as exc:
        raise HistoryError(f"could not read the CSV: {exc}") from exc
    table.columns = [_clean_column(c) for c in table.columns]
    aliases = {"o": "open", "h": "high", "l": "low", "c": "close", "v": "volume", "last": "close",
               "price": "close"}
    table = table.rename(columns={k: v for k, v in aliases.items() if k in table.columns
                                  and v not in table.columns})
    missing = [c for c in ("open", "high", "low", "close") if c not in table.columns]
    if missing:
        raise HistoryError(f"missing column(s) {', '.join(missing)} — found {', '.join(map(str, table.columns[:10]))}")
    if "date" in table.columns and "time" in table.columns:
        stamps = _parse_times(table["date"].astype(str).str.strip() + " " + table["time"].astype(str).str.strip())
    else:
        column = next((c for c in TIME_COLUMNS if c in table.columns), None)
        if column is None:
            raise HistoryError("no time/date column found")
        stamps = _parse_times(table[column])
    if stamps.tz is None:
        stamps = (stamps - pd.Timedelta(hours=float(utc_offset_hours))).tz_localize(UTC)
    else:
        stamps = stamps.tz_convert(UTC)
    volume_col = next((c for c in VOLUME_COLUMNS if c in table.columns), None)
    frame = pd.DataFrame({
        "open": pd.to_numeric(table["open"], errors="coerce").to_numpy(),
        "high": pd.to_numeric(table["high"], errors="coerce").to_numpy(),
        "low": pd.to_numeric(table["low"], errors="coerce").to_numpy(),
        "close": pd.to_numeric(table["close"], errors="coerce").to_numpy(),
        "volume": (pd.to_numeric(table[volume_col], errors="coerce").to_numpy()
                   if volume_col else np.zeros(len(table))),
    }, index=pd.DatetimeIndex(stamps, name="time"))
    frame = frame[frame.index.notna()]
    frame = normalise_frame(frame)
    if frame.empty:
        raise HistoryError("the CSV contains no valid candles")
    return frame


def guess_symbol_timeframe(filename: str) -> tuple[str | None, str | None]:
    match = SYMBOL_TF_RE.search(Path(filename).stem)
    if not match:
        return None, None
    symbol = canonical_symbol(match.group(1))
    known = next((k for k in sorted(DEFAULT_PAPER_SPECS, key=len, reverse=True) if symbol.startswith(k)), None)
    return known or symbol, match.group(2).upper()


def safe_filename(name: str) -> str:
    base = FILENAME_RE.sub("_", Path(str(name)).name).strip("._")
    if not base:
        raise HistoryError("invalid file name")
    if not base.lower().endswith(CSV_SUFFIXES):
        base += ".csv"
    return base[:120]


def csv_path(directory: Path, name: str) -> Path:
    """Resolve ``name`` inside ``directory`` only (no traversal, CSV/TXT files only)."""
    raw = str(name or "")
    if (not raw or "/" in raw or "\\" in raw or raw.startswith(".")
            or not raw.lower().endswith(CSV_SUFFIXES)):
        raise HistoryError(f"invalid CSV name '{name}'")
    path = (directory / raw).resolve()
    if path.parent != directory.resolve():
        raise HistoryError(f"invalid CSV name '{name}'")
    if not path.is_file():
        raise HistoryError(f"CSV file '{raw}' not found in {directory.name}/")
    return path


def list_csv_files(directory: Path) -> list[dict[str, Any]]:
    if not directory.is_dir():
        return []
    rows = []
    for path in sorted(directory.iterdir(), key=lambda p: p.name.lower()):
        if not path.is_file() or not path.name.lower().endswith(CSV_SUFFIXES):
            continue
        stat = path.stat()
        symbol, timeframe = guess_symbol_timeframe(path.name)
        rows.append({"name": path.name, "size": stat.st_size, "symbol": symbol, "timeframe": timeframe,
                     "modified": datetime.fromtimestamp(stat.st_mtime, UTC).isoformat(timespec="seconds")})
    return rows


def describe_frame(frame: pd.DataFrame) -> dict[str, Any]:
    return {"bars": int(len(frame)), "timeframe": infer_timeframe(frame),
            "first": frame.index[0].isoformat() if len(frame) else None,
            "last": frame.index[-1].isoformat() if len(frame) else None}


def save_csv_upload(directory: Path, filename: str, content: str | bytes,
                    max_bytes: int = 64 * 1024 * 1024, utc_offset_hours: float = 0.0) -> dict[str, Any]:
    """Validate an uploaded CSV (it must parse) and store it in the history folder."""
    data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
    if not data.strip():
        raise HistoryError("the uploaded file is empty")
    if len(data) > max_bytes:
        raise HistoryError(f"file is larger than {max_bytes // (1024 * 1024)} MB")
    frame = parse_csv(data, utc_offset_hours)
    if len(frame) < 50:
        raise HistoryError(f"only {len(frame)} candles found — upload at least a few days of bars")
    name = safe_filename(filename)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / name
    temp = target.with_suffix(target.suffix + ".part")
    temp.write_bytes(data)
    temp.replace(target)
    symbol, timeframe = guess_symbol_timeframe(name)
    info = describe_frame(frame)
    return {"name": name, "size": len(data), "symbol": symbol,
            "timeframe": timeframe or info["timeframe"], **info}


# --------------------------------------------------------------------------- #
# Remote sources
# --------------------------------------------------------------------------- #
def _client(client: httpx.Client | None, timeout: float) -> tuple[httpx.Client, bool]:
    if client is not None:
        return client, False
    return httpx.Client(timeout=timeout, follow_redirects=True,
                        headers={"User-Agent": USER_AGENT, "Accept": "application/json"}), True


def _get_json(client: httpx.Client, hosts: Iterable[str], path: str, params: dict[str, Any]) -> Any:
    error = "no host reachable"
    for host in hosts:
        try:
            response = client.get(host + path, params=params)
        except httpx.HTTPError as exc:
            error = str(exc) or exc.__class__.__name__
            continue
        if response.status_code == 200:
            try:
                return response.json()
            except ValueError as exc:
                error = f"invalid JSON from {host}: {exc}"
                continue
        error = f"HTTP {response.status_code} from {host}"
        if response.status_code in (418, 429):
            break
    raise HistoryError(error)


def fetch_binance(pair: str, timeframe: str, start: datetime, end: datetime, *,
                  client: httpx.Client | None = None, timeout: float = 15.0, max_pages: int = 400,
                  pause: float = 0.12, progress: Callable[[float], None] | None = None,
                  cancelled: Callable[[], bool] | None = None) -> pd.DataFrame:
    interval = BINANCE_INTERVALS.get(timeframe.upper())
    if interval is None:
        raise HistoryError(f"Binance has no {timeframe} klines")
    http, owned = _client(client, timeout)
    start_ms = int(as_utc(start).timestamp() * 1000)
    end_ms = int(as_utc(end).timestamp() * 1000)
    span = max(1, end_ms - start_ms)
    rows: list[list[Any]] = []
    cursor = start_ms
    try:
        for _ in range(max_pages):
            if cancelled and cancelled():
                raise HistoryError("cancelled")
            data = _get_json(http, BINANCE_HOSTS, "/api/v3/klines",
                             {"symbol": pair.upper(), "interval": interval, "startTime": cursor,
                              "endTime": end_ms - 1, "limit": 1000})
            if isinstance(data, dict) and data.get("msg"):
                raise HistoryError(f"Binance: {data['msg']}")
            if not isinstance(data, list) or not data:
                break
            rows.extend(data)
            last_open = int(data[-1][0])
            if progress:
                progress(min(1.0, (last_open - start_ms) / span))
            if len(data) < 1000 or last_open >= end_ms:
                break
            cursor = last_open + 1
            if pause:
                time.sleep(pause)
    finally:
        if owned:
            http.close()
    if not rows:
        raise HistoryError(f"Binance returned no {timeframe} candles for {pair} in that range")
    index = pd.DatetimeIndex(pd.to_datetime([int(r[0]) for r in rows], unit="ms", utc=True), name="time")
    frame = pd.DataFrame({"open": [float(r[1]) for r in rows], "high": [float(r[2]) for r in rows],
                          "low": [float(r[3]) for r in rows], "close": [float(r[4]) for r in rows],
                          "volume": [float(r[5]) for r in rows]}, index=index)
    return slice_range(normalise_frame(frame), start, end)


def fetch_yahoo(ticker: str, timeframe: str, start: datetime, end: datetime, *,
                client: httpx.Client | None = None, timeout: float = 20.0) -> pd.DataFrame:
    tf = timeframe.upper()
    interval = YAHOO_INTERVALS.get(tf)
    if interval is None:
        raise HistoryError(f"Yahoo has no {timeframe} candles")
    oldest = datetime.now(UTC) - timedelta(days=YAHOO_MAX_DAYS[tf])
    if as_utc(start) < oldest:
        raise HistoryError(f"Yahoo only keeps about {YAHOO_MAX_DAYS[tf]} days of {tf} candles — "
                           f"start on/after {oldest:%Y-%m-%d}, or import an MT5/CSV history instead")
    http, owned = _client(client, timeout)
    try:
        data = _get_json(http, YAHOO_HOSTS, f"/v8/finance/chart/{quote(ticker, safe='=.-^')}",
                         {"interval": interval, "period1": int(as_utc(start).timestamp()),
                          "period2": int(as_utc(end).timestamp()), "includePrePost": "false"})
    finally:
        if owned:
            http.close()
    chart = (data or {}).get("chart") or {}
    if chart.get("error"):
        raise HistoryError(f"Yahoo: {chart['error'].get('description') if isinstance(chart['error'], dict) else chart['error']}")
    result = (chart.get("result") or [None])[0]
    if not result or not result.get("timestamp"):
        raise HistoryError(f"Yahoo returned no {tf} candles for {ticker} in that range")
    stamps = result["timestamp"]
    quotes = ((result.get("indicators") or {}).get("quote") or [{}])[0]

    def column(name: str, fill: Any = None) -> np.ndarray:
        return pd.to_numeric(pd.Series(quotes.get(name) or [fill] * len(stamps)), errors="coerce").to_numpy()

    frame = pd.DataFrame({"open": column("open"), "high": column("high"), "low": column("low"),
                          "close": column("close"), "volume": column("volume", 0)},
                         index=pd.DatetimeIndex(pd.to_datetime(stamps, unit="s", utc=True), name="time"))
    frame = normalise_frame(frame)
    if tf == "H4":
        frame = resample(frame, "H4")
    return slice_range(frame, start, end)


def fetch_mt5(broker: Any, symbol: str, timeframe: str, start: datetime, end: datetime) -> pd.DataFrame:
    """History from a connected ``MT5Broker`` (resolves the broker's symbol name/suffix)."""
    if broker is None:
        raise HistoryError("MetaTrader 5 is not available on this computer")
    if not broker.ensure_connected():
        raise HistoryError(f"MetaTrader 5 is not connected: {getattr(broker, 'last_error', '') or 'unknown error'}")
    resolved = broker.resolve_symbol(symbol) or symbol
    frame = broker.get_rates_range(resolved, timeframe, as_utc(start), as_utc(end))
    if frame is None or frame.empty:
        raise HistoryError(f"MT5 has no {timeframe} history for {resolved} in that range "
                           f"({getattr(broker, 'last_error', '') or 'scroll the MT5 chart back to download it'})")
    return slice_range(normalise_frame(frame), start, end)


# --------------------------------------------------------------------------- #
# Synthetic market (demo / tests)
# --------------------------------------------------------------------------- #
SYNTHETIC_PROFILE = {
    # base price, daily volatility (fraction), trades 24/7
    "XAUUSD": (2350.0, 0.011, False), "XAGUSD": (28.0, 0.018, False), "BTCUSD": (65000.0, 0.030, True),
    "ETHUSD": (3200.0, 0.035, True), "EURUSD": (1.0850, 0.0045, False), "GBPUSD": (1.2700, 0.0050, False),
    "USDJPY": (155.0, 0.0050, False), "DXY": (104.5, 0.0035, False),
}


def _session_multiplier(index: pd.DatetimeIndex) -> np.ndarray:
    hours = index.tz_convert(NEW_YORK).hour + index.tz_convert(NEW_YORK).minute / 60.0
    mult = np.full(len(index), 0.55)
    mult[(hours >= 2) & (hours < 5)] = 1.35      # London open
    mult[(hours >= 5) & (hours < 7)] = 1.0
    mult[(hours >= 7) & (hours < 11)] = 1.6      # New York AM / overlap
    mult[(hours >= 11) & (hours < 14)] = 0.9
    mult[(hours >= 14) & (hours < 16)] = 1.1
    mult[(hours >= 19) | (hours < 2)] = 0.7      # Asia
    return mult


def synthetic_ohlcv(symbol: str, timeframe: str, start: datetime, end: datetime, seed: int = 7,
                    substeps: int = 6) -> pd.DataFrame:
    """A reproducible random market with trending/ranging regimes, session volatility,
    volatility clustering and occasional liquidity-sweep wicks. Not real prices."""
    key = canonical_symbol(symbol)
    base_price, daily_vol, all_week = SYNTHETIC_PROFILE.get(key, (100.0, 0.012, False))
    minutes = timeframe_minutes(timeframe)
    index = pd.date_range(pd.Timestamp(as_utc(start)).floor(f"{minutes}min"), pd.Timestamp(as_utc(end)),
                          freq=f"{minutes}min", inclusive="left", tz=UTC, name="time")
    if not all_week and len(index):
        ny = index.tz_convert(NEW_YORK)
        weekday, hour = ny.day_of_week, ny.hour
        open_market = ~((weekday == 5) | ((weekday == 4) & (hour >= 17)) | ((weekday == 6) & (hour < 17)))
        index = index[open_market]
    n = len(index)
    if n == 0:
        return empty_frame()
    seed_offset = sum(ord(ch) for ch in key)
    rng = np.random.default_rng([int(seed), seed_offset])
    bars_per_day = 1440.0 / minutes
    sigma_bar = daily_vol / math.sqrt(bars_per_day)
    session = _session_multiplier(index)
    # volatility clustering: AR(1) on log-volatility with a ~12 hour memory on every timeframe
    phi = math.exp(-1.0 / max(1.0, 0.5 * bars_per_day))
    innovation = 0.35 * math.sqrt(1.0 - phi * phi)
    shocks = rng.standard_normal(n)
    log_vol = np.empty(n)
    level = 0.0
    for i in range(n):
        level = phi * level + innovation * shocks[i]
        log_vol[i] = level
    sigma = sigma_bar * session * np.exp(log_vol - 0.5 * float(np.var(log_vol)))
    # trending / ranging regimes; trend speed in daily volatilities per day (timeframe independent)
    drift = np.zeros(n)
    i = 0
    while i < n:
        length = int(rng.geometric(1.0 / (bars_per_day * 0.8))) + 12
        kind = rng.choice(3, p=[0.36, 0.36, 0.28])
        strength = rng.uniform(0.8, 2.0)
        drift[i:i + length] = (strength if kind == 0 else -strength if kind == 1 else 0.0)
        i += length
    drift = drift * daily_vol / bars_per_day * session / float(session.mean())
    steps = (drift[:, None] / substeps
             + (sigma[:, None] / math.sqrt(substeps)) * rng.standard_t(5, (n, substeps)) * math.sqrt(3 / 5))
    path = np.cumsum(steps.ravel()).reshape(n, substeps) + math.log(base_price)
    closes = path[:, -1]
    opens = np.concatenate(([math.log(base_price)], closes[:-1]))
    highs = np.maximum(opens, path.max(axis=1))
    lows = np.minimum(opens, path.min(axis=1))
    # liquidity sweeps: a wick through the recent extreme that closes back inside
    sweep = (rng.random(n) < 0.012 * session) & (np.arange(n) > 30)
    wick = rng.uniform(0.6, 1.8, n) * sigma
    up = rng.random(n) < 0.5
    highs = np.where(sweep & up, highs + wick, highs)
    lows = np.where(sweep & ~up, lows - wick, lows)
    volume = np.round((np.abs(closes - opens) / np.maximum(sigma, 1e-12) + 0.6)
                      * session * 400.0 * rng.uniform(0.6, 1.4, n) * (1.0 + 1.5 * sweep))
    digits = int(paper_spec_for(key)["digits"])
    frame = pd.DataFrame({"open": np.round(np.exp(opens), digits), "high": np.round(np.exp(highs), digits),
                          "low": np.round(np.exp(lows), digits), "close": np.round(np.exp(closes), digits),
                          "volume": volume}, index=index)
    return normalise_frame(frame)


# --------------------------------------------------------------------------- #
# Dispatcher
# --------------------------------------------------------------------------- #
def load_history(source: str, symbol: str, timeframe: str, start: datetime, end: datetime, *,
                 settings: Settings, mt5_broker: Any = None, client: httpx.Client | None = None,
                 csv_utc_offset_hours: float = 0.0, progress: Callable[[float], None] | None = None,
                 cancelled: Callable[[], bool] | None = None) -> pd.DataFrame:
    """Candles of ``timeframe`` for ``symbol`` in ``[start, end)`` from ``source``.

    CSV files of a lower timeframe are resampled up; a CSV of a *higher* timeframe than
    requested is rejected (the strategy needs the base timeframe).
    """
    kind, value = parse_source(source)
    start, end = as_utc(start), as_utc(end)
    if end <= start:
        raise HistoryError("the end date must be after the start date")
    tf = timeframe.upper()
    if kind == "csv":
        frame = parse_csv(csv_path(history_dir(settings), value), csv_utc_offset_hours)
        native = infer_timeframe(frame)
        if native and timeframe_minutes(native) > timeframe_minutes(tf):
            raise HistoryError(f"{value} holds {native} candles — the strategy needs {tf} (or lower) bars")
        if native and native != tf:
            frame = resample(frame, tf)
        frame = slice_range(frame, start, end)
    elif kind == "mt5":
        frame = fetch_mt5(mt5_broker, value or symbol, tf, start, end)
    elif kind == "binance":
        frame = fetch_binance(value, tf, start, end, client=client, timeout=settings.paper.http_timeout,
                              progress=progress, cancelled=cancelled)
    elif kind == "yahoo":
        frame = fetch_yahoo(value, tf, start, end, client=client, timeout=settings.paper.http_timeout)
    else:
        seed = int(value) if value.isdigit() else 7
        frame = synthetic_ohlcv(symbol, tf, start, end, seed=seed)
    if frame.empty:
        raise HistoryError(f"no {tf} candles for {symbol} between {start:%Y-%m-%d} and {end:%Y-%m-%d}")
    return frame


def default_source(settings: Settings, symbol: str) -> str:
    """The paper-trading feed of ``symbol`` as a history source (falls back to synthetic)."""
    key = canonical_symbol(symbol)
    if getattr(settings.app, "demo_mode", False):
        return "synthetic"
    feed = settings.paper.data_sources.get(key, "")
    provider = feed.partition(":")[0].lower()
    if settings.broker_mode == "mt5":
        return "mt5"
    if provider in ("binance", "yahoo"):
        return feed
    if provider == "mt5":
        return "mt5"
    return "synthetic"
