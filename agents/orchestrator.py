"""Orchestrator: the 'lead' agent. Combines the analysts' reports into BUY / SELL / HOLD.

The AI (if enabled) may only confirm the rule-based direction or downgrade to HOLD.
It can never flip the direction against the combined evidence.
The macro agent is a brake only: it can lower confidence or force HOLD, never create or strengthen a trade.
"""
from __future__ import annotations

import json

WEIGHTS = {"technical": 0.45, "quant": 0.25, "news": 0.30}
THRESHOLD = 0.2
MACRO_VETO = 0.30      # opposing macro strength (|bias| x confidence) that turns a trade into HOLD


class Orchestrator:
    name = "orchestrator"

    def __init__(self, cfg, llm):
        self.cfg, self.llm = cfg, llm

    def decide(self, reports: dict) -> dict:
        score = sum(WEIGHTS[k] * reports[k]["bias"] * max(reports[k]["confidence"], 0.1) for k in WEIGHTS if k in reports)
        norm = sum(WEIGHTS[k] * max(reports[k]["confidence"], 0.1) for k in WEIGHTS if k in reports) or 1
        score /= norm
        signs = [1 if reports[k]["bias"] > 0.05 else -1 if reports[k]["bias"] < -0.05 else 0 for k in WEIGHTS if k in reports]
        agreement = abs(sum(signs)) / len(signs) if signs else 0
        action = "buy" if score > THRESHOLD else "sell" if score < -THRESHOLD else "hold"
        conf = round(min(1.0, abs(score) * 0.7 + agreement * 0.4), 2)
        decision = {"action": action, "score": round(score, 3), "confidence": conf,
                    "reason": f"weighted score {score:+.2f}, agreement {agreement:.2f}", "source": "rules"}
        if "macro" in reports:
            self._macro_brake(decision, reports["macro"])
            action, conf = decision["action"], decision["confidence"]

        brief = {k: {"bias": v["bias"], "confidence": v["confidence"], "summary": v["summary"]} for k, v in reports.items()}
        ai = self.llm.ask_json(
            "You are the head trader of a desk that trades ONLY EUR/USD. You receive reports from a technical "
            "analyst, a quant (rule votes), a news analyst and sometimes a macroeconomist, whose slow-moving view may "
            "only argue against a trade. Decide buy, sell or hold. Prefer HOLD when evidence "
            "is mixed or a major event is near. Capital preservation first.",
            "Analyst reports:\n" + json.dumps(brief, indent=1) +
            f"\nRule-based combined score: {score:+.3f} (threshold +/-{THRESHOLD}).\n"
            'Return JSON: {"action": "buy|sell|hold", "confidence": number 0..1, "reason": "max 3 sentences"}')
        if ai:
            decision["ai"] = ai
            ai_action = str(ai.get("action")).strip().lower()
            if ai_action not in ("buy", "sell", "hold"):
                decision["action"] = "hold"
                decision["reason"] = f"AI gave an unclear action ({ai.get('action')!r}) -> HOLD"
                decision["source"] = "ai-unclear"
            elif ai_action in ("hold", action):
                decision["action"] = ai_action
                try:
                    decision["confidence"] = round(min(conf, float(ai.get("confidence", conf))) if ai_action != "hold" else conf, 2)
                except Exception:
                    pass
                decision["reason"] = str(ai.get("reason") or decision["reason"])
                decision["source"] = "ai+rules"
            else:
                decision["action"] = "hold"
                decision["reason"] = f"AI wanted {ai_action} but evidence score says {action}: conflict -> HOLD"
                decision["source"] = "conflict"
        return decision

    def _macro_brake(self, decision: dict, macro: dict) -> None:
        direction = {"buy": 1, "sell": -1}.get(decision["action"], 0)
        against = -direction * macro["bias"] * macro["confidence"]
        if against <= 0:
            return
        limit = self.cfg.get("macro", {}).get("veto_strength", MACRO_VETO)
        if against >= limit:
            decision["reason"] += f"; macro strongly disagrees ({against:.2f} >= {limit}) -> HOLD"
            decision["action"] = "hold"
        else:
            decision["reason"] += f"; macro disagrees, confidence cut by {against:.0%}"
            decision["confidence"] = round(decision["confidence"] * (1 - against), 2)
        decision["source"] = "rules+macro"
