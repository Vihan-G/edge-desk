"""Riverbit test programme on the testnet: trades on each coin, then the limit tests on the first coin.

    .venv/bin/python scripts/riverbit_task.py [XRP LINK] [--dry-run]

--dry-run checks everything public and builds the orders without sending any.
The report goes to data/riverbit_report.json and to stdout. It holds no key and no signature.
"""

import argparse
import asyncio
import json
import sys
import time
from datetime import datetime, timezone
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from pathlib import Path

import httpx
from riverbit_mm import CancelByCloid, CancelByCloidItem, Order, Place, RiverBitError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from edge_desk import config, store  # noqa: E402
from edge_desk.riverbit import Riverbit, RiverbitError, new_cloid, safe_action  # noqa: E402

NET_ERRORS = (RiverBitError, RiverbitError, httpx.HTTPError)
ORDER_USDC = 20


class Stop(Exception):
    """A step did not go as planned: clean up, then go on with the next part."""


def size_for(usd: float, price: str, decimals: int, rounding=ROUND_UP) -> str:
    return format((Decimal(str(usd)) / Decimal(price)).quantize(Decimal(1).scaleb(-decimals), rounding=rounding), "f")


def limit_orders(asset, bids: list, asks: list, cloid=new_cloid) -> list[dict]:
    """The four limit tests that are orders. If wrongly accepted, the post-only ones rest far below."""
    low, d = bids[-1]["px"], asset.sz_decimals
    good = size_for(ORDER_USDC, low, d)
    long_px = format(Decimal(low).quantize(Decimal(1).scaleb(-(6 - d))), "f") + ("1" if d < 6 else ".1")
    return [
        {"test": "order worth less than 10 USDC", "expected": "rejected: below the minimum notional",
         "order": Order(asset.index, True, low, size_for(5, low, d), tif="Alo", cloid=cloid())},
        {"test": "size with too many decimals", "expected": "rejected: precision",
         "order": Order(asset.index, True, low, good + ("1" if d else ".1"), tif="Alo", cloid=cloid())},
        {"test": "price with too many decimals", "expected": "rejected: precision",
         "order": Order(asset.index, True, long_px, good, tif="Alo", cloid=cloid())},
        {"test": "post-only buy above the best ask", "expected": "rejected: would match immediately",
         "order": Order(asset.index, True, asks[4]["px"], size_for(ORDER_USDC, asks[0]["px"], d), tif="Alo", cloid=cloid())},
        {"test": "reduce-only order with no open position", "expected": "rejected: nothing to reduce",
         "order": Order(asset.index, False, bids[4]["px"], size_for(ORDER_USDC, bids[0]["px"], d), reduce_only=True,
                        tif="Gtc", cloid=cloid())},
    ]


