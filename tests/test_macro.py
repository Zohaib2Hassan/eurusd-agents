"""Macro agent tests. Offline: every series here is synthetic or a short made-up sample in the source's format."""
from __future__ import annotations

import json
import logging
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agents.orchestrator import Orchestrator
from macro import agent as agent_mod, dashboard, data, server, signal
from macro.agent import MacroAgent
from macro.forecast import cpi_scenarios, forecast
from macro.toolkit import core, empirical, structural

logging.disable(logging.CRITICAL)
NO_AI = NS(enabled=False, ask_json=lambda *a, **k: None)
NOW = datetime(2026, 3, 4, tzinfo=timezone.utc)


def close(a, b, tol):
    assert abs(a - b) <= tol, (a, b)


def daily(values, end="2026-03-03"):
    return pd.Series(np.asarray(values, float), index=pd.bdate_range(end=end, periods=len(values)))


def inputs(n=1500, seed=3):
    rng = np.random.default_rng(seed)
    walk = lambda s, lvl: daily(lvl + np.cumsum(rng.normal(0, s, n)))
    return {"us_2y": walk(.05, 4), "ea_2y": walk(.05, 2), "us_policy": walk(.02, 4), "ea_policy": walk(.02, 2),
            "vix": daily(18 + 4 * np.sin(np.arange(n) / 40))}


def with_series(values: dict, fn, errors=None):
    """Run fn with data.load_many returning these series."""
    def load_many(keys, refresh=False):
        return ({k: data.Series(data.SPECS[k], values[k], "http://test", "2026-03-04T00:00:00+00:00") for k in keys if k in values},
                {k: "down" for k in keys if k not in values} | (errors or {}))
    real, data.load_many = data.load_many, load_many
    try:
        return fn()
    finally:
        data.load_many = real


# ---------------------------------------------------------------- formulas: check values from the reference, Appendix E
def test_reference_check_values():
    close(1.12 / 1.09 - 1, 0.0275, 5e-5)
    close(core.debt_path(.70, .03, .04, .005, years=1)[-1], .688, 5e-4)
    close(core.stabilizing_primary_balance(.70, .03, .04), -.0067, 5e-5)
    k = (0.2 / 0.09) ** (1 / (1 - 1 / 3))
    close(k, 3.31, .005); close(k ** (1 / 3), 1.49, .005)
    close((1 - .75) * (1 - .99 * .75) / .75 * 2, .172, 5e-4)


def test_debt_with_foreign_currency_matches_worked_example():
    for dep, debt, pb in ((.08, .739, -.001), (.25, .780, .040)):
        d, s = empirical.debt_next(.75, .35, .12, .04, dep, .03, .09, .01)
        close(d, debt, 5e-4); close(s, pb, 5e-4)


def test_two_new_keynesian_solvers_agree():
    a = core.nk_monetary_shock()
    b = structural.impulse(*structural.solve_re(*structural.nk_system()), 0.0025)
    assert np.allclose(a["x"], b[:, 0], atol=1e-8) and np.allclose(a["pi"], b[:, 1], atol=1e-8)


# ---------------------------------------------------------------- data
def test_parsers():
    s = data.parse_csv("observation_date,DFF\n2026-01-01,4.1\n2026-01-02,.\n2026-01-03,4.2\n")
    assert list(s) == [4.1, 4.2]
    e = data.parse_csv("KEY,FREQ,TIME_PERIOD,OBS_VALUE\nx,B,2026-01-02,2.0\n", "TIME_PERIOD", "OBS_VALUE")
    assert e.iloc[0] == 2.0
    b = data.parse_bis("FREQ,REF_AREA,TIME_PERIOD,OBS_VALUE\nM,US,2026-01,4.1\nM,XM,2026-01,2\nM,US,2026-02,\n")
    assert b["US"].iloc[-1] == 4.1 and b["XM"].iloc[-1] == 2
    w = data.parse_worldbank(json.dumps([{}, [{"countryiso3code": "PAK", "date": "2023", "value": 5.0},
                                              {"countryiso3code": "PAK", "date": "2024", "value": None}]]))
    assert w == {"PAK": (2023, 5.0)}


def test_web_page_instead_of_data_is_an_error():
    for bad in ("<html>blocked</html>", "a,b\n2026-01-01,x\n"):
        try:
            data.parse_csv(bad)
            assert False, bad
        except data.DataError:
            pass


