# Architecture and module contract

Pure functions do the work; uAgents are thin wrappers. All times are UTC unix seconds (float).
Testnet only: every 1024EX and Riverbit URL goes through `config.guard`.

| Module | Owns |
|---|---|
| `config`, `store`, `pricing`, `risk` | limits, JSONL logs, kill switch, N(d2), risk decisions |
| `ex1024` | 1024EX client: market list, contract parser, books, signing, orders |
| `riverbit` | Riverbit client: candles, mids, betas, hedge orders |
| `news`, `llm` | RSS scout, reader, asi1 client |
| `fair` | market id -> fair probability (digital, touch or news) |
| `engine` | scan -> price -> risk -> execute -> hedge -> log, settle, replay |
| `agents/*` | fair_odds, risk_check (public); scout, reader, pricer, risk, executor, desk |

## Contracts

`ex1024.Market` (dataclass): `market_id:str, question:str, description:str, rules:str, category:str,
collection:str, multi:bool, end_ts:float, status:str, raw:dict`

`ex1024.Contract` (dataclass): `coin:str, kind:'above'|'below'|'between'|'touch', strike:float|None,
strike2:float|None, start_ts:float|None (up/down window start; strike is then None), end_ts:float,
avg_s:float (settlement averaging window), yes_index:int`

`ex1024.Quote` (dataclass): `yes_bid, yes_ask, no_bid, no_ask: float|None, yes_ask_size, no_ask_size: float, ts`

`async Ex1024(http=None)`: `list_markets()->list[Market]` (census plus the rolling up/down series),
`get_market(id)->Market`, `quote(market)->Quote`, `place(market, side, price, shares, client_id)->dict`,
`fee_rate:float`, `has_keys:bool`. `parse_contract(Market)->Contract|None` is a pure function.

`async Riverbit(http=None)`: `closes(coin, interval, n)->list[tuple[ts_close, close]]`, `mid(coin)->float`,
`price_at(coin, ts)->float` (average of the minute ending at ts), `beta(coin, hedge_coin)->float`,
`hedge(coin, usdc_delta, ref)->dict`, `has_keys:bool`, `async ready()->bool` (API wallet authorised).

`news.fetch()->list[dict]` `{title, source, url, published_ts}`;
`news.read(market, headlines, market_prob)->dict` `{prob, confidence, reason, headlines}`.
`llm.chat(messages, **kw)->str|None` (None when ASI1_API_KEY is not set or the call fails).
