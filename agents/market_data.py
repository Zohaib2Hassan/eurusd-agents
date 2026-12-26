"""MetaTrader 5 connection, hard-locked to ONE symbol (EURUSD).

Every function refuses any other symbol, so no agent can read or trade other charts.
If MT5 isn't available and use_mock_if_unavailable is true, synthetic data is used
(for testing the pipeline only - mock mode can never send orders).
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd

log = logging.getLogger("market")

try:
    import MetaTrader5 as mt5  # Windows only
except Exception:  # pragma: no cover
    mt5 = None

TF_NAMES = ["M1", "M5", "M15", "M30", "H1", "H4", "D1"]


class SymbolLockError(Exception):
    pass


class MarketDataError(RuntimeError):
    """MT5 returned an error instead of data. Never treat this as 'no positions' or 'no losses'."""


def _need(value, what: str):
    """MT5 calls return None on error (an empty result is an empty tuple)."""
    if value is None:
        raise MarketDataError(f"MT5 {what} failed: {mt5.last_error()}")
    return value


class Market:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.symbol = cfg["symbol"].strip()     # brokers may use small letters, e.g. EURUSDm
        self.mcfg = cfg.get("mt5", {})
        self.mock = False
        self.connected = False
        self.server_offset = pd.Timedelta(0)

    # ---------- guard ----------
    def _check(self, symbol: str | None):
        if symbol is not None and symbol.upper() != self.symbol.upper():
            raise SymbolLockError(f"Blocked: only {self.symbol} is allowed, got {symbol}")

    # ---------- connection ----------
    def connect(self) -> bool:
        if mt5 is None:
            return self._fallback("MetaTrader5 package not installed / not Windows")
        kw = {}
        if self.mcfg.get("terminal_path"):
            kw["path"] = self.mcfg["terminal_path"]
        if self.mcfg.get("login"):
            kw.update(login=int(self.mcfg["login"]), password=str(self.mcfg.get("password", "")),
                      server=str(self.mcfg.get("server", "")))
        if not mt5.initialize(**kw):
            return self._fallback(f"mt5.initialize failed: {mt5.last_error()}")
        if not mt5.symbol_select(self.symbol, True):
            self.symbol = self.symbol.upper()
        if not mt5.symbol_select(self.symbol, True):
            return self._fallback(f"Symbol {self.symbol} not available at this broker")
        self.connected = True
        self.server_offset = self._detect_server_offset()
        acc = mt5.account_info()
        log.info("Connected to MT5: %s | %s | balance %.2f %s", acc.server, self.account_type(), acc.balance, acc.currency)
        return True

    def _detect_server_offset(self) -> pd.Timedelta:
        """Broker SERVER time -> UTC (see agents/server_time.py for the method order)."""
        from .server_time import detect_offset
        sec, method = detect_offset(lambda: mt5.symbol_info_tick(self.symbol), mt5.account_info().server,
                                    self.mcfg.get("server_utc_offset_hours"))
        log.info("Broker server time offset: UTC%+.1f h (%s)", sec / 3600, method)
        self.offset_method = method
        return pd.Timedelta(seconds=sec)

    def _fallback(self, why: str) -> bool:
        if self.mcfg.get("use_mock_if_unavailable", True):
            log.warning("%s -> using MOCK data (orders disabled)", why)
            self.mock = True
            return True
        log.error(why)
        return False

    def shutdown(self):
        if self.connected and mt5:
            mt5.shutdown()

    # ---------- data ----------
    def rates(self, timeframe: str, bars: int, symbol: str | None = None) -> pd.DataFrame:
        self._check(symbol)
        if self.mock:
            return _mock_rates(timeframe, bars)
        tf = getattr(mt5, f"TIMEFRAME_{timeframe}")
        r = mt5.copy_rates_from_pos(self.symbol, tf, 0, bars)
        if r is None or len(r) == 0:
            raise RuntimeError(f"No rates: {mt5.last_error()}")
        df = pd.DataFrame(r)
        # MT5 'time' is broker server time -> convert to true UTC
        df["time"] = pd.to_datetime(df["time"], unit="s", utc=True) - self.server_offset
        return df.set_index("time")[["open", "high", "low", "close", "tick_volume", "spread"]]

    def tick(self, symbol: str | None = None) -> dict:
        self._check(symbol)
        if self.mock:
            return {"bid": 1.08500, "ask": 1.08508, "spread_points": 8}
        t = _need(mt5.symbol_info_tick(self.symbol), "tick")
        info = _need(mt5.symbol_info(self.symbol), "symbol info")
        return {"bid": t.bid, "ask": t.ask, "spread_points": int(round((t.ask - t.bid) / info.point))}

    def symbol_info(self) -> dict:
        if self.mock:
            return {"point": 0.00001, "digits": 5, "tick_value": 1.0, "tick_size": 0.00001,
                    "volume_min": 0.01, "volume_max": 100.0, "volume_step": 0.01, "stops_level": 0}
        i = _need(mt5.symbol_info(self.symbol), "symbol info")
        return {"point": i.point, "digits": i.digits, "tick_value": i.trade_tick_value,
                "tick_size": i.trade_tick_size, "volume_min": i.volume_min, "volume_max": i.volume_max,
                "volume_step": i.volume_step, "stops_level": i.trade_stops_level}

    def account(self) -> dict:
        if self.mock:
            return {"balance": 10000.0, "equity": 10000.0, "currency": "USD", "type": "MOCK", "server": "mock"}
        a = _need(mt5.account_info(), "account info")
        return {"balance": a.balance, "equity": a.equity, "currency": a.currency,
                "type": self.account_type(), "server": a.server, "login": a.login}

    def account_type(self) -> str:
        if self.mock:
            return "MOCK"
        a = mt5.account_info()
        if a is None:
            return "UNKNOWN"   # never matches demo/live, so orders stay blocked
        return {mt5.ACCOUNT_TRADE_MODE_DEMO: "DEMO", mt5.ACCOUNT_TRADE_MODE_CONTEST: "CONTEST",
                mt5.ACCOUNT_TRADE_MODE_REAL: "REAL"}.get(a.trade_mode, "UNKNOWN")

    def positions(self) -> list[dict]:
        if self.mock:
            return []
        ps = _need(mt5.positions_get(symbol=self.symbol), "positions query")
        return [{"ticket": p.ticket, "type": "buy" if p.type == 0 else "sell", "volume": p.volume,
                 "price": p.price_open, "sl": p.sl, "tp": p.tp, "profit": p.profit, "swap": p.swap, "magic": p.magic} for p in ps]

    def today_closed_pnl(self, now: datetime | None = None) -> float:
        """Realised P&L since 00:00 UTC. MT5 stamps deals in broker SERVER time, so shift the window."""
        if self.mock:
            return 0.0
        now = now or datetime.now(timezone.utc)
        start = now.replace(hour=0, minute=0, second=0, microsecond=0) + self.server_offset
        # deals cannot be in the future, so a late end is safe even if the offset is wrong
        end = now + self.server_offset + timedelta(days=1)
        deals = _need(mt5.history_deals_get(start, end), "deal history query")
        return float(sum(d.profit + d.commission + d.swap + getattr(d, "fee", 0.0)
                         for d in deals if d.symbol == self.symbol))


def _mock_rates(timeframe: str, bars: int) -> pd.DataFrame:
    minutes = {"M1": 1, "M5": 5, "M15": 15, "M30": 30, "H1": 60, "H4": 240, "D1": 1440}[timeframe]
    rng = np.random.default_rng(42 + minutes)
    rets = rng.normal(0.00002, 0.0009 * np.sqrt(minutes / 60), bars)
    close = 1.085 * np.exp(np.cumsum(rets))
    open_ = np.r_[close[0], close[:-1]]
    spread = np.abs(rng.normal(0, 0.0006 * np.sqrt(minutes / 60), bars))
    high = np.maximum(open_, close) + spread
    low = np.minimum(open_, close) - spread
    idx = pd.date_range(end=pd.Timestamp.now(tz="UTC").floor("min"), periods=bars, freq=f"{minutes}min")
    return pd.DataFrame({"open": open_, "high": high, "low": low, "close": close,
                         "tick_volume": rng.integers(100, 3000, bars), "spread": 8}, index=idx)