def test_yoy_survives_a_missing_month():
    idx = pd.date_range("2024-01-01", periods=26, freq="MS").delete(9)     # October 2024 missing
    y = data.yoy(pd.Series(100 * 1.02 ** ((idx.year - 2024) + (idx.month - 1) / 12), index=idx))
    assert np.allclose(y, 2.0) and pd.Timestamp("2025-10-01") not in y.index


def test_failed_download_uses_marked_copy_and_never_overwrites_it():
    real = data.CACHE, data._download
    with tempfile.TemporaryDirectory() as tmp:
        data.CACHE = Path(tmp)
        data._failed.clear()
        try:
            data._download = lambda url: "d,v\n2026-01-01,4\n"
            assert data.fetch("http://t", "x", data.parse_csv)[2] == ""
            data._download = lambda url: "<html>error</html>"
            out, _, err = data.fetch("http://t", "x", data.parse_csv, refresh=True)
            assert out.iloc[-1] == 4 and "saved copy" in err
            try:
                data.fetch("http://other", "y", data.parse_csv)
                assert False, "no data must be an error"
            except data.DataError:
                pass
        finally:
            data.CACHE, data._download = real
            data._failed.clear()


def test_damaged_saved_copy_is_downloaded_again():
    real = data.CACHE, data._download
    with tempfile.TemporaryDirectory() as tmp:
        data.CACHE = Path(tmp)
        data._failed.clear()
        good = "d,v\n2026-01-01,4\n"
        try:
            for name, junk in (("x.txt", ""), ("x.json", '{"url": "http'), ("x.json", "[]")):
                data._download = lambda url: good
                data.fetch("http://t", "x", data.parse_csv, refresh=True)
                (data.CACHE / name).write_text(junk)
                assert data.fetch("http://t", "x", data.parse_csv)[0].iloc[-1] == 4
                assert data.fetch("http://t", "x", data.parse_csv)[2] == ""
                (data.CACHE / name).write_text(junk)             # damaged and offline: a clear error, not a crash
                data._download = lambda url: "<html>error</html>"
                try:
                    data.fetch("http://t", "x", data.parse_csv)
                    assert False, "must be an error"
                except data.DataError:
                    pass
        finally:
            data.CACHE, data._download = real
            data._failed.clear()


# ---------------------------------------------------------------- signal
def test_signal_direction():
    n = 300
    flat = {"us_2y": daily([4.0] * n), "ea_2y": daily([2.0] * n), "us_policy": daily([4.0] * n), "ea_policy": daily([2.0] * n),
            "vix": daily([15.0] * n)}
    last = lambda s: signal.combine(signal.components(s)).dropna().iloc[-1]
    close(last(flat), 0, 1e-9)
    step = lambda a, b: daily([a] * (n - 20) + [b] * 20)
    assert last({**flat, "ea_2y": step(2.0, 2.4)}) > 0.3             # euro yields up -> EUR
    assert last({**flat, "us_policy": step(4.0, 4.25)}) < -0.1       # Fed hike -> USD
    assert last({**flat, "vix": step(15.0, 40.0)}) < -0.1            # fear -> USD


def test_signal_never_uses_the_future():
    s = inputs()
    cut = s["vix"].index[1000]
    changed = {k: v.where(v.index <= cut, v * 3) for k, v in s.items()}
    a, b = (signal.combine(signal.components(x)).loc[:cut].dropna() for x in (s, changed))
    assert len(a) > 800 and a.equals(b)


def test_backtest_finds_a_planted_signal_and_rejects_noise():
    s = inputs(3000)
    x = signal.combine(signal.components(s)).shift(2)
    rng = np.random.default_rng(1)
    noise = pd.Series(rng.normal(0, .004, len(x)), index=x.index)
    planted = np.exp((noise + 0.004 * x.shift(1).fillna(0)).cumsum())
    good = signal.backtest(s, planted, horizons=(5,))[0]
    assert good["beats_random_walk"] and good["t_stat"] > 3, good
    bad = signal.backtest(s, np.exp(noise.cumsum()), horizons=(5,))[0]
    assert not bad["beats_random_walk"], bad


