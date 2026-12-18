"""Talk to the desk over the real chat protocol, in one process, with no mailbox needed.

  python scripts/e2e_chat.py "scan" "why this trade" "show risk"
Logs go to data/e2e, so test traffic never counts in the live stats.
"""

import asyncio
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from edge_desk import config  # noqa: E402

os.environ["EDGE_DATA_DIR"] = str(config.ROOT / "data" / "e2e")
os.environ["DESK_AUTOSCAN"] = "0"

from uagents import Agent, Protocol  # noqa: E402
from edge_desk.agents import common, desk  # noqa: E402

PROMPTS = sys.argv[1:] or ["hi", "scan", "why this trade?", "show risk", "kill switch", "scan", "resume", "stats"]


async def main() -> int:
    agents = desk.build()
    common.PORTS["e2e-client"] = 8120
    client: Agent = common.make_agent("e2e-client", public=False)
    chat, inbox, ready = Protocol(spec=common.chat_protocol_spec), asyncio.Queue(), asyncio.Event()
    ctxs = {}

    @client.on_event("startup")
    async def start(ctx):
        ctxs["c"] = ctx
        ready.set()

    @chat.on_message(common.ChatMessage)
    async def reply(ctx, sender, msg):
        await inbox.put(msg.text())

    @chat.on_message(common.ChatAcknowledgement)
    async def ack(ctx, sender, msg):
        pass

    client.include(chat)
    serving = asyncio.ensure_future(desk.serve([*agents, client]))
    await asyncio.wait_for(ready.wait(), 20)
    failed = 0
    for p in PROMPTS:
        t0 = time.monotonic()
        await ctxs["c"].send(agents[0].address, common.chat_message(p))
        get = asyncio.ensure_future(inbox.get())
        await asyncio.wait({get, serving}, timeout=130, return_when=asyncio.FIRST_COMPLETED)
        if not get.done():
            print(f"\n>>> {p}\nNO REPLY" + (f": {serving.exception()!r}" if serving.done() else ""))
            failed += 1
            break
        print(f"\n>>> {p}   [{time.monotonic() - t0:.1f}s]\n{get.result()}", flush=True)
    return failed


loop = asyncio.new_event_loop()
asyncio.set_event_loop(loop)
code = loop.run_until_complete(main())
sys.stdout.flush()
os._exit(code)  # uagents cannot cancel several agents in one loop cleanly
