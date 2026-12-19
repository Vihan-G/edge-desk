# Submission text

Paste the parts the form asks for.

**Project name:** Edge Desk

**Track:** Finance

**One line:** A testnet trading desk you can talk to: it prices yes/no coin contracts as options, trades only
on a real edge, and explains every decision.

## Short description

Yes/no contracts look simple, but it is hard to tell whether 42 cents is cheap. Edge Desk answers that in an
ASI:One chat. It scans live 1024EX testnet markets, prices coin contracts as digital options, and trades only
when the edge is at least 0.07 after fees. Ask "why this trade" and it answers from its logs, including when
the answer is "no trade, and here is the rule that stopped it".

## What it does

- **Edge Desk** runs a pipeline of five agents: scout, reader, pricer, risk and executor.
- **Fair Odds** gives any agent or person a fair probability, a confidence and a one-line reason for a
  1024EX testnet market.
- **Risk Check** approves, shrinks or blocks a proposed trade, and says why.

Fair Odds and Risk Check are separate public agents, so other agents can use them. Each caller gets 3 free
answers, then pays 0.01 TEST FET per answer through the Fetch payment protocol.

## How we built it

- **Agents:** Python uAgents with the Fetch chat and payment protocols and Agentverse mailboxes.
- **Pricing:** P = N(d2) with EWMA volatility from Riverbit testnet candles, plus a one-touch formula for
  "will it ever reach X" contracts.
- **News:** RSS headlines can move a probability only by a capped amount, so a headline that tries to
  instruct the agent cannot take over a trade.
- **Language model:** ASI:One reads the news and answers free-form questions. If a number in its answer
  cannot be matched to the logs, the desk shows the logged figures instead.
- **Safety:** testnet hosts only, 5 USDC per trade, 50 USDC total exposure, a daily loss stop and a kill
  switch.

## Results, stated plainly

- Live scans on December 18 covered about 635 markets, priced 6 or 7 and took roughly 10 to 20 seconds. In one
  hour, 55 of 66 scans made no trade, because nothing cleared the bar.
- The other 11 each opened a paper trade. By 4:36 PM PT, 9 had settled: 7 won, 2 lost, +64.16 USDC on paper. That is
  one hour on one coin, with fills assumed at the quoted testnet prices, so it is not evidence of profit.
- On 47 finished Bitcoin 5-minute windows (188 prices), the Brier score was 0.161, against 0.250 for a coin
  flip. The sample is small, and it measures probabilities rather than profit.
- No order has been placed on either testnet yet. Without exchange keys the desk makes paper trades against
  the live testnet order book.

## What was hard

News search was rate-limited and slow, so it must never hold up a scan. Testnet price history also has gaps,
which distort volatility if you assume evenly spaced candles. We wrote up four reproducible Riverbit API
findings in `docs/riverbit-bug-report.md`.

## What's next

Run the signed Riverbit order tests, score the pricer on more markets, and let other agents subscribe to
Fair Odds.

## Links

- GitHub: https://github.com/Vihan-G/edge-desk
- Demo video (2 to 3 minutes): TODO
- Agentverse profiles: TODO Edge Desk, TODO Fair Odds, TODO Risk Check
