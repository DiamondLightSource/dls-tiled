"""Reading Bluesky runs, including ones still being written.

- ``read_leaf``: read an array node, retrying a file that is behind the catalog,
  then answering 503 with ``Retry-After``.
- ``reconcile_lengths``: wait for channels fetched separately to reach one length.
- ``spec_midpoints``: setpoints from a run's serialized scanspec.
"""

import inspect
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import anyio
import anyio.to_thread
from scanspec.core import stack2dimension
from scanspec.specs import Spec
from tiled.adapters.utils import DataNotReadyError
from tiled.ndslice import NDSlice

from dls_tiled import api

logger = logging.getLogger(__name__)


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
                raise api.not_ready(str(err)) from None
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


def spec_midpoints(spec: dict) -> dict:
    """Setpoints per axis of a serialized scanspec ``spec``, in scan order."""
    return stack2dimension(Spec.deserialize(spec).calculate()).midpoints
