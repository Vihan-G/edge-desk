"""Yes/no coin contracts as digital options: P = N(d2), r = 0, EWMA volatility."""

import math
from dataclasses import dataclass

YEAR_S = 365.25 * 86400
BASIS_BPS = 2.0  # Riverbit price vs the contract's own oracle, 1 sd


def ncdf(x: float) -> float:
    return 0.5 * math.erfc(-x / math.sqrt(2))


def npdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2 * math.pi)


def ewma_vol(closes: list[float], step_s: float, lam: float = 0.94) -> float:
    """Annualised EWMA volatility from evenly spaced closes, oldest first."""
    r = [math.log(b / a) for a, b in zip(closes, closes[1:])]
    if len(r) < 20:
        raise ValueError("need at least 21 closes for a volatility estimate")
    seed = r[: max(10, len(r) // 10)]
    var = sum(x * x for x in seed) / len(seed)
    for x in r[len(seed):]:
        var = lam * var + (1 - lam) * x * x
    return math.sqrt(var * YEAR_S / step_s)


def total_sd(vol: float, t_s: float, avg_s: float = 0.0, basis_bps: float = BASIS_BPS) -> float:
    """Sd of the log settlement price. avg_s: settlement is a trailing average this long."""
    t = max(t_s, 0.0)
    if avg_s and t >= avg_s:
        eff = t - avg_s + avg_s / 3
    elif avg_s:
        eff = t * (t / avg_s) ** 2 / 3  # part of the average is already fixed
    else:
        eff = t
    return math.sqrt(vol * vol * eff / YEAR_S + (basis_bps / 1e4) ** 2)


@dataclass
class Fair:
    prob: float        # P(yes)
    delta: float       # d prob / d ln(spot): USDC of coin exposure per $1 contract
    sd: float


def digital_above(spot: float, strike: float, sd: float) -> Fair:
    d2 = (math.log(spot / strike) - 0.5 * sd * sd) / sd
    return Fair(ncdf(d2), npdf(d2) / sd, sd)


def one_touch(spot: float, barrier: float, sd: float) -> Fair:
    """P(price touches barrier before expiry), zero rates."""
    def p(s: float) -> float:
        up = barrier > s
        b = abs(math.log(barrier / s))
        if b == 0:
            return 1.0
        mu = -0.5 * sd * sd * (1 if up else -1)  # total drift towards the barrier
        return min(1.0, ncdf((mu - b) / sd) + (s / barrier) * ncdf((-mu - b) / sd))

    h = 1e-4
    return Fair(p(spot), (p(spot * (1 + h)) - p(spot * (1 - h))) / (2 * h), sd)


def price(kind: str, spot: float, sd: float, strike: float, strike2: float | None = None) -> Fair:
    """kind: above | below | between | touch. Up/down markets are 'above' with the window open as strike."""
    if kind == "above":
        return digital_above(spot, strike, sd)
    if kind == "below":
        f = digital_above(spot, strike, sd)
        return Fair(1 - f.prob, -f.delta, sd)
    if kind == "between":
        a, b = digital_above(spot, strike, sd), digital_above(spot, strike2, sd)
        return Fair(a.prob - b.prob, a.delta - b.delta, sd)
    if kind == "touch":
        return one_touch(spot, strike, sd)
    raise ValueError(f"unknown contract kind {kind}")


def best_side(prob: float, yes_ask: float | None, no_ask: float | None, fee_rate: float) -> dict | None:
    """The side with the larger edge after fees. fee_rate is a fraction of premium."""
    out = []
    for side, p, ask in (("yes", prob, yes_ask), ("no", 1 - prob, no_ask)):
        if ask is not None and 0 < ask < 1:
            fee = ask * fee_rate
            out.append({"side": side, "price": ask, "fee": fee, "edge": p - ask - fee})
    return max(out, key=lambda x: x["edge"]) if out else None
