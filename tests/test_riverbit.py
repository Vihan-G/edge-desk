"""Offline tests: the real SDK runs against a fake HTTP transport."""

import asyncio
import importlib.util
import json
import math
import random
import statistics
import time
from pathlib import Path

import httpx
import pytest
from riverbit_mm import Signer

from edge_desk import config, riverbit, store
from edge_desk.riverbit import Riverbit, RiverbitError, fill_grid, hedge_target, ols_beta, order_size

KEY = "0x" + "11" * 32  # a well-known dummy value, never used on any network
MAIN = "0x" + "ab" * 20
ROOT = Path(__file__).resolve().parent.parent


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Fake:
    """A small exchange behind httpx.MockTransport."""

    def __init__(self, role="agent", exchange=None, chain=12589):
        self.role, self.exchange, self.chain = role, exchange, chain
        self.sent, self.infos, self.in_flight, self.max_in_flight = [], [], 0, 0
        self.candles, self.fills, self.status = lambda req: [], [], (404, {"code": "ORDER_HISTORY_NOT_FOUND"})
        self.bids = [{"px": f"{1 - i / 1000:.3f}", "sz": "1000", "n": 1} for i in range(1, 7)]
        self.asks = [{"px": f"{1 + i / 1000:.3f}", "sz": "1000", "n": 1} for i in range(1, 7)]

    async def __call__(self, request):
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        await asyncio.sleep(0)
        try:
            body = json.loads(request.content)
            if request.url.path == "/exchange":
                self.sent.append(body["action"])
                out = self.exchange(body["action"])
                if isinstance(out, Exception):
                    raise out
                return httpx.Response(200, json=out)
            self.infos.append(body)
            kind = body["type"]
            code, out = 200, None
            if kind == "userRole":
                out = {"role": "agent", "data": {"user": MAIN}} if self.role == "agent" else {"role": self.role}
            elif kind == "chainIdentity":
                out = {"nextAgentChainId": self.chain}
            elif kind == "metaAndAssetCtxs":
                out = [{"universe": [{"name": "BTC", "szDecimals": 5}, {"name": "XRP", "szDecimals": 0}]}, []]
            elif kind == "l2Book":
                out = {"levels": [self.bids, self.asks]}
            elif kind == "candleSnapshot":
                out = self.candles(body["req"])
                if isinstance(out, tuple):
                    code, out = out
            elif kind == "userFills":
                out = self.fills
            elif kind == "orderStatus":
                code, out = self.status
            return httpx.Response(code, json=out)
        finally:
            self.in_flight -= 1

    def client(self):
        return httpx.AsyncClient(transport=httpx.MockTransport(self.__call__))


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    real = asyncio.sleep
    monkeypatch.setattr(riverbit.asyncio, "sleep", lambda s: real(0))
    monkeypatch.setattr(store, "killed", lambda: False)
    monkeypatch.setenv("RIVERBIT_API_WALLET_KEY", KEY)


def go(fake, fn):
    async def main():
        async with fake.client() as http, Riverbit(http) as rb:
            return await fn(rb)
    return asyncio.run(main())


def filled(size="15", px="1.001", oid=7):
    return {"status": "ok", "response": {"type": "order", "data": {"statuses": [
        {"filled": {"totalSz": size, "avgPx": px, "oid": oid}}]}}}


CANCELLED = {"status": "ok", "response": {"type": "cancel", "data": {"statuses": ["success"]}}}


# -- maths ---------------------------------------------------------------------------------------

def series(returns, start=100.0):
    out, p = {0: start}, start
    for i, r in enumerate(returns, 1):
        p *= math.exp(r)
        out[i * 3600] = p
    return out


def test_beta_is_the_regression_of_coin_on_hedge_and_minimises_variance():
    rnd = random.Random(1)
    x = [rnd.gauss(0, 0.01) for _ in range(300)]
    y = [0.5 * a + rnd.gauss(0, 0.004) for a in x]
    beta, r2, n = ols_beta(series(y), series(x))
    slope = statistics.linear_regression(x, y).slope
    assert n == 300 and beta == pytest.approx(slope) and r2 == pytest.approx(statistics.correlation(x, y) ** 2)

    def var(h):
        pnl = [15 * a + h * b for a, b in zip(y, x)]
        m = sum(pnl) / len(pnl)
        return sum((p - m) ** 2 for p in pnl)

    best = hedge_target(15, beta)
    assert best < 0 and all(var(best) < var(h) for h in (best * 1.1, best * 0.9, -15, -15 / beta, 0))


