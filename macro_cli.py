"""Agent 4 - Macroeconomics research agent (read-only).

  python macro_cli.py brief                       EUR/USD macro view + key figures with sources
  python macro_cli.py country PK                  one country
  python macro_cli.py compare PK IN BD LK ID      countries side by side
  python macro_cli.py forecast us_cpi             forecast, only better than "no change" if it proved it
  python macro_cli.py backtest                    does the EUR/USD macro signal predict anything?
  python macro_cli.py debt 75 --fx-share 0.35 --i-dom 12 --i-for 4 --dep 25 --g 3 --infl 9 --pb 1
  python macro_cli.py shock --size 1.0            effect of a rate shock in a small New Keynesian model
  python macro_cli.py ask "How would a Fed cut affect Pakistan?"      needs llm.provider in config.yaml
  python macro_cli.py dashboard                   writes reports/macro_dashboard.html
  python macro_cli.py serve                       live dashboard + OpenBB Workspace backend on this computer
Add --refresh to brief to download again (data is otherwise reused for 12 hours).
"""
import argparse
import logging
import sys
from pathlib import Path

import yaml
from dotenv import load_dotenv

from macro import data
from macro.agent import MacroAgent

ROOT = Path(__file__).parent


def table(rows: list[dict], cols: list[str]) -> str:
    text = [[("-" if r.get(c) is None else str(r[c])) for c in cols] for r in rows]
    w = [max([len(c)] + [len(t[i]) for t in text]) for i, c in enumerate(cols)]
    line = lambda cells: "  ".join(x.ljust(n) for x, n in zip(cells, w)).rstrip()
    return "\n".join([line(cols), line(["-" * n for n in w])] + [line(t) for t in text])


def errors(e: dict):
    for k, v in e.items():
        print(f"  not available: {k} ({v})")


def countries(codes):
    rows, err = data.country_table(codes)
    if len(codes) == 1:
        print(f"{data.COUNTRIES[codes[0]][2]}\n" + table(rows, ["indicator", "value", "unit", "period", "source"]))
    else:
        out = {}
        for r in rows:
            out.setdefault(r["key"], {"indicator": f"{r['indicator']} ({r['unit']})"})[r["country"]] = f"{r['value']} [{r['period']}]"
        print(table(list(out.values()), ["indicator"] + codes))
        print("\nSources: World Bank, IMF WEO (debt, may be an estimate), BIS (policy rate). Periods in brackets can differ.")
    errors(err)


