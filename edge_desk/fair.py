"""Market id -> fair probability, confidence and a one-line reason."""

import asyncio
import time

from . import news, pricing
from .ex1024 import parse_contract

SEARCH_TIMEOUT_S = 2.5
SEARCH_RETRY_S = 300    # after a failed search, use only the RSS headlines for this long
_search_off_until = 0.0


def _span(s: float) -> str:
    return f"{s / 60:.1f} min" if s < 7200 else f"{s / 3600:.1f} h" if s < 2 * 86400 else f"{s / 86400:.1f} days"


async def volatility(rb, coin: str, t_s: float) -> float:
    """EWMA volatility from Riverbit candles whose step suits the horizon."""
    interval, step, n, lam = (("1m", 60, 240, 0.97) if t_s <= 6 * 3600 else
                              ("1h", 3600, 500, 0.97) if t_s <= 3 * 86400 else ("1d", 86400, 90, 0.94))
    return pricing.ewma_vol([c for _, c in await rb.closes(coin, interval, n)], step, lam)


async def price_contract(c, rb, now: float | None = None) -> dict:
    """Digital or one-touch fair value for a parsed contract."""
    now = now or time.time()
    left = c.end_ts - now
    if left <= 0:
        raise ValueError("this market has already expired")
    spot, vol = await rb.mid(c.coin), await volatility(rb, c.coin, left)
    started = c.start_ts is None or now >= c.start_ts
    if c.strike is not None:
        strike, what = c.strike, f"strike {c.strike:,.6g}"
    elif started:
        strike = await rb.price_at(c.coin, c.start_ts)
        what = f"window open {strike:,.6g}"
    else:
        strike, what = spot, "a window that has not opened yet"
    horizon = left if started else c.end_ts - c.start_ts
    sd = pricing.total_sd(vol, horizon, c.avg_s)
    f = pricing.price(c.kind, spot, sd, strike, c.strike2)
    conf = 0.8 if started else 0.6
    if started and horizon < 90:
        conf = 0.5  # oracle basis dominates in the last minute or so
    if c.kind == "touch":
        conf = min(conf, 0.6)
    model = "one-touch barrier" if c.kind == "touch" else "digital option N(d2)"
    return {"prob": f.prob, "delta": f.delta if started else 0.0, "confidence": conf, "method": model,
            "reason": f"{c.coin} {spot:,.6g} vs {what}, {_span(left)} left, {vol:.0%} vol: {model} gives {f.prob:.1%}",
            "inputs": {"coin": c.coin, "kind": c.kind, "spot": spot, "strike": strike, "strike2": c.strike2,
                       "vol": vol, "sd": sd, "seconds_left": left, "started": started}}


def mid(quote) -> float | None:
    if quote.yes_bid is not None and quote.yes_ask is not None:
        return (quote.yes_bid + quote.yes_ask) / 2
    return quote.yes_ask if quote.yes_ask is not None else quote.yes_bid


async def _search(question: str) -> list[dict]:
    """Extra headlines if the search is free to answer now, else []. Never queues and never raises."""
    global _search_off_until
    cached = f"q:{news.search_query(question)}" in news._cache
    if not cached and time.monotonic() < max(news._next_search, _search_off_until):
        return []
    try:
        return await asyncio.wait_for(news.search(question), SEARCH_TIMEOUT_S)
    except Exception:
        _search_off_until = time.monotonic() + SEARCH_RETRY_S
        return []


async def fair(market, quote, rb, headlines: list[dict] | None = None) -> dict:
    """Digital pricing when the contract parses, else a news read anchored on the market price."""
    if market.end_ts <= time.time():
        raise ValueError("this market has already expired")
    contract = parse_contract(market)
    if contract:
        out = await price_contract(contract, rb)
    else:
        seen = {h["title"] for h in headlines or []}
        found = [h for h in await _search(market.question) if h["title"] not in seen]
        r = await news.read(market, (headlines or []) + found, mid(quote))
        out = {"prob": r["prob"], "delta": 0.0, "confidence": r["confidence"], "reason": r["reason"],
               "method": f"news ({r['method']})", "inputs": {"headlines": r.get("headlines", [])}}
    return {"market_id": market.market_id, "question": market.question, "collection": market.collection,
            "market_prob": mid(quote), **out}
