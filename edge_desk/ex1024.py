"""1024EX testnet client: market list, contract parser, books, signed orders.

Text in market titles and rules is data from the API. It is only ever matched
against the strict grammar below, never executed or followed.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import math
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from datetime import timezone as dtz
from zoneinfo import ZoneInfo

import httpx

from . import config

log = logging.getLogger(__name__)
API = "/api/v1/prediction"
ET = ZoneInfo("America/New_York")

# Approximate prior all-time highs, for "new all-time high by ..." markets. The rules name
# Binance's highest 1m candle but not the number. ETH traded at ~1,500 when this was written, so a
# 0.1% error here does not move the fair value away from ~0. Coins not listed do not parse.
ATH = {"ETH": 4953.73}

IOC, FOK = 2, 3


# ---------------------------------------------------------------- types


@dataclass
class Market:
    market_id: str
    question: str       # often only a fragment, e.g. "$500M"
    description: str    # normally the full question
    rules: str
    category: str
    collection: str
    multi: bool
    end_ts: float
    status: str         # lowercase, e.g. "active"
    raw: dict = field(default_factory=dict, repr=False)

    @property
    def title(self) -> str:
        return self.description or self.question


@dataclass
class Contract:
    coin: str
    kind: str                # above | below | between | touch
    strike: float | None     # None for up/down: the strike is the price at start_ts
    strike2: float | None
    start_ts: float | None
    end_ts: float
    avg_s: float
    yes_index: int


@dataclass
class Quote:
    yes_bid: float | None
    yes_ask: float | None
    no_bid: float | None
    no_ask: float | None
    yes_ask_size: float      # shares at the best ask
    no_ask_size: float
    ts: float


class Ex1024Error(RuntimeError):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"1024EX {status} {code}: {message}")
        self.status, self.code = status, code


class MissingKeys(RuntimeError):
    pass


class OrderUnknown(RuntimeError):
    """The order may or may not have been accepted. Never retry it under a new client id."""

    def __init__(self, client_id: str, why: str):
        super().__init__(f"order {client_id} has an unknown outcome ({why}); "
                         "retry only with the same client id")
        self.client_id = client_id


# ---------------------------------------------------------------- parser

_NAMES = {
    "BTC": "bitcoin|btc", "ETH": "ethereum|ether|eth", "SOL": "solana", "XRP": "ripple|xrp",
    "BNB": "binance coin|bnb", "LINK": "chainlink", "AVAX": "avalanche|avax", "SUI": "sui",
    "TRX": "tron|trx", "UNI": "uniswap", "ADA": "cardano", "ARB": "arbitrum",
    "DOGE": "dogecoin|doge", "DOT": "polkadot", "LTC": "litecoin|ltc", "NEAR": "near protocol",
    "AAVE": "aave", "OP": "optimism", "POL": "polygon",
}
# Tickers that are also ordinary words or names count only in capitals.
_CAPS = "SOL|LINK|UNI|ADA|ARB|DOT|NEAR|OP|POL"
_COIN = (r"\$?\b(?:" + "|".join(f"(?P<{c}>{n})" for c, n in _NAMES.items())
         + rf"|(?P<CAPS>(?-i:{_CAPS})))\b(?:\s*[/-]\s*USD[TC]?\b)?(?:['’]s)?")
_MONEY = r"(?:\$\s*)?(\d[\d,]*(?:\.\d+)?)\s*(k|m|mm|b|bn|t|million|billion|trillion|thousand)?(?![\w%]|\.\d)"
_PRE = r"^\s*(?:(?:will|is|does|can|the|spot|price|of)\s+)*"
_MID = (r"(?:\s+(?:the|spot|price|will|be|is|get|close|closes|closing|trade|trades|trading|go|goes|"
        r"finish|end|ends|settle|settles|at|and|or|a|an|new|make|makes|set|sets|daily|candle))*")
_MONTHS = ("january|february|march|april|may|june|july|august|september|october|november|december|"
           "jan|feb|mar|apr|jun|jul|aug|sept|sep|oct|nov|dec")
_TAIL = (r"(?:[\s,?.()-]|\b(?:on|by|before|at|in|the|end|of|this|year|month|week|day|today|tomorrow|"
         r"close|noon|midnight|utc|et|est|edt|am|pm|any|time|point|" + _MONTHS +
         r"|\d{1,2}(?::\d{2})?(?:am|pm|st|nd|rd|th)?|20\d\d)\b)*$")
_ABOVE = (r"(?:above|over|exceeds?|(?:greater|higher|more) than(?: or equal to)?|at least|"
          r"at or above|>=?|≥)")
_BELOW = r"(?:below|under|(?:less|lower) than(?: or equal to)?|at most|at or below|<=?|≤)"
_TOUCH = (r"(?:(?:reach|hit|touch)(?:es)?|(?:dip|drop|fall|crash|decline|rise|climb|surge|rally)s?"
          r"(?: (?:down|up))? to)")


def _rx(body: str) -> re.Pattern:
    return re.compile(_PRE + _COIN + _MID + r"\s+" + body + _TAIL, re.I)


_RX = {
    "between": _rx(rf"(?:between\s+)?{_MONEY}\s*(?:and|to|-|–|—)\s*{_MONEY}"),
    "above": _rx(rf"{_ABOVE}\s*{_MONEY}"),
    "below": _rx(rf"{_BELOW}\s*{_MONEY}"),
    "above2": _rx(rf"{_MONEY}\s+or\s+(?:higher|above|more|over)\b"),
    "below2": _rx(rf"{_MONEY}\s+or\s+(?:lower|below|less|under)\b"),
    "touch": _rx(rf"{_TOUCH}\s+{_MONEY}"),
    "ath": _rx(r"(?:hits?\s+|reach(?:es)?\s+)?(?:an?\s+)?(?:new\s+)?(?:all[- ]time high|ATH)\b"),
}
_UPDOWN = re.compile(_PRE + _COIN + r"\s+up or down\b", re.I)
_ANY_CANDLE = re.compile(r"\bany\b[^.]{0,80}\bcandle\b|\bat any (?:time|point)\b", re.I)
_DATE = re.compile(rf"\b({_MONTHS})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\b(?!:)(?:,?\s+(20\d\d))?", re.I)
_TIME = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*(?:in the\s+)?(ET|EST|EDT|UTC)\b|"
                   r"\b(noon|midnight)\s+(ET|EST|EDT|UTC)\b", re.I)
_AVG = re.compile(r"(\d+)[- ](second|minute|hour)s?\b[^.]{0,30}(?:time[- ]weighted|twap|average)", re.I)


def _coin(m: re.Match) -> str:
    return m["CAPS"] or next(c for c in _NAMES if m[c])


def _money(num: str, unit: str | None, coin: str) -> float | None:
    """Dollars, or None when the size can only be a valuation, not a coin price."""
    unit = (unit or "").lower()
    mult = {"": 1, "k": 1e3, "thousand": 1e3}.get(unit)
    if unit in ("m", "million") and coin == "BTC":
        mult = 1e6
    v = float(num.replace(",", "")) * mult if mult else 0
    return v if 0 < v <= 1e7 else None


def _times(text: str) -> set[tuple[int, int, str]]:
    out = set()
    for h, mi, ap, z, word, z2 in _TIME.findall(text):
        zone = "UTC" if (z or z2).upper() == "UTC" else "ET"
        if word:
            out.add((12 if word.lower() == "noon" else 24, 0, zone))
        elif mi or ap:
            hour = int(h) % 12 + (12 if ap.lower() == "pm" else 0) if ap else int(h)
            if hour < 24 and int(mi or 0) < 60:
                out.add((hour, int(mi or 0), zone))
    return out


def _deadline(title: str, rules: str, end_ts: float, touch: bool) -> float:
    """The date and time in the rules when both are clear and near endTime, else endTime."""
    def days(text: str) -> list[datetime]:
        out = []
        for mon, day, year in _DATE.findall(text):
            y = datetime.fromtimestamp(end_ts, dtz.utc).year
            month = [m[:3] for m in _MONTHS.split("|")[:12]].index(mon[:3].lower()) + 1
            for yy in ([int(year)] if year else [y - 1, y, y + 1]):
                try:
                    d = datetime(yy, month, int(day))
                except ValueError:
                    continue
                if abs(d.replace(tzinfo=dtz.utc).timestamp() - end_ts) < 3 * 86400:
                    out.append(d)
        return out

    dates = set(days(title)) or set(days(rules))
    times = _times(title) or _times(rules)
    if touch and len(times) > 1:
        times = {t for t in times if t[:2] == (23, 59)}  # a range: keep its end
    if len(dates) != 1 or len(times) != 1:
        return end_ts
    (h, mi, zone), d = times.pop(), dates.pop()
    d += timedelta(days=h // 24)
    return d.replace(hour=h % 24, minute=mi, tzinfo=dtz.utc if zone == "UTC" else ET).timestamp()


def _avg_s(rules: str) -> float:
    m = _AVG.search(rules)
    return float(m[1]) * {"second": 1, "minute": 60, "hour": 3600}[m[2].lower()] if m else 0.0


def _labels(m: Market) -> list[str]:
    rows = sorted(m.raw.get("outcomes") or [], key=lambda o: o.get("outcomeIndex", 0))
    return [str(o.get("label", "")).strip().lower() for o in rows]


def _parse_updown(m: Market, coin: str) -> Contract | None:
    window = (m.raw.get("metadata") or {}).get("window_seconds")
    if not isinstance(window, (int, float)) or not 60 <= window <= 7 * 86400:
        return None  # the start of the window is not known
    if not re.search(r"greater than or equal to", m.rules, re.I):
        return None
    labels = _labels(m)
    if labels and sorted(labels) != ["down", "up"]:
        return None
    # get_market() attaches the labels. Without them use index 0, which is Up on every one seen.
    return Contract(coin, "above", None, None, m.end_ts - window, m.end_ts, _avg_s(m.rules),
                    labels.index("up") if labels else 0)


def parse_contract(m: Market) -> Contract | None:
    """A coin price contract, or None. Strict: a title the grammar does not fully cover is None."""
    if m.end_ts <= 0:
        return None
    titles = [m.description, m.question]
    if "___" in m.collection:
        titles.append(re.sub(r"_{3,}", lambda _: m.question, m.collection))
    for title in titles:
        if len(title) > 300:
            continue  # never match a cut title: the part cut off could change its meaning
        title = re.sub(r"\s*\([A-Z]{2,5}\)", "", title).strip()  # "Bitcoin (BTC)"
        if u := _UPDOWN.match(title):
            return _parse_updown(m, _coin(u))
        if m.multi and _labels(m) != ["yes", "no"]:
            continue  # its outcomes are not a yes/no on one strike
        for key, rx in _RX.items():
            if hit := rx.match(title):
                return _build(m, key.rstrip("2"), hit, title)
    return None


def _build(m: Market, kind: str, hit: re.Match, title: str) -> Contract | None:
    coin, g, k2 = _coin(hit), hit.groups()[len(_NAMES) + 1:], None
    if kind == "ath":
        kind, k1 = "touch", ATH.get(coin)
    else:
        k1 = _money(g[0], g[1], coin)
        if kind == "between":
            k2 = _money(g[2], g[3], coin)
            # "$90-95k": the unit applies to both ends
            if k1 and k2 and not g[1] and g[3] and k1 < 1000 <= k2:
                k1 = _money(g[0], g[3], coin)
            if not k2 or not k1 or k1 >= k2:
                return None
    if not k1:
        return None
    by = re.search(r"\b(?:by|before|any (?:time|point))\b", title, re.I)
    if by or _ANY_CANDLE.search(m.rules):
        if kind == "between":
            return None  # "ever inside a range" is not a contract we can price
        kind = "touch"
    elif kind == "touch" and re.search(r"\bon\b", title, re.I):
        return None  # the barrier is live on one day only, not from now
    touch = kind == "touch"
    return Contract(coin, kind, k1, k2, None, _deadline(title, m.rules, m.end_ts, touch),
                    0.0 if touch else _avg_s(m.rules), 0)


# ---------------------------------------------------------------- client


def sign(secret: str, ts_ms: int | str, method: str, path: str, body: bytes = b"") -> str:
    """Lowercase hex HMAC-SHA256 over ts + METHOD + path (no query) + raw body."""
    payload = f"{ts_ms}{method.upper()}{path.split('?')[0]}".encode() + body
    return hmac.new(secret.encode("ascii"), payload, hashlib.sha256).hexdigest()


def _ts(iso: str | None) -> float:
    try:
        d = datetime.fromisoformat(iso or "")
    except ValueError:
        return 0.0
    return (d if d.tzinfo else d.replace(tzinfo=dtz.utc)).timestamp()


def to_market(raw: dict) -> Market:
    def s(k):
        return str(raw.get(k) or "").strip()
    return Market(s("marketId"), s("question"), s("description"), s("resolutionSpec"),
                  s("category").lower(), s("collectionName"),
                  s("marketType").upper() == "MULTI_OUTCOME", _ts(raw.get("endTime")),
                  s("status").lower(), raw)


def _best(book: dict, side: str) -> tuple[float | None, float]:
    """Best price and its size; does not rely on the order of the levels."""
    rows = [(float(x["price"]), float(x["amount"])) for x in book.get(side) or []]
    rows = [r for r in rows if 0 < r[0] < 1 and r[1] > 0]
    if not rows:
        return None, 0.0
    return (max if side == "bids" else min)(rows, key=lambda r: r[0])


def _outcome(m: Market, side: str) -> int:
    c = parse_contract(m)
    yes = c.yes_index if c else 0
    if side == "yes":
        return yes
    if side == "no" and (not m.multi or int(m.raw.get("numOutcomes") or 2) == 2):
        return 1 - yes
    raise ValueError(f"cannot buy side {side!r} of market {m.market_id}")


class Ex1024:
    # The prediction-market taker fee is not documented (llms-full.txt and the public market,
    # stats, depth and trades endpoints give no taker rate). The only hint is `creatorFeeBps` on
    # market objects: 50 on listed markets, 0 on the rolling 5-minute series. 1% of premium is a
    # conservative assumption, not a quoted rate.
    fee_rate = 0.01

    def __init__(self, http: httpx.AsyncClient | None = None):
        self.base = config.guard(config.EX1024_URL).rstrip("/")
        self._own = http is None
        self._http = http or httpx.AsyncClient(timeout=httpx.Timeout(15, connect=5))
        self._slots = asyncio.Semaphore(4)
        self._last_ts = 0
        self.backoff = 0.5

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        if self._own:
            await self._http.aclose()

    @property
    def has_keys(self) -> bool:
        return bool(config.secret("EX1024_API_KEY") and config.secret("EX1024_SECRET_KEY"))

    def _auth(self, method: str, path: str, body: bytes) -> dict:
        key, secret = config.secret("EX1024_API_KEY"), config.secret("EX1024_SECRET_KEY")
        missing = [n for n, v in (("EX1024_API_KEY", key), ("EX1024_SECRET_KEY", secret)) if not v]
        if missing:
            raise MissingKeys(f"set {' and '.join(missing)} in .env to trade on 1024EX testnet")
        # Signatures are single use, so two requests must never share a millisecond.
        self._last_ts = ts = max(int(time.time() * 1000), self._last_ts + 1)
        return {"X-API-KEY": key, "X-TIMESTAMP": str(ts),
                "X-SIGNATURE": sign(secret, ts, method, path, body)}

    async def _send(self, method: str, path: str, params: dict | None = None, body: bytes = b"",
                    auth: bool = False):
        """One request. Returns `data`, or raises Ex1024Error for anything but a success envelope."""
        url = config.guard(self.base + path)
        async with self._slots:
            headers = self._auth(method, path, body) if auth else {}
            if body:
                headers["Content-Type"] = "application/json"
            r = await self._http.request(method, url, params=params, content=body or None,
                                         headers=headers, follow_redirects=False)
        try:
            d = r.json()
        except ValueError:
            d = None
        if r.is_success and isinstance(d, dict) and d.get("success") is True and "data" in d:
            return d["data"]
        err = d.get("error") if isinstance(d, dict) else None
        err = err if isinstance(err, dict) else {}
        raise Ex1024Error(r.status_code, str(err.get("code") or "BAD_RESPONSE"),
                          str(err.get("message") or "not a success envelope")[:200])

    async def _get(self, path: str, params: dict | None = None, auth: bool = False):
        """GET with one retry on a transient failure."""
        try:
            return await self._send("GET", path, params, auth=auth)
        except httpx.TransportError:
            pass
        except Ex1024Error as e:
            if e.status != 429 and e.status < 500:
                raise
        await asyncio.sleep(self.backoff)
        return await self._send("GET", path, params, auth=auth)

    async def list_markets(self) -> list[Market]:
        """Every active market, plus the live rolling up/down windows, which the list omits."""
        async def page(n: int) -> dict:
            return await self._get(f"{API}/markets", {"status": "active", "pageSize": 100, "page": n})

        first, rolling = await asyncio.gather(page(1), self._rolling(), return_exceptions=True)
        if isinstance(first, BaseException):
            raise first
        if isinstance(rolling, BaseException):
            log.warning("rolling up/down markets unavailable: %s", rolling)
            rolling = []
        last = min(int(first["pagination"]["totalPages"]), 50)
        rest = await asyncio.gather(*(page(n) for n in range(2, last + 1)))
        found = {m.market_id: m for p in (first, *rest) for m in map(to_market, p["items"])}
        found.update((m.market_id, m) for m in rolling)  # these carry outcome labels
        return list(found.values())

    async def _rolling(self) -> list[Market]:
        d = await self._get(f"{API}/search/unified", {"q": "up or down", "limit": 25})
        ids = [str(x["marketId"]) for x in d.get("markets") or []
               if x.get("category") == "crypto" and _UPDOWN.match(str(x.get("question")))]
        out = await asyncio.gather(*map(self.get_market, ids), return_exceptions=True)
        for i, m in zip(ids, out):
            if isinstance(m, BaseException):
                log.warning("market %s skipped: %s", i, m)
        return [m for m in out if isinstance(m, Market)]

    async def get_market(self, market_id: str) -> Market:
        """Full detail. Multi-outcome markets also get their labels in raw["outcomes"]."""
        market_id = str(market_id).strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", market_id):
            raise ValueError("not a market id")
        raw = dict(await self._get(f"{API}/markets/{market_id}"))
        if str(raw.get("marketType")).upper() == "MULTI_OUTCOME":
            raw["outcomes"] = await self._get(f"{API}/markets/{raw['marketId']}/outcomes")
        return to_market(raw)

    async def quote(self, market: Market) -> Quote:
        """Best prices on both sides. Without a NO book, NO is implied from the YES book."""
        async def book(side: str) -> dict:
            return await self._get(f"{API}/markets/{market.market_id}/depth",
                                   {"outcomeIndex": _outcome(market, side)})

        yes, no = await asyncio.gather(book("yes"), book("no"), return_exceptions=True)
        if isinstance(yes, BaseException):
            raise yes
        (yb, yb_size), (ya, ya_size) = _best(yes, "bids"), _best(yes, "asks")
        if isinstance(no, ValueError):  # three or more outcomes: there is no NO to buy
            return Quote(yb, ya, None, None, ya_size, 0.0, time.time())
        if isinstance(no, BaseException):
            log.warning("NO book of %s unavailable: %s", market.market_id, no)
            no = {}
        (nb, _), (na, na_size) = _best(no, "bids"), _best(no, "asks")
        if na is None and yb is not None:
            na, na_size = round(1 - yb, 6), yb_size
        if nb is None and ya is not None:
            nb = round(1 - ya, 6)
        return Quote(yb, ya, nb, na, ya_size, na_size, time.time())

    async def place(self, market: Market, side: str, price: float, shares: int,
                    client_id: str) -> dict:
        """Buy `shares` of 'yes' or 'no' at `price` dollars or better, now or not at all.

        Returns the order dict (orderId, status, filledQty, ...). An unfilled order returns
        status "no_fill". Raises OrderUnknown if the exchange never confirmed either way.
        """
        if not self.has_keys:
            self._auth("POST", "", b"")  # raises, naming the missing variables
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", client_id or ""):
            raise ValueError("client_id must be 1-64 characters of A-Z a-z 0-9 _ -")
        if int(shares) != shares or shares < 1:
            raise ValueError("shares must be a whole number of at least 1")
        price_e6 = math.floor(price * 1000 + 1e-6) * 1000  # round down: never pay over the limit
        if not 1000 <= price_e6 <= 999000:
            raise ValueError("price must be between 0.001 and 0.999")
        if price_e6 * shares / 1e6 > config.MAX_TRADE_USDC + 1e-9:
            raise ValueError(f"order is over the {config.MAX_TRADE_USDC} USDC trade limit")
        order = {"marketId": market.market_id, "side": 0, "outcomeIndex": _outcome(market, side),
                 "priceE6": price_e6, "amount": int(shares), "clientOrderId": client_id}
        # An IOC without execType is a MARKET order that derives its own price cap. The binary route
        # accepts execType "limit"; the multi route does not, and there only a FOK keeps our price.
        if market.multi:
            path, order["orderType"] = f"{API}/multi-outcome/orders", FOK
        else:
            path = f"{API}/orders"
            order |= {"orderType": IOC, "execType": "limit"}
        body = json.dumps(order, separators=(",", ":")).encode()

        why = ""
        for attempt in range(3):  # same client id every time; each attempt is signed afresh
            if attempt:
                await asyncio.sleep(self.backoff * attempt)
            try:
                return await self._send("POST", path, body=body, auth=True)
            except httpx.TransportError as e:
                why = type(e).__name__
            except Ex1024Error as e:
                if e.code == "IOC_NO_FILL":
                    return {"orderId": None, "status": "no_fill", "filledQty": 0}
                if e.status == 409 or e.code == "ORDER_DUPLICATE_CLIENT_ID":
                    return await self._find_order(market, client_id, e.code)
                if e.status < 500 and e.code != "BAD_RESPONSE":
                    if attempt and e.status in (401, 429):
                        raise OrderUnknown(client_id, f"{why}, then {e.code}") from e
                    raise
                why = f"{e.status} {e.code}"
        raise OrderUnknown(client_id, why)

    async def _find_order(self, market: Market, client_id: str, why: str) -> dict:
        """The exchange already has this client id: return that order."""
        try:
            rows = await self._get(f"{API}/me/orders", {"marketId": market.market_id, "limit": 100},
                                   auth=True)
        except (httpx.TransportError, Ex1024Error) as e:
            raise OrderUnknown(client_id, f"{why}; lookup failed") from e
        for row in rows:
            if row.get("clientOrderId") == client_id:
                return row
        raise OrderUnknown(client_id, f"{why}; not in recent orders")
