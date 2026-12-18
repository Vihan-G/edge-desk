"""The desk pipeline: scout -> read -> price -> risk -> execute, plus settlement."""

import asyncio
import math
import re
import time
import uuid

from . import config, fair as fv, news, pricing, risk, store
from .ex1024 import OrderUnknown, parse_contract

MIN_CONFIDENCE = 0.3   # below this an estimate is shown but never traded
NEWS_MARKETS = 8       # most-traded news markets read per scan
NEWS_CATEGORIES = ("crypto", "politics")
LIST_WAIT_S = 10       # with a saved list in hand, stop waiting for a slow venue after this
LIST_MAX_AGE_S = 900   # never scan from a saved list older than this
LIST_RETRY_S = 20      # retry once, but only when the first failure came quickly
_saved = {"t": 0.0, "markets": None}
_execute_lock = asyncio.Lock()


def title(market) -> str:
    """Short readable name; many question texts are only a fragment of their collection's."""
    if m := re.match(r"(\w+) Up or Down - .*?(\d+:\d+\w*-\d+:\d+\w* ET)", market.question):
        return f"{m[1]} up, {m[2]}"
    return f"{market.question} ({market.collection})" if market.collection else market.question


async def _markets(ex) -> tuple[list, float]:
    """(markets, age in seconds). Uses the last good list when the venue does not answer.

    Only the list can be old: quotes and prices are always fetched live, so no trade uses a saved price.
    """
    t0 = time.monotonic()
    for attempt in (1, 2):
        usable = _saved["markets"] and 0 <= time.time() - _saved["t"] <= LIST_MAX_AGE_S
        try:
            got = await asyncio.wait_for(ex.list_markets(), LIST_WAIT_S if usable else None)
            if got:
                _saved.update(t=time.time(), markets=got)
            return got, 0.0
        except Exception:
            if usable:
                return _saved["markets"], time.time() - _saved["t"]
            if attempt == 2 or time.monotonic() - t0 > LIST_RETRY_S:
                raise
            await asyncio.sleep(1)


async def scout(ex) -> dict:
    """Free RSS headlines plus the markets worth looking at."""
    heads, listed = await asyncio.gather(news.fetch(), _markets(ex), return_exceptions=True)
    if isinstance(listed, BaseException):
        raise listed
    markets, age = listed
    heads = [] if isinstance(heads, BaseException) else heads
    live = [m for m in markets if m.end_ts > time.time() + 20]
    options = [m for m in live if parse_contract(m)]
    other = [m for m in live if not m.multi and m.category in NEWS_CATEGORIES and not parse_contract(m)
             and news.relevant(m, heads)]
    other.sort(key=lambda m: -float(m.raw.get("totalVolumeE6") or 0))
    return {"headlines": heads, "options": options, "news_markets": other[:NEWS_MARKETS], "n_live": len(live),
            "list_age_s": age}


def _signal(market, quote, f: dict, fee_rate: float) -> dict:
    best = pricing.best_side(f["prob"], quote.yes_ask, quote.no_ask, fee_rate)
    s = {**f, "question": title(market), "side": None, "price": None, "edge": None}
    if best:
        s.update(side=best["side"], price=best["price"], edge=best["edge"], fee=best["fee"],
                 ask_size=quote.yes_ask_size if best["side"] == "yes" else quote.no_ask_size)
    return s


async def _signals(markets, heads, ex, rb) -> list[dict]:
    gate = asyncio.Semaphore(4)

    async def one(m):
        async with gate:
            try:
                q = await ex.quote(m)
                return _signal(m, q, await fv.fair(m, q, rb, heads), ex.fee_rate)
            except Exception as e:
                return {"market_id": m.market_id, "question": title(m), "error": f"{type(e).__name__}: {e}"[:200]}

    return list(await asyncio.gather(*(one(m) for m in markets)))


async def read(batch: dict, ex, rb) -> list[dict]:
    """Reader: news-driven estimates."""
    return await _signals(batch["news_markets"], batch["headlines"], ex, rb)


async def price(batch: dict, ex, rb) -> list[dict]:
    """Pricer: option-style estimates."""
    return await _signals(batch["options"], [], ex, rb)


def assess(signals: list[dict]) -> list[dict]:
    """Risk: a decision on every signal that clears the edge bar; the rest are marked 'no trade'."""
    book = store.portfolio()
    held = {p["market_id"] for p in book["positions"]}
    out = []
    for s in sorted(signals, key=lambda s: -(s.get("edge") or -1)):
        s = dict(s)
        if s.get("error") or s.get("edge") is None:
            s["decision"], s["why"] = "skip", s.get("error") or "no price to trade against"
        elif s["edge"] < config.MIN_EDGE:
            s["decision"], s["why"] = "skip", f"edge {s['edge']:+.3f} is below {config.MIN_EDGE:.2f}"
        elif s["confidence"] < MIN_CONFIDENCE:
            s["decision"], s["why"] = "skip", f"confidence {s['confidence']:.2f} is too low to trade on"
        elif s["market_id"] in held:
            s["decision"], s["why"] = "skip", "already holding this market"
        else:
            r = risk.check({**s, "size_usdc": config.MAX_TRADE_USDC, "fair_prob": s["prob"]}, book)
            s.update(decision=r["decision"], why=r["reason"], size_usdc=r["size_usdc"])
            if r["decision"] != "block":  # later signals see the room this one will use
                book["n_positions"] += 1
                book["exposure_usdc"] += r["size_usdc"]
        store.append("signals", s)
        out.append(s)
    return out