def main():
    ap = argparse.ArgumentParser(description="Agent 4: Macroeconomics", formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    code = lambda s: s.upper()
    sub.add_parser("brief").add_argument("--refresh", action="store_true")
    sub.add_parser("country").add_argument("code", type=code, choices=list(data.COUNTRIES))
    sub.add_parser("compare").add_argument("codes", type=code, nargs="+", choices=list(data.COUNTRIES))
    sub.add_parser("forecast").add_argument("series", choices=[k for k in data.SPECS])
    sub.add_parser("backtest")
    d = sub.add_parser("debt", help="debt-to-GDP next year; percentages")
    d.add_argument("debt", type=float)
    for n, v in (("--fx-share", 0), ("--i-dom", 0), ("--i-for", 0), ("--dep", 0), ("--g", 0), ("--infl", 0), ("--pb", 0), ("--sfa", 0)):
        d.add_argument(n, type=float, default=v)
    sub.add_parser("shock").add_argument("--size", type=float, default=1.0, help="annual percentage points")
    sub.add_parser("ask").add_argument("question", nargs="+")
    sub.add_parser("dashboard")
    sub.add_parser("serve").add_argument("--port", type=int, default=6910)
    a = ap.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")     # AI answers can contain any character
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    load_dotenv(ROOT / ".env")
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))

    if a.cmd == "brief":
        agent = MacroAgent(cfg)
        snap = agent.snapshot(a.refresh)
        v = agent.run()
        print(f"{v['summary']}\nbias {v['bias']:+.2f}, confidence {v['confidence']:.2f}\n")
        print(table([{**f, "stale": "OUT OF DATE" if f["stale"] else ""} for f in snap["facts"].values()],
                    ["name", "value", "unit", "period", "source", "stale"]))
        errors(snap["errors"])
    elif a.cmd in ("country", "compare"):
        countries([a.code] if a.cmd == "country" else a.codes)
    elif a.cmd == "forecast":
        from macro.forecast import forecast
        s = data.load(a.series)
        y, unit = s.shown, "observations"
        if len(y) > 2000:
            y, unit = y.resample("ME").last().dropna(), "months (month-end values)"
        print(f"{s.spec.name}, {s.spec.unit}. Last: {y.iloc[-1]:.2f} ({y.index[-1].date()}). Horizons in {unit}.\n")
        print(table(forecast(y), ["horizon", "point", "low80", "high80", "model", "rmse_ar", "rmse_random_walk", "dm_p_value", "tests"]))
        print("\nMODEL FORECAST, not a certainty. 80% range from past errors. Tested on revised data, which flatters past accuracy.")
    elif a.cmd == "backtest":
        from macro import signal
        got, err = data.load_many(signal.INPUTS + ("eurusd",))
        if err:
            errors(err)
            sys.exit(1)
        rows = signal.backtest({k: got[k].values for k in signal.INPUTS}, got["eurusd"].values)
        print(table(rows, list(rows[0])))
        print("\nrmse_vs_random_walk below 1 = better than assuming no change. |t_stat| above 2 = unlikely to be luck.")
    elif a.cmd == "debt":
        from macro.toolkit.empirical import debt_next
        p = {k: getattr(a, k) / 100 for k in ("debt", "i_dom", "i_for", "dep", "g", "infl", "pb", "sfa")}
        new, stab = debt_next(p["debt"], a.fx_share, p["i_dom"], p["i_for"], p["dep"], p["g"], p["infl"], p["pb"], p["sfa"])
        print(f"MODEL-GENERATED SCENARIO\nDebt next year: {new:.1%} of GDP (now {p['debt']:.1%})\n"
              f"Primary balance that keeps debt stable: {stab + p['sfa']:.1%} of GDP\n"
              "Assumes growth and inflation do not react to the currency or interest rates.")
    elif a.cmd == "shock":
        from macro.toolkit.core import nk_monetary_shock
        r = nk_monetary_shock(shock=a.size / 400)
        print(f"MODEL-GENERATED SCENARIO: {a.size:+.2f} point policy shock (annual), textbook parameters, not estimated for any country\n")
        print(table([{"quarter": q, "output gap %": f"{r['x'][q] * 100:+.2f}", "inflation, annual pp": f"{r['pi'][q] * 400:+.2f}",
                      "policy rate, annual pp": f"{r['i'][q] * 400:+.2f}"} for q in range(8)],
                    ["quarter", "output gap %", "inflation, annual pp", "policy rate, annual pp"]))
    elif a.cmd == "ask":
        from agents.llm import LLM
        r = MacroAgent(cfg, LLM(cfg)).ask(" ".join(a.question))
        print(f"[reference sections: {', '.join(r['sections'])}]\n")
        if r["answer"]:
            print(r["answer"])
            if r["unsupported_figures"]:
                print("\nCHECK THESE: figures not found in the retrieved data (the model's own arithmetic, or its memory): "
                      + ", ".join(r["unsupported_figures"]))
        else:
            print(r["error"] + "\n")
            print(table(r["data"]["series"] + [{**c, "name": f"{c['country']} {c['indicator']}"} for c in r["data"]["countries"]],
                        ["name", "value", "unit", "period", "source"]))
        errors(r["data"]["not_available"])
    elif a.cmd == "dashboard":
        from macro.dashboard import payload, render
        out = ROOT / "reports" / "macro_dashboard.html"
        out.parent.mkdir(exist_ok=True)
        p = payload(cfg)
        out.write_text(render(p), encoding="utf-8")
        errors(p["errors"])
        print(f"Saved {out}")
    elif a.cmd == "serve":
        from macro.server import make_server
        srv = make_server(cfg, a.port)
        print(f"Dashboard and OpenBB backend: http://127.0.0.1:{a.port}   (Ctrl+C to stop)")
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            print("\nStopped.")


if __name__ == "__main__":
    main()
