"""Safety tests for the order path: news / AI / quant -> risk -> approval -> execution.

Uses a fake MT5 terminal, so it runs anywhere and can never reach a broker.
Rule under test: when a check cannot be done, the trade is refused.
"""
from __future__ import annotations

import builtins
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import agents.execution as execution
import agents.llm as llm
import agents.market_data as market_data
import agents.news_agent as news_agent
from agents.execution import Executor
from agents.news_agent import NewsAgent
from agents.orchestrator import Orchestrator
from agents.quant_agent import QuantAgent
from agents.risk_agent import RiskAgent

logging.disable(logging.CRITICAL)
UTC = timezone.utc
BUY = {"action": "buy", "confidence": 0.9}


class FakeMT5:
    ACCOUNT_TRADE_MODE_DEMO, ACCOUNT_TRADE_MODE_CONTEST, ACCOUNT_TRADE_MODE_REAL = 0, 1, 2
    TRADE_ACTION_DEAL, ORDER_TYPE_BUY, ORDER_TYPE_SELL, ORDER_TIME_GTC = 1, 0, 1, 0
    ORDER_FILLING_FOK, ORDER_FILLING_IOC, ORDER_FILLING_RETURN = 0, 1, 2
    TRADE_RETCODE_DONE, TRADE_RETCODE_DONE_PARTIAL, TRADE_RETCODE_INVALID_FILL = 10009, 10010, 10030

    def __init__(self):
        self.bid, self.spread, self.trade_mode = 1.08500, 0.00008, 0
        self.pos, self.deals, self.sent = (), (), []
        self.connected = True

    def symbol_info_tick(self, _):
        return NS(bid=self.bid, ask=self.bid + self.spread, time=0) if self.connected else None

    def symbol_info(self, _):
        return NS(point=1e-5, digits=5, trade_tick_value=1.0, trade_tick_size=1e-5, volume_min=0.01,
                  volume_max=100.0, volume_step=0.01, trade_stops_level=0) if self.connected else None

    def account_info(self):
        return NS(balance=10000.0, equity=10000.0, currency="USD", trade_mode=self.trade_mode,
                  server="fake", login=1) if self.connected else None

    def positions_get(self, symbol=None):      # MT5: () = none open, None = error
        return self.pos

    def history_deals_get(self, start, end):   # MT5 stamps and filters deals in broker SERVER time
        if self.deals is None:
            return None
        return tuple(d for d in self.deals if start.timestamp() <= d.time <= end.timestamp())

    def order_send(self, req):
        self.sent.append(dict(req))
        return NS(retcode=self.TRADE_RETCODE_DONE, order=1, price=req["price"], volume=req["volume"], comment="")

    def last_error(self):
        return (-10004, "no connection")


def setup(offset_hours=0):
    cfg = {"symbol": "EURUSD", "mode": "demo", "require_approval": True, "mt5": {},
           "risk": {"max_spread_points": 20, "max_daily_loss_pct": 2.0, "max_open_positions": 1},
           "news": {"calendar_url": "http://calendar.test", "rss_feeds": []}}
    fake = FakeMT5()
    market_data.mt5 = execution.mt5 = fake
    mk = market_data.Market(cfg)
    mk.connected, mk.server_offset = True, pd.Timedelta(hours=offset_hours)
    return cfg, fake, mk


def reports(**news):
    return {"technical": {"details": {"atr_entry": 0.001}},
            "news": {"details": {"calendar_ok": True, "blackout_windows": [], **news}}}


def deal(server_time: datetime, profit=-500.0, **kw):
    return NS(**{"symbol": "EURUSD", "profit": profit, "commission": 0.0, "swap": 0.0, "fee": 0.0,
                 "time": server_time.timestamp(), **kw})


def position(profit=0.0):
    return NS(ticket=1, type=0, volume=0.1, price_open=1.08, sl=0, tp=0, profit=profit, swap=0.0, magic=1)


def with_calendar(payload, fn):
    """Run fn() while the calendar feed returns payload (or raises it)."""
    def get(*a, **k):
        if isinstance(payload, Exception):
            raise payload
        return NS(raise_for_status=lambda: None, json=lambda: payload)
    real, news_agent.requests = news_agent.requests, NS(get=get)
    try:
        return fn()
    finally:
        news_agent.requests = real


def event(when, title="CPI", impact="High"):
    return {"date": when.isoformat(), "country": "USD", "title": title, "impact": impact}


def approve(cfg, mk, reps=None, during_prompt=lambda: None, answer="y"):
    """Review, then execute with a user who answers the prompt after during_prompt() happened."""
    reps = reps or reports()
    risk = RiskAgent(cfg, mk)
    first = risk.review(BUY, reps)
    assert first["approved"], first["vetoes"]

    def prompt(_):
        during_prompt()
        return answer
    real, builtins.input = builtins.input, prompt
    try:
        return first["order"], Executor(cfg, mk).execute(first["order"], True, lambda: risk.review(BUY, reps))
    finally:
        builtins.input = real