class Task:
    def __init__(self, rb: Riverbit, report: dict):
        self.rb, self.report = rb, report
        self.sent: dict[str, list] = {}     # coin -> cloids of this run
        self.before: dict[str, Decimal] = {}

    async def position(self, coin: str) -> Decimal:
        state = await self.rb.call(self.rb.info.clearinghouse_state(self.rb.account))
        for row in state["assetPositions"]:
            if row["position"]["coin"] == coin:
                return Decimal(row["position"]["szi"])
        return Decimal(0)

    async def position_after(self, coin: str, old: Decimal) -> Decimal:
        for _ in range(20):  # account data can arrive a moment after the receipt
            now = await self.position(coin)
            if now != old:
                return now
            await asyncio.sleep(0.5)
        return old

    async def place(self, coin: str, order: Order) -> dict:
        self.sent.setdefault(coin, []).append(order.cloid)
        return await self.rb.place(order)

    async def send(self, steps: list, name: str, coin: str, order: Order) -> dict:
        started = time.monotonic()
        res = await self.place(coin, order)
        leg = res["leg"]
        steps.append({"step": name, "cloid": str(order.cloid), "oid": leg and leg.oid, "result": leg.kind if leg else res["status"],
                      "filled": leg and leg.total_sz, "avg_px": leg and leg.avg_px, "error": res["error"],
                      "answer": res["answer"], "ms": round((time.monotonic() - started) * 1000)})
        if res["status"] != "ok":
            raise Stop(f"{name}: {res['status']}: {res['error']}")
        return res

    async def trades(self, coin: str, asset, steps: list) -> None:
        bids, asks = await self.rb.book(coin)
        if len(bids) < 5 or len(asks) < 5:
            raise Stop("thin order book")
        d = asset.sz_decimals

        # A. A post-only order below the market rests, is found, and is cancelled.
        px, cloid = bids[-1]["px"], new_cloid()
        await self.send(steps, "rest", coin, Order(asset.index, True, px, size_for(ORDER_USDC, px, d), tif="Alo", cloid=cloid))
        status = await self.rb.call(self.rb.info.order_status(self.rb.account, cloid))
        steps.append({"step": "query", "result": (status.get("order") or {}).get("status") or status.get("status")})
        res = await self.rb.cancel(asset.index, cloid)
        steps.append({"step": "cancel", "result": res["status"], "error": res["error"], "answer": res["answer"]})

        # B. Buy through the fifth ask.
        bids, asks = await self.rb.book(coin)
        before = self.before[coin]
        px = asks[4]["px"]
        await self.send(steps, "open", coin, Order(asset.index, True, px, size_for(ORDER_USDC, px, d), tif="Gtc", cloid=new_cloid()))
        await self.cancel_leftovers(coin, asset)
        opened = await self.position_after(coin, before) - before
        steps.append({"step": "position", "result": str(opened)})
        if opened <= 0:
            raise Stop("the buy order did not open a position")

        # C. Sell the same size, reduce-only, through the fifth bid.
        bids, _ = await self.rb.book(coin)
        await self.send(steps, "close", coin, Order(asset.index, False, bids[4]["px"], format(opened, "f"),
                                                    reduce_only=True, tif="Gtc", cloid=new_cloid()))
        await self.cancel_leftovers(coin, asset)
        left = await self.position_after(coin, before + opened) - before
        steps.append({"step": "closed", "result": str(left)})

    async def limits(self, coin: str, asset, out: list) -> None:
        def record(test, expected, action, res, **extra):
            out.append({"test": test, "coin": coin, "request": safe_action(action), "answer": res["answer"],
                        "error": res["error"], "status": res["status"], "expected": expected,
                        "correct": None if res["status"] == "unknown" else res["status"] == "rejected", **extra})

        bids, asks = await self.rb.book(coin)
        for t in limit_orders(asset, bids, asks):
            order = t["order"]
            if order.reduce_only and await self.position(coin) != 0:
                out.append({"test": t["test"], "coin": coin, "correct": None, "error": "not run: a position is open"})
                continue
            res = await self.place(coin, order)
            record(t["test"], t["expected"], Place([order]), res, cloid=str(order.cloid))
            if res["status"] != "rejected":
                await self.cancel_leftovers(coin, asset)

        # Cancel the same order twice: the second answer is the test.
        px, cloid = bids[-1]["px"], new_cloid()
        res = await self.place(coin, Order(asset.index, True, px, size_for(ORDER_USDC, px, asset.sz_decimals), tif="Alo", cloid=cloid))
        first = await self.rb.cancel(asset.index, cloid) if res["status"] == "ok" else res
        if first["status"] != "ok":
            out.append({"test": "cancel an already cancelled order", "coin": coin, "correct": None,
                        "error": f"not run: setup failed: {first['error']}"})
            return
        res = await self.rb.cancel(asset.index, cloid)
        record("cancel an already cancelled order", "rejected: already cancelled",
               CancelByCloid([CancelByCloidItem(asset.index, cloid)]), res, cloid=str(cloid))

    async def cancel_leftovers(self, coin: str, asset) -> int:
        """Cancel open orders of this run only. Returns how many were found."""
        mine = {str(c): c for c in self.sent.get(coin, [])}
        rows = await self.rb.call(self.rb.info.frontend_open_orders(self.rb.account))
        found = [mine[r["cloid"]] for r in rows if r.get("cloid") in mine]
        for cloid in found:
            await self.rb.cancel(asset.index, cloid)
        return len(found)

    async def clean_up(self, coin: str, asset) -> dict:
        """Leave the coin as it was found: no order of this run, no position from it."""
        out = {"open_orders": None, "position_change": None}
        for _ in range(3):
            try:
                out["open_orders"] = await self.cancel_leftovers(coin, asset)
                extra = await self.position(coin) - self.before[coin]
                out["position_change"] = str(extra)
                if not out["open_orders"] and not extra:
                    break
                if extra:
                    bids, asks = await self.rb.book(coin)
                    px = (bids if extra > 0 else asks)[4]["px"]
                    await self.place(coin, Order(asset.index, extra < 0, px, format(abs(extra), "f"), reduce_only=True,
                                                 tif="Gtc", cloid=new_cloid()))
            except (*NET_ERRORS, IndexError, ValueError) as e:
                out["error"] = f"{type(e).__name__}: {e}"
            await asyncio.sleep(1)
        out["clean"] = out["open_orders"] == 0 and out["position_change"] is not None and Decimal(out["position_change"]) == 0
        return out


