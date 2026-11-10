"""
mt5_broker.py — MetaTrader 5 broker adapter (official MetaTrader5 package).
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import pandas as pd

from config import (
    NEW_YORK,
    Settings,
    canonical_symbol,
)
from broker_types import (  # noqa: F401
    BrokerAdapter, BrokerError, BrokerUnavailableError, MarketDataError, SymbolSpec, Tick, AccountInfo, PositionInfo, PendingOrderInfo, OrderResult, ClosedPositionSummary, volume_decimals, empty_rates, OHLCV,
)

try:  # pragma: no cover - only importable on Windows with the MT5 package installed
    import MetaTrader5 as mt5  # type: ignore[import-not-found]

    MT5_AVAILABLE = True
    MT5_IMPORT_ERROR: str | None = None
except Exception as _exc:  # noqa: BLE001 - any import failure means "not available"
    mt5 = None  # type: ignore[assignment]
    MT5_AVAILABLE = False
    MT5_IMPORT_ERROR = f"{type(_exc).__name__}: {_exc}"

log = logging.getLogger("execution")

UTC = timezone.utc


# --------------------------------------------------------------------------- #
# MetaTrader 5
# --------------------------------------------------------------------------- #
def _mt5_const(name: str, default: int) -> int:
    return int(getattr(mt5, name, default)) if mt5 is not None else default


class MT5Broker(BrokerAdapter):
    """Live execution through the MetaTrader 5 terminal (Windows)."""

    mode = "MT5"
    OFFSET_KEY = "mt5_server_offset_seconds"
    ALIASES: dict[str, tuple[str, ...]] = {
        "XAUUSD": ("GOLD",), "XAGUSD": ("SILVER",), "BTCUSD": ("BITCOIN", "BTCUSDT"),
        "ETHUSD": ("ETHEREUM", "ETHUSDT"),
        "DXY": ("USDX", "DX", "USDIDX", "DOLLARINDEX", "USDINDEX"),
        "US30": ("DJ30", "WS30", "DOW30"), "NAS100": ("USTEC", "NDX100", "US100"),
    }

    def __init__(self, settings: Settings, db: Any = None):
        if not MT5_AVAILABLE:
            raise BrokerUnavailableError(
                f"MetaTrader5 package unavailable ({MT5_IMPORT_ERROR}). It ships Windows wheels "
                "only — run on Windows with the MT5 terminal installed, or set BROKER_MODE=paper.")
        super().__init__(settings)
        self.cfg = settings.mt5
        self.db = db
        self._lock = threading.RLock()
        self._connected = False
        self._next_retry = 0.0
        self._backoff = 1.0
        self._symbol_cache: dict[str, str] = {}
        self._spec_cache: dict[str, tuple[float, SymbolSpec]] = {}
        self._offset: int | None = None
        self._offset_checked = 0.0
        self._offset_detected = False
        self._tick_memory: dict[str, int] = {}
        self._timeframes = {
            "M1": mt5.TIMEFRAME_M1, "M5": mt5.TIMEFRAME_M5, "M15": mt5.TIMEFRAME_M15,
            "M30": mt5.TIMEFRAME_M30, "H1": mt5.TIMEFRAME_H1, "H4": mt5.TIMEFRAME_H4,
            "D1": mt5.TIMEFRAME_D1,
        }
        self.RET_DONE = _mt5_const("TRADE_RETCODE_DONE", 10009)
        self.RET_SUCCESS = {self.RET_DONE, _mt5_const("TRADE_RETCODE_DONE_PARTIAL", 10010),
                            _mt5_const("TRADE_RETCODE_PLACED", 10008)}
        self.RET_RETRY = {_mt5_const("TRADE_RETCODE_REQUOTE", 10004),
                          _mt5_const("TRADE_RETCODE_PRICE_CHANGED", 10020),
                          _mt5_const("TRADE_RETCODE_PRICE_OFF", 10021),
                          _mt5_const("TRADE_RETCODE_TIMEOUT", 10012),
                          _mt5_const("TRADE_RETCODE_TOO_MANY_REQUESTS", 10024),
                          _mt5_const("TRADE_RETCODE_CONNECTION", 10031)}
        self.RET_INVALID_FILL = _mt5_const("TRADE_RETCODE_INVALID_FILL", 10030)
        self.RET_NO_CHANGES = _mt5_const("TRADE_RETCODE_NO_CHANGES", 10025)

    # ------------------------------------------------------------ lifecycle --
    def connect(self) -> bool:
        with self._lock:
            kwargs: dict[str, Any] = {"timeout": self.cfg.timeout_ms}
            if self.cfg.portable:
                kwargs["portable"] = True
            if self.cfg.login:
                kwargs.update(login=int(self.cfg.login), password=self.cfg.password,
                              server=self.cfg.server)
            try:
                if self.cfg.terminal_path:
                    ok = mt5.initialize(self.cfg.terminal_path, **kwargs)
                else:
                    ok = mt5.initialize(**kwargs)
            except Exception as exc:  # noqa: BLE001 - C extension may raise anything
                ok = False
                self.last_error = f"initialize raised {type(exc).__name__}: {exc}"
            if not ok:
                self.last_error = self.last_error or f"initialize failed: {mt5.last_error()}"
                log.error("MT5 %s", self.last_error)
                self._connected = False
                return False
            account = mt5.account_info()
            if account is None:
                self.last_error = f"no trading account: {mt5.last_error()}"
                log.error("MT5 %s", self.last_error)
                return False
            if self.cfg.login and int(account.login) != int(self.cfg.login):
                if not mt5.login(int(self.cfg.login), password=self.cfg.password,
                                 server=self.cfg.server, timeout=self.cfg.timeout_ms):
                    self.last_error = f"login failed: {mt5.last_error()}"
                    log.error("MT5 %s", self.last_error)
                    return False
                account = mt5.account_info()
            terminal = mt5.terminal_info()
            if terminal is not None and not terminal.trade_allowed:
                log.warning("MT5 Algo Trading is DISABLED in the terminal — orders will be rejected "
                            "until you press the 'Algo Trading' button.")
            self._connected = True
            self._backoff = 1.0
            self.last_error = None
            for canonical in self.settings.symbols:
                self.resolve_symbol(canonical)
            if self.settings.strategy.dxy_filter:
                self.resolve_symbol(self.settings.strategy.dxy_symbol)
            self._refresh_offset()
            log.info("Connected to MT5 account %s @ %s (%s, leverage 1:%s)", account.login,
                     account.server, account.currency, account.leverage)
            return True

    def shutdown(self) -> None:
        with self._lock:
            try:
                mt5.shutdown()
            except Exception:  # noqa: BLE001
                pass
            self._connected = False

    def ensure_connected(self) -> bool:
        with self._lock:
            if self._connected:
                try:
                    terminal = mt5.terminal_info()
                    account = mt5.account_info() if terminal is not None else None
                except Exception:  # noqa: BLE001
                    terminal = account = None
                if terminal is not None and account is not None:
                    if not terminal.connected:
                        self.last_error = "MT5 terminal offline (no connection to trade server)"
                        return False
                    return True
                log.warning("Lost IPC link to the MT5 terminal — reconnecting")
                self._connected = False
            now = time.monotonic()
            if now < self._next_retry:
                return False
            try:
                mt5.shutdown()
            except Exception:  # noqa: BLE001
                pass
            ok = self.connect()
            if not ok:
                self._next_retry = now + self._backoff
                self._backoff = min(self._backoff * 2.0, 60.0)
            return ok

    def is_connected(self) -> bool:
        with self._lock:
            if not self._connected:
                return False
            terminal = mt5.terminal_info()
            return bool(terminal is not None and terminal.connected)

    def ping_ms(self) -> float | None:
        with self._lock:
            terminal = mt5.terminal_info() if self._connected else None
        return round(terminal.ping_last / 1000.0, 1) if terminal is not None else None

    # ---------------------------------------------------------- server time --
    @staticmethod
    def ny_close_offset(now: datetime | None = None) -> int:
        """Common broker convention: UTC+2 (US winter) / UTC+3 (US summer) = NY close at 00:00."""
        moment = now or datetime.now(UTC)
        ny = moment.astimezone(NEW_YORK).utcoffset() or timedelta(hours=-5)
        return int(ny.total_seconds()) + 7 * 3600

    def server_offset_seconds(self) -> int:
        with self._lock:
            interval = 600.0 if self._offset_detected else 60.0
            if self._offset is None or time.monotonic() - self._offset_checked > interval:
                self._refresh_offset()
            return self._offset if self._offset is not None else self.ny_close_offset()

    def _refresh_offset(self) -> None:
        mode = self.cfg.server_utc_offset
        self._offset_checked = time.monotonic()
        if mode not in ("auto", "ny_close"):
            self._offset = int(round(float(mode) * 3600))
            self._offset_detected = True
            return
        if mode == "ny_close":
            self._offset = self.ny_close_offset()
            self._offset_detected = True
            return
        detected = self._detect_offset()
        if detected is not None:
            if detected != self._offset:
                log.info("MT5 server clock detected at UTC%+.1fh", detected / 3600.0)
            self._offset = detected
            self._offset_detected = True
            if self.db is not None:
                self.db.kv_set(self.OFFSET_KEY, detected)
            return
        if self._offset is None:
            cached = self.db.kv_get(self.OFFSET_KEY) if self.db is not None else None
            self._offset = int(cached) if cached is not None else self.ny_close_offset()
            log.info("MT5 server clock assumed UTC%+.1fh (%s) until live ticks confirm it",
                     self._offset / 3600.0, "cached" if cached is not None else "NY-close rule")

    def _detect_offset(self) -> int | None:
        """Vote using symbols whose last tick advanced since the previous check (live markets)."""
        now = time.time()
        votes: dict[int, int] = {}
        for name in set(self._symbol_cache.values()):
            tick = mt5.symbol_info_tick(name)
            if tick is None or not tick.time:
                continue
            previous = self._tick_memory.get(name)
            self._tick_memory[name] = int(tick.time)
            if previous is None or int(tick.time) <= previous:
                continue
            diff = float(tick.time) - now
            rounded = int(round(diff / 1800.0) * 1800)
            if abs(diff - rounded) <= 90 and -12 * 3600 <= rounded <= 14 * 3600:
                votes[rounded] = votes.get(rounded, 0) + 1
        if not votes:
            return None
        return max(votes.items(), key=lambda item: item[1])[0]

    def _to_utc(self, server_epoch: float) -> datetime:
        return datetime.fromtimestamp(float(server_epoch) - self.server_offset_seconds(), UTC)

    # ------------------------------------------------------------ symbols --
    def resolve_symbol(self, canonical: str) -> str | None:
        key = canonical_symbol(canonical)
        with self._lock:
            if key in self._symbol_cache:
                return self._symbol_cache[key]
            suffix = self.cfg.symbol_suffix
            candidates: list[str] = []
            if self.cfg.symbol_map.get(key):
                candidates.append(self.cfg.symbol_map[key])
            if suffix:
                candidates.append(f"{key}{suffix}")
            candidates.append(key)
            for alias in self.ALIASES.get(key, ()):
                candidates += [alias, f"{alias}{suffix}"] if suffix else [alias]
            for name in dict.fromkeys(c for c in candidates if c):
                if mt5.symbol_info(name) is not None:
                    return self._remember_symbol(key, name)
            for base in (key, *self.ALIASES.get(key, ())):
                found = mt5.symbols_get(f"*{base}*") or ()
                names = sorted((s.name for s in found
                                if canonical_symbol(s.name).startswith(canonical_symbol(base))), key=len)
                if names:
                    return self._remember_symbol(key, names[0])
            log.warning("Symbol %s not found at the broker (set SYMBOL_MAP / SYMBOL_SUFFIX)", key)
            return None

    def _remember_symbol(self, key: str, name: str) -> str:
        if not mt5.symbol_select(name, True):
            log.warning("Could not add %s to Market Watch: %s", name, mt5.last_error())
        self._symbol_cache[key] = name
        if name != key:
            log.info("Resolved %s -> broker symbol %s", key, name)
        return name

    def get_symbol_spec(self, symbol: str) -> SymbolSpec | None:
        with self._lock:
            cached = self._spec_cache.get(symbol)
            if cached and time.monotonic() - cached[0] < 300:
                return cached[1]
            info = mt5.symbol_info(symbol)
            if info is None:
                return cached[1] if cached else None
            disabled = _mt5_const("SYMBOL_TRADE_MODE_DISABLED", 0)
            spec = SymbolSpec(
                name=info.name, digits=int(info.digits), point=float(info.point),
                tick_size=float(info.trade_tick_size or info.point),
                tick_value=float(getattr(info, "trade_tick_value_loss", 0.0) or info.trade_tick_value or 0.0),
                contract_size=float(info.trade_contract_size or 1.0),
                volume_min=float(info.volume_min), volume_max=float(info.volume_max),
                volume_step=float(info.volume_step or 0.01),
                stops_level=int(info.trade_stops_level), freeze_level=int(info.trade_freeze_level),
                filling_mode=int(info.filling_mode), currency_base=str(info.currency_base),
                currency_profit=str(info.currency_profit),
                trade_allowed=int(info.trade_mode) != disabled, description=str(info.description))
            self._spec_cache[symbol] = (time.monotonic(), spec)
            return spec

    def get_tick(self, symbol: str) -> Tick | None:
        with self._lock:
            tick = mt5.symbol_info_tick(symbol)
        if tick is None or (not tick.bid and not tick.ask):
            return None
        stamp = tick.time_msc / 1000.0 if getattr(tick, "time_msc", 0) else float(tick.time)
        return Tick(symbol, self._to_utc(stamp), float(tick.bid), float(tick.ask))

    def get_rates(self, symbol: str, timeframe: str, count: int) -> pd.DataFrame:
        tf = self._timeframes.get(timeframe.upper())
        if tf is None:
            raise ValueError(f"Unsupported timeframe {timeframe}")
        with self._lock:
            rates = mt5.copy_rates_from_pos(symbol, tf, 0, int(count))
        if rates is None or len(rates) == 0:
            self.last_error = f"no rates for {symbol} {timeframe}: {mt5.last_error()}"
            return empty_rates()
        return self._rates_frame(rates)

    def get_rates_range(self, symbol: str, timeframe: str, start: datetime, end: datetime) -> pd.DataFrame:
        """Historical candles between two UTC instants (bar times are converted from server time)."""
        tf = self._timeframes.get(timeframe.upper())
        if tf is None:
            raise ValueError(f"Unsupported timeframe {timeframe}")
        offset = timedelta(seconds=self.server_offset_seconds())
        # MT5 stamps bars in server time but labels them as UTC: shift the requested window to match.
        frm = (start.astimezone(UTC) + offset).replace(tzinfo=UTC)
        to = (end.astimezone(UTC) + offset).replace(tzinfo=UTC)
        with self._lock:
            rates = mt5.copy_rates_range(symbol, tf, frm, to)
        if rates is None or len(rates) == 0:
            self.last_error = f"no history for {symbol} {timeframe}: {mt5.last_error()}"
            return empty_rates()
        return self._rates_frame(rates)

    def _rates_frame(self, rates: Any) -> pd.DataFrame:
        frame = pd.DataFrame(rates)
        offset = self.server_offset_seconds()
        index = pd.DatetimeIndex(pd.to_datetime(frame["time"].astype("int64") - offset, unit="s",
                                                utc=True), name="time")
        return pd.DataFrame({
            "open": frame["open"].astype(float).to_numpy(),
            "high": frame["high"].astype(float).to_numpy(),
            "low": frame["low"].astype(float).to_numpy(),
            "close": frame["close"].astype(float).to_numpy(),
            "volume": frame["tick_volume"].astype(float).to_numpy(),
        }, index=index)

    # ------------------------------------------------------------ account --
    def get_account(self) -> AccountInfo | None:
        with self._lock:
            account = mt5.account_info()
            terminal = mt5.terminal_info()
        if account is None:
            return None
        allowed = bool(account.trade_allowed and account.trade_expert
                       and (terminal.trade_allowed if terminal is not None else True))
        return AccountInfo(login=int(account.login), server=str(account.server),
                           name=str(account.name), currency=str(account.currency),
                           balance=float(account.balance), equity=float(account.equity),
                           profit=float(account.profit), margin=float(account.margin),
                           free_margin=float(account.margin_free),
                           margin_level=float(account.margin_level or 0.0),
                           leverage=int(account.leverage), trade_allowed=allowed,
                           company=str(account.company),
                           trade_mode={0: "DEMO", 1: "CONTEST", 2: "REAL"}.get(getattr(account, "trade_mode", None), "UNKNOWN"))

    def get_positions(self, symbol: str | None = None) -> list[PositionInfo]:
        with self._lock:
            rows = mt5.positions_get(symbol=symbol) if symbol else mt5.positions_get()
        if rows is None:
            raise BrokerError(f"positions_get failed: {mt5.last_error()}")
        buy = _mt5_const("POSITION_TYPE_BUY", 0)
        return [PositionInfo(
            ticket=int(p.ticket), identifier=int(p.identifier), symbol=str(p.symbol),
            direction="BUY" if int(p.type) == buy else "SELL", volume=float(p.volume),
            price_open=float(p.price_open), sl=float(p.sl) or None, tp=float(p.tp) or None,
            price_current=float(p.price_current), profit=float(p.profit), swap=float(p.swap),
            time_utc=self._to_utc(p.time), magic=int(p.magic), comment=str(p.comment))
            for p in rows]

    def get_pending_orders(self, symbol: str | None = None) -> list[PendingOrderInfo]:
        with self._lock:
            rows = mt5.orders_get(symbol=symbol) if symbol else mt5.orders_get()
        if rows is None:
            raise BrokerError(f"orders_get failed: {mt5.last_error()}")
        kinds = {
            _mt5_const("ORDER_TYPE_BUY_LIMIT", 2): ("BUY", "LIMIT"),
            _mt5_const("ORDER_TYPE_SELL_LIMIT", 3): ("SELL", "LIMIT"),
            _mt5_const("ORDER_TYPE_BUY_STOP", 4): ("BUY", "STOP"),
            _mt5_const("ORDER_TYPE_SELL_STOP", 5): ("SELL", "STOP"),
            _mt5_const("ORDER_TYPE_BUY_STOP_LIMIT", 6): ("BUY", "STOP_LIMIT"),
            _mt5_const("ORDER_TYPE_SELL_STOP_LIMIT", 7): ("SELL", "STOP_LIMIT"),
        }
        orders: list[PendingOrderInfo] = []
        for o in rows:
            direction, kind = kinds.get(int(o.type), ("BUY", "OTHER"))
            orders.append(PendingOrderInfo(
                ticket=int(o.ticket), symbol=str(o.symbol), direction=direction, kind=kind,
                volume=float(o.volume_current), price=float(o.price_open), sl=float(o.sl) or None,
                tp=float(o.tp) or None, time_utc=self._to_utc(o.time_setup), magic=int(o.magic),
                comment=str(o.comment)))
        return orders

    # ------------------------------------------------------------ trading --
    def _filling_modes(self, spec: SymbolSpec) -> list[int]:
        modes: list[int] = []
        if spec.filling_mode & 1:
            modes.append(_mt5_const("ORDER_FILLING_FOK", 0))
        if spec.filling_mode & 2:
            modes.append(_mt5_const("ORDER_FILLING_IOC", 1))
        modes.append(_mt5_const("ORDER_FILLING_RETURN", 2))
        return list(dict.fromkeys(modes))

    def _position_from_deal(self, deal_ticket: int) -> int | None:
        if not deal_ticket:
            return None
        deals = mt5.history_deals_get(ticket=deal_ticket)
        return int(deals[0].position_id) if deals else None

    def _send(self, request: dict[str, Any], spec: SymbolSpec, retries: int = 3) -> OrderResult:
        """order_check + order_send with filling-mode fallback and requote retries."""
        fillings = self._filling_modes(spec)
        fill_index = 0
        deal = request["action"] == mt5.TRADE_ACTION_DEAL
        buy_type = mt5.ORDER_TYPE_BUY
        last_message = ""
        for attempt in range(retries + len(fillings)):
            req = dict(request)
            req["type_filling"] = fillings[min(fill_index, len(fillings) - 1)]
            if deal:
                tick = mt5.symbol_info_tick(req["symbol"])
                if tick is None:
                    return OrderResult(False, -1, f"no tick for {req['symbol']}")
                req["price"] = float(tick.ask if req["type"] == buy_type else tick.bid)
            check = mt5.order_check(req)
            if check is None:
                return OrderResult(False, -1, f"order_check failed: {mt5.last_error()}")
            if check.retcode not in (0, self.RET_DONE):
                if check.retcode == self.RET_INVALID_FILL and fill_index < len(fillings) - 1:
                    fill_index += 1
                    continue
                return OrderResult(False, int(check.retcode), f"rejected by check: {check.comment}")
            result = mt5.order_send(req)
            if result is None:
                last_message = str(mt5.last_error())
                time.sleep(0.3)
                continue
            if result.retcode in self.RET_SUCCESS:
                position = self._position_from_deal(result.deal) if deal else None
                return OrderResult(True, int(result.retcode), str(result.comment),
                                   int(result.order) or None,
                                   position or (int(result.order) if deal and result.order else None),
                                   float(result.price or req.get("price") or 0.0) or None,
                                   float(result.volume or req["volume"]))
            last_message = f"{result.retcode} {result.comment}"
            if result.retcode == self.RET_INVALID_FILL and fill_index < len(fillings) - 1:
                fill_index += 1
                continue
            if result.retcode in self.RET_RETRY:
                time.sleep(0.25 * (attempt + 1))
                continue
            return OrderResult(False, int(result.retcode), str(result.comment))
        return OrderResult(False, -1, f"order failed after retries: {last_message}")

    def place_market_order(self, symbol: str, direction: str, volume: float,
                           sl: float | None = None, tp: float | None = None, comment: str = "",
                           max_spread_points: float | None = None) -> OrderResult:
        with self._lock:
            if not self.ensure_connected():
                return OrderResult(False, -1, self.last_error or "MT5 not connected")
            spec, tick = self.get_symbol_spec(symbol), self.get_tick(symbol)
            if spec is None or tick is None:
                return OrderResult(False, -1, f"{symbol}: specification or tick unavailable")
            if not spec.trade_allowed:
                return OrderResult(False, -1, f"{symbol}: trading disabled by broker")
            spread_pts = tick.spread_points(spec.point)
            if max_spread_points is not None and spread_pts > max_spread_points:
                return OrderResult(False, -1, f"spread {spread_pts:.0f} > max {max_spread_points:.0f} pts")
            lots = spec.normalize_volume(volume)
            if lots < spec.volume_min:
                return OrderResult(False, -1, f"volume {volume} below minimum {spec.volume_min}")
            sl_n = spec.normalize_price(sl) if sl else 0.0
            tp_n = spec.normalize_price(tp) if tp else 0.0
            problem = self.validate_stops(direction, sl_n or None, tp_n or None, tick.bid, tick.ask, spec)
            if problem:
                return OrderResult(False, -1, problem)
            request = {
                "action": mt5.TRADE_ACTION_DEAL, "symbol": symbol, "volume": lots,
                "type": mt5.ORDER_TYPE_BUY if direction == "BUY" else mt5.ORDER_TYPE_SELL,
                "price": tick.ask if direction == "BUY" else tick.bid, "sl": sl_n, "tp": tp_n,
                "deviation": self.cfg.deviation_points, "magic": self.cfg.magic,
                "comment": comment[:31], "type_time": mt5.ORDER_TIME_GTC,
            }
            result = self._send(request, spec)
            log.info("MT5 market %s %s %.2f -> %s %s", direction, symbol, lots,
                     "OK" if result.success else "FAILED", result.message)
            return result

    def place_pending_order(self, symbol: str, direction: str, kind: str, price: float,
                            volume: float, sl: float | None = None, tp: float | None = None,
                            comment: str = "") -> OrderResult:
        with self._lock:
            if not self.ensure_connected():
                return OrderResult(False, -1, self.last_error or "MT5 not connected")
            spec, tick = self.get_symbol_spec(symbol), self.get_tick(symbol)
            if spec is None or tick is None:
                return OrderResult(False, -1, f"{symbol}: specification or tick unavailable")
            types = {("BUY", "LIMIT"): mt5.ORDER_TYPE_BUY_LIMIT,
                     ("SELL", "LIMIT"): mt5.ORDER_TYPE_SELL_LIMIT,
                     ("BUY", "STOP"): mt5.ORDER_TYPE_BUY_STOP,
                     ("SELL", "STOP"): mt5.ORDER_TYPE_SELL_STOP}
            order_type = types.get((direction, kind.upper()))
            if order_type is None:
                return OrderResult(False, -1, f"unsupported pending order {direction} {kind}")
            price_n = spec.normalize_price(price)
            gap = spec.stops_level * spec.point
            valid = {("BUY", "LIMIT"): price_n < tick.ask - gap,
                     ("SELL", "LIMIT"): price_n > tick.bid + gap,
                     ("BUY", "STOP"): price_n > tick.ask + gap,
                     ("SELL", "STOP"): price_n < tick.bid - gap}[(direction, kind.upper())]
            if not valid:
                return OrderResult(False, -1, f"{kind} price {price_n} invalid vs bid/ask "
                                              f"{tick.bid}/{tick.ask}")
            lots = spec.normalize_volume(volume)
            if lots < spec.volume_min:
                return OrderResult(False, -1, f"volume {volume} below minimum {spec.volume_min}")
            sl_n = spec.normalize_price(sl) if sl else 0.0
            tp_n = spec.normalize_price(tp) if tp else 0.0
            if direction == "BUY" and ((sl_n and sl_n >= price_n - gap) or (tp_n and tp_n <= price_n + gap)):
                return OrderResult(False, -1, "SL/TP on the wrong side of the order price")
            if direction == "SELL" and ((sl_n and sl_n <= price_n + gap) or (tp_n and tp_n >= price_n - gap)):
                return OrderResult(False, -1, "SL/TP on the wrong side of the order price")
            request = {
                "action": mt5.TRADE_ACTION_PENDING, "symbol": symbol, "volume": lots,
                "type": order_type, "price": price_n, "sl": sl_n, "tp": tp_n,
                "deviation": self.cfg.deviation_points, "magic": self.cfg.magic,
                "comment": comment[:31], "type_time": mt5.ORDER_TIME_GTC,
            }
            result = self._send(request, spec)
            log.info("MT5 pending %s %s %s %.2f @ %s -> %s %s", direction, kind, symbol, lots,
                     price_n, "OK" if result.success else "FAILED", result.message)
            return result

    def modify_position(self, ticket: int, sl: float | None = None,
                        tp: float | None = None) -> OrderResult:
        with self._lock:
            rows = mt5.positions_get(ticket=int(ticket))
            if not rows:
                return OrderResult(False, -1, f"position {ticket} not found")
            position = rows[0]
            spec, tick = self.get_symbol_spec(position.symbol), self.get_tick(position.symbol)
            if spec is None or tick is None:
                return OrderResult(False, -1, "specification or tick unavailable")
            new_sl = spec.normalize_price(sl) if sl is not None else float(position.sl)
            new_tp = spec.normalize_price(tp) if tp is not None else float(position.tp)
            if abs(new_sl - float(position.sl)) < spec.point / 2 and abs(new_tp - float(position.tp)) < spec.point / 2:
                return OrderResult(True, self.RET_NO_CHANGES, "no change", None, int(ticket))
            direction = "BUY" if int(position.type) == mt5.POSITION_TYPE_BUY else "SELL"
            problem = self.validate_stops(direction, new_sl or None, new_tp or None, tick.bid, tick.ask, spec)
            if problem:
                return OrderResult(False, -1, problem)
            freeze = spec.freeze_level * spec.point
            reference = tick.bid if direction == "BUY" else tick.ask
            if freeze > 0 and position.sl and abs(reference - float(position.sl)) <= freeze:
                return OrderResult(False, -1, "price inside the broker freeze level")
            request = {"action": mt5.TRADE_ACTION_SLTP, "position": int(ticket),
                       "symbol": position.symbol, "sl": new_sl, "tp": new_tp,
                       "magic": int(position.magic)}
            result = mt5.order_send(request)
            if result is None:
                return OrderResult(False, -1, f"order_send failed: {mt5.last_error()}")
            if result.retcode in (self.RET_DONE, self.RET_NO_CHANGES):
                return OrderResult(True, int(result.retcode), str(result.comment), None, int(ticket))
            return OrderResult(False, int(result.retcode), str(result.comment))

    def close_position(self, ticket: int, volume: float | None = None,
                       comment: str = "") -> OrderResult:
        with self._lock:
            rows = mt5.positions_get(ticket=int(ticket))
            if not rows:
                return OrderResult(False, -1, f"position {ticket} not found")
            position = rows[0]
            spec = self.get_symbol_spec(position.symbol)
            if spec is None:
                return OrderResult(False, -1, "specification unavailable")
            lots = float(position.volume) if volume is None else spec.normalize_volume(
                min(float(volume), float(position.volume)))
            if lots <= 0:
                return OrderResult(False, -1, "nothing to close")
            buy = int(position.type) == mt5.POSITION_TYPE_BUY
            request = {
                "action": mt5.TRADE_ACTION_DEAL, "symbol": position.symbol, "volume": lots,
                "type": mt5.ORDER_TYPE_SELL if buy else mt5.ORDER_TYPE_BUY,
                "position": int(ticket), "price": 0.0, "deviation": self.cfg.deviation_points,
                "magic": int(position.magic), "comment": (comment or "close")[:31],
                "type_time": mt5.ORDER_TIME_GTC,
            }
            result = self._send(request, spec)
            if result.success:
                return OrderResult(True, result.retcode, result.message, result.order_ticket,
                                   int(ticket), result.price, lots)
            return result

    def cancel_order(self, ticket: int) -> OrderResult:
        with self._lock:
            result = mt5.order_send({"action": mt5.TRADE_ACTION_REMOVE, "order": int(ticket)})
        if result is None:
            return OrderResult(False, -1, f"order_send failed: {mt5.last_error()}")
        if result.retcode == self.RET_DONE:
            return OrderResult(True, int(result.retcode), "cancelled", int(ticket))
        return OrderResult(False, int(result.retcode), str(result.comment))

    def get_closed_position_summary(self, ticket: int) -> ClosedPositionSummary | None:
        with self._lock:
            if mt5.positions_get(ticket=int(ticket)):
                return None  # still open (partial closes also create OUT deals)
            deals = mt5.history_deals_get(position=int(ticket))
        if not deals:
            return None
        entry_in = _mt5_const("DEAL_ENTRY_IN", 0)
        outs = [d for d in deals if int(d.entry) in (_mt5_const("DEAL_ENTRY_OUT", 1),
                                                     _mt5_const("DEAL_ENTRY_INOUT", 2),
                                                     _mt5_const("DEAL_ENTRY_OUT_BY", 3))]
        if not outs:
            return None
        opening = next((d for d in deals if int(d.entry) == entry_in), None)
        last = max(outs, key=lambda d: d.time_msc)
        total = sum(float(d.profit) + float(d.commission) + float(d.swap) + float(getattr(d, "fee", 0.0))
                    for d in deals)
        reasons = {_mt5_const("DEAL_REASON_SL", 4): "SL", _mt5_const("DEAL_REASON_TP", 5): "TP",
                   _mt5_const("DEAL_REASON_SO", 6): "STOP_OUT",
                   _mt5_const("DEAL_REASON_CLIENT", 0): "MANUAL",
                   _mt5_const("DEAL_REASON_MOBILE", 1): "MANUAL",
                   _mt5_const("DEAL_REASON_WEB", 2): "MANUAL",
                   _mt5_const("DEAL_REASON_EXPERT", 3): "EXPERT"}
        if opening is not None:
            direction = "BUY" if int(opening.type) == _mt5_const("DEAL_TYPE_BUY", 0) else "SELL"
        else:  # an OUT sell deal closes a buy position
            direction = "BUY" if int(last.type) == _mt5_const("DEAL_TYPE_SELL", 1) else "SELL"
        return ClosedPositionSummary(
            ticket=int(ticket), symbol=str(last.symbol), direction=direction,
            volume=float(opening.volume) if opening is not None else sum(float(d.volume) for d in outs),
            price_open=float(opening.price) if opening is not None else 0.0,
            price_close=float(last.price), close_time_utc=self._to_utc(last.time),
            profit=round(total, 2), reason=reasons.get(int(last.reason), "CLOSED"))

    def calc_profit(self, symbol: str, direction: str, volume: float, price_open: float,
                    price_close: float) -> float | None:
        with self._lock:
            value = mt5.order_calc_profit(
                mt5.ORDER_TYPE_BUY if direction == "BUY" else mt5.ORDER_TYPE_SELL, symbol,
                float(volume), float(price_open), float(price_close))
        return float(value) if value is not None else None
