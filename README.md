# Edge Desk

Testnet trading agents you can talk to in ASI:One. They price yes/no coin contracts as digital options,
check every trade against fixed risk limits, and explain each decision from their logs.

Built for AgentVerse Winterhack (Fetch.ai), Finance track. **Testnet only. Not financial advice.**

**[Watch the demo video](https://github.com/Vihan-G/edge-desk/releases/download/demo/edge-desk-demo.mp4)** (2:32, run locally, with a computer-generated voice)

## The agents

| Agent | What you send | What you get | Address |
|---|---|---|---|
| **Edge Desk** | `scan`, `why this trade`, `show risk` | A market scan, with the reason for every trade or non-trade | `agent1q0ez37hgga62arlls3xxpajtcjdjm3vmawht55sq4zlq0y3yddh5xzysh92` |
| **Fair Odds** | `live`, or a 1024EX testnet market id | A fair YES probability, a confidence and a one-line reason | `agent1q2873depwgttg0wvpp6utqea6ncmdvmpf9uhqxxa5r06ayq93l4h54872sp` |
| **Risk Check** | `buy YES at 0.42, 4 USDC, fair 0.55` | Approve, shrink or block, with the reason | `agent1q22gjwrmx2qxa0ktwsze7utvlrhp9azml9zz27uq248gk5f7px2927geq5a` |

All three use the Fetch chat protocol over an Agentverse mailbox. Fair Odds and Risk Check also use the
Fetch payment protocol: each caller gets 3 free answers, then pays 0.01 TEST FET per answer. Payments are
verified on the Fetch test ledger, and each transaction hash is accepted once.

Addresses come from `AGENT_SEED`, so your own copy will have different ones.

## Architecture

```
ASI:One chat
     |  (Agentverse mailbox, chat protocol)
     v
 Edge Desk --> Scout --> Reader --> Pricer --> Risk --> Executor --> Edge Desk
                 |          |          |         |          |
              markets,   headlines  P = N(d2)  limits,   1024EX order,
              RSS feeds  -> odds    + EWMA vol kill      Riverbit hedge
                                               switch

 Fair Odds  (public, paid)  -- same pricing code
 Risk Check (public, paid)  -- same risk code
```

- **Scout** loads live 1024EX testnet markets and free RSS headlines.
- **Reader** starts from the market price and lets relevant headlines move it by a capped amount. It uses
  ASI:One when a key is set, and simple keyword rules otherwise.
- **Pricer** treats coin contracts as digital options, P = N(d2), with zero rates and EWMA volatility from
  Riverbit testnet candles. "Will it ever touch X" contracts use a one-touch formula.
- **Risk** approves, shrinks or blocks.
- **Executor** places the trade, hedges its coin exposure on Riverbit and logs both. Without 1024EX keys,
  trades are paper trades filled against the live testnet order book.

Edge Desk and its five pipeline agents run in one process. Only Edge Desk is public. Module details are in
[docs/architecture.md](docs/architecture.md).

## Limits the desk cannot exceed

| Rule | Value |
|---|---|
| Minimum edge after fees | 0.07 per $1 contract |
| Size per trade | 5 USDC |
| Total exposure, premium plus hedge | 50 USDC |
| Open positions | 6 |
| Daily loss stop | 20 USDC |

Trading URLs are checked against a list of testnet hosts, and anything else is refused. Anyone in the chat
can hit the kill switch. Only the owner can restart trading.

## Setup

Needs Python 3.12.

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp .env.example .env
.venv/bin/python scripts/make_agent_seed.py      # generates AGENT_SEED
```

| `.env` key | Needed for | Without it |
|---|---|---|
| `AGENT_SEED` | Starting any agent | The agents do not start |
| `ASI1_API_KEY` | News reasoning and free-form questions | Keyword rules and logged figures |
| `EX1024_API_KEY`, `EX1024_SECRET_KEY` | 1024EX testnet orders | Paper trades |
| `RIVERBIT_API_WALLET_KEY` | Riverbit testnet hedges, once the wallet is authorised | No testnet hedge orders |

Use testnet credentials only, and never commit `.env`.

## Run

Use one terminal per agent:

```bash
.venv/bin/python -m edge_desk.agents.desk
.venv/bin/python -m edge_desk.agents.fair_odds
.venv/bin/python -m edge_desk.agents.risk_check
```

Connect each mailbox once: open the "Agent inspector" link from that agent's log, sign in to Agentverse,
then choose **Connect** > **Mailbox**. After that, message the agent by its address in ASI:One.

To try the desk without a mailbox:

```bash
.venv/bin/python scripts/e2e_chat.py "scan" "why this trade?" "show risk"
```

Always pass your own prompts to that script. Its default list includes `kill switch`, which turns on the
real one.

### Other commands

```bash
.venv/bin/python -m pytest -q                            # tests
.venv/bin/python -m edge_desk.kill status                # kill switch: on | off | status
.venv/bin/python scripts/backtest.py                     # score the pricer on finished windows
.venv/bin/python -m edge_desk.tape record --minutes 12   # record live testnet data
.venv/bin/python -m edge_desk.tape replay                # rerun the desk on the recording
```

A 12-minute recording is included in `demo/`. Replay uses no keys and no network, and it obeys the kill switch, so no trades
appear while the switch is on.

## Results so far

- Live scans on December 18 covered about 635 markets, priced 6 or 7 of them and took roughly 10 to 20 seconds.
  In one hour it ran 66 scans and 55 made **no trade**. The desk is meant to sit out when prices look fair.
- The other 11 scans each opened a **paper** trade. By 4:36 PM PT, 9 had settled: 7 won, 2 lost, +64.16 USDC on
  paper. That is one hour on one coin, with fills assumed at the quoted testnet prices, so it is not evidence
  of profit.
- On 47 finished Bitcoin 5-minute windows (188 prices), the pricer's Brier score was **0.161**. A coin flip
  scores 0.250 and lower is better. This is a small sample with four prices per window. It measures the
  probabilities, not trading profit.

## Known limits

- Chat through ASI:One has not been tested yet: the Agentverse mailboxes still have to be connected. The same
  chat protocol has been tested locally with `scripts/e2e_chat.py`.
- The Riverbit order test has not been run, because the API wallet was not authorised. The read-only
  findings are in [docs/riverbit-bug-report.md](docs/riverbit-bug-report.md).
- News search (The GDELT Project) is often rate-limited. When it fails, the desk carries on with the RSS
  headlines.
- In the last minute of a contract, price differences between venues dominate, so confidence is lowered.
