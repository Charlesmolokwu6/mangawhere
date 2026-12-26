"""Keep the free-tier Render service awake so the reader and the Telegram bot
always reach a running server instead of a ~30-second cold start.

Render's free web service sleeps after ~15 minutes without an inbound request.
A sleeping server answers with Render's "loading" page for the length of the
cold start — which Telegram's webhook doesn't wait for, so a message sent to a
slept bot is simply lost, and the reader shows nothing until the wake finishes.

Pinging our own public URL every few minutes (well inside that 15-minute idle
window) keeps the idle timer from ever expiring, so the server stays up. One
service kept awake around the clock fits inside Render's 750 free
instance-hours a month.

This runs from inside the app, on Render's own infrastructure, so its timing is
reliable — unlike the GitHub Actions keep-awake workflow, whose scheduled runs
GitHub fires only every few hours. A no-op off Render (RENDER_EXTERNAL_URL is
unset locally and under tests) or when KEEPALIVE_DISABLED is set.
"""
import asyncio
import os
from typing import Optional

import httpx

# 10 minutes — comfortably inside Render's ~15-minute idle window, with margin
# for a late tick.
_EVERY = 600.0

_task: Optional["asyncio.Task"] = None


def _disabled() -> bool:
    return os.environ.get("KEEPALIVE_DISABLED", "").strip().lower() in (
        "1", "true", "yes", "on")


def _target() -> str:
    """Our own public URL's cheap config endpoint, or "" when we're not on
    Render (so local runs and tests never ping anything)."""
    base = os.environ.get("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
    return (base + "/api/config") if base else ""


async def _loop() -> None:
    url = _target()
    if not url:
        return
    async with httpx.AsyncClient() as client:
        while True:
            await asyncio.sleep(_EVERY)
            try:
                await client.get(url, timeout=30.0)
            except Exception as exc:
                print(f"[keepalive] ping failed: {exc}")


def start() -> None:
    global _task
    if _task is not None or _disabled() or not _target():
        return
    _task = asyncio.ensure_future(_loop())


async def stop() -> None:
    global _task
    if _task is None:
        return
    _task.cancel()
    try:
        await _task
    except BaseException:
        pass
    _task = None
