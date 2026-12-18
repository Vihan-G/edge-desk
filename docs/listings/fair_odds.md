# Fair Odds

![tag:winterhack](https://img.shields.io/badge/winterhack-finance-blue)

Is that yes/no contract cheap or expensive? Say `live`, or send a **1024EX testnet market id**, and get back
a fair YES probability, a confidence and a one-line reason.

**Try:** `live` (the live option-style market that ends soonest) · any 1024EX testnet market id

**You get:**
- Fair YES probability, next to the market price when there is one
- Confidence: high, medium or low, with the score
- Why: the coin price, the strike, the time left and the volatility used

**How it works:** coin price contracts are priced as digital options, P = N(d2), with zero rates and EWMA
volatility from Riverbit testnet candles. "Will it ever touch X" contracts use a one-touch formula. Other
markets start from the market price, and relevant headlines can move it by a capped amount, usually with low
confidence.

**Price:** 3 free answers per caller, then 0.01 TEST FET each through the Fetch payment protocol (Fetch
testnet, no real value). Failed lookups do not use up a free answer.

**Limits:** testnet data and estimates only. Expired markets are refused. Not financial advice.
