"""Riverbit testnet client: candles, mids, betas and minimum variance delta hedges.

Hedge result (hedge and close_hedge): mode 'paper' | 'testnet' | 'skipped', status 'filled' |
'partial' | 'unfilled' | 'rejected' | 'unknown' | 'skipped', coin, side, size, px (limit), avg_px,
filled, notional_usdc (signed), residual_usdc, beta, r2, reason, ref, plus cloid and oid on testnet.
On 'unknown' the order may have executed: filled, notional_usdc and residual_usdc are None.
"""

import asyncio
import math
import secrets
import statistics
import time
from decimal import ROUND_DOWN, ROUND_UP, Decimal

import httpx
from riverbit_mm import (
    TESTNET_CHAIN_ID, ActionRejected, CancelByCloid, CancelByCloidItem, Cloid, ExchangeClient, HttpError,
    InfoClient, Order, Place, RiverBitError, Signer, UnknownOutcome, wait_reconciled,
)

from . import config, store

TAG = "0x46494e43"          # every order id starts with this, so reviewers can find it
STEP_S = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}
CANDLE_TTL_S = 5.0
BETA_TTL_S = 900.0
BETA_HOURS = 168
MIN_PAIRS = 48              # hourly return pairs needed for a beta
MIN_R2 = 0.25               # a weaker proxy adds more risk than it removes
MAX_ORDER_USDC = Decimal(100)  # rule of the test programme
MIN_SIZE_USDC = Decimal(str(config.HEDGE_MIN_USDC)) * Decimal("1.01")  # the price may tick before the check


class RiverbitError(RuntimeError):
    pass


def new_cloid() -> Cloid:
    return Cloid.from_hex(TAG + secrets.token_hex(12))


def fill_grid(candles: dict[int, float], first: int, last: int, step: int) -> tuple[list, int, int]:
    """Closes on every step from first to last (candle start times), carrying the last close forward.

    Returns (rows of (ts_close, close), missing, missing at the end). Steps before the first known
    candle are dropped, because there is nothing to carry.
    """
    earlier = [t for t in candles if t < first]
    price = candles[max(earlier)] if earlier else None
    rows, missing, tail = [], 0, 0
    for t in range(first, last + 1, step):
        if t in candles:
            price, tail = candles[t], 0
        elif price is not None:
            missing, tail = missing + 1, tail + 1
        if price is not None:
            rows.append((float(t + step), price))
    return rows, missing, tail


def ols_beta(y: dict[int, float], x: dict[int, float], step: int = 3600) -> tuple[float, float, int]:
    """(beta, r2, pairs) of log returns of y on x.

    Only steps where both coins really traded at both ends count: carried prices would give zero
    returns on one side and one stale jump later, which biases beta.
    """
    ts = [t for t in y if t in x and t - step in y and t - step in x]
    if len(ts) < MIN_PAIRS:
        raise RiverbitError(f"only {len(ts)} common hourly returns, need {MIN_PAIRS}")
    ry = [math.log(y[t] / y[t - step]) for t in ts]
    rx = [math.log(x[t] / x[t - step]) for t in ts]
    my, mx = statistics.fmean(ry), statistics.fmean(rx)
    cov = sum((a - my) * (b - mx) for a, b in zip(ry, rx))
    vy, vx = sum((a - my) ** 2 for a in ry), sum((b - mx) ** 2 for b in rx)
    if vx <= 0 or vy <= 0:
        raise RiverbitError("no price variation")
    return cov / vx, cov * cov / (vx * vy), len(ts)


def hedge_target(usdc_delta: float, beta: float) -> float:
    """Signed USDC notional of the hedge coin that minimises the variance of the pair.

    Var(D*r_coin + H*r_hedge) is smallest at H = -D * cov(r_coin, r_hedge) / var(r_hedge), which is
    -D * beta for beta = the regression of coin ON hedge coin. So multiply by beta, never divide, and
    do not use the opposite regression.
    """
    return -usdc_delta * beta


