"""Check the pricer against finished Bitcoin 5-minute windows (public data, no lookahead).

For each window, price P(up) at 1 to 4 minutes in, using only 1-minute candles completed by then,
and compare with how 1024EX resolved it. This scores the probabilities, not trading profit.
"""

import asyncio
import json
import math
import sys
import time
from datetime import datetime

import httpx

from edge_desk import config, pricing
from edge_desk.ex1024 import Ex1024

N = int(sys.argv[1]) if len(sys.argv) > 1 else 200
WARMUP = 240


async def windows(http, ex) -> list[dict]:
    """Recent resolved windows: ids are close together, so walk back from a live one."""
    live = [m for m in await ex.list_markets() if m.multi and "Up or Down" in m.question]
    top, gate, out = min(int(m.market_id) for m in live), asyncio.Semaphore(4), []

    async def one(i):
        async with gate:
            r = await http.get(config.guard(f"{config.EX1024_URL}/api/v1/prediction/markets/{i}"))
        d = (r.json() or {}).get("data") if r.status_code == 200 else None
        if d and "Bitcoin Up or Down" in d.get("question", "") and d.get("finalOutcomeIndex") is not None:
            out.append({"end": datetime.fromisoformat(d["endTime"].replace("Z", "+00:00")).timestamp(),
                        "up": int(d["finalOutcomeIndex"]) == 0})

    await asyncio.gather(*(one(top - k) for k in range(1, N + 1)))
    return sorted(out, key=lambda w: w["end"])


async def candles(http, start: float) -> dict[int, dict]:
    out, t = {}, int(start) * 1000
    while t < time.time() * 1000:
        r = await http.post(config.guard(f"{config.RIVERBIT_URL}/info"), json={"type": "candleSnapshot", "req": {
            "coin": "BTC", "interval": "1m", "startTime": t, "endTime": t + 12 * 3600_000}})
        rows = r.json()
        if not isinstance(rows, list):
            raise RuntimeError(f"candles: HTTP {r.status_code}")
        out.update({c["t"] // 1000: c for c in rows})
        t += 12 * 3600_000
    return out


async def main():
    async with httpx.AsyncClient(timeout=20) as http, Ex1024(http) as ex:
        ws = await windows(http, ex)
        cs = await candles(http, ws[0]["end"] - 300 - (WARMUP + 5) * 60)
    rows = []
    for w in ws:
        s = int(w["end"]) - 300
        for mins in (1, 2, 3, 4):
            now = s + mins * 60
            hist = [cs.get(now - 60 * k) for k in range(WARMUP, 0, -1)]
            if sum(c is None for c in hist) > 10 or not cs.get(s - 60) or not hist[-1]:
                continue
            k = cs[s - 60]
            strike = sum(float(k[x]) for x in "ohlc") / 4
            closes = [float(c["c"]) for c in hist if c]
            vol = pricing.ewma_vol(closes, 60, 0.97)
            p = pricing.price("above", closes[-1], pricing.total_sd(vol, 300 - mins * 60, 60), strike).prob
            rows.append({"m": mins, "p": p, "up": w["up"], "vol": vol})
    brier = lambda rs: sum((r["p"] - r["up"]) ** 2 for r in rs) / len(rs)
    loss = lambda rs: -sum(math.log(min(max(r["p"] if r["up"] else 1 - r["p"], 1e-4), 1)) for r in rs) / len(rs)
    print(f"{len(ws)} resolved windows, {len(rows)} prices, up rate {sum(w['up'] for w in ws) / len(ws):.1%}, "
          f"median vol {sorted(r['vol'] for r in rows)[len(rows) // 2]:.0%}")
    print(f"Brier {brier(rows):.4f} (coin flip 0.2500), log loss {loss(rows):.4f} (coin flip 0.6931)")
    for m in (1, 2, 3, 4):
        rs = [r for r in rows if r["m"] == m]
        print(f"  {m} min in: Brier {brier(rs):.4f}, right side {sum((r['p'] > .5) == r['up'] for r in rs) / len(rs):.1%}")
    print("calibration (predicted -> happened):")
    for lo in range(0, 10, 2):
        rs = [r for r in rows if lo / 10 <= r["p"] < (lo + 2) / 10 or (lo == 8 and r["p"] == 1)]
        if rs:
            print(f"  {lo * 10:>2}-{lo * 10 + 20}%: {sum(r['p'] for r in rs) / len(rs):.1%} -> {sum(r['up'] for r in rs) / len(rs):.1%}  (n={len(rs)})")
    (config.ROOT / "docs" / "backtest.json").write_text(json.dumps({"windows": len(ws), "prices": len(rows), "brier": round(brier(rows), 4)}))


asyncio.run(main())
