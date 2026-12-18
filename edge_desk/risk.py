"""Risk check: approve, shrink or block a trade, with a reason."""

import math

from . import config, store


def _num(v):
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def check(trade: dict, book: dict | None = None, log: bool = True) -> dict:
    """trade: {market_id, side: yes|no, price, size_usdc, fair_prob?, edge?, url?}

    book: {n_positions, exposure_usdc, pnl_today_usdc}; an empty book if not given.
    fair_prob is P(yes). Returns {decision, size_usdc, reason, checks}.
    """
    book = book or {}
    n, exposure, pnl = (_num(book.get(k)) or 0.0 for k in ("n_positions", "exposure_usdc", "pnl_today_usdc"))
    price, size = _num(trade.get("price")), _num(trade.get("size_usdc"))
    edge, fair = _num(trade.get("edge")), _num(trade.get("fair_prob"))
    side = str(trade.get("side", "")).lower()
    blocks = []

    if store.killed():
        blocks.append("kill switch is on")
    if trade.get("url"):
        try:
            config.guard(str(trade["url"]))
        except config.NotTestnet as e:
            blocks.append(str(e))
    if side not in ("yes", "no"):
        blocks.append("side must be yes or no")
    if price is None or not 0 < price < 1:
        blocks.append("price must be between 0 and 1")
    if size is None or size <= 0:
        blocks.append("size must be a positive USDC amount")
    if fair is not None and not 0 <= fair <= 1:
        blocks.append("fair probability must be between 0 and 1")
    elif edge is None and fair is not None and price is not None and side in ("yes", "no"):
        edge = (fair if side == "yes" else 1 - fair) - price
    if edge is None:
        blocks.append("no fair probability or edge given, so the edge cannot be checked")
    elif edge < config.MIN_EDGE - 1e-9:
        blocks.append(f"edge {edge:.3f} is below the {config.MIN_EDGE:.2f} minimum")
    if pnl <= -config.DAILY_LOSS_STOP_USDC:
        blocks.append(f"daily loss stop hit ({pnl:.2f} USDC today)")
    if n >= config.MAX_POSITIONS:
        blocks.append(f"already at {config.MAX_POSITIONS} open positions")
    room = config.MAX_EXPOSURE_USDC - exposure
    if room < 1:
        blocks.append(f"exposure {exposure:.2f} leaves no room under {config.MAX_EXPOSURE_USDC:.0f} USDC")

    if blocks:
        out = {"decision": "block", "size_usdc": 0.0, "reason": "; ".join(blocks)}
    else:
        allowed = min(size, config.MAX_TRADE_USDC, room)
        if allowed < size:
            cap = "per-trade" if config.MAX_TRADE_USDC <= room else "total exposure"
            out = {"decision": "shrink", "size_usdc": round(allowed, 4),
                   "reason": f"cut from {size:.2f} to {allowed:.2f} USDC by the {cap} limit"}
        else:
            out = {"decision": "approve", "size_usdc": round(size, 4),
                   "reason": f"edge {edge:.3f} and size are within all limits"}
    out["edge"] = edge
    if log:
        store.append("risk", {**{k: trade.get(k) for k in ("market_id", "question", "side", "price")}, **out,
                              "source": trade.get("source", "desk")})
    return out
