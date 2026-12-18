"""Edge Desk: testnet-only agents that price yes/no coin contracts as digital options."""

import os

import certifi

# python.org builds on macOS ship without CA certificates. Must run before aiohttp is imported.
os.environ.setdefault("SSL_CERT_FILE", certifi.where())
