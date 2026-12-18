import math, random
import pytest
from edge_desk import config, pricing as px, risk, store


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("EDGE_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(store, "kill_path", lambda: tmp_path / "KILL")


T = dict(market_id="1", side="yes", price=0.40, size_usdc=4, fair_prob=0.55)


def test_digital_matches_monte_carlo():
    random.seed(1)
    sd = px.total_sd(0.8, 7 * 86400, basis_bps=0)
    n = 200_000
    hits = sum(100 * math.exp(-sd * sd / 2 + sd * random.gauss(0, 1)) > 105 for _ in range(n)) / n
    assert px.price("above", 100, sd, 105).prob == pytest.approx(hits, abs=0.005)


def test_one_touch_matches_monte_carlo_both_ways():
    random.seed(2)
    sd, steps, n = 0.2, 400, 4000
    up = dn = 0
    for _ in range(n):
        x = hi = lo = 0.0
        for _ in range(steps):
            x += -sd * sd / 2 / steps + sd / math.sqrt(steps) * random.gauss(0, 1)
            hi, lo = max(hi, x), min(lo, x)
        up += hi >= math.log(1.15); dn += lo <= math.log(0.85)
    assert px.price("touch", 100, sd, 115).prob == pytest.approx(up / n, abs=0.04)
    assert px.price("touch", 100, sd, 85).prob == pytest.approx(dn / n, abs=0.04)


def test_delta_is_derivative():
    for kind, k, k2 in (("above", 101, None), ("below", 101, None), ("between", 98, 103), ("touch", 110, None)):
        h = 1e-5
        num = (px.price(kind, 100 * math.exp(h), .05, k, k2).prob - px.price(kind, 100 * math.exp(-h), .05, k, k2).prob) / (2 * h)
        assert px.price(kind, 100, .05, k, k2).delta == pytest.approx(num, rel=1e-2)


def test_ewma_recovers_vol():
    random.seed(3)
    c = [100.0]
    for _ in range(3000):
        c.append(c[-1] * math.exp(0.6 / math.sqrt(8766) * random.gauss(0, 1)))
    assert px.ewma_vol(c, 3600, lam=0.995) == pytest.approx(0.6, rel=0.12)


def test_best_side_after_fees():
    s = px.best_side(0.30, 0.45, 0.58, 0.02)
    assert s["side"] == "no" and s["edge"] == pytest.approx(0.70 - 0.58 * 1.02)


def test_guard():
    for bad in ("https://api-mainnet.1024ex.com", "http://pre-api.riverbit.io", "https://api.riverbit.io",
                "https://pre-api.riverbit.io.evil.com", "https://pre-api.riverbit.io@evil.com/"):
        with pytest.raises(config.NotTestnet):
            config.guard(bad)
    config.guard("https://pre-api.riverbit.io/info")


def test_risk_decisions():
    assert risk.check(T)["decision"] == "approve"
    r = risk.check({**T, "size_usdc": 40}); assert (r["decision"], r["size_usdc"]) == ("shrink", 5)
    r = risk.check(T, {"exposure_usdc": 48}); assert (r["decision"], r["size_usdc"]) == ("shrink", 2)
    for t, b in (({**T, "fair_prob": 0.46}, {}), (T, {"n_positions": 6}), (T, {"pnl_today_usdc": -20}),
                 (T, {"exposure_usdc": 50}), ({**T, "price": "nan"}, {}), ({**T, "size_usdc": -1}, {}),
                 ({**T, "fair_prob": None}, {}), ({**T, "url": "https://api-mainnet.1024ex.com"}, {})):
        assert risk.check(t, b)["decision"] == "block", (t, b)


def test_kill_switch_blocks_everything():
    store.set_kill(True, "test")
    assert "kill switch" in risk.check(T)["reason"]
    store.set_kill(False)
    assert risk.check(T)["decision"] == "approve"


def test_portfolio_and_stats():
    store.append("trades", dict(event="open", trade_id="a", cost_usdc=4, hedge_usdc=-12, edge=.1, shares=10, mode="paper"))
    store.append("trades", dict(event="open", trade_id="b", cost_usdc=3, edge=.1, shares=5, mode="paper"))
    store.append("trades", dict(event="settle", trade_id="b", pnl_usdc=-3))
    p = store.portfolio()
    assert (p["n_positions"], p["exposure_usdc"], p["pnl_today_usdc"]) == (1, 16, -3)
    assert store.stats()["edge_captured_usdc"] == 1.5
