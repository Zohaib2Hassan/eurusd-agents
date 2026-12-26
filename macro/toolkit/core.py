"""Reference implementations. Data here are SYNTHETIC: replace with sourced series."""
import numpy as np
from scipy import stats
from statsmodels.tsa.api import VAR
from statsmodels.tsa.ar_model import AutoReg


# 1. Debt sustainability: deterministic path and Monte Carlo fan
def debt_path(d0, r, g, pb, sfa=0.0, years=10):
    """d_t = (1+r)/(1+g) * d_(t-1) - pb + sfa. All arguments are decimals."""
    d = [d0]
    for _ in range(years):
        d.append((1 + r) / (1 + g) * d[-1] - pb + sfa)
    return np.array(d)


def stabilizing_primary_balance(d, r, g):
    return (r - g) / (1 + g) * d


def debt_fan(d0, r, g, pb, sd, corr, years=10, n=10_000, seed=0):
    """sd = (sd_r, sd_g, sd_pb); corr = 3x3 correlation matrix of annual shocks."""
    rng = np.random.default_rng(seed)
    cov = np.outer(sd, sd) * np.asarray(corr)
    e = rng.multivariate_normal(np.zeros(3), cov, size=(n, years))
    d = np.full((n, years + 1), d0, dtype=float)
    for t in range(years):
        d[:, t + 1] = ((1 + r + e[:, t, 0]) / (1 + g + e[:, t, 1]) * d[:, t]
                       - (pb + e[:, t, 2]))
    return np.percentile(d, [10, 25, 50, 75, 90], axis=0)


# 2. Pseudo-out-of-sample forecasting with an expanding window
def rolling_origin(y, h=1, start=80, lags=2):
    """Return h-step errors of an AR model and of a random-walk benchmark."""
    e_ar, e_rw = [], []
    for t in range(start, len(y) - h + 1):
        train = y[:t]                       # only information available at t
        fit = AutoReg(train, lags=lags).fit()
        fc = fit.predict(start=t, end=t + h - 1)[-1]
        e_ar.append(y[t + h - 1] - fc)
        e_rw.append(y[t + h - 1] - train[-1])
    return np.array(e_ar), np.array(e_rw)


def mase(errors, train):
    """Mean absolute error scaled by the in-sample one-step naive error."""
    return np.mean(np.abs(errors)) / np.mean(np.abs(np.diff(train)))


def diebold_mariano(e1, e2, h=1):
    """Squared-error loss, Harvey-Leybourne-Newbold correction.
    Negative statistic: model 1 has the lower loss."""
    d = e1**2 - e2**2
    n, dbar = len(d), np.mean(d)
    dc = d - dbar
    lrv = np.mean(dc**2) + 2 * sum(np.sum(dc[k:] * dc[:-k]) / n
                                   for k in range(1, h))
    if lrv <= 0:
        raise ValueError("Non-positive long-run variance: use a HAC estimator")
    adj = np.sqrt((n + 1 - 2 * h + h * (h - 1) / n) / n)
    stat = adj * dbar / np.sqrt(lrv / n)
    return stat, 2 * stats.t.sf(abs(stat), df=n - 1)


# 3. Three-equation New Keynesian model: response to a monetary policy shock
def nk_monetary_shock(beta=0.99, sigma=1.0, kappa=0.17, phi_pi=1.5,
                      phi_x=0.125, rho=0.5, shock=0.0025, periods=12):
    """IS:   x = E[x'] - (1/sigma)(i - E[pi'])
    NKPC: pi = beta E[pi'] + kappa x
    Rule: i = phi_pi pi + phi_x x + v,  v' = rho v
    Quarterly decimals, deviations from steady state."""
    if kappa * (phi_pi - 1) + (1 - beta) * phi_x <= 0:
        raise ValueError("Indeterminate: the Taylor principle is violated")
    lam = 1 / ((1 - beta * rho) * (sigma * (1 - rho) + phi_x)
               + kappa * (phi_pi - rho))
    v = shock * rho ** np.arange(periods)
    x, pi = -(1 - beta * rho) * lam * v, -kappa * lam * v
    return {"v": v, "x": x, "pi": pi, "i": phi_pi * pi + phi_x * x + v}


# 4. VAR with recursive (Cholesky) identification
def var_irf(data, maxlags=8, horizon=12):
    """Column order IS the identifying assumption: slow-moving variables first."""
    res = VAR(data).fit(maxlags=maxlags, ic="bic")
    if not res.is_stable():
        raise ValueError("Unstable VAR: check unit roots and cointegration")
    return res, res.irf(horizon).orth_irfs


if __name__ == "__main__":
    print("Debt path:", debt_path(0.70, 0.03, 0.04, 0.005, years=3).round(4))
    print("pb*:", round(stabilizing_primary_balance(0.70, 0.03, 0.04), 5))
    corr = [[1, -0.2, 0], [-0.2, 1, 0.4], [0, 0.4, 1]]
    print("Fan, year 10:", debt_fan(0.70, 0.03, 0.04, 0.005,
                                    (0.015, 0.02, 0.01), corr)[:, -1].round(3))
    rng = np.random.default_rng(1)
    y = np.zeros(240)
    for t in range(1, 240):
        y[t] = 0.6 * y[t - 1] + rng.normal()
    ar, rw = rolling_origin(y)
    print("MASE  AR %.3f  RW %.3f" % (mase(ar, y[:80]), mase(rw, y[:80])))
    print("DM stat %.2f, p-value %.4f" % diebold_mariano(ar, rw))
    irf = nk_monetary_shock()
    print("NK impact: x %.5f  pi %.5f" % (irf["x"][0], irf["pi"][0]))
    A = np.array([[0.6, -0.1, -0.1], [0.1, 0.5, 0.0], [0.1, 0.3, 0.7]])
    z = np.zeros((300, 3))
    for t in range(1, 300):
        z[t] = A @ z[t - 1] + rng.normal(size=3)
    res, resp = var_irf(z)
    print("VAR lags:", res.k_ar, " IRF array:", resp.shape)
