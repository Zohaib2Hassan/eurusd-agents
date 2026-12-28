"""risk_lab.py - risk management agent and quantitative risk laboratory.

THE AGENT (plain rules, it only advises: it never sends an order)
  python risk_lab.py check --market fx --entry 1.0693 --stop 1.0643 --target 1.0793
  python risk_lab.py check --market stock --entry 50 --stop 48 --target 55 --open-risk 20 --day-pnl -12
  python risk_lab.py ruin --win 0.45 --payoff 1.5 --risk 1 --trades 500
  python risk_lab.py journal my_trades.csv          a CSV with one column named R (result in R-multiples)

THE LABORATORY (every number in docs/RISK_AND_TRADING_REFERENCE.md)
  python risk_lab.py test                           self-tests against known answers, no internet
  python risk_lab.py lab                            all experiments; real prices from FRED
  python risk_lab.py lab --sim                      the same without internet, on simulated prices

Needs numpy, scipy, pandas, statsmodels; matplotlib only for the charts.
Conventions: losses are POSITIVE numbers, returns are simple daily returns, seed = 20261227.
Nothing here is investment advice, and a backtest is not a forecast.
"""
from __future__ import annotations

import argparse
import io
import json
import math
import sys
import warnings
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd
from scipy import optimize, signal, stats

SEED = 20261227
ROOT = Path(__file__).resolve().parent
CACHE, OUT = ROOT / "data" / "risk_lab", ROOT / "reports" / "risk_lab"
END = "2026-12-18"          # last day used from the real series, so a later run uses the same period
N, G = stats.norm.cdf, stats.norm.ppf


# =============================================================== 1. VaR and Expected Shortfall
def var_es_historical(losses, a=0.99):
    x = np.sort(np.asarray(losses, float))
    n = len(x)
    k = int(np.ceil(n * a - 1e-9))                      # the a-quantile is the k-th smallest loss
    var = x[k - 1]
    return var, (x[k:].sum() + (k - n * a) * var) / (n * (1 - a))


def var_es_normal(mu, sigma, a=0.99):
    z = G(a)
    return mu + sigma * z, mu + sigma * stats.norm.pdf(z) / (1 - a)


def var_es_student(mu, sigma, nu, a=0.99):
    """sigma is the standard deviation, so nu must be above 2."""
    s, q = sigma * np.sqrt((nu - 2) / nu), stats.t.ppf(a, nu)
    return mu + s * q, mu + s * stats.t.pdf(q, nu) / (1 - a) * (nu + q * q) / (nu - 1)


def pot_var_es(losses, a=0.99, u_quantile=0.95):
    """Extreme value theory, peaks over threshold: a generalised Pareto tail above u."""
    x = np.asarray(losses, float)
    u = np.quantile(x, u_quantile)
    exc = x[x > u] - u
    xi, _, beta = stats.genpareto.fit(exc, floc=0)
    ratio = (1 - a) / (len(exc) / len(x))
    var = u - beta * np.log(ratio) if abs(xi) < 1e-8 else u + beta / xi * (ratio ** -xi - 1)
    es = (var + beta - xi * u) / (1 - xi) if xi < 1 else np.inf
    return {"u": u, "n_exc": len(exc), "xi": xi, "beta": beta, "var": var, "es": es}


def var_es_monte_carlo(value, mu, cov, weights, a, n, rng, nu=None):
    """Portfolio loss by simulation; nu = degrees of freedom of a multivariate t (None = normal)."""
    z = rng.standard_normal((n, len(mu))) @ np.linalg.cholesky(cov).T
    if nu:
        z *= np.sqrt((nu - 2) / rng.chisquare(nu, n))[:, None]
    return var_es_historical(-value * ((mu + z) @ weights), a)


# =============================================================== 2. Volatility: GARCH(1,1) with t errors
def garch_filter(x, omega, alpha, beta, h0):
    """h[t] = variance expected for day t; the last value is the forecast for tomorrow."""
    x = np.asarray(x, float)
    tail, _ = signal.lfilter([1.0], [1.0, -beta], omega + alpha * x ** 2, zi=[beta * h0])
    return np.r_[h0, tail]


def garch_t_fit(x):
    x = np.asarray(x, float)
    v = x.var()

    def nll(p):
        om, al, be, nu = p[0] * v, p[1], p[2], p[3]
        if al + be >= 0.9999:
            return 1e10
        s = np.sqrt(garch_filter(x, om, al, be, v)[:-1] * (nu - 2) / nu)
        return -np.sum(stats.t.logpdf(x / s, nu) - np.log(s))
    best = min((optimize.minimize(nll, p0, method="L-BFGS-B", bounds=[(1e-6, 10), (1e-6, 1), (1e-6, 1), (2.1, 60)])
                for p0 in ([0.03, 0.10, 0.87, 6.0], [0.10, 0.15, 0.75, 6.0])), key=lambda r: r.fun)
    if best.fun >= 1e10:
        raise RuntimeError("GARCH fit failed")
    om, al, be, nu = best.x
    return {"omega": om * v, "alpha": al, "beta": be, "nu": nu, "h": garch_filter(x, om * v, al, be, v)}


# =============================================================== 3. Backtests of risk forecasts
def _xlogy(k, p):
    return 0.0 if k == 0 else k * np.log(p)


def kupiec(hits, p):
    n, x = len(hits), int(np.sum(hits))
    ph = x / n
    lr = -2 * (_xlogy(n - x, 1 - p) + _xlogy(x, p) - _xlogy(n - x, 1 - ph) - _xlogy(x, ph))
    return x, lr, stats.chi2.sf(lr, 1)


def christoffersen(hits):
    h = np.asarray(hits, int)
    n = np.zeros((2, 2))
    np.add.at(n, (h[:-1], h[1:]), 1)
    p01, p11 = n[0, 1] / max(n[0].sum(), 1), n[1, 1] / max(n[1].sum(), 1)
    p = n[:, 1].sum() / n.sum()
    ll0 = _xlogy(n[:, 0].sum(), 1 - p) + _xlogy(n[:, 1].sum(), p)
    ll1 = _xlogy(n[0, 0], 1 - p01) + _xlogy(n[0, 1], p01) + _xlogy(n[1, 0], 1 - p11) + _xlogy(n[1, 1], p11)
    lr = max(0.0, -2 * (ll0 - ll1))
    return lr, stats.chi2.sf(lr, 1)


def acerbi_szekely_z2(losses, var, es, a):
    """About 0 when the model is right; negative means Expected Shortfall is too small."""
    x = np.asarray(losses)
    return 1 - np.sum(x * (x > var) / es) / (len(x) * (1 - a))


def pinball(losses, var, a):
    x = np.asarray(losses) - var
    return np.where(x > 0, a * x, (a - 1) * x)


def diebold_mariano(d, lags=5):
    """Two-sided test that the mean score difference d is zero (Newey-West variance)."""
    d = np.asarray(d, float)
    e = d - d.mean()
    v = e @ e / len(d) + 2 * sum((1 - k / (lags + 1)) * (e[k:] @ e[:-k]) / len(d) for k in range(1, lags + 1))
    t = d.mean() / np.sqrt(v / len(d))
    return t, 2 * stats.norm.sf(abs(t))


def benjamini_hochberg(p, q=0.05):
    p = np.asarray(p, float)
    order = np.argsort(p)
    ok = p[order] <= q * np.arange(1, len(p) + 1) / len(p)
    keep = np.zeros(len(p), bool)
    if ok.any():
        keep[order[: np.max(np.nonzero(ok)) + 1]] = True
    return keep


# =============================================================== 4. Dependence
def copula_sample(n, corr, rng, nu=None):
    z = rng.standard_normal((n, len(corr))) @ np.linalg.cholesky(corr).T
    if nu is None:
        return N(z)
    return stats.t.cdf(z / np.sqrt(rng.chisquare(nu, n) / nu)[:, None], nu)


def t_tail_dependence(rho, nu):
    return 2 * stats.t.cdf(-np.sqrt((nu + 1) * (1 - rho) / (1 + rho)), nu + 1)


# =============================================================== 5. Minimum-CVaR portfolio
def min_cvar(returns, a=0.95):
    """Rockafellar-Uryasev linear programme: long only, weights sum to one."""
    r = np.asarray(returns)
    s, d = r.shape
    c = np.r_[np.zeros(d), 1, np.full(s, 1 / (s * (1 - a)))]
    res = optimize.linprog(c, np.hstack([-r, -np.ones((s, 1)), -np.eye(s)]), np.zeros(s),
                           np.r_[np.ones(d), np.zeros(s + 1)][None], [1],
                           bounds=[(0, 1)] * d + [(None, None)] + [(0, None)] * s, method="highs")
    if not res.success:
        raise RuntimeError(res.message)
    return res.x[:d], res.fun


# =============================================================== 6. Options
def black_scholes(S, K, T, r, sigma, kind="call", q=0.0):
    """Price and Greeks. vega is per 1.00 of volatility, theta per year."""
    if T <= 0:
        return {"price": max(0.0, S - K if kind == "call" else K - S)}
    d1 = (np.log(S / K) + (r - q + sigma ** 2 / 2) * T) / (sigma * np.sqrt(T))
    d2 = d1 - sigma * np.sqrt(T)
    w = 1 if kind == "call" else -1
    dq, dr, pdf = np.exp(-q * T), np.exp(-r * T), stats.norm.pdf(d1)
    return {"price": w * (S * dq * N(w * d1) - K * dr * N(w * d2)), "delta": w * dq * N(w * d1),
            "gamma": dq * pdf / (S * sigma * np.sqrt(T)), "vega": S * dq * pdf * np.sqrt(T),
            "theta": -S * dq * pdf * sigma / (2 * np.sqrt(T)) - w * r * K * dr * N(w * d2) + w * q * S * dq * N(w * d1),
            "rho": w * K * T * dr * N(w * d2), "d1": d1, "d2": d2}


# =============================================================== 7. Bet size, ruin, expectancy
def kelly(p, b):
    """Growth-optimal fraction: win b per unit staked with probability p, lose the stake otherwise."""
    return p - (1 - p) / b


def expectancy(p, b, cost=0.0):
    return p * b - (1 - p) - cost


