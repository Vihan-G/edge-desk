# RiverBit testnet: test report

Project: Edge Desk. Environment: `https://pre-api.riverbit.io`, agent chain id 12589, Python SDK `riverbit_mm`.

## 1. Addresses

- API wallet: `0x08a0831494c1ef8462726b785dcc84c91c7d5dc0`
- Main wallet: TODO (the owner adds the public address)

## 2. Trading test (two markets)

**Not run: needs authorisation.** At 2026-12-18 20:21 UTC, `userRole` for the API wallet answered `missing`.

After the owner has claimed test funds and authorised the address, run:

```bash
.venv/bin/python scripts/riverbit_task.py XRP LINK
```

TODO: paste the JSON summary from `data/riverbit_report.json`.

`--dry-run` passed for XRP and LINK at 2026-12-18 20:21 UTC. It checked market status, five book levels, depth,
precision and order size, and sent no orders.

## 3. Limit tests

| Test | Expected | Exact answer | Correct |
|---|---|---|---|
| Order worth less than 10 USDC | rejected | not run: needs authorisation | |
| Size with too many decimals | rejected | not run: needs authorisation | |
| Price with too many decimals | rejected | not run: needs authorisation | |
| Post-only buy above the best ask | rejected | not run: needs authorisation | |
| Reduce-only order with no open position | rejected | not run: needs authorisation | |
| Cancel an already cancelled order | rejected | not run: needs authorisation | |

The requests (without signature) and the exact answers will be in `limit_tests` of `data/riverbit_report.json`.

## 4. Findings

All findings come from public read-only calls to `POST https://pre-api.riverbit.io/info` on 2026-12-18 (times in UTC).

### 4.1 `orderStatus` answers 404 for an unknown order, which breaks the SDK's reconciliation

Request (20:21:17):

```json
{"type":"orderStatus","user":"0x0000000000000000000000000000000000000001","oid":"0x46494e43000000000000000000000000"}
```

Answer, HTTP 404:

```json
{"code":"ORDER_HISTORY_NOT_FOUND","message":"Order not found in the recent 2000 status events available for this user."}
```

A numeric `oid` of 1 gives the same answer (20:18:05).

- Documented (API guide, section 9): the results are `order`, `unknownOid` or `legResult`. This 404 is not mentioned.
- Effect: `order_state()` in the SDK handles `{"status":"unknownOid"}`, but the 404 is raised as `HttpError`.
  `reconcile_unknown()` raised it when called with an unsigned order action that names this cloid (20:20:58):
  `HttpError: /info HTTP 404: {"code":"ORDER_HISTORY_NOT_FOUND",...}`.
- `wait_reconciled()` calls `reconcile_unknown()` in a loop and does not catch the error. So, from reading the code, it
  would stop at the first lookup instead of polling. That matters after a timeout, when the order may not be visible yet.
- Tested only with an address that has no orders. An account with history may answer differently.
- Suggestion: answer `unknownOid` as documented, or treat this 404 as `unknownOid` in the SDK. Our client does the latter.

### 4.2 `candleSnapshot` returns a partial candle for a finished hour if `endTime` falls inside it

Same request, only `endTime` changes (20:21:38 to 20:21:40):

```json
{"type":"candleSnapshot","req":{"coin":"BTC","interval":"1h","startTime":1797321600000,"endTime":1797323400000}}
```

| `endTime` | `T` in the answer | `c` | `l` | `v` | `n` |
|---|---|---|---|---|---|
| 1797321600000 (start of the hour) | 1797325199999 | 44093 | 44093 | 0.06408 | 4 |
| 1797323400000 (middle) | 1797325199999 | 43995 | 43791 | 2.01263 | 110 |
| 1797325199999 (end) | 1797325199999 | 44635 | 43791 | 5.02785 | 280 |

The hour was over two days earlier, and `T` claims the full hour each time, so a client cannot see that the candle was cut.
The API guide does not mention this. A 1m request with `endTime` inside the minute did return the whole minute.

Suggestion: return whole candles, or document that `endTime` cuts the last one.

### 4.3 Candles without trades are left out, and the next candle opens at the old price

Request (20:21:13):

```json
{"type":"candleSnapshot","req":{"coin":"BTC","interval":"1h","startTime":1797260400000,"endTime":1797321600000}}
```

Two consecutive rows of the answer are 16 hours apart (`t` 1797260400000, then 1797318000000). The second one has
`o` 48520, which is the close of the first one, and `l` 43990. The 1m request for a missing hour (`startTime`
1797264000000, `endTime` 1797267599999) answers `[]`.

In the last 168 hours, 83 hourly BTC candles were missing (20:20). XRP, BNB, UNI and ADA had none missing in 8 days.

- Effect: a client that treats the rows as evenly spaced gets wrong returns, volatility and correlations.
- The API guide describes `candleSnapshot` only as "Historical candles". This may be intended, but it is not documented.
- Suggestion: document it.

### 4.4 `fundingHistory` for an unknown coin answers 503, not 200 with `[]`

Request (20:21:15, repeated at 20:21:16 with the same answer):

```json
{"type":"fundingHistory","coin":"NOPE","startTime":1797618073642}
```

Answer, HTTP 503:

```json
{"code":"HISTORY_UNAVAILABLE","message":"Funding history temporarily unavailable."}
```

The same request for `BTC` (20:21:17) answered 200 with rows, so the service was up.

- Documented (API guide, section 10): "`fundingHistory` 200 with `[]`" for an unknown coin.
- Effect: "temporarily unavailable" invites a client to retry a request that cannot succeed.

### Checked, no difference found

`l2Book` for an unknown coin (404), `l2Book` with `nSigFigs` (501), `candleSnapshot` for an unknown coin (400), an
unknown type (400) and an invalid address (400) answered as documented.

### Seen but not reproduced

Before this test we saw `candleSnapshot` return something other than a list for a long BTC range. We did not keep the
answer. Later requests for 2 to 72 hours of 1m BTC candles, including four identical 72-hour ones, all answered 200 with
a list. One 24-hour request took 17 seconds; the same request right after it took 1.2 seconds. This is not a confirmed bug.

## 5. Where the agent got stuck

- Nothing that needs a signature could be tested before the owner authorised the API wallet.
- Finding 4.1 needed a workaround before orders could be reconciled safely.
- Unclear in the documentation: whether a reduce-only order that closes a position worth less than 10 USDC is exempt from
  the minimum order value.
