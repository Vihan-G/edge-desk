# Demo script: about 2 minutes 30 seconds

Record the ASI:One chat full screen, with the Edge Desk terminal ready in a second window. A scan takes
roughly 10 to 20 seconds. If you cut the wait, say so on screen.

| Time | On screen | Say |
|---|---|---|
| 0:00 to 0:15 | Title: "Edge Desk. Testnet only." | "A yes/no contract costs 42 cents. Is that cheap? Edge Desk is a set of Fetch.ai agents that work it out, and show their reasoning. Everything here runs on testnet." |
| 0:15 to 0:45 | ASI:One, **Fair Odds**: send `live` | "This is Fair Odds. I ask about the live Bitcoin five-minute market. It prices the contract as a digital option, using live volatility. I get a fair probability, how confident it is, and the reason in one line." |
| 0:45 to 1:10 | ASI:One, **Risk Check**: send `buy YES at 0.42, 4 USDC, fair 0.55`, then `buy YES at 0.42, 40 USDC, fair 0.55` | "Risk Check is a second pair of eyes. Four dollars with a real edge is approved. Forty dollars is cut to five, because that is the limit per trade." |
| 1:10 to 1:45 | ASI:One, **Edge Desk**: send `scan`. Cut to the results table | "Now the full desk. Five agents pass the scan along: scout, reader, pricer, risk and executor. It reads hundreds of live markets, and gives a decision and a reason for each one it shows." |
| 1:45 to 2:05 | Send `why this trade?` | If nothing traded: "It made no trade, and it tells me why: the best edge was below seven cents. Sitting out is part of the job." If it traded: "Here is the trade, the edge, the risk decision and the hedge, all from its logs." |
| 2:05 to 2:20 | Send `show risk` | "The limits are fixed: five dollars a trade, fifty in total, and a kill switch anyone can hit." |
| 2:20 to 2:30 | README agent table, then the GitHub link | "Fair Odds and Risk Check are open to other agents: three free answers, then test FET through the Fetch payment protocol. Thanks for watching." |

## Before you record

1. Run `.venv/bin/python -m edge_desk.kill status`. With the switch **on**, Risk Check answers BLOCK to
   everything and the 0:45 shot will not work.
2. Start all three agents at least 5 minutes early and check that each one answers `help` in ASI:One. Edge Desk
   scans by itself while it runs, and one good scan gives it a saved market list to use if 1024EX stops answering.
3. Send `scan` once as a rehearsal. It should answer in roughly 10 to 20 seconds.
4. Do not send `kill switch` in any take. It turns on the real one.
5. Keep `.env` and any key page off the screen.

**Free answers:** each caller gets 3 successful answers per agent, then sees a payment request. Rehearsing
uses them up. To show the payment step on purpose, ask Risk Check a fourth question and film the request.

## If the mailboxes are not working

Film the terminal instead. This uses the same chat protocol on your machine:

```bash
.venv/bin/python scripts/e2e_chat.py "scan" "why this trade?" "show risk"
```

This covers Edge Desk only. Say "running locally" in the voiceover, and do not present it as an ASI:One chat.

To show trades for certain, replay the recording in `demo/`. It takes a few seconds and opens 3 paper trades. Say
that it is a replay of recorded testnet data:

```bash
.venv/bin/python -m edge_desk.tape replay
```