def ruin_simulation(p, b, risk, trades, rng, paths=20_000, ruin_at=0.5, cost=0.0, start=1000.0):
    """Risk a fixed fraction of current equity on independent trades. ruin_at 0.5 = the account halves."""
    r = np.where(rng.random((paths, trades)) < p, b, -1.0) - cost
    eq = start * np.cumprod(np.maximum(1 + risk * r, 0), axis=1)
    peak = np.maximum(np.maximum.accumulate(eq, axis=1), start)
    return {"p_halved": np.mean(eq.min(axis=1) <= ruin_at * start), "median_end": np.median(eq[:, -1]),
            "mean_end": eq[:, -1].mean(), "p_loss": np.mean(eq[:, -1] < start),
            "median_max_dd": np.median((1 - eq / peak).max(axis=1)), "p5_end": np.quantile(eq[:, -1], 0.05),
            "p95_end": np.quantile(eq[:, -1], 0.95)}


# =============================================================== 8. Position size
@dataclass
class Market:
    unit: str                # what one unit is
    value: float             # account currency gained per unit when the price rises by 1.0
    step: float              # smallest step in size (also the smallest size)
    margin: float            # fraction of the position value the broker asks for
    note: str = ""


# Typical retail terms, for teaching. Check your own broker's contract specification before use.
MARKETS = {
    "fx": Market("lot (100,000 EUR)", 100_000, 0.01, 1 / 30, "EUR/USD with a USD account; 0.01 lot = 1,000 EUR"),
    "stock": Market("share", 1, 1, 1.0, "no leverage, whole shares"),
    "crypto": Market("coin", 1, 0.0001, 1.0, "spot, no leverage"),
    "commodity": Market("micro crude contract (100 barrels)", 100, 1, 0.10, "margin is illustrative"),
    "future": Market("micro S&P 500 contract", 5, 1, 0.07, "5 USD per index point; margin is illustrative"),
    "option": Market("option contract (100 shares)", 100, 1, 1.0, "buying only; stop 0 = the whole premium can be lost"),
}


def position_size(account, risk_pct, entry, stop, market: Market, cost_per_unit=0.0, fx_rate=1.0):
    """size = (account x risk%) / (|entry - stop| x value per unit + costs), rounded DOWN to the broker's step.

    fx_rate converts the instrument's profit currency into the account currency.
    """
    budget = account * risk_pct / 100
    loss_per_unit = abs(entry - stop) * market.value * fx_rate + cost_per_unit
    if not (loss_per_unit > 0 and math.isfinite(loss_per_unit)):
        raise ValueError("entry and stop must be different, finite prices")
    raw = budget / loss_per_unit
    size = round(math.floor(raw / market.step + 1e-9) * market.step, 10)
    notional = size * entry * market.value * fx_rate
    return {"budget": budget, "loss_per_unit": loss_per_unit, "raw": raw, "size": size, "risk": size * loss_per_unit,
            "notional": notional, "margin": notional * market.margin, "leverage": notional / account,
            "min_size_risk_pct": 100 * market.step * loss_per_unit / account}


# =============================================================== 9. THE RISK MANAGEMENT AGENT
@dataclass
class Limits:
    """Numeric risk appetite for the 1,000 USD example. Percentages are of current equity."""
    risk_per_trade: float = 1.0
    total_open_risk: float = 3.0
    correlated_risk: float = 1.5        # open risk in positions with correlation of 0.7 or more
    daily_loss: float = 2.0
    weekly_loss: float = 4.0
    half_size_drawdown: float = 5.0     # from here on trade half size
    stop_drawdown: float = 10.0         # from here on stop and review
    margin_use: float = 30.0
    cost_share_of_stop: float = 10.0    # spread + commission as % of the stop distance
    losses_in_a_row: int = 3            # stop for the day
    min_reward_risk: float = 1.5


@dataclass
class State:
    equity: float = 1000.0
    peak: float = 1000.0
    day_pnl: float = 0.0
    week_pnl: float = 0.0
    open_risk: float = 0.0              # money lost if every open stop is hit
    correlated_open_risk: float = 0.0
    margin_used: float = 0.0
    losses_in_a_row: int = 0


@dataclass
class RiskManager:
    """Says ALLOW, REDUCE or BLOCK, with reasons. When something cannot be checked, the answer is BLOCK."""
    limits: Limits = field(default_factory=Limits)

    def review(self, market: Market, entry, stop, target, state: State, cost_per_unit=0.0, fx_rate=1.0):
        L, s = self.limits, state
        nums = [entry, stop, target, cost_per_unit, fx_rate, *vars(s).values()]
        if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in nums):
            return self._answer("BLOCK", ["an input is missing or not a number"])
        if min(entry, s.equity, s.peak, fx_rate) <= 0 or stop < 0 or cost_per_unit < 0 or entry == stop \
                or min(s.open_risk, s.correlated_open_risk, s.margin_used) < 0:
            return self._answer("BLOCK", ["prices, equity or open risk are impossible values"])
        if (target - entry) * (entry - stop) <= 0:
            return self._answer("BLOCK", ["the target must be on the other side of the entry than the stop"])

        block, notes = [], []
        drawdown = 100 * max(0.0, 1 - s.equity / max(s.peak, s.equity))
        if s.day_pnl <= -L.daily_loss / 100 * s.equity:
            block.append(f"daily loss limit reached ({s.day_pnl:.2f})")
        if s.week_pnl <= -L.weekly_loss / 100 * s.equity:
            block.append(f"weekly loss limit reached ({s.week_pnl:.2f})")
        if drawdown >= L.stop_drawdown:
            block.append(f"drawdown {drawdown:.1f}%: stop trading and review")
        if s.losses_in_a_row >= L.losses_in_a_row:
            block.append(f"{s.losses_in_a_row} losses in a row: stop for today")
        move = abs(entry - stop) * market.value * fx_rate
        if 100 * cost_per_unit / move > L.cost_share_of_stop:
            block.append(f"costs are {100 * cost_per_unit / move:.0f}% of the stop distance")
        gain = abs(target - entry) * market.value * fx_rate - cost_per_unit
        rr = gain / (move + cost_per_unit)
        if rr < L.min_reward_risk:
            block.append(f"reward/risk after costs is {rr:.2f}, the minimum is {L.min_reward_risk}")

        full = L.risk_per_trade / 100 * s.equity
        budget = full / 2 if drawdown >= L.half_size_drawdown else full
        if budget < full:
            notes.append(f"drawdown {drawdown:.1f}%: half size")
        for room, name in ((L.total_open_risk / 100 * s.equity - s.open_risk, "total open risk"),
                           (L.correlated_risk / 100 * s.equity - s.correlated_open_risk, "correlated open risk"),
                           (L.daily_loss / 100 * s.equity + min(0.0, s.day_pnl) - s.open_risk, "daily loss limit"),
                           (L.weekly_loss / 100 * s.equity + min(0.0, s.week_pnl) - s.open_risk, "weekly loss limit")):
            if room <= 1e-9:
                block.append(f"no room left under the {name}")
            elif room < budget:
                budget = room
                notes.append(f"size cut to stay inside the {name}")
        if block:
            return self._answer("BLOCK", block + notes)
        p = position_size(s.equity, 100 * budget / s.equity, entry, stop, market, cost_per_unit, fx_rate)
        room = L.margin_use / 100 * s.equity - s.margin_used
        if market.margin < 1 and p["margin"] > room and p["size"] > 0:
            size = round(max(0, math.floor(p["size"] * room / p["margin"] / market.step + 1e-9)) * market.step, 10)
            notes.append("size cut to stay inside the margin limit")
        elif market.margin >= 1 and p["notional"] > s.equity - s.margin_used:    # paid in full: cannot spend more than there is
            size = round(max(0, math.floor((s.equity - s.margin_used) / (entry * market.value * fx_rate) / market.step
                                           + 1e-9)) * market.step, 10)
            notes.append("size cut to the cash available")
        else:
            size = p["size"]
        if size <= 0:
            return self._answer("BLOCK", notes + [f"the smallest possible size would risk {p['min_size_risk_pct']:.1f}% "
                                                  f"of the account, the budget is {100 * budget / s.equity:.2f}%"])
        p.update(size=size, risk=size * p["loss_per_unit"], reward_risk=rr,
                 margin=size * entry * market.value * fx_rate * market.margin)
        return self._answer("REDUCE" if notes else "ALLOW", notes or ["all limits respected"], **p)

    @staticmethod
    def _answer(decision, reasons, **kw):
        return {"decision": decision, "reasons": reasons, "size": 0.0, "risk": 0.0, **kw}


# =============================================================== 10. Performance and backtesting
def metrics(r, ppy=252):
    r = pd.Series(r).dropna()
    eq = np.r_[1.0, np.cumprod(1 + r.to_numpy())]
    years, sd = len(r) / ppy, r.std(ddof=1)
    down = np.sqrt(np.mean(np.minimum(r, 0) ** 2))
    mdd = np.max(1 - eq / np.maximum.accumulate(eq))
    cagr = eq[-1] ** (1 / years) - 1 if eq[-1] > 0 else -1.0
    return {"cagr": cagr, "vol": sd * np.sqrt(ppy), "sharpe": r.mean() / sd * np.sqrt(ppy) if sd > 0 else 0.0,
            "sortino": r.mean() / down * np.sqrt(ppy) if down > 0 else 0.0, "mdd": mdd,
            "calmar": cagr / mdd if mdd > 0 else 0.0, "end": 1000 * eq[-1], "days": len(r)}


def backtest(price, target, cost_bps=0.0, slippage_bps=0.0, delay=1):
    """Net daily returns of a target exposure (1 = fully long, -1 = fully short, 0 = cash).

    The signal uses the close of day t, the order is filled at the close of day t + delay, and only later moves
    are earned. Every change of exposure pays cost + slippage. delay=-1 is the look-ahead mistake, for teaching.
    """
    ret = price.pct_change()
    held = target.shift(1 + delay).fillna(0.0)
    turnover = held.diff().abs().fillna(held.abs())
    return (held * ret - turnover * (cost_bps + slippage_bps) / 1e4).fillna(0.0), turnover


def probabilistic_sharpe(sr, n, skew, kurt, benchmark=0.0):
    """Chance that the true Sharpe ratio is above the benchmark. sr is per period, kurt is 3 for a normal."""
    return N((sr - benchmark) * np.sqrt(n - 1) / np.sqrt(1 - skew * sr + (kurt - 1) / 4 * sr ** 2))


def alpha_vs_hold(r, hold, ppy=252, lags=21):
    """Yearly return not explained by simply holding the market; one-sided test with Newey-West errors."""
    import statsmodels.api as sm
    f = sm.OLS(np.asarray(r), sm.add_constant(np.asarray(hold))).fit(cov_type="HAC", cov_kwds={"maxlags": lags})
    return {"alpha": f.params[0] * ppy, "beta": f.params[1], "p": stats.norm.sf(f.tvalues[0])}


