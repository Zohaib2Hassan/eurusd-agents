"""EUR/USD macro signal: fixed rules, no AI. Positive = favours EUR, negative = favours USD.

  rates  (50%): 3-month change in the euro area minus US 2-year yield gap; 0.50 points = full strength
  policy (25%): 6-month change in the ECB minus Fed policy-rate gap;       0.50 points = full strength
  risk   (25%): VIX against its 3-month average; 50% above = full strength for the dollar

Weights and scales are judgement, not estimates. backtest() measures whether they have any forecasting value.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
import statsmodels.api as sm

from .toolkit.core import diebold_mariano

INPUTS = ("us_2y", "ea_2y", "us_policy", "ea_policy", "vix")
WEIGHTS = {"rates": 0.50, "policy": 0.25, "risk": 0.25}
DAYS_3M, DAYS_6M = 63, 126
MAX_CONFIDENCE = 0.6     # macro data explains little of short-term currency moves


def components(s: dict[str, pd.Series]) -> pd.DataFrame:
    """Daily components in -1..1, each using only data up to that day."""
    idx = pd.bdate_range(min(v.index[0] for v in s.values()), max(v.index[-1] for v in s.values()))
    # carry a value over holidays only; a series that stops must not live on forever
    d = {k: v.reindex(idx.union(v.index)).ffill(limit=7).reindex(idx) for k, v in s.items()}
    out = pd.DataFrame(index=idx)
    if {"us_2y", "ea_2y"} <= d.keys():
        out["rates"] = (d["ea_2y"] - d["us_2y"]).diff(DAYS_3M) / 0.50
    if {"us_policy", "ea_policy"} <= d.keys():
        out["policy"] = (d["ea_policy"] - d["us_policy"]).diff(DAYS_6M) / 0.50
    if "vix" in d:
        out["risk"] = -(d["vix"] / d["vix"].rolling(DAYS_3M).mean() - 1) / 0.50
    return out.clip(-1, 1)


def combine(c: pd.DataFrame) -> pd.Series:
    """Weighted average; NaN unless every component is there."""
    return sum(c[k] * w for k, w in WEIGHTS.items()) if set(WEIGHTS) <= set(c) else pd.Series(np.nan, index=c.index)


def backtest(s: dict[str, pd.Series], eurusd: pd.Series, horizons=(5, 20, 60), lag=2, strong=0.3) -> list[dict]:
    """Does the signal predict EUR/USD? Compared out of sample with a random walk (no change).
    lag: business days between an observation and being able to use it."""
    sig = combine(components({k: s[k] for k in INPUTS})).shift(lag)
    px = np.log(eurusd.reindex(sig.index).ffill(limit=5))
    rows = []
    for h in horizons:
        df = pd.DataFrame({"x": sig, "y": px.shift(-h) - px}).dropna()
        x, y = df["x"].to_numpy(), df["y"].to_numpy()
        n = len(df)
        if n < 750:
            raise ValueError(f"only {n} usable days")
        fit = sm.OLS(y, sm.add_constant(x)).fit(cov_type="HAC", cov_kwds={"maxlags": h})
        # expanding window: at day t only outcomes finished by t (start <= t-h) are known
        t = np.arange(500 + h, n)
        m = t - h + 1
        cx, cy, cxx, cxy = (np.cumsum(v)[m - 1] for v in (x, y, x * x, x * y))
        b = (cxy - cx * cy / m) / (cxx - cx * cx / m)
        pred = cy / m + b * (x[t] - cx / m)
        e_model, e_rw = (y[t] - pred)[::h], y[t][::h]      # non-overlapping outcomes
        stat, p = diebold_mariano(e_model, e_rw)
        big = np.abs(x) >= strong
        rows.append({"horizon_days": h, "days": n, "from": str(df.index[0].date()), "to": str(df.index[-1].date()),
                     "correlation": round(float(np.corrcoef(x, y)[0, 1]), 3), "t_stat": round(float(fit.tvalues[1]), 2),
                     "strong_signal_days": int(big.sum()),
                     "hit_rate_strong_pct": round(float((np.sign(x[big]) == np.sign(y[big])).mean() * 100), 1) if big.any() else None,
                     "rmse_vs_random_walk": round(float(np.sqrt(np.mean(e_model**2) / np.mean(e_rw**2))), 4),
                     "dm_p_value": round(float(p), 3), "beats_random_walk": bool(stat < 0 and p < 0.10)})
    return rows
