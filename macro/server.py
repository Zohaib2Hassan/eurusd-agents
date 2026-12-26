"""Local, read-only web server: the dashboard, and a custom backend for OpenBB Workspace.

Listens on this computer only. In OpenBB Workspace add a data connector with the address it prints.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from . import dashboard

log = logging.getLogger("macro")
ORIGINS = {"https://pro.openbb.co", "https://pro.openbb.dev"}
REUSE_SECONDS = 300


def _widget(name, description, kind, w, h, endpoint):
    return {"name": name, "description": description, "category": "Macro desk", "type": kind, "endpoint": endpoint,
            "gridData": {"w": w, "h": h}, "source": ["FRED", "ECB", "BIS", "World Bank", "IMF"]}


WIDGETS = {
    "macro_view": _widget("EUR/USD macro view", "What the macro agent tells the trading team", "markdown", 14, 9, "view"),
    "macro_facts": _widget("Key macro figures", "Latest value with period and source", "table", 26, 9, "facts"),
    "macro_policy": _widget("Central bank policy rates", "Fed and ECB", "chart", 20, 12, "chart/policy"),
    "macro_y2": _widget("2-year government yields", "US and euro area", "chart", 20, 12, "chart/y2"),
    "macro_cpi": _widget("Consumer price inflation", "US and euro area, % y/y", "chart", 20, 12, "chart/cpi"),
    "macro_scen": _widget("US inflation scenarios", "Arithmetic, not a forecast", "chart", 20, 12, "chart/scen"),
    "macro_countries": _widget("Country comparison", "World Bank, IMF and BIS", "table", 40, 14, "countries"),
    "macro_team": _widget("Trading team", "Last decision of the EUR/USD agents", "table", 40, 9, "team"),
}


def apps() -> list[dict]:
    layout, x, y, row = [], 0, 0, 0
    for wid, w in WIDGETS.items():
        g = w["gridData"]
        if x + g["w"] > 40:
            x, y, row = 0, y + row, 0
        layout.append({"i": wid, "x": x, "y": y, "w": g["w"], "h": g["h"]})
        x, row = x + g["w"], max(row, g["h"])
    return [{"name": "Macro desk", "description": "Macro agent and EUR/USD trading team", "img": "", "allowCustomization": True,
             "tabs": {"overview": {"id": "overview", "name": "Overview", "layout": layout}}, "groups": []}]


def plotly(c: dict) -> dict:
    light = {"--s1": "#338ced", "--s2": "#e76624", "--ink2": "#8a8a8a", "--r1": "#9dc8f7", "--r2": "#6aabf1", "--r3": "#338ced",
             "--r4": "#2370cd", "--r5": "#1757ac"}
    return {"data": [{"type": "scatter", "mode": "lines", "name": s["name"], "x": [p[0] for p in s["points"]],
                      "y": [p[1] for p in s["points"]], "line": {"width": 2, "color": light[s["color"]]}} for s in c["series"]],
            "layout": {"yaxis": {"ticksuffix": "%"}, "hovermode": "x unified", "legend": {"orientation": "h"},
                       "margin": {"l": 45, "r": 15, "t": 15, "b": 35}, "paper_bgcolor": "rgba(0,0,0,0)",
                       "plot_bgcolor": "rgba(0,0,0,0)", "font": {"color": "#8a8a8a"}}}


def respond(path: str, p) -> object:
    """JSON for one endpoint; p() returns the dashboard payload. Raises KeyError for an unknown path."""
    if path == "/widgets.json":
        return WIDGETS
    if path == "/apps.json":
        return apps()
    if path == "/view":
        v = p()["view"]
        return f"**{v['summary']}**\n\nBias {v['bias']:+.2f}, confidence {v['confidence']:.2f}. " \
               "Used only as a brake: it can weaken or stop a trade, never start one."
    if path == "/facts":
        return [{k: t[k] for k in ("name", "value", "unit", "period", "source", "stale")} for t in p()["tiles"]]
    if path.startswith("/chart/"):
        return plotly({c["id"]: c for c in p()["charts"]}[path[7:]])
    if path == "/countries":
        d = p()
        return [{"country": n, **{title: next((r["value"] for r in d["countries"] if r["country"] == c and r["key"] == k), None)
                                  for k, title, _ in d["columns"]}} for c, n in d["country_names"].items()]
    if path == "/team":
        d = p()["decision"]
        return [] if not d else [{"agent": k, **r} for k, r in d["reports"].items()] + [
            {"agent": "DECISION: " + d["decision"]["action"].upper(), "bias": d["decision"]["score"],
             "confidence": d["decision"]["confidence"], "summary": d["decision"]["reason"]}]
    raise KeyError(path)


def make_server(cfg: dict, port: int = 6910, payload=dashboard.payload) -> ThreadingHTTPServer:
    lock, saved = threading.Lock(), {}

    def current():
        with lock:
            if not saved or time.monotonic() - saved["at"] > REUSE_SECONDS:
                saved.update(p=payload(cfg), at=time.monotonic())
            return saved["p"]

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, body: bytes, kind="application/json"):
            self.send_response(code)
            self.send_header("Content-Type", kind + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            if self.headers.get("Origin") in ORIGINS:
                self.send_header("Access-Control-Allow-Origin", self.headers["Origin"])
                self.send_header("Access-Control-Allow-Headers", "*")
                self.send_header("Access-Control-Allow-Private-Network", "true")
            self.end_headers()
            self.wfile.write(body)

        def do_OPTIONS(self):
            self._send(200, b"")

        def do_GET(self):
            path = urlsplit(self.path).path
            try:
                if path == "/":
                    return self._send(200, dashboard.render(current()).encode(), "text/html")
                self._send(200, json.dumps(respond(path, current), default=str).encode())
            except KeyError:
                self._send(404, b'{"detail": "not found"}')
            except Exception as e:
                log.exception("request failed")
                self._send(500, json.dumps({"detail": str(e)}).encode())

        def log_message(self, *a):
            pass

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)