def expected_max_sharpe(sd_trials, trials):
    """Best Sharpe ratio to expect from `trials` strategies that all have no skill."""
    g = 0.5772156649015329
    return sd_trials * ((1 - g) * G(1 - 1 / trials) + g * G(1 - 1 / (trials * np.e)))


def deflated_sharpe(r, sd_trials, trials):
    r = np.asarray(r, float)
    sr = r.mean() / r.std(ddof=1)
    return probabilistic_sharpe(sr, len(r), stats.skew(r), stats.kurtosis(r, fisher=False), expected_max_sharpe(sd_trials, trials))


def purged_kfold(n, k, horizon, embargo=0):
    """Train/test splits in time order; training labels that overlap the test block are removed."""
    for test in np.array_split(np.arange(n), k):
        lo, hi = test[0], test[-1]
        idx = np.arange(n)
        yield idx[(idx + horizon < lo) | (idx > hi + horizon + embargo)], test


def block_bootstrap_sharpe(r, rng, block=20, reps=2000, ppy=252):
    r = np.asarray(r, float)
    k = int(np.ceil(len(r) / block))
    starts = rng.integers(0, len(r) - block + 1, (reps, k))
    s = r[(starts[:, :, None] + np.arange(block)).reshape(reps, -1)[:, : len(r)]]
    return np.quantile(s.mean(1) / s.std(1, ddof=1) * np.sqrt(ppy), [0.025, 0.975])


# ---------- strategies: fixed textbook settings, chosen before looking at any result
def trend(price, fast=50, slow=200, short=False):
    up = price.rolling(fast).mean() > price.rolling(slow).mean()
    return pd.Series(np.where(up, 1.0, -1.0 if short else 0.0), price.index).where(price.rolling(slow).mean().notna(), 0.0)


def _state_machine(enter_long, enter_short, exit_long, exit_short, index):
    pos, out = 0.0, np.zeros(len(index))
    for i, (el, es, xl, xs) in enumerate(zip(enter_long, enter_short, exit_long, exit_short)):
        if (pos > 0 and xl) or (pos < 0 and xs):
            pos = 0.0
        if pos == 0:
            pos = 1.0 if el else -1.0 if es else 0.0
        out[i] = pos
    return pd.Series(out, index)


def mean_reversion(price, window=20, z_in=2.0, short=False):
    z = (price - price.rolling(window).mean()) / price.rolling(window).std()
    return _state_machine(z < -z_in, (z > z_in) & short, z >= 0, z <= 0, price.index)


def breakout(price, entry=55, exit_=20, short=False):
    hi, lo = price.shift(1).rolling(entry).max(), price.shift(1).rolling(entry).min()
    xhi, xlo = price.shift(1).rolling(exit_).max(), price.shift(1).rolling(exit_).min()
    return _state_machine(price > hi, (price < lo) & short, price < xlo, price > xhi, price.index)


def pairs(a, b, window=250, z_window=60, z_in=2.0):
    """Long the cheap one and short the dear one. The hedge ratio comes from past data only."""
    la, lb = np.log(a), np.log(b)
    beta = (la.rolling(window).cov(lb) / lb.rolling(window).var()).clip(0, 3)
    spread = la - beta * lb
    z = (spread - spread.rolling(z_window).mean()) / spread.rolling(z_window).std()
    return _state_machine(z < -z_in, z > z_in, z >= 0, z <= 0, a.index), beta


def cross_momentum(prices, look=252, skip=21, top=2, every=21):
    """Factor example: long the strongest `top` markets of the past year, short the weakest, monthly."""
    mom = prices.shift(skip) / prices.shift(look) - 1
    rank = mom.rank(axis=1)
    w = ((rank > prices.shape[1] - top).astype(float) - (rank <= top).astype(float)) / (2 * top)
    w[mom.isna().any(axis=1)] = 0.0
    w.iloc[np.arange(len(w)) % every != 0] = np.nan
    return w.ffill().fillna(0.0)


def option_overlay(index, vix, collar=False, moneyness=0.05, days=21, option_cost=0.05, r=0.0, put_vol=1.0, call_vol=1.0):
    """Index plus a one-month put 5% below the price (and, for a collar, a sold call 5% above).

    Options are PRICED BY BLACK-SCHOLES, not taken from a market. put_vol and call_vol scale the VIX: real puts below
    the price usually cost more than the VIX suggests and real calls above it cost less (the volatility skew).
    """
    S, iv = index.to_numpy(), vix.to_numpy() / 100
    value, i = [1.0], 0
    while i < len(S) - 1:
        kp, kc, j_end = S[i] * (1 - moneyness), S[i] * (1 + moneyness), min(i + days, len(S) - 1)

        def package(j, half_cost=0.0):
            T = (i + days - j) / 252
            put = black_scholes(S[j], kp, T, r, iv[j] * put_vol, "put")["price"] * (1 + half_cost)
            call = black_scholes(S[j], kc, T, r, iv[j] * call_vol, "call")["price"] * (1 - half_cost) if collar else 0.0
            return S[j] + put - call
        base, v0 = package(i, option_cost), value[-1]
        value += [v0 * package(j) / base for j in range(i + 1, j_end + 1)]
        i = j_end
    return pd.Series(value, index.index).pct_change().fillna(0.0)


def walk_forward(price, grid, train=1260, test=252, cost=0.0, slip=0.0, short=False, ppy=252):
    """Pick the best setting on the past `train` days, use it for the next `test` days, roll on."""
    targets = {g: trend(price, *g, short=short) for g in grid}
    nets = {g: backtest(price, t, cost, slip)[0] for g, t in targets.items()}
    first = max(g[1] for g in grid) + 2
    stitched, picks = pd.Series(np.nan, price.index), []
    for s in range(first + train, len(price), test):
        past = {g: metrics(n.iloc[s - train: s], ppy)["sharpe"] for g, n in nets.items()}
        g = max(past, key=past.get)
        picks.append(g)
        stitched.iloc[s: s + test] = targets[g].iloc[s: s + test]
    start = first + train
    oos = backtest(price, stitched.fillna(0.0), cost, slip)[0].iloc[start:]
    return oos, {g: n.iloc[start:] for g, n in nets.items()}, picks


# =============================================================== 11. Other statistical tools
def kaplan_meier(time, event):
    t, e = np.asarray(time, float), np.asarray(event, bool)
    s, out = 1.0, []
    for u in np.unique(t[e]):
        s *= 1 - np.sum((t == u) & e) / np.sum(t >= u)
        out.append((u, s))
    return out


def markov_two_state(x, iters=200):
    """Two volatility regimes, Gaussian, fitted by EM (Hamilton filter and Kim smoother)."""
    x = np.asarray(x, float)
    mu, sd = np.array([x.mean()] * 2), x.std() * np.array([0.6, 1.8])
    P, pi, old = np.array([[0.98, 0.02], [0.05, 0.95]]), np.array([0.7, 0.3]), -np.inf
    for _ in range(iters):
        like = stats.norm.pdf(x[:, None], mu, sd) + 1e-300
        f, pr, ll, p = np.empty((len(x), 2)), np.empty((len(x), 2)), 0.0, pi
        for t in range(len(x)):
            pr[t] = p
            j = p * like[t]
            c = j.sum()
            f[t], ll = j / c, ll + math.log(c)
            p = f[t] @ P
        sm, xi = f.copy(), np.zeros((2, 2))
        for t in range(len(x) - 2, -1, -1):
            ratio = sm[t + 1] / pr[t + 1]
            xi += f[t][:, None] * P * ratio
            sm[t] = f[t] * (P @ ratio)
        P, pi, w = xi / xi.sum(1, keepdims=True), sm[0], sm.sum(0)
        mu = (sm * x[:, None]).sum(0) / w
        sd = np.sqrt((sm * (x[:, None] - mu) ** 2).sum(0) / w)
        if ll - old < 1e-6 * len(x) / 1000:
            break
        old = ll
    return {"mu": mu, "sd": sd, "P": P, "prob": f, "loglik": ll}


def brier_parts(p, o, bins=10):
    p, o = np.asarray(p, float), np.asarray(o, float)
    b = np.minimum((p * bins).astype(int), bins - 1)
    rel = res = 0.0
    for k in np.unique(b):
        m = b == k
        rel += m.mean() * (p[m].mean() - o[m].mean()) ** 2
        res += m.mean() * (o[m].mean() - o.mean()) ** 2
    return {"brier": np.mean((p - o) ** 2), "reliability": rel, "resolution": res, "uncertainty": o.mean() * (1 - o.mean())}


def eisenberg_noe(L, e):
    """Clearing payments in a network. L[i, j] = what i owes j, e = outside assets."""
    pbar = L.sum(1)
    Pi = np.divide(L, pbar[:, None], out=np.zeros_like(L), where=pbar[:, None] > 0)
    p = pbar.copy()
    for _ in range(1000):
        new = np.minimum(pbar, e + Pi.T @ p)
        if np.allclose(new, p, atol=1e-12):
            break
        p = new
    return p, pbar


# =============================================================== 12. Data
SERIES = {"SP500": "S&P 500 index", "NASDAQCOM": "NASDAQ Composite index", "DEXUSEU": "EUR/USD", "CBBTCUSD": "Bitcoin (Coinbase)",
          "DCOILBRENTEU": "Brent crude oil, spot", "VIXCLS": "VIX", "DEXUSAL": "AUD/USD", "DEXUSNZ": "NZD/USD",
          "DEXUSUK": "GBP/USD", "DEXJPUS": "USD/JPY", "DEXCAUS": "USD/CAD", "DEXSZUS": "USD/CHF",
          "DEXNOUS": "USD/NOK", "DEXSDUS": "USD/SEK"}
STARTS = {"NASDAQCOM": "2000-01-01", "DCOILBRENTEU": "2000-01-01", "CBBTCUSD": "2015-01-15"}