# ---------------------------------------------------------------- baseline
def test_normal_trade_is_approved():
    cfg, _, mk = setup()
    r = RiskAgent(cfg, mk).review(BUY, reports())
    assert r["approved"], r["vetoes"]


# ---------------------------------------------------------------- 1. calendar
def test_calendar_failure_vetoes_trade():
    cfg, _, mk = setup()
    news = with_calendar(OSError("down"), NewsAgent(cfg).run)
    r = RiskAgent(cfg, mk).review(BUY, {**reports(), "news": news})
    assert not r["approved"] and any("calendar" in v for v in r["vetoes"]), r


def test_empty_calendar_feed_counts_as_failure():
    cfg, _, mk = setup()
    news = with_calendar([], NewsAgent(cfg).run)
    assert not RiskAgent(cfg, mk).review(BUY, {**reports(), "news": news})["approved"]


def test_missing_news_report_vetoes_trade():
    cfg, _, mk = setup()
    r = RiskAgent(cfg, mk).review(BUY, {"technical": reports()["technical"]})
    assert not r["approved"]


def test_news_disabled_by_user_does_not_veto():
    cfg, _, mk = setup()
    cfg["news"]["enabled"] = False
    r = RiskAgent(cfg, mk).review(BUY, {**reports(), "news": NewsAgent(cfg).run()})
    assert r["approved"], r["vetoes"]


def test_blackout_blocks_near_event_only():
    cfg, _, mk = setup()
    now = datetime.now(UTC)
    for minutes, ok in ((10, False), (-10, False), (180, True)):
        news = with_calendar([event(now + timedelta(minutes=minutes))], NewsAgent(cfg).run)
        r = RiskAgent(cfg, mk).review(BUY, {**reports(), "news": news})
        assert r["approved"] is ok, (minutes, r["vetoes"])


# ---------------------------------------------------------------- 2. daily loss
def test_recent_loss_counted_for_any_broker_offset():
    now = datetime(2026, 3, 4, 12, 0, tzinfo=UTC)
    for off in (-5, 0, 2, 3):
        _, fake, mk = setup(off)
        fake.deals = (deal(now - timedelta(minutes=30) + timedelta(hours=off)),)
        assert mk.today_closed_pnl(now) == -500.0, off


def test_yesterdays_loss_not_counted():
    now = datetime(2026, 3, 4, 12, 0, tzinfo=UTC)
    for off in (-5, 0, 3):
        _, fake, mk = setup(off)
        fake.deals = (deal(datetime(2026, 3, 3, 23, 30, tzinfo=UTC) + timedelta(hours=off)),)
        assert mk.today_closed_pnl(now) == 0.0, off


def test_deal_fee_is_part_of_the_loss():
    now = datetime(2026, 3, 4, 12, 0, tzinfo=UTC)
    _, fake, mk = setup()
    fake.deals = (deal(now, profit=-100.0, commission=-3.0, swap=-2.0, fee=-1.0),)
    assert mk.today_closed_pnl(now) == -106.0


def test_open_loss_counts_towards_daily_limit():
    cfg, fake, mk = setup()
    cfg["risk"]["max_open_positions"] = 5
    fake.pos = (position(-250.0),)
    r = RiskAgent(cfg, mk).review(BUY, reports())
    assert any("daily loss" in v for v in r["vetoes"]), r


def test_open_profit_does_not_hide_closed_loss():
    cfg, fake, mk = setup()
    cfg["risk"]["max_open_positions"] = 5
    fake.pos, fake.deals = (position(400.0),), (deal(datetime.now(UTC)),)
    r = RiskAgent(cfg, mk).review(BUY, reports())
    assert any("daily loss" in v for v in r["vetoes"]), r


# ---------------------------------------------------------------- 3. MT5 errors
def test_position_query_error_vetoes():
    cfg, fake, mk = setup()
    fake.pos = None
    r = RiskAgent(cfg, mk).review(BUY, reports())
    assert not r["approved"] and any("MT5" in v for v in r["vetoes"]), r


def test_history_query_error_vetoes():
    cfg, fake, mk = setup()
    fake.deals = None
    r = RiskAgent(cfg, mk).review(BUY, reports())
    assert not r["approved"] and any("MT5" in v for v in r["vetoes"]), r


def test_lost_connection_vetoes():
    cfg, fake, mk = setup()
    fake.connected = False
    r = RiskAgent(cfg, mk).review(BUY, reports())
    assert not r["approved"] and r["order"] is None, r
    assert mk.account_type() == "UNKNOWN"


