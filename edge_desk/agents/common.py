"""Shared uAgent plumbing: identity, chat protocol, seller payments and call logging."""

import re
import time
import uuid
from typing import Awaitable, Callable

from uagents import Agent, Context, Protocol
from uagents.registration import AlmanacApiRegistrationPolicy
from uagents_core.contrib.protocols.chat import (
    ChatAcknowledgement, ChatMessage, EndSessionContent, TextContent, chat_protocol_spec,
)
from uagents_core.contrib.protocols.payment import (
    CancelPayment, CommitPayment, CompletePayment, Funds, RejectPayment, RequestPayment, payment_protocol_spec,
)

from .. import config, payments, store

PORTS = {"fair-odds": 8101, "risk-check": 8102, "edge-desk": 8103}
PRICE_FET = 0.01
FREE_CALLS = 3
PAY_DEADLINE_S = 600

# A handler takes (text, sender) and returns (answer, log fields). Log fields never include raw text.
Handler = Callable[[str, str], Awaitable[tuple[str, dict]]]


def make_agent(name: str, *, public: bool = True, description: str = "", readme: str | None = None,
               concurrent: bool = False) -> Agent:
    seed = config.secret("AGENT_SEED")
    if not seed:
        raise SystemExit("AGENT_SEED is not set in .env: run python scripts/make_agent_seed.py")
    return Agent(
        name=name, seed=f"{seed}:{name}", port=PORTS.get(name, 8110), host="127.0.0.1",
        mailbox=public, network="testnet", description=description,
        readme_path=str(config.ROOT / readme) if readme else None,
        # The default policy also registers on chain and calls the testnet faucet by itself.
        registration_policy=AlmanacApiRegistrationPolicy(),
        report_events=False, enable_agent_inspector=public, handle_messages_concurrently=concurrent,
    )


def chat_message(text: str, end: bool = False) -> ChatMessage:
    return ChatMessage(content=[TextContent(text)] + ([EndSessionContent()] if end else []))


def clean(text: str) -> str:
    """Drop the @agent1... mention that ASI:One puts in front of a message."""
    return re.sub(r"@?(test-)?agent1[a-z0-9]{20,}", " ", text or "").strip()


def served(service: str, caller: str) -> int:
    return sum(1 for c in store.read("calls") if c.get("service") == service and c.get("caller") == caller and c.get("ok"))


async def answer(ctx: Context, service: str, sender: str, text: str, handler: Handler, paid: bool = False) -> None:
    t0 = time.monotonic()
    try:
        reply, fields = await handler(text, sender)
        ok = fields.pop("ok", True)
    except Exception as e:
        ctx.logger.exception("handler failed")
        reply, fields, ok = f"Sorry, I could not answer that: {type(e).__name__}.", {"error": type(e).__name__}, False
    store.append("calls", {"service": service, "caller": sender, "ok": ok, "paid": paid,
                           "ms": round((time.monotonic() - t0) * 1000), **fields})
    await ctx.send(sender, chat_message(reply))


def attach_chat(agent: Agent, service: str, handler: Handler, charge: bool = False) -> None:
    """Chat protocol, plus the payment protocol (seller role) when charge is set."""
    chat = Protocol(spec=chat_protocol_spec)
    pending: dict[str, dict] = {}  # reference -> {sender, text, expires}

    @chat.on_message(ChatMessage)
    async def on_chat(ctx: Context, sender: str, msg: ChatMessage):
        await ctx.send(sender, ChatAcknowledgement(acknowledged_msg_id=msg.msg_id))
        text = clean(msg.text())
        if not text:
            return
        if charge and served(service, sender) >= FREE_CALLS:
            now = time.time()
            for ref in [r for r, p in pending.items() if p["expires"] < now or p["sender"] == sender]:
                del pending[ref]
            ref = uuid.uuid4().hex
            pending[ref] = {"sender": sender, "text": text, "expires": now + PAY_DEADLINE_S}
            await ctx.send(sender, RequestPayment(
                accepted_funds=[Funds(amount=str(PRICE_FET), currency="FET", payment_method="fet_direct")],
                recipient=str(agent.wallet.address()), deadline_seconds=PAY_DEADLINE_S, reference=ref,
                description=f"{service}: one answer, paid in TEST FET on the Fetch testnet (no real value)",
                metadata={"fet_network": "stable-testnet", "mainnet": "false",
                          "provider_agent_wallet": str(agent.wallet.address())}))
            return
        await answer(ctx, service, sender, text, handler)

    @chat.on_message(ChatAcknowledgement)
    async def on_ack(ctx: Context, sender: str, msg: ChatAcknowledgement):
        pass

    agent.include(chat, publish_manifest=True)
    if not charge:
        return

    pay = Protocol(spec=payment_protocol_spec, role="seller")

    @pay.on_message(CommitPayment)
    async def on_commit(ctx: Context, sender: str, msg: CommitPayment):
        # Some buyers omit the reference; each sender has at most one pending request.
        ref = msg.reference if msg.reference in pending else next(
            (r for r, p in pending.items() if p["sender"] == sender), None)
        p = pending.get(ref) if ref else None
        if not p or p["sender"] != sender or p["expires"] < time.time():
            await ctx.send(sender, CancelPayment(transaction_id=msg.transaction_id, reason="no open payment request"))
            return
        if msg.funds.currency.upper() != "FET" or msg.funds.payment_method != "fet_direct":
            await ctx.send(sender, CancelPayment(transaction_id=msg.transaction_id, reason="only test FET is accepted"))
            return
        ok, why = await payments.verify(msg.transaction_id, str(agent.wallet.address()), PRICE_FET)
        if not ok:
            await ctx.send(sender, CancelPayment(transaction_id=msg.transaction_id, reason=why))
            return
        pending.pop(ref, None)
        await ctx.send(sender, CompletePayment(transaction_id=msg.transaction_id))
        await answer(ctx, service, sender, p["text"], handler, paid=True)

    @pay.on_message(RejectPayment)
    async def on_reject(ctx: Context, sender: str, msg: RejectPayment):
        for ref in [r for r, p in pending.items() if p["sender"] == sender]:
            del pending[ref]
        await ctx.send(sender, chat_message("No problem, nothing was charged."))

    agent.include(pay, publish_manifest=True)