def load(code, sim=False):
    """A daily price series. Real data: FRED, Federal Reserve Bank of St. Louis (public CSV, saved locally)."""
    if sim:
        rng = np.random.default_rng([SEED, sorted(SERIES).index(code)])
        idx = pd.bdate_range("2000-01-03", END)
        if code == "VIXCLS":
            x = np.zeros(len(idx))
            e = rng.standard_normal(len(idx)) * 0.07
            for t in range(1, len(x)):
                x[t] = 0.98 * x[t - 1] + e[t]
            return pd.Series(18 * np.exp(x), idx)
        h, ret = 1e-4, np.empty(len(idx))
        z = stats.t.rvs(5, size=len(idx), random_state=rng) * np.sqrt(3 / 5)
        for t in range(len(idx)):
            ret[t] = 0.0002 + np.sqrt(h) * z[t]
            h = 2e-6 + 0.08 * (ret[t] - 0.0002) ** 2 + 0.90 * h
        return pd.Series(100 * np.exp(np.cumsum(ret)), idx)
    f = CACHE / f"{code}.csv"
    if not f.exists():
        import requests
        r = requests.get("https://fred.stlouisfed.org/graph/fredgraph.csv", params={"id": code}, timeout=40)
        r.raise_for_status()
        if "," not in r.text[:60] or "<" in r.text[:60]:
            raise RuntimeError(f"unexpected answer from FRED for {code}")
        CACHE.mkdir(parents=True, exist_ok=True)
        f.write_text(r.text, encoding="utf-8")
    s = pd.read_csv(io.StringIO(f.read_text(encoding="utf-8")), index_col=0, parse_dates=True).iloc[:, 0]
    s = pd.to_numeric(s, errors="coerce").dropna()
    return s.loc[STARTS.get(code, "1999-01-01"):END]


# =============================================================== 13. Experiments
def lab_tail(rng):
    """Simulated: 5,000 losses from a Student t with 4 degrees of freedom, so the right answer is known."""
    nu, sd = 4, 1.0
    x = stats.t.rvs(nu, size=5000, random_state=rng) * np.sqrt((nu - 2) / nu) * sd
    df, loc, sc = stats.t.fit(x)
    out = {}
    for a in (0.99, 0.999):
        e = pot_var_es(x, a)
        out[f"a{a}"] = {"truth": var_es_student(0, sd, nu, a), "normal": var_es_normal(x.mean(), x.std(ddof=1), a),
                        "historical": var_es_historical(x, a), "student": var_es_student(loc, sc * np.sqrt(df / (df - 2)), df, a),
                        "evt": (e["var"], e["es"])}
    miss = {"normal": [], "historical": [], "evt": []}                 # repeat 300 times: how far off is each method?
    truth = var_es_student(0, sd, nu, 0.99)[1]
    for _ in range(300):
        y = stats.t.rvs(nu, size=1000, random_state=rng) * np.sqrt((nu - 2) / nu)
        miss["normal"].append(var_es_normal(y.mean(), y.std(ddof=1), 0.99)[1] / truth - 1)
        miss["historical"].append(var_es_historical(y, 0.99)[1] / truth - 1)
        miss["evt"].append(pot_var_es(y, 0.99, 0.90)["es"] / truth - 1)
    out["repeat"] = {k: {"bias": np.mean(v), "rmse": np.sqrt(np.mean(np.square(v)))} for k, v in miss.items()}
    e = pot_var_es(x, 0.99)
    out["evt_fit"] = {"xi": e["xi"], "beta": e["beta"], "u": e["u"], "n": e["n_exc"], "nu_fit": df}
    return out


def lab_var_backtest(price, a=0.99, window=1000, refit=125):
    """One-day forecasts made only with past data, then scored on the next day."""
    loss = -price.pct_change().dropna()
    x, n = loss.to_numpy(), len(loss)
    rows = {k: np.empty((n - window, 2)) for k in ("normal", "historical", "garch", "evt")}
    for t in range(window, n):
        past, i = x[t - window: t], t - window
        if i % refit == 0:
            m = past.mean()
            g = garch_t_fit(past - m)
            z = (past - m) / np.sqrt(g["h"][:-1])
            zt, ze = var_es_student(0, 1, g["nu"], a), pot_var_es(z, a, 0.90)
            h = g["h"][-1]
        rows["normal"][i] = var_es_normal(past.mean(), past.std(ddof=1), a)
        rows["historical"][i] = var_es_historical(past[-250:], a)
        s = np.sqrt(h)
        rows["garch"][i] = m + s * zt[0], m + s * zt[1]
        rows["evt"][i] = m + s * ze["var"], m + s * ze["es"]
        h = g["omega"] + g["alpha"] * (x[t] - m) ** 2 + g["beta"] * h
    y, out = x[window:], {}
    for k, v in rows.items():
        hits = y > v[:, 0]
        c, lr, p = kupiec(hits, 1 - a)
        lri, pi = christoffersen(hits)
        out[k] = {"exceptions": c, "kupiec_p": p, "indep_p": pi, "cc_p": stats.chi2.sf(lr + lri, 2),
                  "z2": acerbi_szekely_z2(y, v[:, 0], v[:, 1], a), "score": 1e4 * pinball(y, v[:, 0], a).mean()}
    t, p = diebold_mariano(pinball(y, rows["historical"][:, 0], a) - pinball(y, rows["garch"][:, 0], a))
    out["info"] = {"days": len(y), "expected": len(y) * (1 - a), "from": str(loss.index[window].date()), "dm_t": t, "dm_p": p}
    return out, pd.DataFrame({"loss": y, "garch": rows["garch"][:, 0], "hist": rows["historical"][:, 0]}, loss.index[window:])


MARKET_TESTS = {            # commission + half spread, slippage (basis points per side); may go short; trading days a year
    "SP500": (1, 1, False, 252), "NASDAQCOM": (1, 1, False, 252), "DEXUSEU": (0.5, 0.5, True, 252),
    "CBBTCUSD": (10, 5, False, 365), "DCOILBRENTEU": (3, 2, False, 252)}


def lab_strategies(sim, rng):
    out, curves, trials, holds = {}, {}, [], {}
    for code, (c, s, short, ppy) in MARKET_TESTS.items():
        p = load(code, sim)
        res = {"name": SERIES[code], "from": str(p.index[202].date()), "to": str(p.index[-1].date()), "short": short, "cost": c + s}
        runs = {"hold": pd.Series(1.0, p.index), "trend": trend(p, short=short), "reversion": mean_reversion(p, short=short),
                "breakout": breakout(p, short=short)}
        for k, target in runs.items():
            if k == "hold":
                target = target.where(np.arange(len(p)) >= 200, 0.0)
            r, turn = backtest(p, target, c, s)
            r, turn = r.iloc[202:], turn.iloc[202:]
            res[k] = {**metrics(r, ppy), "trades_year": turn.sum() / 2 / (len(r) / ppy), "cost_year": turn.sum() * (c + s) / 1e4 / (len(r) / ppy)}
            if k != "hold":
                trials.append((code, k, r.to_numpy(), ppy))
            else:
                holds[code] = r.to_numpy()
                res["hold"]["ci"] = list(block_bootstrap_sharpe(r, rng, ppy=ppy))
            curves[(code, k)] = (1 + r).cumprod()
        out[code] = res
    alpha = [alpha_vs_hold(r, holds[c], ppy) for c, _, r, ppy in trials]
    pv = np.array([stats.ttest_1samp(r, 0, alternative="greater").pvalue for _, _, r, _ in trials])
    srs = np.array([r.mean() / r.std(ddof=1) for _, _, r, _ in trials])
    keep, keep_alpha = benjamini_hochberg(pv), benjamini_hochberg([a["p"] for a in alpha])
    out["tests"] = [{"market": SERIES[c], "strategy": k, "p": p, "bh": bool(b), "bonferroni": bool(p < 0.05 / len(pv)),
                     "dsr": deflated_sharpe(r, srs.std(ddof=1), len(srs)),
                     "alpha": al["alpha"], "alpha_p": al["p"], "alpha_bh": bool(ab)} for (c, k, r, _), p, b, al, ab in zip(trials, pv, keep, alpha, keep_alpha)]
    return out, curves


def lab_pairs(sim):
    a, b = load("DEXUSAL", sim).align(load("DEXUSNZ", sim), join="inner")
    from statsmodels.tsa.stattools import coint
    pos, beta = pairs(a, b)
    lag = lambda s: s.shift(2).fillna(0.0)
    wa, wb = lag(pos), lag(-pos * beta.fillna(0))
    gross = 1 + beta.shift(2).fillna(1.0)                     # scale both legs together to 1x the account
    wa, wb = wa / gross, wb / gross
    turn = wa.diff().abs().fillna(0) + wb.diff().abs().fillna(0)
    r = (wa * a.pct_change() + wb * b.pct_change() - turn * 2.0 / 1e4).fillna(0.0).iloc[312:]
    hold = backtest(a, pd.Series(1.0, a.index).where(np.arange(len(a)) >= 310, 0.0), 1, 1)[0].iloc[312:]
    basket = (0.5 * a.pct_change() + 0.5 * b.pct_change()).iloc[312:]
    half = len(r) // 2
    return {"pairs": metrics(r), "hold": metrics(basket), "hold_aud": metrics(hold), "coint_p": coint(np.log(a), np.log(b))[1],
            "first_half": metrics(r.iloc[:half])["sharpe"], "second_half": metrics(r.iloc[half:])["sharpe"],
            "from": str(r.index[0].date()), "split": str(r.index[half].date()), "in_market": float((wa != 0).iloc[312:].mean())}


def lab_factor(sim):
    codes = ["DEXUSEU", "DEXUSUK", "DEXUSAL", "DEXUSNZ", "DEXJPUS", "DEXCAUS", "DEXSZUS", "DEXNOUS", "DEXSDUS"]
    p = pd.DataFrame({c: (load(c, sim) if c.startswith("DEXUS") else 1 / load(c, sim)) for c in codes}).dropna()
    w = cross_momentum(p).shift(2).fillna(0.0)
    turn = w.diff().abs().sum(axis=1)
    r = ((w * p.pct_change()).sum(axis=1) - turn * 2.0 / 1e4).iloc[275:]
    hold = p.pct_change().mean(axis=1).iloc[275:]
    return {"factor": metrics(r), "hold": metrics(hold), "from": str(r.index[0].date()), "turnover_year": turn.iloc[275:].sum() / (len(r) / 252)}


def lab_options(sim):
    s, v = load("SP500", sim).align(load("VIXCLS", sim), join="inner")
    runs = {"hold": s.pct_change().fillna(0.0), "put": option_overlay(s, v), "collar": option_overlay(s, v, collar=True),
            "put_skew": option_overlay(s, v, put_vol=1.2), "collar_skew": option_overlay(s, v, collar=True, put_vol=1.2, call_vol=0.75)}
    out = {k: metrics(r) for k, r in runs.items()}
    crash = {}
    for k, r in runs.items():
        c = (1 + r.loc["2020-02-19":"2020-03-23"]).prod() - 1
        crash[k] = c
    return {**out, "crash": crash, "from": str(s.index[0].date())}


