import asyncio
import time
import types

import pytest

from edge_desk import engine, fair, news


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(engine, "_saved", {"t": 0.0, "markets": None})
    monkeypatch.setattr(fair, "_search_off_until", 0.0)
    monkeypatch.setattr(news, "_next_search", 0.0)
    monkeypatch.setattr(news, "_cache", {})

    async def empty(*a, **k): return []
    monkeypatch.setattr(news, "fetch", empty)


class Ex:
    """list_markets plays back one outcome per call; an exception is raised."""
    def __init__(self, *outcomes): self.outcomes, self.calls = list(outcomes), 0

    async def list_markets(self):
        self.calls += 1
        o = self.outcomes.pop(0)
        if isinstance(o, Exception): raise o
        if o == "hang": await asyncio.sleep(30)
        return o


def market():
    return types.SimpleNamespace(market_id="1", question="Will it?", description="", rules="", category="other",
                                 collection="", multi=False, end_ts=time.time() + 3600, status="ACTIVE", raw={})


def test_quick_failure_is_retried():
    ex = Ex(ConnectionError(), [market()])
    out = asyncio.run(engine.scout(ex))
    assert ex.calls == 2 and out["n_live"] == 1 and out["list_age_s"] == 0


def test_saved_list_covers_an_outage():
    asyncio.run(engine.scout(Ex([market()])))
    engine._saved["t"] -= 60
    out = asyncio.run(engine.scout(Ex(ConnectionError())))
    assert out["n_live"] == 1 and 59 < out["list_age_s"] < 70


def test_saved_list_covers_a_hang(monkeypatch):
    monkeypatch.setattr(engine, "LIST_WAIT_S", 0.05)
    asyncio.run(engine.scout(Ex([market()])))
    engine._saved["t"] -= 60
    t0 = time.monotonic()
    assert asyncio.run(engine.scout(Ex("hang")))["n_live"] == 1
    assert time.monotonic() - t0 < 2


def test_no_list_or_an_old_list_still_fails():
    with pytest.raises(ConnectionError):
        asyncio.run(engine.scout(Ex(ConnectionError(), ConnectionError())))
    asyncio.run(engine.scout(Ex([market()])))
    engine._saved["t"] -= engine.LIST_MAX_AGE_S + 1
    with pytest.raises(ConnectionError):
        asyncio.run(engine.scout(Ex(ConnectionError(), ConnectionError())))


def test_dead_news_feed_does_not_stop_the_scan(monkeypatch):
    async def boom(*a, **k): raise TimeoutError
    monkeypatch.setattr(news, "fetch", boom)
    assert asyncio.run(engine.scout(Ex([market()])))["headlines"] == []


def test_failed_search_is_skipped_for_a_while(monkeypatch):
    calls = []

    async def slow(q):
        calls.append(q)
        await asyncio.sleep(30)
    monkeypatch.setattr(news, "search", slow)
    monkeypatch.setattr(fair, "SEARCH_TIMEOUT_S", 0.05)
    assert asyncio.run(fair._search("Will it?")) == [] and asyncio.run(fair._search("Will it?")) == []
    assert len(calls) == 1


def test_search_never_queues(monkeypatch):
    async def found(q): return [{"title": "x"}]
    monkeypatch.setattr(news, "search", found)
    assert asyncio.run(fair._search("Will it?")) == [{"title": "x"}]
    monkeypatch.setattr(news, "_next_search", time.monotonic() + 5)
    assert asyncio.run(fair._search("Will it?")) == []
    assert fair._search_off_until == 0.0
