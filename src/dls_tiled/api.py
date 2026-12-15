"""Request handling shared by the plugin routers.

- ``env_count``: a count setting from the environment.
- ``bad_request``, ``not_found``, ``unprocessable``, ``not_ready``: HTTP errors.
- ``segments``, ``label``: catalog paths.
- ``Access``, ``access``, ``READ_DATA``: looking nodes up as the requesting user.
- ``SharedResults``: request coalescing and a short result cache.
- ``conditional``, ``encode_json``, ``etag``: ETag / 304 responses.
"""

import asyncio
import hashlib
import json
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from fastapi import Depends, HTTPException, Request, Response, Security
from starlette.status import (
    HTTP_400_BAD_REQUEST,
    HTTP_404_NOT_FOUND,
    HTTP_422_UNPROCESSABLE_CONTENT,
    HTTP_503_SERVICE_UNAVAILABLE,
)
from tiled.server.authentication import (  # type: ignore
    check_scopes,
    get_current_access_tags,
    get_current_principal,
    get_current_scopes,
    get_session_state,
)
from tiled.server.dependencies import get_entry, get_root_tree  # type: ignore
from tiled.server.schemas import Principal
from tiled.server.utils import filter_for_access
from tiled.type_aliases import AccessTags, Scopes


def env_count(name: str, default: int) -> int:
    """A non-negative count from the environment (a negative one counts as 0)."""
    return max(0, int(os.getenv(name, str(default))))


# The Retry-After Tiled's own array routes send for a file behind the catalog.
RETRY_AFTER_SECONDS = int(os.getenv("TILED_ARRAY_RETRY_AFTER", "1"))


# Route dependency requiring the ``read:data`` scope: ``_=api.READ_DATA``.
READ_DATA = Security(check_scopes, scopes=["read:data"])


def bad_request(detail: str) -> HTTPException:
    return HTTPException(status_code=HTTP_400_BAD_REQUEST, detail=detail)


def not_found(detail: str) -> HTTPException:
    return HTTPException(status_code=HTTP_404_NOT_FOUND, detail=detail)


def unprocessable(detail: str) -> HTTPException:
    return HTTPException(status_code=HTTP_422_UNPROCESSABLE_CONTENT, detail=detail)


def not_ready(detail: str) -> HTTPException:
    """A 503 telling the client to retry shortly."""
    return HTTPException(
        status_code=HTTP_503_SERVICE_UNAVAILABLE,
        detail=detail,
        headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
    )


def segments(path: str) -> tuple[str, ...]:
    """A catalog path's segments, ignoring empty ones."""
    return tuple(s for s in path.strip("/").split("/") if s)


def label(path: tuple[str, ...]) -> str:
    return "/".join(path)


@dataclass
class Access:
    """Looks nodes up as the requesting user, through Tiled's access policy."""

    request: Request
    principal: Principal | None
    access_tags: AccessTags | None
    scopes: Scopes
    root_tree: object
    session_state: dict

    async def entry(self, path: tuple[str, ...]):
        """The node at ``path``; 404 if the user can't see it (403 if they can
        see it but lack ``read:data``)."""
        return await get_entry(
            label(path),
            ["read:data"],
            self.principal,
            self.access_tags,
            self.scopes,
            self.root_tree,
            self.session_state,
            self.request.state.metrics,
            None,
            getattr(self.request.app.state, "access_policy", None),
        )

    async def search(self, path: tuple[str, ...]):
        """The container at ``path``, narrowed to the nodes under it the user may
        read data from, ready for ``.search(query)``."""
        return await filter_for_access(
            await self.entry(path),
            getattr(self.request.app.state, "access_policy", None),
            self.principal,
            self.access_tags,
            self.scopes,
            ["read:data"],
            self.request.state.metrics,
        )


def access(
    request: Request,
    principal: Principal | None = Depends(get_current_principal),  # type: ignore  # noqa: B008
    root_tree=Depends(get_root_tree),  # type: ignore  # noqa: B008
    session_state: dict = Depends(get_session_state),  # type: ignore  # noqa: B008
    authn_access_tags: AccessTags | None = Depends(get_current_access_tags),  # type: ignore  # noqa: B008
    authn_scopes: Scopes = Depends(get_current_scopes),  # type: ignore  # noqa: B008
) -> Access:
    """Route dependency: ``access: api.Access = Depends(api.access)``."""
    return Access(
        request, principal, authn_access_tags, authn_scopes, root_tree, session_state
    )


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