def lab_walk_forward(sim):
    grid = [(10, 50), (20, 50), (10, 100), (20, 100), (50, 100), (10, 200), (20, 200), (50, 200)]
    out = {}
    for code in ("NASDAQCOM", "DEXUSEU"):
        c, s, short, ppy = MARKET_TESTS[code]
        p = load(code, sim)
        oos, allr, picks = walk_forward(p, grid, cost=c, slip=s, short=short)
        sh = {g: metrics(r)["sharpe"] for g, r in allr.items()}
        best = max(sh, key=sh.get)
        sd = np.std([r.mean() / r.std(ddof=1) for r in allr.values()], ddof=1)
        out[code] = {"walk_forward": metrics(oos), "hindsight": metrics(allr[best]), "hindsight_setting": list(best),
                     "median_setting": float(np.median(list(sh.values()))), "worst": min(sh.values()), "changes": int(sum(a != b for a, b in zip(picks, picks[1:]))),
                     "windows": len(picks), "dsr": deflated_sharpe(allr[best], sd, len(grid)), "from": str(oos.index[0].date()),
                     "hold": metrics(p.pct_change().loc[oos.index])}
    return out


def lab_biases(sim, rng):
    p = load("SP500", sim)
    z = p.pct_change()
    rule = (z > 0).astype(float)                                       # "own it on days it rises"
    cheat = metrics(backtest(p, rule, delay=-1)[0])
    honest = metrics(backtest(p, rule, delay=0)[0])
    out = {"lookahead": {"cheat": cheat, "honest": honest}}
    T, trials = 1000, 200                                              # simulated: strategies without any skill
    noise = rng.normal(0, 0.01, (trials, T))
    sr = noise.mean(1) / noise.std(1, ddof=1)
    b = int(np.argmax(sr))
    out["overfit"] = {"trials": trials, "days": T, "best": sr[b] * np.sqrt(252), "expected_best": expected_max_sharpe(sr.std(ddof=1), trials) * np.sqrt(252),
                      "naive_p": stats.ttest_1samp(noise[b], 0, alternative="greater").pvalue, "psr": probabilistic_sharpe(sr[b], T, stats.skew(noise[b]), stats.kurtosis(noise[b], fisher=False)),
                      "dsr": deflated_sharpe(noise[b], sr.std(ddof=1), trials)}
    n_firms, years = 500, 10                                           # simulated: survivorship bias
    r = rng.normal(0.05, 0.35, (n_firms, years))
    dead = np.minimum.accumulate(np.cumprod(np.maximum(1 + r, 0.01), 1), 1)[:, -1] < 0.4
    out["survivorship"] = {"all": r.mean(), "survivors": r[~dead].mean(), "dead_share": dead.mean()}
    H, n, skill = 20, 1500, {"shuffled": [], "purged": []}             # simulated: random walk, 20-day labels
    for _ in range(20):
        e = rng.normal(0, 0.01, n + 2 * H + 60)
        c = np.cumsum(e)
        t0 = np.arange(60, 60 + n)
        X = np.c_[c[t0] - c[t0 - 20], c[t0] - c[t0 - 60]]
        X = X / X.std(0)
        y = c[t0 + H] - c[t0]
        perm = rng.permutation(n)
        for name, folds in (("shuffled", [(np.setdiff1d(perm, f), f) for f in np.array_split(perm, 5)]), ("purged", purged_kfold(n, 5, H, 60))):
            pred = np.empty(n)
            for tr, te in folds:
                d = ((X[te][:, None, :] - X[tr][None]) ** 2).sum(-1)
                pred[te] = y[tr][np.argpartition(d, 5, axis=1)[:, :5]].mean(1)
            skill[name].append(np.corrcoef(pred, y)[0, 1])
    out["cv"] = {k: np.mean(v) for k, v in skill.items()} | {"runs": 20}
    return out


def lab_ruin(rng):
    p, b, cost = 0.45, 1.5, 0.05
    f = kelly(p, b)
    rows = {f"{k:g}": ruin_simulation(p, b, k / 100, 500, rng, cost=cost) for k in (0.5, 1, 2, 5, 10, 20)}
    noedge = {f"{k:g}": ruin_simulation(0.40, b, k / 100, 500, rng, cost=cost) for k in (1, 5)}
    # Kelly with an estimated win rate: 100 past trades, then bet what they suggest
    est = rng.binomial(100, p, 20_000) / 100
    fr = np.clip(est - (1 - est) / b, 0, None)
    growth = lambda x: p * np.log1p(b * x) + (1 - p) * np.log1p(-x)
    grid = np.linspace(0, 0.25, 251)
    streak = 1 - _no_streak(1 - p, 8, 500)
    return {"p": p, "b": b, "cost": cost, "kelly": f, "expectancy_gross": expectancy(p, b), "expectancy": expectancy(p, b, cost), "rows": rows, "noedge": noedge,
            "growth": {"full": growth(f), "half": growth(f / 2), "double": growth(2 * f), "estimated": growth(np.minimum(fr, 0.99)).mean(),
                       "estimated_half": growth(np.minimum(fr / 2, 0.99)).mean(), "p_overbet": np.mean(fr > f), "p_zero": np.mean(fr == 0)},
            "curve": [grid.tolist(), growth(grid).tolist()], "p_8_losses": streak,
            "breakeven_win": (1 + cost) / (1 + b),
            "stopped": {f"{name}_{n}": drawdown_policy(w, b, cost, n, rng) for name, w in (("edge", p), ("none", 0.40)) for n in (100, 500)}}


def drawdown_policy(p, b, cost, trades, rng, limits=None, paths=20_000):
    """How often the agent's own drawdown rules stop an account (half size, then stop)."""
    L = limits or Limits()
    eq, peak, stopped = np.ones(paths), np.ones(paths), np.zeros(paths, bool)
    for _ in range(trades):
        dd = 1 - eq / peak
        stopped |= dd >= L.stop_drawdown / 100
        f = L.risk_per_trade / 100 * np.where(dd >= L.half_size_drawdown / 100, 0.5, 1.0) * ~stopped
        eq = eq * (1 + f * (np.where(rng.random(paths) < p, b, -1.0) - cost))
        peak = np.maximum(peak, eq)
    return float(np.mean(stopped | (1 - eq / peak >= L.stop_drawdown / 100)))


def _no_streak(q, k, n):
    """Chance of NO run of k losses in n trades (q = loss probability)."""
    s = np.zeros(k)
    s[0] = 1.0
    for _ in range(n):
        s = np.r_[(1 - q) * s.sum(), q * s[:-1]]
    return s.sum()


def lab_statistics(sim, rng):
    from statsmodels.tsa.arima.model import ARIMA
    from statsmodels.tsa.stattools import adfuller
    import statsmodels.api as sm
    sp, eu = load("SP500", sim), load("DEXUSEU", sim)
    r = sp.pct_change().dropna()
    g = garch_t_fit(r - r.mean())
    m = markov_two_state(100 * r.to_numpy())
    o = np.argsort(m["sd"])
    le, re = np.log(eu), np.log(eu).diff().dropna()
    split = int(len(re) * 0.8)
    fit = ARIMA(re.iloc[:split].to_numpy() * 100, order=(1, 0, 1)).fit()
    f = fit.apply(re.to_numpy() * 100).fittedvalues[split:]
    act = re.iloc[split:].to_numpy() * 100
    mom = sp.pct_change(252).shift(1)
    d = pd.DataFrame({"y": 100 * r, "x": mom}).dropna()
    ols = sm.OLS(d["y"], sm.add_constant(d["x"]))
    lo, hi = block_bootstrap_sharpe(r, rng)
    out = {"garch": {k: g[k] for k in ("omega", "alpha", "beta", "nu")} | {"persist": g["alpha"] + g["beta"], "half_life": math.log(0.5) / math.log(g["alpha"] + g["beta"]),
                     "long_vol": math.sqrt(g["omega"] / (1 - g["alpha"] - g["beta"]) * 252), "now_vol": math.sqrt(g["h"][-1] * 252)},
           "regimes": {"calm_vol": m["sd"][o[0]] * math.sqrt(252), "storm_vol": m["sd"][o[1]] * math.sqrt(252), "calm_days": 1 / (1 - m["P"][o[0], o[0]]),
                       "storm_days": 1 / (1 - m["P"][o[1], o[1]]), "storm_share": m["prob"][:, o[1]].mean(), "calm_mu": m["mu"][o[0]] * 252, "storm_mu": m["mu"][o[1]] * 252},
           "adf": {"level_p": adfuller(le)[1], "return_p": adfuller(re)[1]},
           "arima": {"rmse": np.sqrt(np.mean((act - f) ** 2)), "rmse_zero": np.sqrt(np.mean(act ** 2)), "days": len(act)},
           "ols": {"beta": ols.fit().params["x"], "t_plain": ols.fit().tvalues["x"], "t_hac": ols.fit(cov_type="HAC", cov_kwds={"maxlags": 21}).tvalues["x"]},
           "sharpe": {"value": metrics(r)["sharpe"], "lo": lo, "hi": hi, "years": len(r) / 252},
           "sp": {"kurt": stats.kurtosis(r), "skew": stats.skew(r), "worst": r.min(), "worst_day": str(r.idxmin().date()), "ac1": r.autocorr(1), "ac1_abs": r.abs().autocorr(1)}}
    # maximum likelihood by hand and Bayesian updating
    x = rng.exponential(5.0, 40)
    lam = 1 / x.mean()
    out["mle"] = {"lambda": lam, "se": lam / math.sqrt(40), "n": 40, "truth": 0.2}
    a0, b0, k, T = 2, 4, 5, 3
    out["bayes"] = {"mean": (a0 + k) / (b0 + T), "lo": stats.gamma.ppf(0.05, a0 + k, scale=1 / (b0 + T)), "hi": stats.gamma.ppf(0.95, a0 + k, scale=1 / (b0 + T)),
                    "p0": ((b0 + T) / (b0 + T + 1)) ** (a0 + k), "plug": math.exp(-(a0 + k) / (b0 + T))}
    out["km"] = kaplan_meier([5, 8, 8, 12, 15, 20, 20, 25], [1, 1, 0, 1, 0, 1, 0, 0])
    q = rng.beta(2, 5, 5000)
    y = rng.random(5000) < q
    out["brier"] = {"honest": brier_parts(q, y), "overconfident": brier_parts(np.clip(q + 1.0 * (q - 0.5), 0, 1), y)}
    return out


