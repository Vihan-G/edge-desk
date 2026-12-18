"""Minimal ASI:One chat client. Returns None instead of raising; never logs keys, headers or bodies."""

import asyncio
import logging

import httpx

from edge_desk import config

log = logging.getLogger(__name__)
RETRY_WAIT_S = 1.0


def has_key() -> bool:
    return config.secret("ASI1_API_KEY") is not None


async def chat(messages, *, json_mode=False, max_tokens=600, temperature=0.2, timeout=25) -> str | None:
    """Assistant text, or None when there is no key or the call still fails after one retry."""
    key = config.secret("ASI1_API_KEY")
    if not key:
        log.info("asi1 skipped: ASI1_API_KEY is not set")
        return None
    body = {"model": config.ASI1_MODEL, "messages": messages,
            "max_tokens": max_tokens, "temperature": temperature}
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    for attempt in (1, 2):
        try:
            async with httpx.AsyncClient(timeout=timeout) as http:
                r = await http.post(f"{config.ASI1_URL}/chat/completions", json=body,
                                    headers={"Authorization": f"Bearer {key}"})
            if r.status_code == 200:
                text = r.json()["choices"][0]["message"]["content"]
                if isinstance(text, str) and text.strip():
                    return text
                reason, retry = "empty reply", True
            else:
                reason = f"HTTP {r.status_code}"
                # a 400 may only mean that response_format is unsupported, so retry without it
                retry = (r.status_code == 400 and body.pop("response_format", None) is not None) \
                    or r.status_code == 429 or r.status_code >= 500
        except Exception as e:  # the type only: messages can echo request details
            reason, retry = type(e).__name__, True
        log.warning("asi1 attempt %d failed: %s", attempt, reason)
        if not retry:
            break
        if attempt == 1:
            await asyncio.sleep(RETRY_WAIT_S)
    return None
