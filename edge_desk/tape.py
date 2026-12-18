"""Record live venue HTTP traffic, and replay it through the unchanged desk code.

  python -m edge_desk.tape record --minutes 12     -> demo/tape.jsonl.gz
  python -m edge_desk.tape replay                  -> data/replay/*.jsonl

Replay serves each request with the last response recorded at or before the tape clock. It runs in
its own process, writes to its own folder, has no keys, and never opens a network connection.
"""

import argparse
import asyncio
import gzip
import json
import os
import time

import httpx

from . import config

TAPE = config.ROOT / "demo" / "tape.jsonl.gz"
real_time = time.time


def _key(request: httpx.Request) -> str:
    body = request.content.decode() if request.content else ""
    if request.url.path.endswith("/info"):
        d = json.loads(body)
        if d.get("type") == "candleSnapshot":
            return f"candles {d['req']['coin']} {d['req']['interval']}"
    return f"{request.method} {request.url} {body}"


class Recorder(httpx.AsyncBaseTransport):
    def __init__(self, sink):
        self.inner, self.sink = httpx.AsyncHTTPTransport(), sink

    async def handle_async_request(self, request):
        config.guard(str(request.url))
        resp = await self.inner.handle_async_request(request)
        body = await resp.aread()
        # Public reads only: the recorder runs without keys, and request headers are never stored.
        self.sink.write(json.dumps({"t": real_time(), "k": _key(request), "s": resp.status_code,
                                    "b": body.decode("utf-8", "replace")}) + "\n")
        return httpx.Response(resp.status_code, content=body, request=request)

    async def aclose(self):
        await self.inner.aclose()


class Player(httpx.AsyncBaseTransport):
    def __init__(self, rows):
        self.by_key: dict[str, list] = {}
        for r in rows:
            self.by_key.setdefault(r["k"], []).append(r)

    async def handle_async_request(self, request):
        key, now = _key(request), time.time()
        seen = [r for r in self.by_key.get(key, []) if r["t"] <= now + 1e-6]
        if not seen:
            return httpx.Response(404, json={"success": False, "error": "not on tape"}, request=request)
        if key.startswith("candles "):
            q, merged = json.loads(request.content)["req"], {}
            for r in seen:
                data = json.loads(r["b"]) if r["s"] == 200 else []
                if isinstance(data, list):
                    merged.update({c["t"]: c for c in data})
            rows = [merged[t] for t in sorted(merged) if q["startTime"] <= t <= q.get("endTime", 1e18)]
            return httpx.Response(200, json=rows, request=request)
        return httpx.Response(seen[-1]["s"], content=seen[-1]["b"].encode(), request=request)


def _without_keys():
    for k in ("EX1024_API_KEY", "EX1024_SECRET_KEY", "RIVERBIT_API_WALLET_KEY", "ASI1_API_KEY"):
        os.environ[k] = ""


def _returns(value):
    async def f(*a, **k):
        return value
    return f


async def record(minutes: float, every: float = 20) -> None:
    _without_keys()
    os.environ["EDGE_DATA_DIR"] = str(config.ROOT / "data" / "recording")
    from . import engine, news
    from .ex1024 import Ex1024
    from .riverbit import Riverbit

    TAPE.parent.mkdir(exist_ok=True)
    tmp, end, n = TAPE.with_suffix(".tmp"), real_time() + minutes * 60, 0
    with gzip.open(tmp, "wt", encoding="utf-8") as sink:
        heads = await news.fetch()
        news.fetch, news.search = _returns(heads), _returns([])  # exactly what replay will see
        sink.write(json.dumps({"t": real_time(), "k": "headlines", "s": 200, "b": json.dumps(heads)}) + "\n")
        while real_time() < end:
            t0 = real_time()
            sink.write(json.dumps({"t": t0, "k": "tick"}) + "\n")
            try:
                async with httpx.AsyncClient(transport=Recorder(sink), timeout=15) as http:
                    async with Ex1024(http) as ex, Riverbit(http) as rb:
                        out = await engine.cycle(ex, rb)
                n += 1
                print(f"tick {n}: {len(out['results'])} signals, "
                      f"{sum(r['decision'] == 'traded' for r in out['results'])} paper trades, {len(out['settled'])} settled", flush=True)
            except Exception as e:
                print(f"tick failed: {type(e).__name__}: {e}", flush=True)
            await asyncio.sleep(max(0, every - (real_time() - t0)))
    tmp.replace(TAPE)
    print(f"saved {TAPE} ({TAPE.stat().st_size / 1e6:.1f} MB)")


async def replay(verbose: bool = True) -> dict:
    _without_keys()
    out_dir = config.ROOT / "data" / "replay"
    os.environ["EDGE_DATA_DIR"] = str(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    for f in out_dir.glob("*.jsonl"):
        f.unlink()
    from . import engine, news, store
    from .ex1024 import Ex1024
    from .riverbit import Riverbit

    with gzip.open(TAPE, "rt", encoding="utf-8") as f:
        rows = [json.loads(line) for line in f]
    heads = next((json.loads(r["b"]) for r in rows if r["k"] == "headlines"), [])
    ticks = [r["t"] for r in rows if r["k"] == "tick"]
    responses = [r for r in rows if "b" in r and r["k"] != "headlines"]

    news.fetch, news.search = _returns(heads), _returns([])
    clock = {"t": 0.0}
    time.time = lambda: clock["t"]
    try:
        for i, t in enumerate(ticks):
            # Run each pass at the moment its recorded responses were all in.
            clock["t"] = max([r["t"] for r in responses if t <= r["t"] < (ticks[i + 1] if i + 1 < len(ticks) else 1e18)] or [t])
            async with httpx.AsyncClient(transport=Player(responses)) as http:
                async with Ex1024(http) as ex, Riverbit(http) as rb:
                    res = await engine.cycle(ex, rb)
            for r in res["results"]:
                if verbose and r["decision"] == "traded":
                    tr = r["trade"]
                    print(f"[REPLAY {time.strftime('%H:%M:%S', time.gmtime(t))} UTC] buy {tr['side'].upper()} {tr['shares']} @ {tr['price']:.3f} "
                          f"edge {tr['edge']:+.3f} | {tr['question']} | {tr['reason']}")
            for s in res["settled"]:
                if verbose:
                    print(f"[REPLAY] settled {s['result']}: {s['pnl_usdc']:+.2f} USDC | {s['question']}")
        stats = store.stats()
    finally:
        time.time = real_time
    if verbose:
        print("REPLAY of recorded testnet data, paper fills only:", json.dumps(stats))
    return stats


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("cmd", choices=["record", "replay"])
    p.add_argument("--minutes", type=float, default=12)
    a = p.parse_args()
    asyncio.run(record(a.minutes) if a.cmd == "record" else replay())