def lab_maths(rng):
    out = {}
    out["cx"] = {"var1": 0, "var2": 100, "p_any": 1 - 0.96 ** 2, "es1": 0.04 * 100 / 0.05, "es2": (0.0016 * 200 + 0.0484 * 100) / 0.05}
    s, c = np.array([10, 20, 5.0]), np.full((3, 3), 0.3)
    np.fill_diagonal(c, 1)
    S = np.outer(s, s) * c
    k = stats.norm.pdf(G(0.975)) / 0.025
    sp = np.sqrt(S.sum())
    out["euler"] = {"total": k * sp, "parts": (k * S.sum(1) / sp).tolist(), "alone": (k * s).tolist(), "sum_alone": (k * s).sum()}
    C = np.array([[1, 0.5], [0.5, 1]])
    out["copula"] = {n: float(np.mean((copula_sample(2_000_000, C, rng, nu) > 0.99).all(1))) for n, nu in (("gauss", None), ("t4", 4))}
    out["copula"]["lambda_t4"] = t_tail_dependence(0.5, 4)
    bs, pt = black_scholes(100, 100, 0.5, 0.04, 0.2), black_scholes(100, 100, 0.5, 0.04, 0.2, "put")
    out["bs"] = {"call": bs, "put": pt, "parity": bs["price"] - pt["price"] - (100 - 100 * math.exp(-0.02))}
    up = black_scholes(105, 100, 0.5, 0.04, 0.2)["price"] - bs["price"]
    out["bs"]["move5"] = {"true": up, "delta": 5 * bs["delta"], "delta_gamma": 5 * bs["delta"] + 12.5 * bs["gamma"]}
    z = rng.standard_normal(1_000_000)
    mu, sg = 0.08, 0.40
    st = np.exp((mu - sg ** 2 / 2) + sg * z)
    out["ito"] = {"mean": st.mean(), "mean_theory": math.exp(mu), "median": np.median(st), "median_theory": math.exp(mu - sg ** 2 / 2), "p_loss": np.mean(st < 1)}
    out["ruin"] = {str(u): math.exp(-0.2 * u / 1.2) / 1.2 for u in (0, 5, 10, 20, 30)}
    n, claims = 20_000, 400                                            # check the closed form by simulation at u = 10
    path = 10 + np.cumsum(1.2 * rng.exponential(1, (n, claims)) - rng.exponential(1, (n, claims)), axis=1)
    out["ruin"]["sim10"] = np.mean(path.min(1) < 0)
    w = lambda x: np.log(x)
    ce = math.exp(0.5 * w(1500) + 0.5 * w(600))
    out["utility"] = {"ev": 1050, "ce": ce, "premium": 1050 - ce, "approx": 0.5 * 450 ** 2 / 1050, "growth": math.sqrt(1.5 * 0.6)}
    mean, sd = np.array([4, 2, 3, 0.5]) * 1e-4, np.array([1.2, 0.4, 0.9, 0.05]) * 1e-2
    corr = np.array([[1, .1, .5, 0], [.1, 1, .1, .1], [.5, .1, 1, 0], [0, .1, 0, 1.0]])
    R = mean + stats.multivariate_t.rvs(np.zeros(4), np.outer(sd, sd) * corr * 0.5, df=4, size=4000, random_state=rng)
    tr, te = R[:1500, :3], R[1500:, :3]
    wt, cv = min_cvar(tr)
    out["cvar"] = {"w": wt.tolist(), "in": cv, "check": var_es_historical(-tr @ wt, 0.95)[1], "out": var_es_historical(-te @ wt, 0.95)[1],
                   "equal_out": var_es_historical(-te.mean(1), 0.95)[1]}
    # robust: worst case when each mean return can be wrong by one standard error
    se = tr.std(0, ddof=1) / math.sqrt(len(tr))
    cov, lam = np.cov(tr.T), 5.0
    solve = lambda kap: optimize.minimize(lambda v: -(v @ tr.mean(0) - kap * np.abs(v) @ se) + lam / 2 * v @ cov @ v, np.ones(3) / 3,
                                          bounds=[(0, 1)] * 3, constraints={"type": "eq", "fun": lambda v: v.sum() - 1}, method="SLSQP", options={"ftol": 1e-14}).x
    out["robust"] = {"plain": solve(0).tolist(), "robust": solve(1).tolist(), "mean": tr.mean(0).tolist(), "se": se.tolist()}
    cv2 = np.outer([0.01, 0.006], [0.01, 0.006]) * np.array([[1, 0.3], [0.3, 1]])
    ww = np.array([0.6, 0.4])
    out["mc"] = {"normal": var_es_monte_carlo(1000, np.zeros(2), cv2, ww, 0.99, 1_000_000, rng), "t4": var_es_monte_carlo(1000, np.zeros(2), cv2, ww, 0.99, 1_000_000, rng, nu=4),
                 "exact": var_es_normal(0, 1000 * math.sqrt(ww @ cv2 @ ww), 0.99)}
    return out


def lab_disciplines(rng):
    d = {}
    c = black_scholes(100, 100, 0.25, 0.04, 0.2)
    d["market"] = {"dg": 1000 * (c["delta"] * -5 + 0.5 * c["gamma"] * 25), "full": 1000 * (black_scholes(95, 100, 0.25, 0.04, 0.2)["price"] - c["price"]),
                   "delta_only": 1000 * c["delta"] * -5, "with_vol": 1000 * (black_scholes(95, 100, 0.25, 0.04, 0.28)["price"] - c["price"]), "delta": c["delta"], "gamma": c["gamma"]}
    pd_, rho, lgd = 0.01, 0.2, 0.45
    wc = N((G(pd_) + math.sqrt(rho) * G(0.999)) / math.sqrt(1 - rho))
    d["credit"] = {"el": 1e6 * pd_ * lgd, "wcdr": wc, "ul": 1e6 * lgd * (wc - pd_)}
    d["liquidity"] = {"lcr": 120 / 100, "lcr_run": 120 / 180, "impact": 0.02 * math.sqrt(500_000 / 2_000_000), "cost": 500_000 * 50 * 0.02 * math.sqrt(0.25)}
    mc = np.bincount(np.repeat(np.arange(400_000), k := rng.poisson(12, 400_000)), weights=rng.lognormal(10, 2, k.sum()), minlength=400_000)
    d["operational"] = {"mean": 12 * math.exp(12), "mean_mc": mc.mean(), "q999": np.quantile(mc, 0.999), "sla": math.exp(10 + 2 * G(1 - 0.001 / 12)) + 11 * math.exp(12)}
    tri = np.array([[100, 150, 165], [110, 168, np.nan], [120, np.nan, np.nan]])
    f1, f2 = (150 + 168) / 210, 165 / 150
    d["insurance"] = {"f1": f1, "f2": f2, "ult2": 168 * f2, "ult3": 120 * f1 * f2, "reserve": 168 * f2 - 168 + 120 * f1 * f2 - 120, "latest": float(np.nansum([165, 168, 120]))}
    mu, s = (math.log(5e4) + math.log(2e6)) / 2, (math.log(2e6) - math.log(5e4)) / (2 * G(0.95))
    def year(lam):
        k = rng.poisson(lam, 1_000_000)
        return np.bincount(np.repeat(np.arange(1_000_000), k), weights=rng.lognormal(mu, s, k.sum()), minlength=1_000_000)
    a, b = year(0.6), year(0.25)
    m = math.exp(mu + s * s / 2)
    d["cyber"] = {"sev": m, "ale0": 0.6 * m, "ale1": 0.25 * m, "saving": 0.35 * m, "p99_0": np.quantile(a, 0.99), "p99_1": np.quantile(b, 0.99), "median0": np.median(a)}
    d["project"] = {}
    for r in (0.0, 0.4):
        C = np.full((10, 10), r)
        np.fill_diagonal(C, 1)
        t = stats.triang.ppf(copula_sample(200_000, C, rng), 0.2, 8, 10).sum(1)
        d["project"][f"r{r}"] = {"mean": t.mean(), "p80": np.quantile(t, 0.8), "p95": np.quantile(t, 0.95), "p100": np.mean(t <= 100)}
    u = lambda *q: 1 - np.prod([1 - x for x in q])
    d["engineering"] = {"indep": u(0.02 ** 2, 0.0005, 0.0002), "beta": u(0.018 ** 2, 0.002, 0.0005, 0.0002)}
    d["health"] = {"ppv": 0.01 * 0.9 / (0.01 * 0.9 + 0.99 * 0.05), "arr": 0.03, "nnt": 1 / 0.03}
    z = G(0.75)
    d["supply"] = {"ratio": 3 / 4, "q": 100 + 20 * z, "profit_opt": 3 * 100 - 4 * 20 * stats.norm.pdf(z), "profit_mean": 3 * 100 - 4 * 20 * stats.norm.pdf(0)}
    level = lambda loc: stats.genextreme.ppf(0.99, -0.1, loc, 10)
    d["climate"] = {"now": level(50), "later": level(56), "p_later": stats.genextreme.sf(level(50), -0.1, 56, 10), "p30": 1 - 0.99 ** 30}
    d["climate"]["period_later"] = 1 / d["climate"]["p_later"]
    L = np.array([[0, 60, 40], [30, 0, 50], [40, 20, 0.0]])
    for name, e in (("calm", np.array([50, 30, 10.0])), ("shock", np.array([5, 30, 10.0]))):
        p, bar = eisenberg_noe(L, e)
        d.setdefault("systemic", {})[name] = {"paid": p.tolist(), "owed": bar.tolist(), "short": (bar - p).tolist()}
    d["ai"] = {"bound200": 1 - 0.05 ** (1 / 200), "need": math.log(0.05) / math.log(1 - 0.001)}
    base, new = np.array([.25, .25, .25, .25]), np.array([.10, .20, .30, .40])
    d["ai"]["psi"] = float(np.sum((new - base) * np.log(new / base)))
    return d


def lab_sizing(sim):
    eur, sp, btc = (float(load(c, sim).iloc[-1]) for c in ("DEXUSEU", "SP500", "CBBTCUSD"))
    brent = float(load("DCOILBRENTEU", sim).iloc[-1])
    cases = {"fx": (eur, eur - 0.0050, 10.0), "stock": (50.0, 48.0, 0.02), "crypto": (btc, btc * 0.95, btc * 0.003),
             "commodity": (brent, brent - 2.0, 3.0), "future": (sp, sp - 50, 3.0), "option": (0.09, 0.0, 0.5)}
    return {k: {"entry": e, "stop": s, "cost": c, **position_size(1000, 1.0, e, s, MARKETS[k], c)} for k, (e, s, c) in cases.items()}