async def dry_run(rb: Riverbit, coins: list[str], assets: dict, report: dict) -> bool:
    ok = True
    for coin in coins:
        bids, asks = await rb.book(coin)
        asset, c = assets[coin], {"coin": coin, "index": assets[coin].index, "sz_decimals": assets[coin].sz_decimals}
        c.update(status=asset.raw.get("status"), bid_levels=len(bids), ask_levels=len(asks))
        if len(bids) >= 5 and len(asks) >= 5:
            def depth(levels):
                return sum(Decimal(lv["px"]) * Decimal(lv["sz"]) for lv in levels[:5])
            rest = Order(asset.index, True, bids[-1]["px"], size_for(ORDER_USDC, bids[-1]["px"], asset.sz_decimals), cloid=new_cloid())
            buy = Order(asset.index, True, asks[4]["px"], size_for(ORDER_USDC, asks[4]["px"], asset.sz_decimals), tif="Gtc", cloid=new_cloid())
            sell = Order(asset.index, False, bids[4]["px"], buy.size, reduce_only=True, tif="Gtc", cloid=new_cloid())
            c.update(best_bid=bids[0]["px"], best_ask=asks[0]["px"], bid_usdc_5=str(round(depth(bids), 2)),
                     ask_usdc_5=str(round(depth(asks), 2)), orders={"rest": rest.to_obj(), "open": buy.to_obj(), "close": sell.to_obj()})
            if coin == coins[0]:
                c["limit_tests"] = [{"test": t["test"], "expected": t["expected"], "order": t["order"].to_obj(),
                                     "usdc": str(round(Decimal(t["order"].price) * Decimal(t["order"].size), 2))}
                                    for t in limit_orders(asset, bids, asks)]
            c["ok"] = (asset.raw.get("status") == "active" and min(depth(bids), depth(asks)) > 3 * ORDER_USDC
                       and Decimal(rest.price) * Decimal(rest.size) > 10)
        else:
            c["ok"] = False
        ok = ok and c["ok"]
        report["coins"].append(c)
    return ok


def how_to_authorise(address: str | None) -> str:
    if not address:
        return "No API wallet key. Run: .venv/bin/python scripts/make_riverbit_key.py"
    return ("The API wallet is not authorised yet. A person must do this in a browser:\n"
            "  1. Claim test funds at https://pre.riverbit.io/faucet with a NEW wallet that holds nothing of value.\n"
            "  2. Open https://pre.riverbit.io/API with the same wallet, enter a name, and paste this address\n"
            f"     (do not press Generate): {address}\n"
            "  3. Keep the main account selected, set the validity to 7 days, and sign.\n"
            "Then run this script again.")


def save(report: dict) -> None:
    text = json.dumps(report, indent=2, default=str)
    (config.ROOT / "data").mkdir(exist_ok=True)
    (config.ROOT / "data" / "riverbit_report.json").write_text(text + "\n", encoding="utf-8")
    print(text)


async def run(coins: list[str], dry: bool) -> int:
    report = {"started": datetime.now(timezone.utc).isoformat(timespec="seconds"), "url": config.RIVERBIT_URL,
              "mode": "dry-run" if dry else "testnet", "coins": []}
    async with Riverbit() as rb:
        report["api_wallet"] = rb.address
        assets = await rb.assets()
        authorised = await rb.ready()
        report["authorised"] = authorised
        if dry:
            report["ok"] = await dry_run(rb, coins, assets, report)
            save(report)
            if not authorised:
                print(how_to_authorise(rb.address), file=sys.stderr)
            return 0 if report["ok"] else 1
        if not authorised:
            print(rb.not_ready, file=sys.stderr)
            print(how_to_authorise(rb.address), file=sys.stderr)
            return 2
        if store.killed():
            print("The kill switch is on (data/KILL): no orders sent.", file=sys.stderr)
            return 3
        report["main_wallet"] = rb.account
        task = Task(rb, report)
        for coin in coins:
            task.before[coin] = await task.position(coin)
            if task.before[coin]:
                print(f"{coin} already has an open position; close it or pick another coin.", file=sys.stderr)
                return 3
        report["limit_tests"] = []
        try:
            for i, coin in enumerate(coins):
                entry = {"coin": coin, "steps": []}
                report["coins"].append(entry)
                try:
                    try:
                        await task.trades(coin, assets[coin], entry["steps"])
                    except (*NET_ERRORS, Stop) as e:
                        entry["error"] = f"{type(e).__name__}: {e}"
                    if i == 0:
                        # The tests need a flat position, also when a trade step failed.
                        entry["cleanup_before_limits"] = await task.clean_up(coin, assets[coin])
                        try:
                            await task.limits(coin, assets[coin], report["limit_tests"])
                        except NET_ERRORS as e:
                            entry["limits_error"] = f"{type(e).__name__}: {e}"
                finally:
                    entry["cleanup"] = await task.clean_up(coin, assets[coin])
        finally:
            report["ok"] = (len(report["coins"]) == len(coins) and len(report["limit_tests"]) >= 5
                            and all("error" not in c and c.get("cleanup", {}).get("clean") for c in report["coins"])
                            and all(t["correct"] for t in report["limit_tests"]))
            save(report)
    return 0 if report["ok"] else 1


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("coins", nargs="*", type=str.upper, help=f"default XRP LINK; allowed: {' '.join(config.HEDGE_COINS)}")
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args()
    coins = list(dict.fromkeys(a.coins or ["XRP", "LINK"]))
    if bad := [c for c in coins if c not in config.HEDGE_COINS]:
        p.error(f"not allowed: {' '.join(bad)}; use {' '.join(config.HEDGE_COINS)}")
    try:
        sys.exit(asyncio.run(run(coins, a.dry_run)))
    except NET_ERRORS as e:
        sys.exit(f"stopped: {type(e).__name__}: {e}")


if __name__ == "__main__":
    main()
