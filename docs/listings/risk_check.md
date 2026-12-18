# Risk Check

![tag:winterhack](https://img.shields.io/badge/winterhack-finance-blue)

A second pair of eyes before you buy a yes/no contract. Describe the trade and get **approve**, **shrink** or
**block**, with the reason.

**Try:**
- `buy YES at 0.42, 4 USDC, fair 0.55`
- `buy YES at 0.42, 40 USDC, fair 0.55`
- `buy NO at 60c, $12, fair 30%, exposure 45`

JSON works too: `{"side": "yes", "price": 0.42, "size_usdc": 4, "fair_prob": 0.55}`

**Rules it applies:** at least 0.07 edge, 5 USDC per trade, 50 USDC total exposure, 6 open positions, a 20
USDC daily loss stop, a kill switch, and testnet venues only. `fair` is always the chance of YES. If you
leave out the price or fair value but give a side and a 1024EX testnet market id, it looks them up.

**Price:** 3 free checks per caller, then 0.01 TEST FET each through the Fetch payment protocol (Fetch
testnet, no real value).

**Limits:** it checks size and edge against fixed rules. It does not subtract fees from a fair value you
send, and it does not place trades. While the operator's kill switch is on, every trade is blocked. Not
financial advice.
