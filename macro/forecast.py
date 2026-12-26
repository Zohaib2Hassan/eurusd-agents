"""Forecasts that must earn their place: an AR model is used only if it beat a random walk out of sample."""
from __future__ import annotations

import numpy as np
import pandas as pd
from statsmodels.tsa.ar_model import AutoReg

from .toolkit.core import diebold_mariano, rolling_origin


def forecast(y: pd.Series, horizons=(1, 3, 6, 12), lags: int = 2) -> list[dict]:
    """Point and 80% interval (from past errors at the same horizon) for each horizon, in periods of y."""
    v = y.dropna().to_numpy(float)[-300:]
    start = max(80, len(v) // 2)
    if len(v) < 120:
        raise ValueError(f"only {len(v)} observations; need 120")
    out = []
    for h in horizons:
        e_ar, e_rw = rolling_origin(v, h=h, start=start, lags=lags)
        try:
            stat, p = diebold_mariano(e_ar, e_rw, h=h)
        except ValueError:                       # long-run variance not positive: cannot claim a win
            stat, p = 0.0, 1.0
        use_ar = stat < 0 and p < 0.10
        point = float(AutoReg(v, lags=lags).fit().predict(len(v), len(v) + h - 1)[-1]) if use_ar else float(v[-1])
        lo, hi = np.quantile(e_ar if use_ar else e_rw, [0.10, 0.90])
        out.append({"horizon": h, "point": round(point, 2), "low80": round(point + lo, 2), "high80": round(point + hi, 2),
                    "model": f"AR({lags})" if use_ar else "random walk (no change)",
                    "rmse_ar": round(float(np.sqrt(np.mean(e_ar**2))), 3),
                    "rmse_random_walk": round(float(np.sqrt(np.mean(e_rw**2))), 3), "dm_p_value": round(float(p), 3),
                    "tests": len(e_ar)})
    return out


def cpi_scenarios(index: pd.Series, monthly=(0.0, 0.1, 0.2, 0.3, 0.4, 0.5), months: int = 12) -> dict[str, pd.Series]:
    """Year-on-year inflation if prices rise by a fixed % every month. Arithmetic, not a forecast."""
    s = index.dropna()
    out = {}
    for m in monthly:
        future = pd.date_range(s.index[-1], periods=months + 1, freq="MS")[1:]
        path = pd.concat([s, pd.Series(s.iloc[-1] * (1 + m / 100) ** np.arange(1, months + 1), index=future)])
        prev = path.reindex(future - pd.DateOffset(years=1)).to_numpy()
        out[f"{m:.1f}%"] = pd.Series((path[future].to_numpy() / prev - 1) * 100, index=future)
    return out
