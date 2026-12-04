"""Lua scripts sent to Redis by hash: ``EVALSHA`` first, the full source on ``NOSCRIPT``.

A `Script` keeps the source and its SHA-1. Each call sends only the 40-character hash
when the server already has the script; the server answers ``NOSCRIPT`` after a restart
or ``SCRIPT FLUSH``, and the source is then sent once with ``EVAL``, which also caches
it. A client without ``evalsha`` (a minimal or proxied client) always uses ``EVAL``.
"""

from __future__ import annotations

import hashlib
from typing import Any

__all__ = ["Script"]


def _no_script(exc: Exception) -> bool:
    """True for Redis's NOSCRIPT reply (redis-py: NoScriptError, "No matching script")."""
    text = str(exc)
    return type(exc).__name__ == "NoScriptError" or "NOSCRIPT" in text or "No matching" in text


class Script:
    """A Lua script with its SHA-1, run with ``EVALSHA`` and reloaded on ``NOSCRIPT``.

    Args:
        source: The Lua source. Its bytes define the hash, so any edit changes the id.
    """

    __slots__ = ("sha", "source")

    def __init__(self, source: str) -> None:
        self.source = source
        self.sha = hashlib.sha1(source.encode(), usedforsecurity=False).hexdigest()

    def run(self, client: Any, numkeys: int, *args: Any) -> Any:
        """Run the script on a synchronous client; ``args`` are its keys then its arguments."""
        evalsha = getattr(client, "evalsha", None)
        if evalsha is None:
            return client.eval(self.source, numkeys, *args)
        try:
            return evalsha(self.sha, numkeys, *args)
        except Exception as exc:
            if not _no_script(exc):
                raise
            return client.eval(self.source, numkeys, *args)

    async def arun(self, client: Any, numkeys: int, *args: Any) -> Any:
        """`run` for an ``redis.asyncio`` client: the round trip is awaited."""
        evalsha = getattr(client, "evalsha", None)
        if evalsha is None:
            return await client.eval(self.source, numkeys, *args)
        try:
            return await evalsha(self.sha, numkeys, *args)
        except Exception as exc:
            if not _no_script(exc):
                raise
            return await client.eval(self.source, numkeys, *args)
