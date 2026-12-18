import asyncio, json, time, types
import pytest
from uagents_core.contrib.protocols.chat import ChatAcknowledgement, ChatMessage, TextContent
from uagents_core.contrib.protocols.payment import CancelPayment, CommitPayment, CompletePayment, Funds, RequestPayment

from edge_desk import config, engine, llm, news, payments, store
from edge_desk.agents import common, desk, fair_odds, risk_check
from edge_desk.ex1024 import Market, Quote


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("EDGE_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_SEED", "unit-test-seed-not-a-secret")
    monkeypatch.setattr(store, "kill_path", lambda: tmp_path / "KILL")

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    async def none(*a, **k): return None
    async def empty(*a, **k): return []
    monkeypatch.setattr(llm, "chat", none)
    monkeypatch.setattr(news, "fetch", empty)
    monkeypatch.setattr(news, "search", empty)


def run(c): return asyncio.get_event_loop_policy().get_event_loop().run_until_complete(c)


def btc(end_in=150, mid="990000001", **raw):
    end = time.time() + end_in
    return Market(market_id=mid, question="Bitcoin above $50,000 on December 31?", description="Will the price of Bitcoin be above $50,000?",
                  rules="Resolves Yes if the price of Bitcoin is above $50,000.", category="crypto", collection="", multi=False,
                  end_ts=end, status="ACTIVE", raw={"endTime": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(end)), "status": "ACTIVE", **raw})


class FakeEx:
    fee_rate, has_keys = 0.0, False
    def __init__(self, market, quote): self.m, self.q = market, quote
    async def list_markets(self): return [self.m]
    async def get_market(self, i): return self.m
    async def quote(self, m): return self.q


class FakeRb:
    has_keys = False
    def __init__(self, spot=50_000): self.spot, self.hedged = spot, []
    async def mid(self, c): return self.spot
    async def price_at(self, c, ts): return self.spot
    async def closes(self, c, i, n): return [(k, self.spot * (1 + 0.0005 * (-1) ** k)) for k in range(n)]
    async def hedge(self, coin, d, ref):
        self.hedged.append(d)
        return {"mode": "paper", "coin": "XRP", "side": "sell", "size": "20", "px": "1.0", "notional_usdc": -20.0, "residual_usdc": d - 20, "reason": "cap"}
    async def close_hedge(self, h): return {"px": "1.0", "pnl_usdc": 0.0}


def q(yb, ya, nb, na, size=1000): return Quote(yb, ya, nb, na, size, size, time.time())


@pytest.fixture
def digital(monkeypatch):
    """A parsed above-50,000 contract whatever the real parser makes of the fixture's dates."""
    c = types.SimpleNamespace(coin="BTC", kind="above", strike=50_000, strike2=None, start_ts=None, avg_s=0, yes_index=0)
    def parse(m):
        c.end_ts = m.end_ts
        return c
    from edge_desk import fair
    for mod in (engine, fair, fair_odds): monkeypatch.setattr(mod, "parse_contract", parse)


def test_trades_hedges_and_settles(digital):
    m = btc(3600)
    ex, rb = FakeEx(m, q(.28, .30, .68, .72)), FakeRb()
    out = run(engine.cycle(ex, rb))
    t = out["results"][0]["trade"]
    assert t["side"] == "yes" and t["mode"] == "paper" and t["cost_usdc"] <= 5
    assert t["edge"] == pytest.approx(0.2, abs=0.02) and rb.hedged[0] > 0
    assert run(engine.cycle(ex, rb))["results"][0]["why"] == "already holding this market"
    m.raw.update(status="RESOLVED", finalOutcomeIndex=0)
    s = run(engine.settle(ex, rb))[0]
    assert s["result"] == "won" and s["pnl_usdc"] == pytest.approx(t["shares"] - t["cost_usdc"], abs=1e-3)
    assert store.portfolio()["n_positions"] == 0


def test_no_trade_below_edge_killed_or_price_moved(digital):
    rb = FakeRb()
    assert run(engine.cycle(FakeEx(btc(3600), q(.45, .46, .53, .55)), rb))["results"][0]["decision"] == "skip"
    ex = FakeEx(btc(3600), q(.28, .30, .68, .72))
    batch = run(engine.scout(ex)); sig = engine.assess(run(engine.price(batch, ex, rb)))[0]
    store.set_kill(True)
    assert run(engine.execute(sig, ex, rb))["decision"] == "block"
    store.set_kill(False)
    ex.q = q(.48, .50, .48, .52)
    assert "moved" in run(engine.execute(sig, ex, rb))["why"]
    assert store.read("trades") == []


def test_fair_odds_reply(digital):
    text, f = run(fair_odds.handle("@agent1qvx0" + "a" * 50 + " fair for 990000001?", "u", FakeEx(btc(3600), q(.48, .52, .46, .5)), FakeRb()))
    assert "Fair YES probability" in text and 0.45 < f["prob"] < 0.55 and f["market_id"] == "990000001"
    assert run(fair_odds.handle("hello", "u", FakeEx(btc(), q(.4, .5, .4, .5)), FakeRb()))[1]["help"]


@pytest.mark.parametrize("text,want,book", [
    ("buy YES on 990276612 at 0.42, 4 USDC, fair 0.55", dict(market_id="990276612", side="yes", price=.42, size_usdc=4, fair_prob=.55), {}),
    ("buy NO at 60c, $12, fair 30%, exposure 45", dict(side="no", price=.6, size_usdc=12, fair_prob=.3), dict(exposure_usdc=45)),
    ("yes @ 0.3 size 5 edge 0.1 positions 6 pnl -12", dict(side="yes", price=.3, size_usdc=5, edge=.1), dict(n_positions=6, pnl_today_usdc=-12)),
    ('{"side":"yes","price":0.4,"size_usdc":4,"fair_prob":0.6,"exposure_usdc":10}', dict(side="yes", price=.4, size_usdc=4, fair_prob=.6), dict(exposure_usdc=10)),
])
def test_parse_trade(text, want, book):
    t, b = risk_check.parse_trade(text)
    assert t == want and b == book


