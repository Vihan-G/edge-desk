"""Fair Odds: send a 1024EX testnet market id, get a fair probability, confidence and reason."""

import re
import time

from .. import fair as fv
from ..ex1024 import Ex1024, parse_contract
from ..riverbit import Riverbit
from . import common

MIN_LEFT_S = 45  # `live` skips a window about to close: it could expire before the answer arrives

HELP = ("Send me a 1024EX testnet market id, for example `{id}`, and I reply with a fair YES probability, "
        "a confidence and a one-line reason. Say `live` for the current Bitcoin 5-minute market.")


def find_id(text: str) -> str | None:
    m = re.search(r"(?<![\w.])(\d{4,12})(?![\w.]*\d)", text.replace(",", ""))
    return m.group(1) if m else None


async def live_id(ex) -> str | None:
    """The soonest-ending market that prices as an option and has time left to answer."""
    ms = [m for m in await ex.list_markets() if m.end_ts > time.time() + MIN_LEFT_S
          and (c := parse_contract(m)) and c.kind != "touch"]
    return min(ms, key=lambda m: m.end_ts).market_id if ms else None


async def quote_fair(market_id: str, ex, rb) -> tuple[dict, object]:
    market = await ex.get_market(market_id)
    quote = await ex.quote(market)
    return await fv.fair(market, quote, rb), quote


def confidence_word(c: float) -> str:
    return "high" if c >= 0.7 else "medium" if c >= 0.45 else "low"


async def handle(text: str, sender: str, ex=None, rb=None) -> tuple[str, dict]:
    if ex is None:
        async with Ex1024() as ex, Riverbit() as rb:
            return await handle(text, sender, ex, rb)
    mid = find_id(text)
    if not mid and re.search(r"\b(live|btc|bitcoin|5.?min\w*)\b", text, re.I):
        mid = await live_id(ex)
        if not mid:
            return "No option-style market is live right now. Send me a market id instead.", {"ok": False}
    if not mid:
        return HELP.format(id=await live_id(ex) or "990197456"), {"ok": False, "help": True}
    try:
        r, _ = await quote_fair(mid, ex, rb)
    except ValueError as e:
        return f"Market {mid}: {e}.", {"ok": False, "market_id": mid}
    title = r["question"] if not r["collection"] else f"{r['collection']}: {r['question']}"
    mkt = f" Market price: {r['market_prob']:.1%}." if r["market_prob"] is not None else ""
    return (f"**{title}** (market {mid})\n\n"
            f"Fair YES probability: **{r['prob']:.1%}**\n"
            f"Confidence: {confidence_word(r['confidence'])} ({r['confidence']:.2f})\n"
            f"Why: {r['reason']}\n\n{mkt.strip()} Testnet estimate, not financial advice.",
            {"market_id": mid, "prob": round(r["prob"], 4), "confidence": r["confidence"], "method": r["method"]})


def build():
    agent = common.make_agent("fair-odds", readme="docs/listings/fair_odds.md",
                              description="Fair probability, confidence and a one-line reason for any 1024EX testnet market id.")
    common.attach_chat(agent, "fair-odds", handle, charge=True)
    return agent


if __name__ == "__main__":
    build().run()
