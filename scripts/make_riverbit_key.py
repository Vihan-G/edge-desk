"""Create the Riverbit testnet API wallet key in .env once, and print only its address."""

import os
import secrets
import sys
from pathlib import Path

from dotenv import dotenv_values
from riverbit_mm import Signer

NAME = "RIVERBIT_API_WALLET_KEY"
ENV = Path(__file__).resolve().parent.parent / ".env"


def ensure_key(env: Path = ENV) -> str:
    """Return the API wallet address, generating the key only if .env has none."""
    fd = os.open(env, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "r+", encoding="utf-8") as f:
        os.fchmod(f.fileno(), 0o600)
        f.seek(0)
        text = f.read()
        key = (dotenv_values(env).get(NAME) or "").strip()
        if not key or key.startswith("replace-"):
            # python-dotenv uses the last assignment, so appending also supersedes a placeholder.
            key = "0x" + secrets.token_hex(32)
            f.write(("" if not text or text.endswith("\n") else "\n") + f"{NAME}={key}\n")
    try:
        return Signer(key).address_lower
    except Exception:
        # "from None": the original error could quote the value.
        raise ValueError(f"{NAME} in .env is not a valid key; it was left unchanged") from None


if __name__ == "__main__":
    try:
        print(ensure_key())
    except ValueError as e:
        sys.exit(str(e))
