"""Self-contained HTML dashboard (no internet needed to open it) and the data behind it."""
from __future__ import annotations

import json
from pathlib import Path

from . import data
from .agent import MacroAgent
from .forecast import cpi_scenarios

ROOT = Path(__file__).resolve().parents[1]
TILES = ["us_policy", "ea_policy", "us_2y", "ea_2y", "us_cpi", "ea_hicp", "us_unemployment", "vix"]
DEFAULT_COUNTRIES = ["US", "XM", "GB", "JP", "CH", "CN", "IN", "PK", "BD", "LK", "ID", "TR"]


def _pts(s, start: str, freq: str | None = None) -> list:
    s = s.dropna().loc[start:]
    if freq:
        s = s.resample(freq).last().dropna()
    return [[str(d.date()), round(float(v), 3)] for d, v in s.items()]


def last_decision(path: Path = ROOT / "logs" / "decisions.jsonl") -> dict | None:
    if not path.exists():
        return None
    lines = path.read_text(encoding="utf-8").strip().splitlines()
    return json.loads(lines[-1]) if lines else None


def payload(cfg: dict, countries=None) -> dict:
    agent = MacroAgent(cfg)
    snap, view = agent.snapshot(), agent.run()
    s = snap["series"]
    charts = []

    def chart(cid, title, note, unit, lines, ref=None):
        if lines:
            charts.append({"id": cid, "title": title, "note": note, "unit": unit, "series": lines, "ref": ref})

    def pair(us, ea, start, freq=None):
        return [{"name": n, "color": c, "points": _pts(s[k].shown, start, freq)}
                for k, n, c in ((us, "United States", "--s1"), (ea, "Euro area", "--s2")) if k in s]

    chart("policy", "Central bank policy rates", "Fed funds effective rate and ECB deposit rate, month end. FRED",
          "%", pair("us_policy", "ea_policy", "2005", "ME"))
    chart("y2", "2-year government yields", "The gap between these lines drives half of the EUR/USD signal. Weekly. FRED, ECB",
          "%", pair("us_2y", "ea_2y", "2019", "W"))
    chart("cpi", "Consumer price inflation", "All items, change on a year earlier. FRED, ECB", "%",
          pair("us_cpi", "ea_hicp", "2015"), {"value": 2, "label": "2% target"})
    if "us_cpi" in s:
        sc = cpi_scenarios(s["us_cpi"].values, monthly=(0.0, 0.1, 0.2, 0.3, 0.4))
        hist = s["us_cpi"].shown
        start = str((hist.index[-1] - data.pd.DateOffset(years=2)).date())
        lines = [{"name": "Actual", "color": "--ink2", "points": _pts(hist, start)}]
        lines += [{"name": f"+{n} a month", "color": f"--r{i}", "points": _pts(p, "1900")}
                  for i, (n, p) in enumerate(sc.items(), 1)]
        chart("scen", "Where US inflation goes if prices rise at a fixed monthly pace",
              "Arithmetic scenarios, not a forecast. Change on a year earlier. FRED, own calculation", "%", lines,
              {"value": 2, "label": "2% target"})
    codes = countries or DEFAULT_COUNTRIES
    rows, errors = data.country_table(codes)
    return {"time": snap["time"], "view": view, "tiles": [dict(snap["facts"][k], key=k) for k in TILES if k in snap["facts"]],
            "charts": charts, "countries": rows, "country_names": {c: data.COUNTRIES[c][2] for c in codes},
            "columns": [["policy_rate", "Policy rate", "%"]] + [[k, v[0], v[2]] for k, v in data.INDICATORS.items()]
            + [["debt", "Government debt", "% of GDP"]],
            "errors": {**snap["errors"], **errors}, "decision": last_decision()}


def render(p: dict) -> str:
    # "<" escaped so text from a data source can never close the script tag
    blob = json.dumps(p, default=str).replace("<", "\\u003c")
    return (Path(__file__).parent / "dashboard.html").read_text(encoding="utf-8").replace("/*DATA*/null", blob)