def test_beta_ignores_hours_next_to_a_gap():
    x = [0.01 * (-1) ** i for i in range(100)]
    a, b = series([2 * r for r in x]), series(x)
    for t in range(20, 30):
        del a[t * 3600]
    a[35 * 3600 - 1800] = 1.0  # off the grid: must not pair with anything
    beta, r2, n = ols_beta(a, b)
    assert beta == pytest.approx(2) and r2 == pytest.approx(1) and n == 100 - 11
    with pytest.raises(RiverbitError):
        ols_beta(series(x[:10]), series(x[:10]))


def test_gaps_are_carried_forward_and_counted():
    rows, missing, tail = fill_grid({0: 1.0, 60: 2.0, 240: 5.0}, 60, 360, 60)
    assert rows == [(120, 2.0), (180, 2.0), (240, 2.0), (300, 5.0), (360, 5.0), (420, 5.0)]
    assert (missing, tail) == (4, 2)
    assert fill_grid({180: 5.0}, 60, 180, 60) == ([(240.0, 5.0)], 0, 0)  # nothing to carry before the start


@pytest.mark.parametrize("usdc, touch, dec", [(10.0, "0.77", 0), (10.01, "443.9", 3), (12, "7.7325", 1), (19.99, "6.0087", 2), (80, "0.77", 0)])
def test_size_stays_between_minimum_and_cap(usdc, touch, dec):
    size = order_size(usdc, touch, dec)
    assert config.HEDGE_MIN_USDC < float(size) * float(touch) <= config.HEDGE_MAX_USDC
    assert size == round(size, dec)


def test_size_is_zero_when_one_step_is_larger_than_the_cap():
    assert order_size(15, "30", 0) == 0


# -- candles -------------------------------------------------------------------------------------

def candle(t, c=10.0):
    return {"t": t * 1000, "o": "10", "h": "12", "l": "8", "c": str(c)}


def test_closes_retries_a_non_list_answer_and_leaves_out_the_running_candle():
    fake, calls = Fake(), []
    now = int(time.time()) // 3600 * 3600

    def answer(req):
        calls.append(req)
        if len(calls) == 1:
            return {"error": "try later"}
        return [candle(now - k * 3600, k) for k in (5, 4, 2, 1)] + [candle(now, 99)]

    fake.candles = answer

    async def main(rb):
        rows = await rb.closes("BTC", "1h", 4)
        assert await rb.closes("BTC", "1h", 4) == rows
        return rows, rb.gaps[("BTC", "1h")]

    rows, gaps = go(fake, main)
    assert [c for _, c in rows] == [4, 4, 2, 1] and rows[-1][0] == now
    assert gaps == {"missing": 1, "trailing": 0, "of": 4} and len(calls) == 2


def test_closes_gives_up_with_a_clear_error():
    fake = Fake()
    fake.candles = lambda req: (400, {"error": "unknown market symbol"})
    with pytest.raises(RiverbitError, match="unknown market symbol"):
        go(fake, lambda rb: rb.closes("NOPE", "1h", 4))


def test_price_at():
    fake = Fake()
    ts = int(time.time()) // 60 * 60 - 600
    fake.candles = lambda req: [candle(ts - 180, 7), candle(ts - 60, 14), candle(ts + 60)]
    assert go(fake, lambda rb: rb.price_at("BTC", ts)) == 11
    assert go(fake, lambda rb: rb.price_at("BTC", ts - 60)) == 7  # no trades in that minute
    fake.candles = lambda req: [candle(ts - 180, 7)]
    with pytest.raises(RiverbitError):
        go(fake, lambda rb: rb.price_at("BTC", ts))
    with pytest.raises(RiverbitError, match="not over"):
        go(fake, lambda rb: rb.price_at("BTC", time.time() + 120))


