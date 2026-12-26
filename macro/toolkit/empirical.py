"""More reference implementations. Data here are SYNTHETIC."""
import numpy as np
import statsmodels.api as sm


# 5. Local projections with HAC standard errors
def local_projection(y, shock, horizon=8, lags=2):
    """Response of y(t+h) to shock(t), controlling for lags of both.
    Causal only if the shock is exogenous. Returns rows of (beta, se)."""
    y, s = np.asarray(y, float), np.asarray(shock, float)
    out = []
    for h in range(horizon + 1):
        t = np.arange(lags, len(y) - h)
        X = [s[t]] + [y[t - k] for k in range(1, lags + 1)]
        X += [s[t - k] for k in range(1, lags + 1)]
        fit = sm.OLS(y[t + h], sm.add_constant(np.column_stack(X))).fit(
            cov_type="HAC", cov_kwds={"maxlags": h + 1})
        out.append((fit.params[1], fit.bse[1]))
    return np.array(out)


# 6. Inflation pass-through with a delta-method standard error
def pass_through(pi, dep):
    """pi_t = c + a pi_(t-1) + b dep_(t-1) + e.  Long run = b / (1 - a)."""
    pi, dep = np.asarray(pi, float), np.asarray(dep, float)
    X = sm.add_constant(np.column_stack([pi[:-1], dep[:-1]]))
    fit = sm.OLS(pi[1:], X).fit(cov_type="HAC", cov_kwds={"maxlags": 4})
    _, a, b = fit.params
    if a >= 1:
        raise ValueError("Persistence >= 1: long-run effect is undefined")
    grad = np.array([0, b / (1 - a) ** 2, 1 / (1 - a)])
    se = np.sqrt(grad @ fit.cov_params() @ grad)
    return {"short_run": b, "long_run": b / (1 - a), "long_run_se": se}


# 7. Solow model: transition path per effective worker
def solow_path(k0, s=0.2, alpha=0.33, n=0.02, g=0.02, delta=0.05, years=200):
    """Discrete time: k' = [s k^alpha + (1-delta) k] / [(1+n)(1+g)]."""
    k = [k0]
    for _ in range(years):
        k.append((s * k[-1] ** alpha + (1 - delta) * k[-1])
                 / ((1 + n) * (1 + g)))
    k_star = (s / ((1 + n) * (1 + g) - 1 + delta)) ** (1 / (1 - alpha))
    return np.array(k), k_star


# 8. Growth accounting (log differences, decimals)
def growth_accounting(gy, gk, gl, alpha=0.33):
    """tfp is the residual contribution, (1 - alpha) * g_A."""
    return {"capital": alpha * gk, "labor": (1 - alpha) * gl,
            "tfp": gy - alpha * gk - (1 - alpha) * gl}


# 9. Recession probability model and its Brier score
def recession_probit(spread, recession, split):
    """Fit on [:split], score on [split:]. Align recession to the target date
    and leave a gap at the split equal to the forecast horizon."""
    X = sm.add_constant(np.asarray(spread, float))
    y = np.asarray(recession, float)
    fit = sm.Probit(y[:split], X[:split]).fit(disp=0)
    p = fit.predict(X[split:])
    base = y[:split].mean()
    return {"slope": fit.params[1],
            "brier": np.mean((p - y[split:]) ** 2),
            "brier_benchmark": np.mean((base - y[split:]) ** 2)}


# 10. Debt ratio with foreign-currency debt (one year, ratios as decimals)
def debt_next(d, a, i_dom, i_for, dep, g, infl, pb, sfa=0.0):
    factor = (((1 - a) * (1 + i_dom) + a * (1 + i_for) * (1 + dep))
              / ((1 + g) * (1 + infl)))
    return factor * d - pb + sfa, (factor - 1) * d   # new ratio, pb*


if __name__ == "__main__":
    rng = np.random.default_rng(7)
    n = 4000
    s, e = rng.normal(size=(2, n))
    y = np.zeros(n)
    for t in range(1, n):
        y[t] = 0.7 * y[t - 1] + 0.5 * s[t] + e[t]
    print("LP (true 0.5, 0.35, 0.245):",
          local_projection(y, s, 2)[:, 0].round(3))
    pi, dep = np.zeros(n), rng.normal(size=n)
    for t in range(1, n):
        pi[t] = 0.6 * pi[t - 1] + 0.1 * dep[t - 1] + 0.5 * e[t]
    print("Pass-through (true 0.10, 0.25):",
          {k: round(float(v), 3) for k, v in pass_through(pi, dep).items()})
    k, k_star = solow_path(0.5)
    print("Solow: final k %.4f, steady state %.4f" % (k[-1], k_star))
    print("Growth accounting:", {q: round(v, 4) for q, v in
                                 growth_accounting(.05, .06, .02).items()})
    sp = rng.normal(1, 1, n)
    rec = (-0.8 - 0.7 * sp + rng.normal(size=n) > 0).astype(int)
    print("Probit (true slope -0.7):", {q: round(float(v), 3) for q, v in
                                        recession_probit(sp, rec, 3000).items()})
    for dp in (0.08, 0.25):
        d1, pbs = debt_next(.75, .35, .12, .04, dp, .03, .09, .01)
        print("Depreciation %.0f%%: debt %.2f%%, pb* %.2f%%"
              % (100 * dp, 100 * d1, 100 * pbs))