# =============================================================== 14. Charts
def charts(res, curves, var_path):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    blue, orange, aqua, ink, grey = "#257de0", "#f47230", "#00b894", "#1f1f1f", "#6b6b6b"
    plt.rcParams.update({"font.size": 10, "axes.spines.top": False, "axes.spines.right": False, "axes.edgecolor": "#c9c9c9", "text.color": ink,
                         "axes.labelcolor": grey, "xtick.color": grey, "ytick.color": grey, "axes.grid": True, "grid.color": "#ececec", "axes.axisbelow": True})
    OUT.mkdir(parents=True, exist_ok=True)

    def new(title, w=8.0, h=4.0):
        f, ax = plt.subplots(figsize=(w, h))
        ax.set_title(title, loc="left", fontsize=11, fontweight="bold", pad=12)
        return f, ax

    def save(f, name):
        f.tight_layout()
        f.savefig(OUT / f"{name}.png", dpi=170)
        plt.close(f)
    src = res["data"]
    f, ax = new(f"One-day 99% VaR against what happened, S&P 500 ({src})")
    ax.bar(var_path.index, 100 * var_path["loss"].clip(lower=0), width=2, color="#c4c4c4", label="Daily loss")
    ax.plot(var_path.index, 100 * var_path["hist"], color=orange, lw=1.6, label="Historical, 250 days")
    ax.plot(var_path.index, 100 * var_path["garch"], color=blue, lw=1.3, label="GARCH-t")
    ax.set_ylim(0, 10.5), ax.set_ylabel("% of portfolio"), ax.legend(frameon=False, ncols=3, loc="upper right"), save(f, "var_backtest")

    f, axs = plt.subplots(1, 2, figsize=(9.2, 4.0))
    for ax, code in zip(axs, ("NASDAQCOM", "DEXUSEU")):
        for k, c, n in (("hold", ink, "Buy and hold"), ("trend", blue, "Trend 50/200"), ("reversion", orange, "Mean reversion"), ("breakout", aqua, "Breakout 55/20")):
            ax.plot(1000 * curves[(code, k)], color=c, lw=1.5, label=n)
        ax.set_yscale("log")
        lo, hi = ax.get_ylim()
        ticks = [t for t in (300, 400, 600, 800, 1000, 1500, 2000, 4000, 6000, 8000, 15000) if lo <= t <= hi]
        ax.set_yticks(ticks, [f"{t:,}" for t in ticks]), ax.minorticks_off()
        ax.set_title(SERIES[code], loc="left", fontsize=11, fontweight="bold")
    axs[0].set_ylabel("Value of 1,000 USD, log scale")
    f.legend(*axs[0].get_legend_handles_labels(), frameon=False, ncols=4, loc="lower center")
    f.suptitle(f"Strategies after costs ({src})", x=0.01, ha="left", fontsize=11)
    f.tight_layout(rect=(0, 0.07, 1, 1)), f.savefig(OUT / "strategies.png", dpi=170), plt.close(f)

    x, y = res["ruin"]["curve"]
    k = res["ruin"]["kelly"]
    f, ax = new("Growth per trade against the fraction risked (exact formula)")
    ax.plot(100 * np.array(x), 100 * np.array(y), color=blue, lw=2)
    ax.axhline(0, color=grey, lw=0.8)
    for fr, name, dy in ((k / 2, "Half Kelly", -16), (k, "Full Kelly", 9), (2 * k, "Twice Kelly", 9)):
        v = 100 * (0.45 * np.log1p(1.5 * fr) + 0.55 * np.log1p(-fr))
        ax.plot(100 * fr, v, "o", color=blue, ms=8, mec="white", mew=2)
        ax.annotate(f"{name}, {100 * fr:.1f}%", (100 * fr, v), xytext=(4, dy), textcoords="offset points")
    ax.set_xlabel("% of the account risked per trade"), ax.set_ylabel("Average log growth per trade, %"), save(f, "kelly")

    f, ax = new("Chance that the account halves within 500 trades (simulated)")
    ks = list(res["ruin"]["rows"])
    v = [100 * res["ruin"]["rows"][q]["p_halved"] for q in ks]
    bars = ax.bar([f"{q}%" for q in ks], v, color=blue, width=0.55)
    ax.bar_label(bars, [f"{i:.1f}%" if i >= 0.05 else "0%" if i == 0 else "<0.1%" for i in v], padding=3)
    ax.set_xlabel("Risk per trade; win rate 45%, win 1.5R, cost 0.05R"), ax.set_ylabel("Chance, %"), ax.grid(axis="x", visible=False), save(f, "ruin")

    rng = np.random.default_rng(SEED)
    f, axs = plt.subplots(1, 2, figsize=(8.4, 4.1), sharey=True)
    C = np.array([[1, 0.5], [0.5, 1]])
    for ax, nu, name in zip(axs, (None, 4), ("Gaussian copula", "Student t copula, 4 d.f.")):
        u = copula_sample(4000, C, rng, nu)
        m = (u > 0.95).all(1)
        ax.scatter(*u[~m].T, s=4, color="#b9b9b9", lw=0), ax.scatter(*u[m].T, s=14, color=orange, lw=0)
        ax.set_title(f"{name}: {m.sum()} joint extremes", loc="left", fontsize=10.5, fontweight="bold"), ax.set_xlabel("Loss rank, asset 1")
    axs[0].set_ylabel("Loss rank, asset 2")
    f.suptitle("Same correlation (0.5), different joint tails: both in the worst 5% (simulated)", x=0.01, ha="left", fontsize=10.5)
    save(f, "copulas")


# =============================================================== 15. Self-tests: known answers
def self_test():
    rng, near = np.random.default_rng(SEED), lambda a, b, t=1e-6: abs(a - b) <= t
    T = {}
    T["VaR/ES of 1..100 at 95%"] = np.allclose(var_es_historical(np.arange(1, 101), 0.95), (95, 98))
    T["normal ES 97.5% = 2.3378"] = near(var_es_normal(0, 1, 0.975)[1], 2.3378, 1e-4)
    q = np.linspace(0.99, 1, 400_002)[1:-1]
    T["Student ES = mean of its quantiles"] = near(var_es_student(0, 1, 5, 0.99)[1], np.mean(stats.t.ppf(q, 5)) * math.sqrt(3 / 5), 2e-3)
    x = stats.genpareto.rvs(0.25, size=200_000, random_state=rng)
    T["EVT recovers a known Pareto tail"] = near(pot_var_es(x, 0.999)["var"] / stats.genpareto.ppf(0.999, 0.25), 1, 0.05)
    z, h, y = stats.t.rvs(6, size=8000, random_state=rng) * math.sqrt(4 / 6), 1.0, np.empty(8000)
    for t in range(8000):
        y[t] = math.sqrt(h) * z[t]
        h = 0.02 + 0.09 * y[t] ** 2 + 0.89 * h
    g = garch_t_fit(y)
    T["GARCH recovers known parameters"] = near(g["alpha"], 0.09, 0.025) and near(g["beta"], 0.89, 0.035)
    hh = [1.0]
    for v in y[:50]:
        hh.append(0.02 + 0.09 * v * v + 0.89 * hh[-1])
    T["fast GARCH filter = plain loop"] = np.allclose(garch_filter(y[:50], 0.02, 0.09, 0.89, 1.0), hh)
    T["Kupiec: the expected count gives LR 0"] = near(kupiec(np.r_[np.ones(10), np.zeros(990)], 0.01)[1], 0, 1e-9)
    T["Christoffersen sees clustering"] = christoffersen(np.r_[np.zeros(480), np.ones(20), np.zeros(500)])[1] < 0.001
    T["Benjamini-Hochberg textbook case"] = benjamini_hochberg([0.01, 0.04, 0.03, 0.5]).tolist() == [True, False, False, False]
    c, p = black_scholes(100, 95, 0.5, 0.03, 0.25), black_scholes(100, 95, 0.5, 0.03, 0.25, "put")
    T["put-call parity"] = near(c["price"] - p["price"], 100 - 95 * math.exp(-0.015), 1e-9)
    e = 1e-3
    pr = lambda S=100, T_=0.5, v=0.25, r=0.03: black_scholes(S, 95, T_, r, v)["price"]
    T["Greeks = numerical derivatives"] = (near(c["delta"], (pr(100 + e) - pr(100 - e)) / (2 * e), 1e-6) and near(c["gamma"], (pr(100 + e) - 2 * pr() + pr(100 - e)) / e ** 2, 1e-4)
        and near(c["vega"], (pr(v=0.25 + e) - pr(v=0.25 - e)) / (2 * e), 1e-3) and near(c["theta"], -(pr(T_=0.5 + e) - pr(T_=0.5 - e)) / (2 * e), 1e-3) and near(c["rho"], (pr(r=0.03 + e) - pr(r=0.03 - e)) / (2 * e), 1e-3))
    f = optimize.minimize_scalar(lambda q: -(0.45 * np.log1p(1.5 * q) + 0.55 * np.log1p(-q)), bounds=(0, 0.9), method="bounded", options={"xatol": 1e-9}).x
    T["Kelly = numerical optimum"] = near(f, kelly(0.45, 1.5), 1e-5)
    R = rng.standard_t(4, (600, 3)) * [0.01, 0.02, 0.005]
    w, v = min_cvar(R)
    best = min(var_es_historical(-R @ u, 0.95)[1] for u in rng.dirichlet([1, 1, 1], 3000))
    T["min-CVaR value is right and not beaten"] = near(v, var_es_historical(-R @ w, 0.95)[1], 1e-9) and v <= best + 1e-9
    T["t tail dependence, rho 0 and nu 4"] = near(t_tail_dependence(0, 4), 2 * stats.t.cdf(-math.sqrt(5), 5))
    fx = position_size(1000, 1, 1.10, 1.095, MARKETS["fx"])
    T["FX size: 10 USD / 50 pips = 0.02 lot"] = near(fx["size"], 0.02) and near(fx["risk"], 10, 1e-6)
    idx = pd.bdate_range("2020-01-01", periods=5)
    pr5 = pd.Series([100, 110, 121, 133.1, 146.41], idx)
    r, _ = backtest(pr5, pd.Series(1.0, idx), 10, 0)
    T["backtester: delay and one entry cost"] = np.allclose(r, [0, 0, 0.1 - 0.001, 0.1, 0.1])
    walk = pd.Series(100 * np.exp(np.cumsum(rng.normal(0, 0.01, 1500))), pd.bdate_range("2015-01-01", periods=1500))
    changed = walk.copy()
    changed.iloc[1000:] *= np.linspace(1, 3, 500)
    T["no strategy looks into the future"] = all(np.allclose(backtest(walk, s(walk))[0][:1000], backtest(changed, s(changed))[0][:1000])
        for s in (trend, mean_reversion, breakout, lambda q: pairs(q, walk.shift(3).bfill())[0]))
    m = metrics(pd.Series([0.10, -0.20, 0.05]))
    T["maximum drawdown by hand"] = near(m["mdd"], 0.20)
    ok = all(((tr + 5 < te[0]) | (tr > te[-1] + 5)).all() for tr, te in purged_kfold(100, 5, 5))
    T["purged folds do not overlap"] = ok
    T["Kaplan-Meier by hand"] = np.allclose([s for _, s in kaplan_meier([1, 2, 2, 3], [1, 1, 0, 1])], [0.75, 0.5, 0.0])
    b = brier_parts([0.25] * 4 + [0.75] * 4, [1, 0, 0, 0, 1, 1, 1, 0])
    T["Brier = reliability - resolution + uncertainty"] = near(b["brier"], b["reliability"] - b["resolution"] + b["uncertainty"])
    pay, _ = eisenberg_noe(np.array([[0, 100.0], [0, 0]]), np.array([30.0, 5.0]))
    T["clearing: a bank with 30 pays 30 of 100"] = np.allclose(pay, [30, 0])
    T["8 losses in a row: recursion = simulation"] = near(1 - _no_streak(0.55, 8, 100), np.mean([_run(rng.random(100) < 0.55) >= 8 for _ in range(20_000)]), 0.012)
    M, ok = RiskManager(), State()
    go = lambda **k: M.review(MARKETS["fx"], 1.10, 1.095, 1.11, State(**k), cost_per_unit=10)
    T["agent: normal trade allowed, risk within 1%"] = go()["decision"] == "ALLOW" and 0 < go()["risk"] <= 10
    T["agent: blocks at every limit"] = all(go(**k)["decision"] == "BLOCK" for k in ({"day_pnl": -20}, {"week_pnl": -40}, {"equity": 900}, {"losses_in_a_row": 3},
        {"open_risk": 30}, {"correlated_open_risk": 15}, {"day_pnl": float("nan")}, {"equity": -5}, {"open_risk": 12, "day_pnl": -8}))
    T["agent: half size after a 5% drawdown"] = M.review(MARKETS["crypto"], 100, 95, 115, State(equity=940))["risk"] <= 4.7 + 1e-9
    T["agent: target on the wrong side is blocked"] = M.review(MARKETS["fx"], 1.10, 1.095, 1.09, ok)["decision"] == "BLOCK"
    T["agent: a contract that is too big is blocked"] = M.review(MARKETS["future"], 7000, 6950, 7100, ok)["decision"] == "BLOCK"
    worst = 0.0
    for _ in range(4000):                                              # random states: the promises must always hold
        st = State(rng.uniform(850, 1100), 1100 * rng.uniform(0.9, 1), rng.uniform(-30, 20), rng.uniform(-50, 20), rng.uniform(0, 35), rng.uniform(0, 20), rng.uniform(0, 300), int(rng.integers(0, 4)))
        side, dist = rng.choice([-1, 1]), rng.uniform(0.5, 20)
        a = M.review(MARKETS["crypto"], 100, 100 - side * dist, 100 + side * dist * 2, st, cost_per_unit=0.05)
        if a["decision"] != "BLOCK":
            worst = max(worst, a["risk"] - 0.01 * st.equity, a["risk"] + st.open_risk - 0.03 * st.equity, a["risk"] + st.open_risk - st.day_pnl * (st.day_pnl < 0) - 0.02 * st.equity,
                        a["size"] * 100 - (st.equity - st.margin_used))
    T["agent: 4,000 random cases stay inside all limits"] = worst <= 1e-6
    bad = [k for k, v in T.items() if not v]
    for k, v in T.items():
        print(("PASS " if v else "FAIL ") + k)
    print(f"\n{len(T) - len(bad)} of {len(T)} passed")
    return not bad