def order_size(usdc: float, touch: str, sz_decimals: int) -> Decimal:
    """Size for this notional at the best price, which is what the exchange values it at.

    Rounded up, at least the minimum order with 1% to spare; one step less if that breaks the cap.
    """
    step, px = Decimal(1).scaleb(-sz_decimals), Decimal(touch)
    want = max(Decimal(str(usdc)), MIN_SIZE_USDC)
    size = (want / px).quantize(step, rounding=ROUND_UP)
    cap = Decimal(str(config.HEDGE_MAX_USDC))
    if size * px > cap:
        size = (cap / px).quantize(step, rounding=ROUND_DOWN)
    return size if size * px >= Decimal(str(config.HEDGE_MIN_USDC)) else Decimal(0)


def sweep(levels: list[dict], size: Decimal) -> tuple[Decimal, Decimal]:
    """(filled, average price) of taking size from these book levels."""
    left, paid = size, Decimal(0)
    for lv in levels:
        take = min(left, Decimal(lv["sz"]))
        left, paid = left - take, paid + take * Decimal(lv["px"])
    filled = size - left
    return filled, (paid / filled if filled else Decimal(0))


def safe_action(action) -> dict:
    """The action as sent, which holds no signature."""
    return action.to_obj()


class _Lookup:
    """InfoSource for reconciliation.

    The node answers 404 for an order it does not know yet. The SDK expects 'unknownOid' and would
    raise in the middle of reconciling, so translate it and keep polling.
    """

    def __init__(self, rb: "Riverbit"):
        self.rb = rb

    async def query(self, body):
        try:
            return await self.rb.call(self.rb.info.query(body))
        except HttpError as e:
            if body.get("type") == "orderStatus" and e.status == 404:
                return {"status": "unknownOid"}
            raise