async def execute(s: dict, ex, rb) -> dict:
    """Place one approved trade (paper without keys), hedge its delta and log it."""
    async with _execute_lock:
        # Fresh portfolio and kill switch check at the last moment.
        r = risk.check({**s, "fair_prob": s["prob"]}, store.portfolio(), log=False)
        if r["decision"] == "block":
            store.append("risk", {"market_id": s["market_id"], "question": s["question"], **r, "source": "executor"})
            return {**s, "decision": "block", "why": r["reason"]}
        unit = s["price"] + s.get("fee", 0)
        shares = min(math.floor(r["size_usdc"] / unit), math.floor(s.get("ask_size") or 0))
        if shares < 1:
            return {**s, "decision": "skip", "why": "not enough size offered at that price"}
        tid = uuid.uuid4().hex[:12]
        base = {"trade_id": tid, **{k: s.get(k) for k in (
            "market_id", "question", "side", "prob", "market_prob", "edge", "confidence", "method", "reason")}}
        market = await ex.get_market(s["market_id"])
        if ex.has_keys:
            store.append("trades", {"event": "intent", **base, "shares": shares, "price": s["price"]})
            mode = "testnet"
            try:
                res = await ex.place(market, s["side"], s["price"], shares, f"edge-{tid}")
                shares, order = int(res.get("filledQty") or 0), res.get("orderId")
            except OrderUnknown as e:  # may have filled: count it as open, never send it again
                order, base["order_note"] = None, f"outcome unknown, counted as filled: {e}"[:200]
        else:
            q = await ex.quote(market)
            ask, size = (q.yes_ask, q.yes_ask_size) if s["side"] == "yes" else (q.no_ask, q.no_ask_size)
            shares = min(shares, math.floor(size or 0)) if ask is not None and ask <= s["price"] + 1e-9 else 0
            mode, order = "paper", None
        if shares < 1:
            return {**s, "decision": "skip", "why": "the price moved before the order filled"}
        sign = 1 if s["side"] == "yes" else -1
        delta = sign * s.get("delta", 0) * shares
        row = {"event": "open", **base, "mode": mode, "order_id": order, "shares": shares, "price": s["price"],
               "cost_usdc": round(shares * unit, 4), "delta_usdc": round(delta, 2), "risk": r["reason"],
               "hedge": None, "hedge_usdc": 0.0}
        coin = (s.get("inputs") or {}).get("coin")
        if coin and delta:
            try:
                h = await rb.hedge(coin, delta, tid)
                n = h.get("notional_usdc")
                if h.get("status") == "unknown":  # may be on the book: reserve the largest hedge
                    n = -math.copysign(config.HEDGE_MAX_USDC, delta)
                row["hedge"], row["hedge_usdc"] = h, round(n or 0.0, 2)
            except Exception as e:  # the option leg exists either way, so it must still be logged
                row["hedge"] = {"error": f"{type(e).__name__}: {e}"[:200]}
        store.append("trades", row)
        return {**s, "decision": "traded", "why": r["reason"], "trade": row}


async def settle(ex, rb) -> list[dict]:
    """Close out positions whose market has resolved."""
    done = []
    for p in store.portfolio()["positions"]:
        try:
            m = await ex.get_market(p["market_id"])
        except Exception:
            continue
        status, won_index = str(m.raw.get("status", "")).upper(), m.raw.get("finalOutcomeIndex")
        if status in ("CANCELLED", "CANCELED"):
            pnl, result = 0.0, "cancelled, refunded"
        elif status == "RESOLVED" and won_index is not None:
            c = parse_contract(m)
            yes = int(won_index) == (c.yes_index if c else 0)
            won = yes == (p["side"] == "yes")
            pnl, result = (p["shares"] if won else 0) - p["cost_usdc"], "won" if won else "lost"
        else:
            continue
        hedge_pnl, hedge_close = 0.0, None
        h = p.get("hedge") or {}
        if h.get("notional_usdc") or h.get("status") == "unknown":
            try:
                hedge_close = await rb.close_hedge(h)
                hedge_pnl = float(hedge_close.get("pnl_usdc") or 0.0)
            except Exception as e:
                hedge_close = {"error": f"{type(e).__name__}: {e}"[:200]}
        done.append(store.append("trades", {
            "event": "settle", "trade_id": p["trade_id"], "market_id": p["market_id"], "question": p["question"],
            "mode": p["mode"], "result": result, "option_pnl_usdc": round(pnl, 4),
            "hedge_pnl_usdc": round(hedge_pnl, 4), "pnl_usdc": round(pnl + hedge_pnl, 4), "hedge_close": hedge_close}))
    return done


async def cycle(ex, rb) -> dict:
    """One full pass without the agent layer (CLI, replay and tests)."""
    settled = await settle(ex, rb)
    batch = await scout(ex)
    news_s, option_s = await asyncio.gather(read(batch, ex, rb), price(batch, ex, rb))
    decided = assess(option_s + news_s)
    results = [await execute(s, ex, rb) if s["decision"] in ("approve", "shrink") else s for s in decided]
    return {"n_live": batch["n_live"], "results": results, "settled": settled}
