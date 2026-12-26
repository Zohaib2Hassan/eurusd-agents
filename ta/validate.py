"""Validation layer: checks bars BEFORE any calculation (spec 17.C / 17.D step 3).

Returns cleaned completed bars + a list of warnings + a 0..1 quality score.
FX convention: market closed roughly Fri 22:00 UTC -> Sun 21:00 UTC; gaps over the weekend are expected.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

TF_MIN = {"M1": 1, "M5": 5, "M15": 15, "M30": 30, "H1": 60, "H4": 240, "D1": 1440, "W1": 10080}
NY = ZoneInfo("America/New_York")


def _weekend_gap(t0: pd.Timestamp, t1: pd.Timestamp) -> bool:
    """True if the interval (t0, t1) spans the FX weekend close."""
    days = pd.date_range(t0.normalize(), t1.normalize(), freq="D")
    return any(d.weekday() == 5 for d in days)  # interval contains a Saturday


def _weekend_closed(t0: pd.Timestamp, t1: pd.Timestamp) -> pd.Timedelta:
    """Time between t0 and t1 when FX was closed for the weekend (Fri 17:00 to Sun 17:00 New York)."""
    total, day = pd.Timedelta(0), t0.date() - timedelta(days=3)
    while day <= t1.date():
        if day.weekday() == 4:
            sun = day + timedelta(days=2)
            shut = pd.Timestamp(datetime(day.year, day.month, day.day, 17, tzinfo=NY))
            reopen = pd.Timestamp(datetime(sun.year, sun.month, sun.day, 17, tzinfo=NY))
            total += max(pd.Timedelta(0), min(t1, reopen) - max(t0, shut))
        day += timedelta(days=1)
    return total


def market_open(now: datetime) -> bool:
    wd, h = now.weekday(), now.hour
    if wd == 5:
        return False
    if wd == 4 and h >= 22:
        return False
    if wd == 6 and h < 21:
        return False
    return True


def validate(df: pd.DataFrame, timeframe: str, now: datetime | None = None,
             calendar: str = "fx") -> tuple[pd.DataFrame, list[str], float, dict]:
    """calendar: 'fx' (24x5, weekend gap expected) or '24x7' (crypto: no expected gaps)."""
    now = now or datetime.now(timezone.utc)
    warn: list[str] = []
    score = 1.0
    tf = pd.Timedelta(minutes=TF_MIN[timeframe])
    meta = {"timeframe": timeframe, "bars_in": int(len(df))}

    if df.empty:
        return df, ["no data"], 0.0, meta
    df = df.sort_index()

    # duplicates
    dup = df.index.duplicated(keep="last")
    if dup.any():
        warn.append(f"{int(dup.sum())} duplicate timestamps removed")
        df = df[~dup]; score -= 0.05

    # OHLC consistency / non-positive
    bad = (df["high"] < df[["open", "close"]].max(axis=1)) | (df["low"] > df[["open", "close"]].min(axis=1)) | \
          (df[["open", "high", "low", "close"]] <= 0).any(axis=1)
    if bad.any():
        warn.append(f"{int(bad.sum())} bars with inconsistent OHLC removed")
        df = df[~bad]; score -= 0.1

    # incomplete (still forming) last bar - MT5 position 0 is the live candle
    if len(df) and df.index[-1] + tf > pd.Timestamp(now):
        meta["dropped_forming_bar"] = str(df.index[-1])
        df = df.iloc[:-1]

    # gaps (excluding expected FX weekend)
    if len(df) > 2:
        d = df.index.to_series().diff().iloc[1:]
        big = d[d > tf * (1.5 if timeframe != "D1" else 3.5)]
        unexpected = [(i, g) for i, g in big.items() if calendar == "24x7" or not _weekend_gap(i - g, i)]
        if unexpected:
            warn.append(f"{len(unexpected)} unexpected gaps (largest {max(g for _, g in unexpected)})")
            score -= min(0.2, 0.02 * len(unexpected))

    # outliers: |log return| > 8 robust sigmas
    if len(df) > 30:
        lr = np.log(df["close"]).diff().dropna()
        mad = np.median(np.abs(lr - lr.median())) * 1.4826
        if mad > 0:
            n_out = int((np.abs(lr - lr.median()) > 8 * mad).sum())
            if n_out:
                warn.append(f"{n_out} extreme return bars (>8 robust sigma) - check data or news spikes")
                score -= min(0.15, 0.03 * n_out)

    # staleness
    if len(df):
        end = df.index[-1] + tf
        age = pd.Timestamp(now) - end
        trading_age = age if calendar == "24x7" else age - _weekend_closed(end, pd.Timestamp(now))
        meta["last_completed_bar"] = str(df.index[-1])
        meta["age_minutes"] = round(age.total_seconds() / 60, 1)
        if (calendar == "24x7" or market_open(now)) and trading_age > tf * 2 + pd.Timedelta(minutes=5):
            warn.append(f"stale data: last completed bar is {age} old while market is open")
            score -= 0.3

    meta["bars_out"] = int(len(df))
    return df, warn, max(0.0, round(score, 2)), meta