# ---------------------------------------------------------------- 4. re-check after approval
def test_unchanged_market_fills_after_approval():
    cfg, fake, mk = setup()
    _, res = approve(cfg, mk)
    assert res["status"] == "filled" and len(fake.sent) == 1, res


def test_no_answer_sends_nothing():
    cfg, fake, mk = setup()
    _, res = approve(cfg, mk, answer="n")
    assert res["status"] == "rejected_by_user" and not fake.sent


def test_changes_during_prompt_block_order():
    def spread(f): f.spread = 0.0006
    def opened(f): f.pos = (position(),)
    def loss(f): f.deals = (deal(datetime.now(UTC)),)
    def dropped(f): f.connected = False
    def real_account(f): f.trade_mode = 2
    def moved(f): f.bid += 0.0012
    for change in (spread, opened, loss, dropped, real_account, moved):
        cfg, fake, mk = setup()
        _, res = approve(cfg, mk, during_prompt=lambda: change(fake))
        assert res["status"] == "blocked" and not fake.sent, (change.__name__, res)


def test_blackout_starting_during_prompt_blocks_order():
    cfg, fake, mk = setup()
    reps = reports()

    def starts():
        now = datetime.now(UTC)
        reps["news"]["details"]["blackout_windows"].append(
            {"start": now - timedelta(seconds=1), "end": now + timedelta(hours=1), "label": "USD CPI"})
    _, res = approve(cfg, mk, reps, starts)
    assert res["status"] == "blocked" and not fake.sent, res


def test_late_approval_expires():
    cfg, fake, mk = setup()
    clock = [1000.0]
    real, execution.time = execution.time, NS(monotonic=lambda: clock[0])
    try:
        _, res = approve(cfg, mk, during_prompt=lambda: clock.__setitem__(0, 1000.0 + 3600))
    finally:
        execution.time = real
    assert res["status"] == "blocked" and "expired" in res["why"] and not fake.sent, res


def test_small_move_keeps_approved_risk():
    cfg, fake, mk = setup()
    order, res = approve(cfg, mk, during_prompt=lambda: setattr(fake, "bid", fake.bid + 0.0001))
    req = fake.sent[0]
    assert res["status"] == "filled"
    assert abs((req["price"] - req["sl"]) * 1e4 - order["sl_pips"]) < 0.11, req
    assert req["volume"] <= order["volume"]


def test_approval_without_recheck_is_refused():
    cfg, fake, mk = setup()
    order = RiskAgent(cfg, mk).review(BUY, reports())["order"]
    real, builtins.input = builtins.input, lambda _: "y"
    try:
        res = Executor(cfg, mk).execute(order, True)
    finally:
        builtins.input = real
    assert res["status"] == "blocked" and not fake.sent, res


def test_dry_run_never_sends():
    cfg, fake, mk = setup()
    cfg["mode"] = "dry_run"
    _, res = approve(cfg, mk)
    assert res["status"] == "dry_run" and not fake.sent


# ---------------------------------------------------------------- 5. order results
def test_partial_fill_reported_with_real_volume():
    cfg, fake, mk = setup()
    fake.order_send = lambda req: NS(retcode=10010, order=7, price=req["price"], volume=0.1, comment="partial")
    _, res = approve(cfg, mk)
    assert res["status"] == "partially_filled" and res["volume"] == 0.1 and res["ticket"] == 7, res


def test_order_not_resent_when_result_is_unknown():
    cfg, fake, mk = setup()
    fake.order_send = lambda req: fake.sent.append(dict(req))   # returns None: outcome unknown
    _, res = approve(cfg, mk)
    assert len(fake.sent) == 1 and res["status"] == "failed", res


def test_unsupported_filling_mode_tries_the_next_one():
    cfg, fake, mk = setup()
    ok = fake.order_send
    fake.order_send = lambda req: ok(req) if req["type_filling"] == fake.ORDER_FILLING_FOK else NS(
        retcode=fake.TRADE_RETCODE_INVALID_FILL, comment="")
    _, res = approve(cfg, mk)
    assert res["status"] == "filled", res


# ---------------------------------------------------------------- 6. AI answers
def decide(ai_action):
    reps = {k: {"bias": 0.8, "confidence": 0.8, "summary": ""} for k in ("technical", "quant", "news")}
    ai = NS(ask_json=lambda *a, **k: {"action": ai_action, "confidence": 0.9, "reason": "r"})
    return Orchestrator({}, ai).decide(reps)["action"]


def test_ai_action_is_case_insensitive():
    assert [decide(a) for a in ("HOLD", " Hold ", "BUY", "buy")] == ["hold", "hold", "buy", "buy"]


