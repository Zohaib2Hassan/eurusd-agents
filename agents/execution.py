"""Execution agent: the ONLY part that can send orders to MT5.

Safety gates, in order:
 1. mock data      -> never trades
 2. mode dry_run   -> logs only (default)
 3. mode demo      -> only if the MT5 account is DEMO
 4. mode live      -> only if allow_live: true AND account is REAL
 5. require_approval -> you type 'y' in the console
 6. after 'y'      -> account and risk are checked again; blocked if anything changed for the worse
"""
from __future__ import annotations

import logging
import time

from .market_data import mt5

log = logging.getLogger("execution")


class Executor:
    name = "execution"

    def __init__(self, cfg, market):
        self.cfg, self.market = cfg, market

    def _account_block(self) -> str | None:
        """Why this account may not trade in the configured mode, or None if it may."""
        mode, acct = self.cfg.get("mode", "dry_run"), self.market.account_type()
        if mode == "demo" and acct != "DEMO":
            return f"mode demo but account is {acct}"
        if mode == "live" and not (self.cfg.get("allow_live") and acct == "REAL"):
            return "live mode needs allow_live: true and a REAL account"
        if mode not in ("demo", "live"):
            return f"unknown mode {mode}"
        return None

    def execute(self, order: dict, interactive: bool = True, recheck=None) -> dict:
        """recheck: callable that runs the risk review again; required when approval is on."""
        if self.market.mock:
            return {"status": "skipped", "why": "mock data - orders disabled"}
        if self.cfg.get("mode", "dry_run") == "dry_run":
            return {"status": "dry_run", "why": "mode is dry_run (would have sent order)", "order": order}
        why = self._account_block()
        if why:
            return {"status": "blocked", "why": why}

        if self.cfg.get("require_approval", True):
            if not interactive:
                return {"status": "blocked", "why": "approval required but running non-interactively"}
            asked = time.monotonic()
            ans = input(f"\n>>> APPROVE {order['side'].upper()} {order['volume']} {self.market.symbol} "
                        f"SL {order['sl']} TP {order['tp']} (risk {order['risk_money']})? [y/N]: ").strip().lower()
            if ans != "y":
                return {"status": "rejected_by_user"}
            order, why = self._after_approval(order, time.monotonic() - asked, recheck)
            if why:
                return {"status": "blocked", "why": why}
        return self._send(order)

    def _after_approval(self, approved: dict, waited: float, recheck) -> tuple[dict | None, str | None]:
        """The market moved on while the prompt was open: check everything again. Returns (order, why_blocked)."""
        r = self.cfg.get("risk", {})
        limit = r.get("approval_timeout_seconds", 300)
        if waited > limit:
            return None, f"approval expired after {waited:.0f}s (limit {limit}s) - run a new analysis"
        why = self._account_block()
        if why:
            return None, why
        if recheck is None:
            return None, "no risk re-check available after approval"
        review = recheck()
        if not review["approved"]:
            return None, "re-check after approval: " + "; ".join(review["vetoes"])
        fresh = review["order"]
        drift = abs(fresh["price"] - approved["price"]) / self.market.symbol_info()["point"]
        max_drift = r.get("max_approval_drift_points", 20)
        if fresh["side"] != approved["side"] or drift > max_drift + 1e-6:
            return None, f"price moved {drift:.0f} pts during approval (limit {max_drift})"
        # fresh SL/TP keep the approved stop distance; never trade more than was approved
        return {**fresh, "volume": min(fresh["volume"], approved["volume"])}, None

    def _send(self, o: dict) -> dict:
        sym = self.market.symbol
        tick = mt5.symbol_info_tick(sym)
        is_buy = o["side"] == "buy"
        req = {"action": mt5.TRADE_ACTION_DEAL, "symbol": sym, "volume": float(o["volume"]),
               "type": mt5.ORDER_TYPE_BUY if is_buy else mt5.ORDER_TYPE_SELL,
               "price": tick.ask if is_buy else tick.bid, "sl": float(o["sl"]), "tp": float(o["tp"]),
               "deviation": 10, "magic": int(self.cfg["mt5"].get("magic", 260411)),
               "comment": "eurusd-agents", "type_time": mt5.ORDER_TIME_GTC}
        last = None
        for filling in (mt5.ORDER_FILLING_IOC, mt5.ORDER_FILLING_FOK, mt5.ORDER_FILLING_RETURN):
            req["type_filling"] = filling
            res = mt5.order_send(req)
            last = res
            if res is not None and res.retcode == mt5.TRADE_RETCODE_DONE:
                log.info("ORDER FILLED ticket=%s price=%s", res.order, res.price)
                return {"status": "filled", "ticket": res.order, "price": res.price, "volume": res.volume}
            if res is not None and res.retcode == mt5.TRADE_RETCODE_DONE_PARTIAL:
                log.warning("ORDER PARTLY FILLED ticket=%s %s of %s lots", res.order, res.volume, o["volume"])
                return {"status": "partially_filled", "ticket": res.order, "price": res.price,
                        "volume": res.volume, "requested_volume": o["volume"]}
            # retry only when the broker refused the filling mode; anything else could open a second position
            if res is None or res.retcode != mt5.TRADE_RETCODE_INVALID_FILL:
                break
        return {"status": "failed", "retcode": getattr(last, "retcode", None),
                "comment": getattr(last, "comment", str(mt5.last_error()))}
