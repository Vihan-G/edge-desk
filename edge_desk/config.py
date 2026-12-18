"""Settings, hard limits and the testnet URL guard. Secrets come only from .env."""

import os
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

EX1024_URL = os.getenv("EX1024_URL", "https://api-testnet-stable.1024ex.com")
RIVERBIT_URL = os.getenv("RIVERBIT_URL", "https://pre-api.riverbit.io")
ASI1_URL = "https://api.asi1.ai/v1"
ASI1_MODEL = os.getenv("ASI1_MODEL", "asi1")
TESTNET_HOSTS = {"api-testnet-stable.1024ex.com", "pre-api.riverbit.io"}

MIN_EDGE = 0.07            # after fees, per $1 contract
MAX_TRADE_USDC = 5.0
MAX_EXPOSURE_USDC = 50.0   # option premium plus hedge notional
MAX_POSITIONS = 6
DAILY_LOSS_STOP_USDC = 20.0
HEDGE_MIN_USDC = 10.0      # Riverbit minimum order
HEDGE_MAX_USDC = 20.0
HEDGE_COINS = ("XRP", "BNB", "LINK", "AVAX", "SUI", "TRX", "UNI", "ADA", "ARB")


class NotTestnet(RuntimeError):
    pass


def guard(url: str) -> str:
    """Return url only if it is HTTPS on a known testnet trading host."""
    p = urlsplit(url)
    if p.scheme not in ("https", "wss") or p.hostname not in TESTNET_HOSTS or p.username or p.port:
        raise NotTestnet(f"refusing non-testnet URL host: {p.hostname}")
    return url


def secret(name: str) -> str | None:
    """A value from .env, or None if missing or still a placeholder. Never log the result."""
    v = os.getenv(name, "").strip()
    return None if not v or v.startswith("replace-") else v


def data_dir() -> Path:
    """data/ for live and paper runs; replay points EDGE_DATA_DIR elsewhere so stats never mix."""
    d = Path(os.getenv("EDGE_DATA_DIR", ROOT / "data"))
    d.mkdir(parents=True, exist_ok=True)
    return d