def test_unclear_ai_action_holds():
    assert [decide(a) for a in ("no trade", None, 1)] == ["hold"] * 3


def ask(provider, reply):
    """Returns (parsed answer, request body) for one AI call answered with reply."""
    sent = {}

    def post(url, json=None, **k):
        sent.update(json)
        return NS(raise_for_status=lambda: None, json=lambda: reply)
    real, llm.requests = llm.requests, NS(post=post)
    os.environ.setdefault("ANTHROPIC_API_KEY", "test")
    try:
        return llm.LLM({"llm": {"provider": provider, "temperature": 0.2}}).ask_json("s", "u"), sent
    finally:
        llm.requests = real


def test_claude_request_has_no_temperature_and_room_to_think():
    reply = {"stop_reason": "end_turn", "content": [{"type": "thinking", "thinking": ""},
                                                    {"type": "text", "text": '{"action": "hold"}'}]}
    out, sent = ask("anthropic", reply)
    assert out == {"action": "hold"}
    assert "temperature" not in sent and sent["max_tokens"] >= 4000, sent


def test_openai_request_uses_reasoning_model_parameters():
    out, sent = ask("openai", {"choices": [{"message": {"content": '{"action": "hold"}'}}]})
    assert out == {"action": "hold"}
    assert "temperature" not in sent and "max_tokens" not in sent and sent["max_completion_tokens"] >= 4000, sent


def test_local_models_keep_temperature():
    _, sent = ask("ollama", {"choices": [{"message": {"content": "{}"}}]})
    assert sent["temperature"] == 0.2 and sent["max_tokens"] == 800, sent


# ---------------------------------------------------------------- 7. quant agent
def test_quant_ignores_the_unfinished_candle():
    cfg, _, mk = setup()
    cfg["timeframes"] = {"entry": "H1"}
    base = market_data._mock_rates("H1", 300)
    this_hour = pd.Timestamp.now(tz="UTC").floor("h")

    def votes(jump, last_bar):
        df = base.copy()
        df.index = pd.date_range(end=last_bar, periods=len(df), freq="h")
        df.iloc[-1, df.columns.get_loc("close")] += jump
        df["high"], df["low"] = df[["high", "close"]].max(axis=1), df[["low", "close"]].min(axis=1)
        mk.rates = lambda *a: df
        return QuantAgent(cfg, mk).run()["details"]["votes"]
    done = this_hour - pd.Timedelta(hours=1)
    assert votes(0.05, done) != votes(-0.05, done)              # a finished candle matters
    assert votes(0.05, this_hour) == votes(-0.05, this_hour)    # the live one does not


def test_broken_ai_reply_is_harmless():
    real = NewsAgent.calendar_strict, NewsAgent.headlines
    NewsAgent.calendar_strict, NewsAgent.headlines = lambda self: (_ for _ in ()).throw(ValueError("down")), lambda self: []
    try:
        def news(reply):
            return NewsAgent({"news": {}}, None, NS(ask_json=lambda *a, **k: reply)).run()
        assert "CALENDAR UNAVAILABLE" in news({"bias": 0.1, "summary": None})["summary"]
        for bad in (float("nan"), float("inf"), "strong", None):
            assert news({"bias": bad, "confidence": 1, "summary": "s"})["bias"] == 0
        assert news({"bias": 5, "confidence": 1})["bias"] == 1       # an ordinary number is still limited to 1
    finally:
        NewsAgent.calendar_strict, NewsAgent.headlines = real
    try:
        llm._parse_json('{"bias": NaN}')
        assert False, "NaN must be refused"
    except ValueError:
        pass
    reports = {k: {"bias": 0.9, "confidence": 0.9, "summary": ""} for k in ("technical", "quant", "news")}
    d = Orchestrator({}, NS(ask_json=lambda *a, **k: {"action": "buy", "confidence": 0.9, "reason": None})).decide(reports)
    assert d["action"] == "buy" and isinstance(d["reason"], str)


def test_symbol_spelling_is_kept_for_the_broker():
    real = market_data.mt5
    try:
        for offered, written in (("EURUSDm", "EURUSDm"), ("EURUSD", "eurusd")):
            fake = FakeMT5()
            fake.initialize = lambda **k: True
            fake.symbol_select = lambda s, on, offered=offered: s == offered
            market_data.mt5 = fake
            m = market_data.Market({"symbol": written, "mt5": {"server_utc_offset_hours": 0}})
            assert m.connect() and not m.mock and m.symbol == offered
            m._check(offered.lower())
            try:
                m._check("GBPUSD")
                assert False, "other symbols must stay blocked"
            except market_data.SymbolLockError:
                pass
    finally:
        market_data.mt5 = real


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
