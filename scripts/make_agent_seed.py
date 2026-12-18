"""Put a random AGENT_SEED in .env if there is none. Prints nothing secret."""

import os
import secrets
from pathlib import Path

env = Path(__file__).resolve().parent.parent / ".env"
text = env.read_text() if env.exists() else ""
if any(l.startswith("AGENT_SEED=") and l.split("=", 1)[1].strip() for l in text.splitlines()):
    print("AGENT_SEED already set")
else:
    fd = os.open(env, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.write(fd, f"{'' if not text or text.endswith(chr(10)) else chr(10)}AGENT_SEED={secrets.token_hex(32)}\n".encode())
    os.close(fd)
    print("AGENT_SEED written to .env")
os.chmod(env, 0o600)
