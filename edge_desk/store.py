"""Append-only JSONL logs, the kill switch, and the portfolio and stats derived from the logs."""

import json
import time
from datetime import datetime, timezone
from pathlib import Path

from . import config


def path(name: str) -> Path:
    return config.data_dir() / f"{name}.jsonl"


def append(name: str, row: dict) -> dict:
    """Append one row (name: trades, calls, risk, signals, news). Adds ts if missing."""
    row = {"ts": time.time(), **row}
    with open(path(name), "a", encoding="utf-8") as f:
        f.write(json.dumps(row, default=str) + "\n")
    return row


def read(name: str, limit: int | None = None) -> list[dict]:
    p = path(name)
    if not p.exists():
        return []
    rows = []
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # a torn last line must not take the desk down
    return rows[-limit:] if limit else rows


def kill_path() -> Path:
    # The kill switch is global: replay honours the real one too.
    return config.ROOT / "data" / "KILL"


def killed() -> bool:
    return kill_path().exists()


def set_kill(on: bool, who: str = "") -> None:
    if on:
        kill_path().parent.mkdir(exist_ok=True)
        kill_path().write_text(f"{datetime.now(timezone.utc).isoformat()} {who}\n")
    else:
        kill_path().unlink(missing_ok=True)


def portfolio() -> dict:
    """Open positions, exposure and today's realised P&L, from trades.jsonl.

    Rows: event=open {trade_id, cost_usdc, hedge_usdc, ...} and
    event=settle {trade_id, pnl_usdc}.
    """
    open_, pnl_today = {}, 0.0
    today = datetime.now(timezone.utc).date()
    for r in read("trades"):
        if r.get("event") == "open":
            open_[r["trade_id"]] = r
        elif r.get("event") == "settle":
            open_.pop(r["trade_id"], None)
            if datetime.fromtimestamp(r["ts"], timezone.utc).date() == today:
                pnl_today += r.get("pnl_usdc", 0.0)
    exposure = sum(r.get("cost_usdc", 0) + abs(r.get("hedge_usdc") or 0) for r in open_.values())
    return {"positions": list(open_.values()), "n_positions": len(open_),
            "exposure_usdc": round(exposure, 4), "pnl_today_usdc": round(pnl_today, 4)}


def stats() -> dict:
    """Headline counters. Edge captured is expected value at entry, not realised profit."""
    calls, trades, risk = read("calls"), read("trades"), read("risk")
    opens = [t for t in trades if t.get("event") == "open"]
    settled = [t for t in trades if t.get("event") == "settle"]
    return {
        "calls_served": sum(1 for c in calls if c.get("ok")),
        "unique_callers": len({c.get("caller") for c in calls if c.get("ok")}),
        "trades_blocked": sum(1 for r in risk if r.get("decision") == "block"),
        "trades_shrunk": sum(1 for r in risk if r.get("decision") == "shrink"),
        "trades_opened": len(opens),
        "trades_paper": sum(1 for t in opens if t.get("mode") != "testnet"),
        "edge_captured_usdc": round(sum(t.get("edge", 0) * t.get("shares", 0) for t in opens), 4),
        "realised_pnl_usdc": round(sum(t.get("pnl_usdc", 0) for t in settled), 4),
        "killed": killed(),
    }
