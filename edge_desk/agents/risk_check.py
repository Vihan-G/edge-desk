"""Risk Check: send a trade, get approve, shrink or block with a reason."""

import json
import re

from .. import config, risk
from ..ex1024 import Ex1024
from ..riverbit import Riverbit
from . import common
from .fair_odds import find_id, quote_fair

NUM = r"(-?\d+(?:\.\d+)?)"
HELP = ("Send me a trade, for example: `buy YES on 990276612 at 0.42, 4 USDC, fair 0.55`. "
        "You can add `exposure 30`, `positions 4` or `pnl -12`. JSON works too. "
        "With a market id I can fill in the price and fair value myself.")


def _prob(num: str, unit: str | None) -> float:
    v = float(num)
    return v / 100 if unit or v > 1 else v


def parse_trade(text: str) -> tuple[dict, dict]:
    """(trade, portfolio) from JSON or plain words."""
    m = re.search(r"\{.*\}", text, re.S)
    if m:
        try:
            d = json.loads(m.group(0))
            book = {k: d[k] for k in ("n_positions", "exposure_usdc", "pnl_today_usdc") if k in d}
            keys = ("market_id", "side", "price", "size_usdc", "fair_prob", "edge", "url")
            return {k: d[k] for k in keys if d.get(k) is not None}, book
        except (json.JSONDecodeError, TypeError):
            pass
    trade, book, t = {}, {}, text

    def take(pattern: str):
        """Match and remove, so one number is never read as two fields."""
        nonlocal t
        m = re.search(pattern, t, re.I)
        if m:
            t = t[:m.start()] + " " + t[m.end():]
        return m

    if m := take(r"https?://\S+"):
        trade["url"] = m.group(0)
    for key, word in (("exposure_usdc", r"exposure"), ("n_positions", r"(?:open )?positions?"),
                      ("pnl_today_usdc", r"(?:p&l|pnl|daily loss)")):
        if m := take(rf"\b{word}\b\s*(?:is|of|=|:|today)?\s*\$?{NUM}"):
            v = float(m.group(1))
            book[key] = -abs(v) if "loss" in m.group(0).lower() else v
    if m := take(rf"\bfair\b[a-z ]*[=:]?\s*{NUM}\s*(%|c\b)?"):
        trade["fair_prob"] = _prob(m.group(1), m.group(2))
    if m := take(rf"\bedge\b\s*(?:of|=|:)?\s*{NUM}\s*(%)?"):
        trade["edge"] = _prob(m.group(1), m.group(2))
    if mid := find_id(t):
        trade["market_id"] = mid
        t = t.replace(mid, " ", 1)
    if m := take(rf"\$\s*{NUM}") or take(rf"{NUM}\s*(?:usdc|usd|dollars?)\b") or take(rf"\bsize\b\s*[=:]?\s*{NUM}"):
        trade["size_usdc"] = float(m.group(1))
    if m := take(rf"(?:\bat\b|@|\bprice\b)\s*[=:]?\s*\$?{NUM}\s*(%|c\b|cents?)?"):
        trade["price"] = _prob(m.group(1), m.group(2))
    if m := re.search(r"\b(yes|no|up|down)\b", t, re.I):
        trade["side"] = {"up": "yes", "down": "no"}.get(m.group(1).lower(), m.group(1).lower())
    return trade, book


async def handle(text: str, sender: str, ex=None, rb=None) -> tuple[str, dict]:
    trade, book = parse_trade(text)
    if "side" not in trade and "price" not in trade and "url" not in trade:
        return HELP, {"ok": False, "help": True}
    notes = []
    needs = "price" not in trade or ("fair_prob" not in trade and "edge" not in trade)
    if needs and trade.get("market_id") and trade.get("side") in ("yes", "no"):
        if ex is None:
            async with Ex1024() as ex, Riverbit() as rb:
                return await handle(text, sender, ex, rb)
        try:
            f, q = await quote_fair(str(trade["market_id"]), ex, rb)
            trade["question"] = f["question"]
            if "price" not in trade:
                trade["price"] = q.yes_ask if trade["side"] == "yes" else q.no_ask
                notes.append(f"used the live ask {trade['price']}")
            if "fair_prob" not in trade and "edge" not in trade:
                trade["fair_prob"] = f["prob"]
                notes.append(f"used our fair YES value {f['prob']:.1%}")
        except Exception as e:
            notes.append(f"could not look up the market ({e})")
    if "size_usdc" not in trade:
        trade["size_usdc"] = config.MAX_TRADE_USDC
        notes.append(f"assumed {config.MAX_TRADE_USDC:.0f} USDC")
    r = risk.check({**trade, "source": "risk-check"}, book)
    word = {"approve": "APPROVE", "shrink": "SHRINK", "block": "BLOCK"}[r["decision"]]
    size = f" to {r['size_usdc']:.2f} USDC" if r["decision"] == "shrink" else ""
    extra = f"\nNotes: {'; '.join(notes)}." if notes else ""
    return (f"**{word}{size}**\nWhy: {r['reason']}.{extra}\n\nTestnet risk limits, not financial advice.",
            {"decision": r["decision"], "market_id": trade.get("market_id"), "size_usdc": r["size_usdc"]})


def build():
    agent = common.make_agent("risk-check", readme="docs/listings/risk_check.md",
                              description="Checks a yes/no contract trade: approve, shrink or block, with the reason.")
    common.attach_chat(agent, "risk-check", handle, charge=True)
    return agent


if __name__ == "__main__":
    build().run()