# -- hedging -------------------------------------------------------------------------------------

def proxy(rb, beta, r2=0.8):
    async def best(coin):
        return "XRP", beta, r2
    rb.best_hedge = best


def test_paper_hedge_uses_the_book_and_sends_nothing():
    fake = Fake(role="missing")

    async def main(rb):
        proxy(rb, 0.8)
        h = await rb.hedge("BTC", 15, "t1")
        return h, await rb.close_hedge(h)

    h, c = go(fake, main)
    assert (h["mode"], h["side"], h["coin"], h["px"], h["status"]) == ("paper", "sell", "XRP", 0.995, "filled")
    assert h["notional_usdc"] < 0 and abs(h["notional_usdc"]) == pytest.approx(12, abs=1.1)
    assert h["residual_usdc"] == pytest.approx(15 + h["notional_usdc"] / 0.8, abs=1e-3)
    assert (c["mode"], c["side"], c["remaining"]) == ("paper", "buy", 0)
    assert c["pnl_usdc"] == pytest.approx(-h["filled"] * 0.002)
    assert fake.sent == [] and fake.max_in_flight <= 2


def test_no_key_means_paper(monkeypatch):
    monkeypatch.setenv("RIVERBIT_API_WALLET_KEY", "")
    fake = Fake()

    async def main(rb):
        proxy(rb, 1.0)
        assert not rb.has_keys and not await rb.ready()
        return await rb.hedge("BTC", -15, "t")

    h = go(fake, main)
    assert h["mode"] == "paper" and h["side"] == "buy" and h["notional_usdc"] > 0


def test_cap_minimum_weak_proxy_and_kill_switch(monkeypatch):
    fake = Fake(role="missing")

    async def main(rb):
        proxy(rb, 1.0)
        big = await rb.hedge("BTC", -200, "t")
        small = await rb.hedge("BTC", 9.9, "t")
        proxy(rb, 1.0, r2=0.1)
        weak = await rb.hedge("BTC", 15, "t")
        monkeypatch.setattr(store, "killed", lambda: True)
        return big, small, weak, await rb.hedge("BTC", 15, "t")

    big, small, weak, killed = go(fake, main)
    assert 0 < big["notional_usdc"] <= 20.1 and big["residual_usdc"] == pytest.approx(-180, abs=1.1) and "capped" in big["reason"]
    assert small["mode"] == "skipped" and "minimum" in small["reason"] and small["residual_usdc"] == 9.9
    assert weak["mode"] == killed["mode"] == "skipped" and "kill" in killed["reason"]


def test_testnet_hedge_and_reduce_only_close():
    fake = Fake(exchange=lambda a: filled(a["orders"][0]["s"], a["orders"][0]["p"]))

    async def main(rb):
        proxy(rb, 1.0)
        h = await rb.hedge("BTC", 15, "t")
        return h, await rb.close_hedge(h)

    h, c = go(fake, main)
    a, b = (s["orders"][0] for s in fake.sent)
    assert h["mode"] == "testnet" and h["oid"] == 7 and h["cloid"] == a["c"] and a["c"].startswith("0x46494e43")
    assert (a["b"], a["r"], a["t"]) == (False, False, {"limit": {"tif": "Gtc"}})
    assert (b["b"], b["r"], b["s"]) == (True, True, a["s"]) and b["c"] != a["c"] and c["remaining"] == 0


def test_partial_fill_cancels_the_remainder():
    def exchange(a):
        return filled("5") if a["type"] == "order" else CANCELLED

    fake = Fake(exchange=exchange)
    fake.fills = [{"oid": 7, "sz": "5", "px": "1.0"}, {"oid": 7, "sz": "3", "px": "1.0"}, {"oid": 8, "sz": "9", "px": "1"}]

    async def main(rb):
        proxy(rb, 1.0)
        return await rb.hedge("BTC", 15, "t")

    h = go(fake, main)
    assert [s["type"] for s in fake.sent] == ["order", "cancelByCloid"]
    assert h["status"] == "partial" and h["filled"] == 8 and h["residual_usdc"] == pytest.approx(7)