def test_risk_check_replies():
    h = lambda t: run(risk_check.handle(t, "u"))[0]
    assert "APPROVE" in h("buy YES at 0.42, 4 USDC, fair 0.55")
    assert "SHRINK to 5.00" in h("buy YES at 0.42, 40 USDC, fair 0.55")
    assert "BLOCK" in h("buy YES at 0.42, 4 USDC, fair 0.45")
    assert "non-testnet" in h("buy YES at 0.42, 4 USDC, fair 0.55 https://api-mainnet.1024ex.com/x")


class Ctx:
    def __init__(self): self.sent = []; self.logger = types.SimpleNamespace(exception=print, info=print)
    async def send(self, to, m): self.sent.append(m)


def test_free_calls_then_payment(monkeypatch):
    agent = common.make_agent("risk-check")
    common.attach_chat(agent, "risk-check", risk_check.handle, charge=True)
    def handler(model): return agent._signed_message_handlers[type(model).build_schema_digest(type(model))]
    me, ctx = str(agent.wallet.address()), Ctx()
    ask = common.chat_message("buy YES at 0.42, 4 USDC, fair 0.55")

    async def flow():
        for _ in range(common.FREE_CALLS): await handler(ask)(ctx, "alice", ask)
        assert not any(isinstance(m, RequestPayment) for m in ctx.sent)
        await handler(ask)(ctx, "alice", ask)
        req = ctx.sent[-1]
        assert isinstance(req, RequestPayment) and req.metadata["mainnet"] == "false"
        sends = {"A" * 64: [("x", me, 10**16)], "B" * 64: [("x", "someone-else", 10**18)]}
        monkeypatch.setattr(payments.verify, "__defaults__", (lambda tx: sends[tx],))
        def commit(tx): return CommitPayment(funds=Funds(amount="0.01", currency="FET"), recipient=me, transaction_id=tx, reference=req.reference)
        c = commit("B" * 64); await handler(c)(ctx, "alice", c); assert isinstance(ctx.sent[-1], CancelPayment)
        c = commit("A" * 64); await handler(c)(ctx, "mallory", c); assert isinstance(ctx.sent[-1], CancelPayment)
        await handler(c)(ctx, "alice", c)
        assert isinstance(ctx.sent[-2], CompletePayment) and "APPROVE" in ctx.sent[-1].text()
        await handler(ask)(ctx, "alice", ask); req2 = ctx.sent[-1]
        c.reference = req2.reference; await handler(c)(ctx, "alice", c)
        assert "already used" in ctx.sent[-1].reason
    run(flow())
    calls = store.read("calls")
    assert len(calls) == 4 and calls[-1]["paid"] and "0.42" not in json.dumps(calls)


def test_registration_never_touches_the_ledger():
    a = common.make_agent("fair-odds")
    assert type(a._registration_policy).__name__ == "AlmanacApiRegistrationPolicy" and a._network == "testnet"


def test_desk_answers_from_logs(monkeypatch):
    h = desk.make_handler({})
    ask = lambda t: run(h(t, "u"))[0]
    assert "nothing in the logs" in ask("why this trade?")
    store.append("trades", dict(event="open", trade_id="abcdefabcdef", market_id="1", question="BTC up?", side="yes", shares=10, price=.4, mode="paper",
                                cost_usdc=4, prob=.55, market_prob=.39, edge=.15, reason="BTC 50,000 vs window open 49,900", risk="within limits", hedge=None))
    assert "paper trade" in ask("why this trade?") and "+0.150" in ask("why this trade?")
    assert "4.00 USDC" in ask("show risk")
    async def liar(*a, **k): return "You made 9,999 USDC today."
    monkeypatch.setattr(llm, "chat", liar)
    assert "9,999" not in ask("how much money did we make?")
    async def honest(*a, **k): return "One paper trade with an edge of 0.15 at 40%."
    monkeypatch.setattr(llm, "chat", honest)
    assert ask("summarise today") == "One paper trade with an edge of 0.15 at 40%."


def test_anyone_can_kill_only_owner_resumes(monkeypatch):
    h = desk.make_handler({})
    run(h("show kill switch", "u")); assert not store.killed()
    run(h("hit the kill switch", "u")); assert store.killed()
    run(h("resume", "u")); assert store.killed()
    monkeypatch.setenv("DESK_OWNER", "owner"); run(h("resume", "owner")); assert not store.killed()


def test_scan_waits_for_startup(monkeypatch):
    state, seen = {}, []

    async def scan(ctx):
        seen.append(ctx)
        return {"n_live": 3, "results": [], "settled": []}
    monkeypatch.setattr(desk, "run_scan", scan)
    monkeypatch.setattr(desk, "LAST", {"scan": 0.0, "result": None})

    async def flow():
        asyncio.get_running_loop().call_later(0.1, state.update, {"ctx": "ready"})
        return await desk.make_handler(state)("scan", "u")
    assert "Scanned 3" in run(flow())[0] and seen == ["ready"]
    monkeypatch.setattr(desk, "STARTUP_WAIT_S", 0.1)
    assert "took too long" in run(desk.make_handler({})("scan", "u"))[0]


def test_live_skips_a_window_about_to_close(digital):
    ex = FakeEx(None, None)
    async def two(): return [btc(10, mid="closing"), btc(300, mid="next"), btc(9000, mid="later")]
    ex.list_markets = two
    assert run(fair_odds.live_id(ex)) == "next"
