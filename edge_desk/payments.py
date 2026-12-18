"""Verify Fetch test-ledger payments. Testnet only: mainnet is never queried."""

import asyncio

from . import store

DENOM = "atestfet"


def _transfers(tx_hash: str) -> list[tuple[str, str, int]]:
    """(from, to, atestfet) for every bank send in a successful dorado-1 transaction."""
    from cosmpy.aerial.client import LedgerClient
    from cosmpy.aerial.config import NetworkConfig
    from cosmpy.protos.cosmos.bank.v1beta1.tx_pb2 import MsgSend
    from cosmpy.protos.cosmos.tx.v1beta1.service_pb2 import GetTxRequest

    ledger = LedgerClient(NetworkConfig.fetchai_stable_testnet())
    resp = ledger.txs.GetTx(GetTxRequest(hash=tx_hash))
    if resp.tx_response.code != 0:
        return []
    out = []
    for m in resp.tx.body.messages:
        if m.Is(MsgSend.DESCRIPTOR):
            s = MsgSend()
            m.Unpack(s)
            out += [(s.from_address, s.to_address, int(c.amount)) for c in s.amount if c.denom == DENOM]
    return out


async def verify(tx_hash: str, recipient: str, amount_fet: float, lookup=_transfers) -> tuple[bool, str]:
    """True if tx_hash pays recipient at least amount_fet test FET and was not used before."""
    tx = (tx_hash or "").strip().upper()
    if len(tx) != 64 or any(c not in "0123456789ABCDEF" for c in tx):
        return False, "that is not a transaction hash"
    if any(p.get("tx") == tx for p in store.read("payments")):
        return False, "that transaction was already used"
    try:
        sends = await asyncio.wait_for(asyncio.to_thread(lookup, tx), 20)
    except Exception as e:
        return False, f"could not confirm it on the Fetch test ledger ({type(e).__name__})"
    paid = sum(a for _, to, a in sends if to == recipient)
    if paid < round(amount_fet * 10**18):
        return False, "it does not pay the requested amount to this agent on the Fetch test ledger"
    # Checked again after the await, so two messages with one hash cannot both pass.
    if any(p.get("tx") == tx for p in store.read("payments")):
        return False, "that transaction was already used"
    store.append("payments", {"tx": tx, "fet": paid / 10**18})
    return True, "paid"
