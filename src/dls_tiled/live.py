"""Helpers shared by the plugins for serving runs while they are being written.

- ``read_leaf``: read an array node, retrying a file that is behind the catalog,
  then answering 503 with ``Retry-After``.
- ``reconcile_lengths``: wait for channels fetched separately to reach one length.
- ``SharedResults``: request coalescing and a short result cache.
- ``conditional``, ``encode_json``, ``etag``: ETag / 304 responses.
"""

import asyncio
import hashlib
import inspect
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable
from typing import Any

import anyio
import anyio.to_thread
from fastapi import HTTPException, Request, Response
from starlette.status import HTTP_503_SERVICE_UNAVAILABLE
from tiled.adapters.utils import DataNotReadyError
from tiled.ndslice import NDSlice

logger = logging.getLogger(__name__)


def env_count(name: str, default: int) -> int:
    """A non-negative count from the environment (a negative one counts as 0)."""
    return max(0, int(os.getenv(name, str(default))))


# The Retry-After Tiled's own array routes send for a file behind the catalog.
RETRY_AFTER_SECONDS = int(os.getenv("TILED_ARRAY_RETRY_AFTER", "1"))


def not_ready(detail: str) -> HTTPException:
    """A 503 telling the client to retry shortly."""
    return HTTPException(
        status_code=HTTP_503_SERVICE_UNAVAILABLE,
        detail=detail,
        headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
    )


async def read_leaf(
    adapter, label: str, *, retries: int, delay: float, slice: tuple | None = None
):
    """Read an array adapter, optionally only ``slice`` of it.

    Tiled raises ``DataNotReadyError`` when the file has fewer frames than the
    catalog advertises (a live write that hasn't landed). That is retried
    ``retries`` times, ``delay`` seconds apart, then answered with 503.
    """
    args = () if slice is None else (NDSlice(*slice),)
    for attempt in range(retries + 1):
        try:
            if inspect.iscoroutinefunction(adapter.read):
                return await adapter.read(*args)
            return await anyio.to_thread.run_sync(adapter.read, *args)
        except DataNotReadyError as err:
            if attempt == retries:
                raise not_ready(str(err)) from None
            logger.info(
                "Data for %s not ready (attempt %d/%d): %s",
                label,
                attempt + 1,
                retries + 1,
                err,
            )
            await anyio.sleep(delay)
    raise AssertionError("unreachable")  # pragma: no cover


async def reconcile_lengths(
    fetch: Callable[[], Awaitable[tuple[Any, dict[str, int]]]],
    first: tuple[Any, dict[str, int]],
    label: str,
    *,
    retries: int,
    delay: float,
    what: str = "channel",
) -> tuple[Any, dict[str, int], int]:
    """Re-fetch channels until they all reach the longest length first seen.

    Channels fetched one after another can race a live write and land at
    different lengths. ``first`` is the first fetch, ``(values, lengths)``;
    ``fetch`` repeats it. Gives up after ``retries`` (or when a re-fetch fails)
    and returns the latest ``(values, lengths, common_len)``, ``common_len``
    being the length every channel has, to truncate to.
    """
    values, lengths = first
    target_len = max(lengths.values())
    for attempt in range(retries):
        if min(lengths.values()) >= target_len:
            break
        logger.info(
            "Cross-%s length mismatch for '%s' (attempt %d/%d): %s, "
            "waiting to reach %d",
            what,
            label,
            attempt + 1,
            retries,
            lengths,
            target_len,
        )
        await anyio.sleep(delay)
        try:
            # commit only a complete re-fetch, so values and lengths agree
            values, lengths = await fetch()
        except Exception as e:
            logger.info(
                "Re-fetch failed while reconciling %s lengths for '%s': %s",
                what,
                label,
                e,
            )
            break
    if min(lengths.values()) < target_len:
        logger.info(
            "Giving up on cross-%s reconciliation for '%s' after %d attempt(s), "
            "falling back to shortest: %s",
            what,
            label,
            retries,
            lengths,
        )
    return values, lengths, min(target_len, min(lengths.values()))


class SharedResults:
    """Results shared by concurrent identical requests and kept briefly."""

    def __init__(self) -> None:
        self.recent: dict[tuple, tuple[float, Any]] = {}
        self.inflight: dict[tuple, asyncio.Task] = {}

    async def get(self, key: tuple, compute: Callable[[], Awaitable], seconds: float):
        """Await ``compute()`` once for concurrent callers with the same key, and
        reuse its result for ``seconds``. Errors are shared with the callers
        waiting on that call but never kept. ``seconds <= 0`` turns this off.

        The call runs as its own task, so a caller that goes away (a client
        disconnecting cancels its request) doesn't cancel it for the others.
        """
        if seconds <= 0:
            return await compute()
        hit = self.recent.get(key)
        if hit is not None and time.monotonic() - hit[0] < seconds:
            return hit[1]
        task = self.inflight.get(key)
        if task is None:
            task = asyncio.ensure_future(self._compute_and_keep(key, compute, seconds))
            # Mark any error as retrieved, so a call nobody waited on doesn't warn.
            task.add_done_callback(lambda t: t.cancelled() or t.exception())
            self.inflight[key] = task
        return await asyncio.shield(task)

    async def _compute_and_keep(self, key: tuple, compute, seconds: float):
        try:
            result = await compute()
        finally:
            self.inflight.pop(key, None)
        now = time.monotonic()
        for stale in [k for k, (t, _) in self.recent.items() if now - t > seconds]:
            del self.recent[stale]
        self.recent[key] = (now, result)
        return result


def encode_json(output: dict) -> bytes:
    """Compact JSON, refusing NaN and infinities (which JSON can't carry)."""
    return json.dumps(output, separators=(",", ":"), allow_nan=False).encode()


def etag(payload: bytes) -> str:
    """A quoted tag for a payload, for ``conditional``."""
    return f'"{hashlib.sha1(payload).hexdigest()[:20]}"'


def conditional(request: Request, payload: bytes, media: str, tag: str) -> Response:
    """The response, or 304 if the client already has it (``If-None-Match``).

    The ETag is weak: Tiled's compression middleware may gzip the body and
    keeps the header, so the tag can only promise the same content, not the
    same bytes. Matching compares the quoted tag alone, so a client or proxy
    sending it back in either form gets the 304.
    """
    headers = {"ETag": f"W/{tag}", "Cache-Control": "no-cache"}
    if tag in request.headers.get("if-none-match", ""):
        return Response(status_code=304, headers=headers)
    return Response(payload, media_type=media, headers=headers)