def test_unknown_outcome_is_looked_up_and_never_resent(monkeypatch):
    fake = Fake(exchange=lambda a: httpx.ReadTimeout("lost"))
    ticks = iter(range(0, 10_000, 20))
    monkeypatch.setattr("riverbit_mm.reconcile.time.monotonic", lambda: next(ticks))

    async def main(rb):
        proxy(rb, 1.0)
        return await rb.hedge("BTC", 15, "t"), rb

    h, rb = go(fake, main)
    assert len(fake.sent) == 1 and h["status"] == "unknown" and h["filled"] is None and h["notional_usdc"] is None
    assert sum(i["type"] == "orderStatus" for i in fake.infos) >= 1  # the 404 did not stop the lookup


def test_unknown_outcome_that_is_found_uses_the_real_fills():
    def exchange(a):
        return httpx.ReadTimeout("lost") if a["type"] == "order" else CANCELLED

    fake = Fake(exchange=exchange)
    fake.status = (200, {"status": "order", "height": 1, "order": {"status": "filled", "order": {"oid": 7}}})
    fake.fills = [{"oid": 7, "sz": "16", "px": "0.999"}]

    async def main(rb):
        proxy(rb, 1.0)
        return await rb.hedge("BTC", 15, "t")

    h = go(fake, main)
    assert [s["type"] for s in fake.sent].count("order") == 1
    assert h["oid"] == 7 and h["filled"] == 16 and h["status"] == "filled"


def test_rejected_order_and_wrong_chain():
    bad = {"status": "ok", "response": {"type": "order", "data": {"statuses": [{"error": "no margin"}]}}}

    async def main(rb):
        proxy(rb, 1.0)
        return await rb.hedge("BTC", 15, "t")

    h = go(Fake(exchange=lambda a: bad), main)
    assert h["status"] == "rejected" and h["notional_usdc"] == 0 and "no margin" in h["reason"]
    with pytest.raises(config.NotTestnet):
        go(Fake(chain=12588), lambda rb: rb.ready())


def test_only_the_testnet_host(monkeypatch):
    monkeypatch.setattr(config, "RIVERBIT_URL", "https://api.riverbit.io")
    with pytest.raises(config.NotTestnet):
        Riverbit()


# -- scripts -------------------------------------------------------------------------------------

def test_key_script_creates_once_and_never_shows_the_key(tmp_path, capsys):
    ensure = load("make_riverbit_key").ensure_key
    env = tmp_path / ".env"
    env.write_text("A=1\nRIVERBIT_API_WALLET_KEY=replace-me")
    address = ensure(env)
    text = env.read_text()
    key = text.strip().splitlines()[-1].split("=")[1]
    assert text.startswith("A=1\n") and len(key) == 66 and env.stat().st_mode & 0o777 == 0o600
    assert address == Signer(key).address_lower
    assert ensure(env) == address and env.read_text() == text
    out = capsys.readouterr()
    assert key[2:] not in out.out + out.err + address

    env.write_text("RIVERBIT_API_WALLET_KEY=not-a-key\n")
    with pytest.raises(ValueError) as e:
        ensure(env)
    assert "not-a-key" not in str(e.value) and env.read_text() == "RIVERBIT_API_WALLET_KEY=not-a-key\n"


def test_task_limit_orders_break_exactly_one_rule():
    from decimal import Decimal

    from riverbit_mm import Asset
    task = load("riverbit_task")
    fake = Fake()
    small, size, price, cross, reduce = (t["order"] for t in task.limit_orders(Asset(6, "XRP", 0, {}), fake.bids, fake.asks))

    def usd(o):
        return Decimal(o.price) * Decimal(o.size)

    assert usd(small) < 10 and all(10 < usd(o) <= 100 for o in (size, price, cross, reduce))
    assert "." in size.size and len(price.price.split(".")[1]) == 7
    assert cross.tif == "Alo" and Decimal(cross.price) > Decimal(fake.asks[0]["px"])
    assert reduce.reduce_only and all(str(o.cloid).startswith("0x46494e43") for o in (small, size, price, cross, reduce))