# ---------------------------------------------------------------- agent -> trading team
def test_view_with_good_data():
    v = with_series(inputs(), lambda: MacroAgent({})._view(NOW))
    assert v["details"]["available"] and -1 <= v["bias"] <= 1 and 0 < v["confidence"] <= signal.MAX_CONFIDENCE
    assert all(f["period"] and f["source"] for f in v["details"]["facts"].values())


def test_missing_or_old_data_has_no_effect():
    s = inputs()
    del s["vix"]
    v = with_series(s, lambda: MacroAgent({})._view(NOW))
    assert v["bias"] == v["confidence"] == 0 and "vix" in v["summary"]
    v = with_series(inputs(), lambda: MacroAgent({})._view(datetime(2026, 6, 1, tzinfo=timezone.utc)))
    assert v["bias"] == v["confidence"] == 0 and "out of date" in v["summary"]


def test_crash_in_macro_never_stops_the_cycle():
    real, data.load_many = data.load_many, lambda *a: 1 / 0
    try:
        v = MacroAgent({}).run()
    finally:
        data.load_many = real
    assert v["confidence"] == 0 and "UNAVAILABLE" in v["summary"]


def team(bias, macro=None, ai=NO_AI):
    r = {k: {"bias": bias, "confidence": .8, "summary": ""} for k in ("technical", "quant", "news")}
    if macro:
        r["macro"] = {"bias": macro[0], "confidence": macro[1], "summary": ""}
    return Orchestrator({}, ai).decide(r)


def test_macro_can_only_brake():
    rank = {"sell": -1, "hold": 0, "buy": 1}
    for bias in np.linspace(-1, 1, 21):
        base = team(bias)
        for mb in np.linspace(-1, 1, 21):
            for mc in (0, .3, .6):
                d = team(bias, (mb, mc))
                assert rank[d["action"]] in (0, rank[base["action"]]), (bias, mb, mc)    # never created, never flipped
                assert d["confidence"] <= base["confidence"]                             # never strengthened
                assert d["score"] == base["score"]


def test_macro_brake_levels():
    base = team(.8)
    assert base["action"] == "buy"
    assert team(.8, (-.9, .6))["action"] == "hold"
    mild = team(.8, (-.3, .6))
    assert mild["action"] == "buy" and mild["confidence"] < base["confidence"] and "macro" in mild["reason"]
    assert team(.8, (.9, .6)) == base and team(.8, (-1, 0)) == base


def test_ai_cannot_undo_a_macro_hold():
    ai = NS(ask_json=lambda *a, **k: {"action": "buy", "confidence": 1, "reason": ""})
    assert team(.8, (-1, .6), ai)["action"] == "hold"


def test_macro_code_cannot_trade():
    src = "".join(p.read_text(encoding="utf-8") for p in (ROOT / "macro").rglob("*.py")) + (ROOT / "macro_cli.py").read_text(encoding="utf-8")
    assert not any(w in src for w in ("order_send", "agents.execution", "agents.market_data", "MetaTrader5"))


# ---------------------------------------------------------------- research questions
def test_routing_points_at_real_sections():
    book = agent_mod.sections()
    assert len([k for k in book if k.isdigit()]) == 24
    for _, secs in agent_mod.ROUTES:
        assert set(secs) <= set(book), secs
    assert agent_mod.route("Outlook for Pakistan")[2] == "13"
    assert "8" in agent_mod.route("What will the ECB do?") and "10" in agent_mod.route("Causes of the 2008 financial crisis")
    assert agent_mod.route("hello") == ["1", "18", "2"]
    assert agent_mod.countries_in("How does the Fed affect Pakistan?") == ["US", "PK"]
    assert agent_mod.countries_in("Tell us about it") == []


def test_invented_figures_are_flagged():
    ctx = '{"value": 3.6251, "period": "2026-01"} {"value": -0.4}'
    assert agent_mod.unsupported_figures("In 2026 the rate was 3.63% (3.6%), change -0.4 points.", ctx) == []
    assert agent_mod.unsupported_figures("Inflation is 7.9% and growth 12 percent.", ctx) == ["7.9%", "12 percent"]