def _run(x):
    best = cur = 0
    for v in x:
        cur = cur + 1 if v else 0
        best = max(best, cur)
    return best


# =============================================================== 16. Command line
def _plain(o):
    if isinstance(o, dict):
        return {str(k): _plain(v) for k, v in o.items()}
    if isinstance(o, (list, tuple, np.ndarray)):
        return [_plain(v) for v in o]
    return o.item() if isinstance(o, np.generic) else o


def run_lab(sim, only=None):
    gen = lambda i: np.random.default_rng([SEED, i])                   # every experiment has its own stream
    res, curves, path = {"seed": SEED, "data": "simulated prices" if sim else "real prices, FRED", "end": END}, {}, None
    steps = {"maths": lambda: lab_maths(gen(1)), "tail": lambda: lab_tail(gen(2)), "ruin": lambda: lab_ruin(gen(3)), "disciplines": lambda: lab_disciplines(gen(4)),
             "sizing": lambda: lab_sizing(sim), "statistics": lambda: lab_statistics(sim, gen(5)), "var": lambda: lab_var_backtest(load("SP500", sim)),
             "strategies": lambda: lab_strategies(sim, gen(6)), "pairs": lambda: lab_pairs(sim), "factor": lambda: lab_factor(sim), "options": lambda: lab_options(sim),
             "walk": lambda: lab_walk_forward(sim), "biases": lambda: lab_biases(sim, gen(7))}
    for k, f in steps.items():
        if only and k not in only:
            continue
        print("running", k, flush=True)
        v = f()
        if k == "var":
            v, path = v
        if k == "strategies":
            v, curves = v
        res[k] = v
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "results.json").write_text(json.dumps(_plain(res), indent=1), encoding="utf-8")
    if not only:
        try:
            charts(res, curves, path)
        except ImportError:
            print("matplotlib is not installed: no charts")
    print("results:", OUT / "results.json")
    return res


def main():
    warnings.filterwarnings("ignore", category=FutureWarning, module="statsmodels|__main__")
    ap = argparse.ArgumentParser(description="Risk management agent and laboratory", formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="review one planned trade")
    c.add_argument("--market", choices=MARKETS, required=True)
    for n in ("entry", "stop", "target"):
        c.add_argument("--" + n, type=float, required=True)
    c.add_argument("--account", type=float, default=1000.0)
    c.add_argument("--peak", type=float, help="highest account value so far (default: the account)")
    c.add_argument("--cost", type=float, default=0.0, help="spread + commission for one full unit, in account currency")
    c.add_argument("--fx-rate", type=float, default=1.0, help="account currency per unit of profit currency")
    for n in ("day-pnl", "week-pnl", "open-risk", "correlated-risk", "margin-used"):
        c.add_argument("--" + n, type=float, default=0.0)
    c.add_argument("--losses-in-a-row", type=int, default=0)
    r = sub.add_parser("ruin", help="simulate an account")
    for n, d in (("win", 0.45), ("payoff", 1.5), ("risk", 1.0), ("cost", 0.05), ("account", 1000.0)):
        r.add_argument("--" + n, type=float, default=d)
    r.add_argument("--trades", type=int, default=500)
    sub.add_parser("journal", help="statistics of your own trades").add_argument("file")
    sub.add_parser("test", help="self-tests")
    lab = sub.add_parser("lab", help="run all experiments")
    lab.add_argument("--sim", action="store_true")
    lab.add_argument("--only", nargs="+")
    a = ap.parse_args()
    if a.cmd == "test":
        sys.exit(0 if self_test() else 1)
    if a.cmd == "lab":
        run_lab(a.sim, a.only)
    elif a.cmd == "check":
        m = MARKETS[a.market]
        s = State(a.account, a.peak or a.account, a.day_pnl, a.week_pnl, a.open_risk, a.correlated_risk, a.margin_used, a.losses_in_a_row)
        v = RiskManager().review(m, a.entry, a.stop, a.target, s, a.cost, a.fx_rate)
        print(f"{v['decision']}")
        for t in v["reasons"]:
            print(" -", t)
        if v["size"]:
            print(f"size        {v['size']:g} x {m.unit}\nrisk        {v['risk']:.2f} ({100 * v['risk'] / a.account:.2f}% of the account)\n"
                  f"reward/risk {v['reward_risk']:.2f} after costs\nmargin      {v['margin']:.2f}\nneeds to win more than {100 / (1 + v['reward_risk']):.0f}% of such trades to break even")
        print(f"note        {m.note}. Risk check only: it does not say whether the trade is a good idea.")
    elif a.cmd == "ruin":
        x = ruin_simulation(a.win, a.payoff, a.risk / 100, a.trades, np.random.default_rng(SEED), cost=a.cost, start=a.account)
        print(f"SIMULATED, 20,000 accounts, seed {SEED}. Expectancy {expectancy(a.win, a.payoff, a.cost):+.3f}R per trade, full Kelly {100 * max(0, kelly(a.win, a.payoff)):.1f}%")
        print(f"account halves {x['p_halved']:.1%} | ends with a loss {x['p_loss']:.1%} | typical worst drawdown {x['median_max_dd']:.1%}\n"
              f"end value: median {x['median_end']:,.0f}, 5% {x['p5_end']:,.0f}, 95% {x['p95_end']:,.0f}")
    elif a.cmd == "journal":
        x = pd.to_numeric(pd.read_csv(a.file)["R"], errors="coerce").dropna().to_numpy()
        if len(x) < 2:
            sys.exit("need at least 2 trades with a number in column R")
        b = np.random.default_rng(SEED).choice(x, (5000, len(x))).mean(1)
        lo, hi = np.quantile(b, [0.025, 0.975])
        print(f"{len(x)} trades | win rate {np.mean(x > 0):.0%} | expectancy {x.mean():+.3f}R (95% range {lo:+.3f} to {hi:+.3f}) | "
              f"profit factor {x[x > 0].sum() / max(-x[x < 0].sum(), 1e-9):.2f} | longest losing run {_run(x < 0)}")
        print("The range includes zero: these trades do not prove an edge." if lo <= 0 else "The range is above zero for these trades; the future can differ.")


if __name__ == "__main__":
    main()