class Riverbit:
    def __init__(self, http: httpx.AsyncClient | None = None):
        self.url = config.guard(config.RIVERBIT_URL)
        self.info = InfoClient(self.url, http_client=http, max_retries=3)
        self._http = http
        self._signer: Signer | None = None
        self._exchange: ExchangeClient | None = None
        self._sem = asyncio.Semaphore(2)
        self._order_lock = asyncio.Lock()
        self._cache: dict = {}
        self._locks: dict = {}
        self.account: str | None = None     # main wallet, known once the API wallet is authorised
        self.gaps: dict = {}                # (coin, interval) -> {missing, trailing, of}
        self.not_ready = ""
        key = config.secret("RIVERBIT_API_WALLET_KEY")
        if key:
            try:
                self._signer = Signer(key)
            except Exception:  # never let an error quote the key
                self.not_ready = "RIVERBIT_API_WALLET_KEY in .env is not a valid key"
        else:
            self.not_ready = "RIVERBIT_API_WALLET_KEY is not set"

    async def __aenter__(self) -> "Riverbit":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self.info.aclose()
        if self._exchange:
            await self._exchange.aclose()

    # -- reads ---------------------------------------------------------------------------------

    async def call(self, coro):
        """Await one request with at most two in flight."""
        async with self._sem:
            return await coro

    async def _cached(self, key, ttl: float, make):
        async with self._locks.setdefault(key, asyncio.Lock()):
            hit = self._cache.get(key)
            if hit and time.monotonic() - hit[0] < ttl:
                return hit[1]
            value = await make()
            self._cache[key] = (time.monotonic(), value)
            return value

    async def _candles(self, coin: str, interval: str, start: int, end: int) -> list[dict]:
        """Candle rows between two unix seconds. Retries errors and answers that are not candles.

        end must be the last second of a candle: the exchange cuts a candle that end falls into.
        """
        why = ""
        for attempt in range(3):
            if attempt:
                await asyncio.sleep(0.5 * 2 ** attempt)
            try:
                rows = await self.call(self.info.candle_snapshot(coin, interval, start * 1000, end * 1000 + 999))
            except HttpError as e:
                if 400 <= e.status < 500:
                    raise RiverbitError(f"{coin} {interval} candles: {e}") from None
                why = str(e)
                continue
            except (RiverBitError, httpx.HTTPError) as e:
                why = f"{type(e).__name__}: {e}"
                continue
            try:
                out = [{"t": int(r["t"]) // 1000, **{k: float(r[k]) for k in "ohlc"}} for r in rows]
                if isinstance(rows, list) and all(r[k] > 0 for r in out for k in "ohlc"):
                    return sorted(out, key=lambda r: r["t"])
                why = "malformed candles"
            except (TypeError, KeyError, ValueError):
                why = f"not a candle list: {str(rows)[:120]}"
        raise RiverbitError(f"{coin} {interval} candles failed after 3 tries: {why}")

    async def closes(self, coin: str, interval: str, n: int) -> list[tuple[float, float]]:
        """The last n completed closes as (ts_close, close), evenly spaced, oldest first.

        The exchange leaves out candles without trades. Those steps repeat the last close, and
        self.gaps counts them. Fewer than n rows come back only if history starts later.
        """
        step = STEP_S[interval]
        last = int(time.time()) // step * step - step  # start of the last completed candle
        first = last - (n - 1) * step

        async def load():
            start = first - max(5 * step, 3600)  # a little more, to have a close to carry
            rows = await self._candles(coin, interval, start, last + step - 1)
            return fill_grid({r["t"]: r["c"] for r in rows}, first, last, step)

        out, missing, tail = await self._cached(("closes", coin, interval, n, last), CANDLE_TTL_S, load)
        if not out:
            raise RiverbitError(f"no {interval} candles for {coin}")
        self.gaps[(coin, interval)] = {"missing": missing, "trailing": tail, "of": len(out)}
        self._cache = {k: v for k, v in self._cache.items()
                       if k[0] != "closes" or time.monotonic() - v[0] < CANDLE_TTL_S}
        return list(out)

    async def mid(self, coin: str) -> float:
        mids = await self._cached(("mids",), 1.0, lambda: self.call(self.info.query({"type": "allMids"})))
        if not isinstance(mids, dict) or coin not in mids:
            raise RiverbitError(f"no mid price for {coin}")
        return float(mids[coin])

    async def price_at(self, coin: str, ts: float) -> float:
        """Average price of the minute ending at ts, approximated by (o+h+l+c)/4 of its 1m candle.

        A minute without trades has no candle: once a later candle proves the minute is over, the
        close before it is used, if it is at most 10 minutes old.
        """
        start = math.ceil(ts / 60) * 60 - 60
        if time.time() < start + 60:
            raise RiverbitError(f"the {coin} minute ending at {ts:.0f} is not over yet")
        rows = await self._candles(coin, "1m", start - 600, start + 660)
        for r in rows:
            if r["t"] == start:
                return (r["o"] + r["h"] + r["l"] + r["c"]) / 4
        before = [r for r in rows if r["t"] < start]
        if before and any(r["t"] > start for r in rows):
            return before[-1]["c"]
        raise RiverbitError(f"no {coin} 1m candle for the minute ending at {ts:.0f} yet")

    async def _hourly(self, coin: str) -> dict[int, float]:
        async def load():
            end = int(time.time()) // 3600 * 3600
            rows = await self._candles(coin, "1h", end - (BETA_HOURS + 1) * 3600, end - 1)
            return {r["t"]: r["c"] for r in rows}
        return await self._cached(("hourly", coin), BETA_TTL_S, load)

    async def beta(self, coin: str, hedge_coin: str) -> float:
        """Regression slope of hourly log returns of coin on hedge_coin over about 7 days."""
        if coin == hedge_coin:
            return 1.0
        y, x = await asyncio.gather(self._hourly(coin), self._hourly(hedge_coin))
        return ols_beta(y, x)[0]

    async def best_hedge(self, coin: str) -> tuple[str, float, float]:
        """(hedge_coin, beta, r2): the coin itself if it may be hedged, else the best proxy by r2."""
        if coin in config.HEDGE_COINS:
            return coin, 1.0, 1.0
        y = await self._hourly(coin)
        found = []

        async def one(h):
            try:
                b, r2, _ = ols_beta(y, await self._hourly(h))
                found.append((h, b, r2))
            except RiverbitError:
                pass  # a coin without enough history is simply not a candidate

        await asyncio.gather(*(one(h) for h in config.HEDGE_COINS))
        if not found:
            raise RiverbitError(f"no hedge coin has enough common history with {coin}")
        return max(found, key=lambda f: f[2])

    async def book(self, coin: str) -> tuple[list[dict], list[dict]]:
        b = await self.call(self.info.l2_book(coin))
        try:
            bids, asks = b["levels"]
        except (TypeError, KeyError, ValueError):
            raise RiverbitError(f"malformed {coin} book") from None
        return bids, asks

    async def assets(self) -> dict:
        return await self._cached(("assets",), 3600.0, lambda: self.call(self.info.assets()))

    # -- account and orders --------------------------------------------------------------------

    @property
    def has_keys(self) -> bool:
        return self._signer is not None

    @property
    def address(self) -> str | None:
        return self._signer.address_lower if self._signer else None

    async def ready(self) -> bool:
        """True if the API wallet is authorised. Asked once (weight 60); a 'no' is kept 60 s."""
        if not self._signer:
            return False
        if self.account:
            return True

        async def ask():
            role = await self.call(self.info.user_role(self._signer.address))
            if role.get("role") != "agent":
                self.not_ready = f"API wallet {self.address} is not authorised (role: {str(role.get('role'))[:20]})"
                return False
            chain = await self.call(self.info.next_agent_chain_id())
            if chain != TESTNET_CHAIN_ID:
                raise config.NotTestnet(f"refusing chain id {chain}")
            self.account = role["data"]["user"]
            self._exchange = ExchangeClient(self.url, self._signer, chain_id=TESTNET_CHAIN_ID, http_client=self._http)
            return True

        try:
            return await self._cached(("role",), 60.0, ask)
        except (RiverBitError, httpx.HTTPError, AttributeError, KeyError, TypeError, ValueError) as e:
            self.not_ready = f"could not check the API wallet: {type(e).__name__}"
            return False

    async def submit(self, action, wait_s: float = 30.0) -> dict:
        """Send one signed action exactly once. Returns {status, answer, leg, error}.

        status: 'ok' | 'rejected' (nothing executed) | 'unknown'. An unknown outcome is looked up by
        order id for up to wait_s seconds and never sent again; 'found' is then the order state or None.
        """
        if not await self.ready():
            raise RiverbitError(self.not_ready)
        try:
            receipt = await self.call(self._exchange.post(action))
        except ActionRejected as e:
            return {"status": "rejected", "answer": e.response, "leg": None, "error": str(e)}
        except UnknownOutcome as e:
            out = {"status": "unknown", "answer": None, "leg": None, "error": e.reason, "found": None}
            try:
                rec = await wait_reconciled(_Lookup(self), self.account, e, timeout=wait_s, interval=1.0)
                states = rec.placed + rec.cancels
                if rec.targets_settled and states:
                    out["found"] = states[0]
            except (RiverBitError, httpx.HTTPError) as err:
                out["error"] += f"; lookup failed: {type(err).__name__}"
            return out
        leg = receipt.legs[0]
        return {"status": "rejected" if leg.error else "ok", "answer": receipt.raw, "leg": leg, "error": leg.error}

    async def place(self, order: Order) -> dict:
        if not str(order.cloid or "").startswith(TAG):
            raise ValueError(f"order ids must start with {TAG}")
        if Decimal(order.price) * Decimal(order.size) > MAX_ORDER_USDC:
            raise ValueError(f"order is above {MAX_ORDER_USDC} USDC")
        return await self.submit(Place([order]))

    async def cancel(self, asset: int, cloid: Cloid) -> dict:
        return await self.submit(CancelByCloid([CancelByCloidItem(asset, cloid)]))

    async def fills(self, oid: int) -> tuple[Decimal, Decimal]:
        """(size, average price) executed for one order."""
        rows = [f for f in await self.call(self.info.user_fills(self.account)) if f.get("oid") == oid]
        size = sum((Decimal(f["sz"]) for f in rows), Decimal(0))
        paid = sum((Decimal(f["sz"]) * Decimal(f["px"]) for f in rows), Decimal(0))
        return size, (paid / size if size else Decimal(0))

    async def _take(self, coin: str, buy: bool, size: Decimal, levels: list[dict], reduce_only: bool) -> dict:
        """Cross the book up to its 5th level, cancel what is left, report what was filled."""
        asset = (await self.assets())[coin]
        size = size.quantize(Decimal(1).scaleb(-asset.sz_decimals))
        px, cloid = levels[4]["px"], new_cloid()
        out = {"size": float(size), "px": float(px)}
        if not await self.ready():
            filled, avg = sweep(levels[:5], size)
            return {**out, "mode": "paper", "filled": float(filled), "avg_px": float(avg),
                    "reason": f"paper fill from the live book: {self.not_ready}"}

        out.update(mode="testnet", cloid=str(cloid), oid=None, filled=0.0, avg_px=None, reason="")
        order = Order(asset.index, buy, px, format(size, "f"), reduce_only=reduce_only, tif="Gtc", cloid=cloid)
        async with self._order_lock:
            res = await self.place(order)
            if res["status"] == "rejected":
                return {**out, "status": "rejected", "reason": f"rejected: {res['error']}"}
            if res["status"] == "unknown":
                if not res["found"]:
                    return {**out, "status": "unknown", "filled": None,
                            "reason": f"outcome unknown, not resent; check order {cloid}: {res['error']}"}
                oid, filled, avg, notes = res["found"].oid, Decimal(0), Decimal(0), ["found after a lost answer"]
            else:
                leg, notes = res["leg"], []
                oid, filled, avg = leg.oid, Decimal(leg.total_sz or 0), Decimal(leg.avg_px or 0)
            out["oid"] = oid
            if filled < size:
                done = await self.cancel(asset.index, cloid)
                ended = done["status"] == "ok" or (done["status"] == "unknown" and done["found"])
                # The remainder can fill before the cancel lands, so count the fills themselves.
                for _ in range(6):
                    try:
                        seen, seen_avg = await self.fills(oid)
                    except (RiverBitError, httpx.HTTPError):
                        seen = Decimal(-1)
                    if seen > filled:
                        filled, avg = seen, seen_avg
                    if filled >= size or (ended and seen == filled and filled > 0):
                        break
                    await asyncio.sleep(0.5)
                if filled < size:
                    notes.append("remainder cancelled" if ended else f"cancel not confirmed: {done['error']}")
        return {**out, "filled": float(filled), "avg_px": float(avg) if filled else None, "reason": "; ".join(notes)}

    async def hedge(self, coin: str, usdc_delta: float, ref: str) -> dict:
        """Offset usdc_delta of coin exposure (held by the option position) with a perp.

        residual_usdc is the coin exposure that stays unhedged. It ignores the noise of a proxy; see r2.
        """
        out = {"mode": "skipped", "status": "skipped", "coin": None, "side": None, "size": 0.0, "px": None,
               "avg_px": None, "filled": 0.0, "notional_usdc": 0.0, "residual_usdc": round(float(usdc_delta), 4),
               "beta": None, "r2": None, "reason": "", "ref": ref, "hedged_coin": coin}

        def skip(why):
            return {**out, "reason": why}

        if store.killed():
            return skip("kill switch is on")
        if not math.isfinite(usdc_delta):
            return skip("delta is not a number")
        if abs(usdc_delta) < 1e-9:
            return skip("no delta to hedge")
        try:
            h, beta, r2 = await self.best_hedge(coin)
            out.update(coin=h, beta=round(beta, 4), r2=round(r2, 4))
            if r2 < MIN_R2:
                return skip(f"best proxy {h} explains only {r2:.0%} of {coin} moves")
            target = hedge_target(usdc_delta, beta)
            out["side"] = "buy" if target > 0 else "sell"
            if abs(target) < config.HEDGE_MIN_USDC:
                return skip(f"hedge of {abs(target):.2f} USDC is below the {config.HEDGE_MIN_USDC:.0f} USDC minimum order")
            bids, asks = await self.book(h)
            levels = asks if target > 0 else bids
            if len(bids) < 5 or len(asks) < 5:
                return skip(f"{h} order book is too thin")
            size = order_size(abs(target), levels[0]["px"], (await self.assets())[h].sz_decimals)
            if not size:
                return skip(f"no {h} size fits between the minimum order and the hedge cap")
            if store.killed():
                return skip("kill switch is on")
        except (RiverbitError, RiverBitError, httpx.HTTPError) as e:
            return skip(f"hedge data unavailable: {e}")

        got = await self._take(h, target > 0, size, levels, reduce_only=False)
        out.update(got)
        if got["filled"] is None:
            return {**out, "notional_usdc": None, "residual_usdc": None}
        sign = 1 if target > 0 else -1
        notional = sign * got["filled"] * (got["avg_px"] or 0)
        out["notional_usdc"] = round(notional, 4)
        out["residual_usdc"] = round(usdc_delta + notional / beta, 4)
        out["status"] = got.get("status") or _status(got["filled"], got["size"])
        why = "direct hedge" if h == coin else f"{h} is the best proxy (beta {beta:.2f}, r2 {r2:.2f})"
        if abs(target) > config.HEDGE_MAX_USDC:
            why += f", capped at {config.HEDGE_MAX_USDC:.0f} USDC"
        out["reason"] = "; ".join(x for x in (why, got["reason"]) if x)
        return out

    async def close_hedge(self, hedge_result: dict) -> dict:
        """Close what hedge() filled with a reduce-only order. Allowed while the kill switch is on."""
        h = hedge_result
        out = {"mode": "skipped", "status": "skipped", "coin": h.get("coin"), "side": None, "size": 0.0, "px": None,
               "avg_px": None, "filled": 0.0, "notional_usdc": 0.0, "residual_usdc": 0.0, "remaining": 0.0,
               "pnl_usdc": 0.0, "reason": "", "ref": h.get("ref")}
        if h.get("filled") is None:
            return {**out, "status": "unknown", "remaining": None, "pnl_usdc": None,
                    "reason": f"the hedge outcome is unknown; check order {h.get('cloid')} first"}
        if not h["filled"]:
            return {**out, "reason": "nothing to close"}
        buy = h["side"] == "sell"
        size = Decimal(str(h["filled"]))
        out.update(side="buy" if buy else "sell", size=float(size), remaining=float(size),
                   residual_usdc=h["notional_usdc"])
        if h["mode"] == "testnet" and not await self.ready():
            # A paper close would hide a position that is still open.
            return {**out, "mode": "testnet", "status": "rejected", "reason": f"cannot close: {self.not_ready}"}
        try:
            bids, asks = await self.book(h["coin"])
            levels = asks if buy else bids
            if len(levels) < 5:
                return {**out, "reason": f"{h['coin']} order book is too thin, hedge still open"}
            if h["mode"] == "paper":  # never send an order for a position that was never opened
                await self.assets()
                filled, avg = sweep(levels[:5], size)
                got = {"mode": "paper", "size": float(size), "px": float(levels[4]["px"]), "filled": float(filled),
                       "avg_px": float(avg), "reason": "paper close from the live book"}
            else:
                got = await self._take(h["coin"], buy, size, levels, reduce_only=True)
        except (RiverbitError, RiverBitError, httpx.HTTPError) as e:
            return {**out, "reason": f"close failed, hedge still open: {e}"}
        out.update(got)
        if got["filled"] is None:
            return {**out, "notional_usdc": None, "residual_usdc": None, "remaining": None, "pnl_usdc": None}
        sign = 1 if buy else -1
        px = got["avg_px"] or 0.0
        left = float(size - Decimal(str(got["filled"])))
        out.update(notional_usdc=round(sign * got["filled"] * px, 4), remaining=left,
                   residual_usdc=round(-sign * left * h["avg_px"], 4),
                   pnl_usdc=round(-sign * got["filled"] * (px - h["avg_px"]), 6))
        out["status"] = got.get("status") or _status(got["filled"], got["size"])
        return out


def _status(filled: float, size: float) -> str:
    return "filled" if filled >= size else "partial" if filled > 0 else "unfilled"