def test_ask_sends_rules_data_and_sections():
    seen = {}

    def ask_text(system, user, max_tokens):
        seen.update(system=system, user=user)
        return "The rate is 9.99%."
    real, data.country_table = data.country_table, lambda c, refresh=False: ([], {})
    try:
        r = with_series(inputs(), lambda: MacroAgent({}, NS(enabled=True, ask_text=ask_text)).ask("Pakistan outlook"))
        off = with_series(inputs(), lambda: MacroAgent({}, NO_AI).ask("Pakistan outlook"))
    finally:
        data.country_table = real
    assert "Never invent data" in seen["system"] and "PAKISTAN MACROECONOMIC" in seen["system"] and "not_available" in seen["user"]
    assert r["unsupported_figures"] == ["9.99%"]
    assert off["answer"] is None and "AI is off" in off["error"] and off["data"]["series"]


# ---------------------------------------------------------------- forecasts
def test_forecast_uses_ar_only_when_it_wins():
    rng = np.random.default_rng(5)
    ar = np.zeros(300)
    for t in range(1, 300):
        ar[t] = .5 * ar[t - 1] + rng.normal()
    idx = pd.date_range("2000-01-01", periods=300, freq="MS")
    assert forecast(pd.Series(ar, idx), (1,))[0]["model"].startswith("AR")
    walk = pd.Series(np.cumsum(rng.normal(size=300)), idx)
    f = forecast(walk, (1,))[0]
    assert "random walk" in f["model"] and f["point"] == round(walk.iloc[-1], 2) and f["low80"] < f["point"] < f["high80"]


def test_cpi_scenarios_arithmetic():
    idx = pd.date_range("2023-01-01", periods=36, freq="MS")
    s = cpi_scenarios(pd.Series(100.0, idx), monthly=(0.0, 0.2))
    close(s["0.0%"].iloc[-1], 0, 1e-9); close(s["0.2%"].iloc[-1], (1.002 ** 12 - 1) * 100, 1e-9)


# ---------------------------------------------------------------- dashboard + OpenBB backend
def sample_payload():
    s = inputs()
    m = pd.date_range("2014-01-01", "2026-01-01", freq="MS")
    s |= {k: pd.Series(100 * 1.0025 ** np.arange(len(m)), m) for k in ("us_cpi", "ea_hicp", "us_core_cpi")}
    rows = [{"country": "PK", "key": "growth", "indicator": "g", "value": 3.0, "unit": "%", "period": "2024", "source": "</script><b>x"}]
    real, data.country_table = data.country_table, lambda c, refresh=False: (rows, {"debt": "down"})
    try:
        return with_series(s, lambda: dashboard.payload({}))
    finally:
        data.country_table = real


def test_dashboard_is_complete_and_escapes_source_text():
    p = sample_payload()
    assert [c["id"] for c in p["charts"]] == ["policy", "y2", "cpi", "scen"]
    html = dashboard.render(p)
    assert html.count("</script>") == 1 and "/*DATA*/" not in html
    json.loads(html.split("const D=")[1].split(",$=i=>")[0])


def test_server_endpoints():
    p = sample_payload()
    srv = server.make_server({}, 0, payload=lambda cfg: p)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"

    def get(path, origin=None):
        with urllib.request.urlopen(urllib.request.Request(base + path, headers={"Origin": origin} if origin else {})) as r:
            return r.read().decode(), r.headers
    try:
        w = json.loads(get("/widgets.json")[0])
        for x in w.values():
            json.loads(get("/" + x["endpoint"])[0])
        used = {i["i"] for i in json.loads(get("/apps.json")[0])[0]["tabs"]["overview"]["layout"]}
        assert used == set(w) and "Macro desk" in get("/")[0]
        assert get("/facts", "https://pro.openbb.co")[1]["Access-Control-Allow-Origin"] == "https://pro.openbb.co"
        assert get("/facts", "https://evil.example")[1]["Access-Control-Allow-Origin"] is None
        try:
            get("/../config.yaml")
            assert False
        except urllib.error.HTTPError as e:
            assert e.code == 404
    finally:
        srv.shutdown()


if __name__ == "__main__":
    fails = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn(); print(f"PASS {name}")
            except Exception as e:
                fails += 1; print(f"FAIL {name}: {type(e).__name__}: {e}")
    print(f"\n{'ALL PASSED' if not fails else str(fails) + ' FAILED'}")
    sys.exit(1 if fails else 0)
