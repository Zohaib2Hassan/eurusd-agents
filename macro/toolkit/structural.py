"""Model solution and evaluation tools. Data here are SYNTHETIC."""
import numpy as np
import statsmodels.api as sm


# 11. Linear rational-expectations solver (time iteration)
def solve_re(A, B, C, D, tol=1e-12, max_iter=10_000):
    """Solve A x_t = B E_t[x_(t+1)] + C x_(t-1) + D e_t
    as x_t = P x_(t-1) + Q e_t. Raises if no unique stable solution is found."""
    P = np.zeros_like(A, dtype=float)
    for _ in range(max_iter):
        new = np.linalg.solve(A - B @ P, C)
        if not np.all(np.isfinite(new)):
            raise ValueError("Iteration diverged")
        done = np.max(np.abs(new - P)) < tol
        P = new
        if done:
            break
    else:
        raise ValueError("No convergence")
    M = A - B @ P
    radius = lambda m: np.max(np.abs(np.linalg.eigvals(m)))
    if radius(P) >= 1:
        raise ValueError("Solution is not stable")
    if radius(np.linalg.solve(M, B)) >= 1:
        raise ValueError("Indeterminate: many stable solutions")
    return P, np.linalg.solve(M, D)


def nk_system(beta=0.99, sigma=1.0, kappa=0.17, phi_pi=1.5, phi_x=0.125,
              rho_i=0.0, rho_v=0.5):
    """Variables: x, pi, i, v. Shock: monetary policy innovation."""
    A = np.array([[1, 0, 1 / sigma, 0],
                  [-kappa, 1, 0, 0],
                  [-(1 - rho_i) * phi_x, -(1 - rho_i) * phi_pi, 1, -1],
                  [0, 0, 0, 1]], float)
    B = np.zeros((4, 4))
    B[0, 0], B[0, 1], B[1, 1] = 1, 1 / sigma, beta
    C = np.zeros((4, 4))
    C[2, 2], C[3, 3] = rho_i, rho_v
    return A, B, C, np.array([[0], [0], [0], [1.0]])


def impulse(P, Q, size=1.0, periods=12):
    x = [Q[:, 0] * size]
    for _ in range(periods - 1):
        x.append(P @ x[-1])
    return np.array(x)


# 12. Hamilton regression filter (quarterly default: h = 8, p = 4)
def hamilton_filter(y, h=8, p=4):
    """Regress y(t) on y(t-h), ..., y(t-h-p+1). Returns cycle (NaN-padded)."""
    y = np.asarray(y, float)
    t = np.arange(h + p - 1, len(y))
    X = sm.add_constant(np.column_stack([y[t - h - j] for j in range(p)]))
    cycle = np.full(len(y), np.nan)
    cycle[t] = sm.OLS(y[t], X).fit().resid
    return cycle


# 13. Interval and quantile evaluation
def pinball(y, q, tau):
    e = np.asarray(y) - np.asarray(q)
    return np.mean(np.maximum(tau * e, (tau - 1) * e))


def coverage(y, low, high):
    y = np.asarray(y)
    return np.mean((y >= low) & (y <= high))


def crps_sample(y, draws):
    """CRPS for one outcome and an array of forecast draws. Lower is better."""
    x = np.sort(np.asarray(draws, float))
    n = len(x)
    spread = 2 * np.sum((2 * np.arange(1, n + 1) - n - 1) * x) / n**2
    return np.mean(np.abs(x - y)) - 0.5 * spread


# 14. Gravity model of trade by PPML (handles zero trade flows)
def gravity_ppml(trade, regressors):
    """trade in levels; regressors such as log GDPs and log distance.
    Add exporter and importer fixed effects in applied work."""
    X = sm.add_constant(np.asarray(regressors, float))
    return sm.GLM(np.asarray(trade, float), X,
                  family=sm.families.Poisson()).fit(cov_type="HC1")


# 15. Input-output model
def leontief(A, final_demand, value_added):
    """Returns (output by sector, unit prices)."""
    A = np.asarray(A, float)
    I = np.eye(len(A))
    return (np.linalg.solve(I - A, final_demand),
            np.linalg.solve(I - A.T, value_added))


if __name__ == "__main__":
    rng = np.random.default_rng(11)
    P, Q = solve_re(*nk_system())
    irf = impulse(P, Q, 0.0025)
    print("NK impact: x %.5f  pi %.5f" % (irf[0, 0], irf[0, 1]))
    P, Q = solve_re(*nk_system(rho_i=0.8, rho_v=0.0))
    print("With smoothing, x for 3 periods:",
          impulse(P, Q, 0.0025, 3)[:, 0].round(5))
    try:
        solve_re(*nk_system(phi_pi=0.8, phi_x=0.0))
    except ValueError as err:
        print("Taylor principle violated ->", err)
    y = np.cumsum(0.005 + 0.01 * rng.normal(size=200))
    print("Hamilton cycle: mean %.4f, sd %.4f" % (
        np.nanmean(hamilton_filter(y)), np.nanstd(hamilton_filter(y))))
    z = rng.normal(size=20_000)
    print("Coverage of an 80%% interval: %.3f" % coverage(z, -1.2816, 1.2816))
    print("CRPS of N(0,1) at 0 (exact 0.2337): %.4f" % crps_sample(0, z))
    X = rng.normal(size=(5000, 3))
    mu = np.exp(1 + X @ np.array([0.8, 0.7, -1.0]))
    flows = rng.poisson(mu * rng.exponential(size=5000))
    print("Gravity (true 0.8, 0.7, -1.0):",
          gravity_ppml(flows, X).params[1:].round(2))
    out, price = leontief([[.2, .3], [.1, .4]], [100, 50], [.7, .3])
    print("Input-output: output", out.round(1), " prices", price.round(3))
