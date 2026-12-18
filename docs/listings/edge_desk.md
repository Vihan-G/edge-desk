# Edge Desk

![tag:winterhack](https://img.shields.io/badge/winterhack-finance-blue)

A testnet trading desk you can talk to. It prices yes/no coin contracts as digital options, trades only when
the edge is at least 0.07 after fees, and explains each decision from its logs.

**Try:** `scan` · `why this trade` · `show risk` · `stats`

A scan usually takes 10 to 20 seconds. If nothing clears the bar it makes no trade, and `why this trade` tells you
what came closest and which rule stopped it.

**Safety:** testnet only, 5 USDC per trade, 50 USDC exposure, 6 positions, 20 USDC daily loss stop. Anyone
can say `kill switch` to stop new trades; only the owner can restart trading.

Without exchange keys, trades are paper trades against the live testnet order book and are labelled as paper.
Not financial advice.
