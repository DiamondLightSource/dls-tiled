"""The grant compiler: copies the authz data into tiled's access grant tables.

The access policy (dls_tiled.policy) answers "what may this principal see and
do" from tiled's own tables -- access_tags, access_tags_principals and
access_grants -- with a join in SQL, rather than asking OPA for a list of tags
and filtering on it. This module keeps those tables in step with the authz
data that OPA serves, by fetching OPA's data bundle and rewriting the grants
whenever it changes (one transaction, see tiled's update_access_tags_tables).

Run it as a single process (dls-tiled grants), not in every tiled replica.

Principals:
    <fedid>                      a person, as named in the authz data
    instrument:<instrument>      the instrument's writer service account
                                 (token with the instrument role and an
                                 instrument claim; see dls_tiled.policy)

Grants, on the tags of dls_tiled.tags:
    super_admin           read:metadata on SUPER_ADMIN_TAG, which the policy
                          takes to mean everything
    session member        read on the instrument and the session;
    (directly, or via     read on raw; read, write and create on processed
    its proposal)
    instrument admin      as a session member, for every session of the
    (data.admin roles)    instrument
    writer service        read:metadata on the instrument and its sessions,
    account               to walk to raw (made beforehand by hydrate /
                          sync-sessions); read:metadata, write:metadata,
                          write:data, create:node and register on raw (no
                          read:data); nothing on processed
"""

import asyncio
import io
import json
import logging
import tarfile
import time
import warnings
from collections import defaultdict
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from tiled.access_control.access_tags import (
    create_access_tags_tables,
    update_access_tags_tables,
)
from tiled.utils import ensure_specified_sql_driver

from .tags import PUBLIC_TAG, SUPER_ADMIN_TAG, Kind

logger = logging.getLogger(__name__)

READ = frozenset({"read:metadata", "read:data"})
TRAVERSE = frozenset({"read:metadata"})
USER_PROCESSED = READ | {"write:metadata", "write:data", "create:node", "register"}
# The least TiledWriter needs: read:metadata to walk to raw and look up its
# nodes; write:metadata + create:node for containers, arrays and tables (and
# update_metadata, drop_revision included); write:data to patch arrays and
# append to tables; register for detector files. It never reads data back.
WRITER_RAW = frozenset(
    {"read:metadata", "write:metadata", "write:data", "create:node", "register"}
)

POLL_INTERVAL = 600  # seconds


def writer_principal(instrument: str) -> str:
    "The principal name of an instrument's writer service account."
    return f"instrument:{instrument}"


def session_name(session: Mapping[str, Any]) -> str:
    return f"{int(session['proposal_number'])}-{int(session['visit_number'])}"


# tag -> principal -> scopes
Grants = dict[str, dict[str, set[str]]]


def compile_grants(data: Mapping[str, Any]) -> Grants:
    """The grants given by the authz data (the "diamond.data" document)."""
    sessions = {}
    for id_, session in (data.get("sessions") or {}).items():
        try:
            if not isinstance(session.get("beamline"), str):
                raise ValueError("no beamline")
            session_name(session)
        except (AttributeError, KeyError, TypeError, ValueError) as e:
            # One bad record must not stop every other grant from updating.
            logger.warning("Skipping session %s in the authz data: %r", id_, e)
            continue
        sessions[str(id_)] = session
    instruments = data.get("beamlines") or {}
    proposals = data.get("proposals") or {}
    roles = data.get("admin") or {}
    grants: Grants = defaultdict(lambda: defaultdict(set))

    def grant(principal: str, tags: Iterable[str], scopes: Iterable[str]) -> None:
        for tag in tags:
            grants[tag][principal].update(scopes)

    def member_of(principal: str, session: Mapping[str, Any]) -> None:
        grant(principal, [session["beamline"], session_name(session)], READ)

    # Every tag a node can carry is defined, granted or not, so that nodes can
    # be tagged before anyone is granted anything on them.
    grants[PUBLIC_TAG]
    grants[SUPER_ADMIN_TAG]
    for kind in Kind:
        grants[kind]
    for instrument in instruments:
        grants[instrument]
    for session in sessions.values():
        grants[session["beamline"]]
        grants[session_name(session)]

    for instrument, entry in instruments.items():
        writer = writer_principal(instrument)
        # The instrument/session/raw folders are made beforehand (dls-tiled
        # hydrate and sync-sessions); the writer only walks down to raw and
        # writes scans under it.
        grant(writer, [instrument], TRAVERSE)
        for id_ in entry.get("sessions") or ():
            if (session := sessions.get(str(id_))) is not None:
                grant(writer, [session_name(session)], TRAVERSE)
        if entry.get("sessions"):
            grant(writer, [Kind.raw], WRITER_RAW)

    for fedid, subject in (data.get("subjects") or {}).items():
        permissions = subject.get("permissions") or []
        if "super_admin" in permissions:
            grant(fedid, [SUPER_ADMIN_TAG], {"read:metadata"})
            continue
        ids = {str(id_) for id_ in subject.get("sessions") or ()}
        for number in subject.get("proposals") or ():
            ids.update(
                str(id_)
                for id_ in (
                    (proposals.get(str(number)) or {}).get("sessions") or {}
                ).values()
            )
        for role in permissions:
            for instrument in roles.get(role) or ():
                ids.update(
                    str(id_)
                    for id_ in (instruments.get(instrument) or {}).get("sessions") or ()
                )
        member = False
        for id_ in ids:
            if (session := sessions.get(id_)) is not None:
                member_of(fedid, session)
                member = True
        if member:
            grant(fedid, [Kind.raw], READ)
            grant(fedid, [Kind.processed], USER_PROCESSED)
    return {tag: dict(principals) for tag, principals in grants.items()}


def data_from_bundle(content: bytes) -> dict[str, Any]:
    """The "diamond.data" document from an OPA bundle (tar.gz), or from a
    plain JSON document holding it (or holding {"diamond": {"data": ...}})."""
    if content[:2] == b"\x1f\x8b":
        document: dict[str, Any] = {}
        with tarfile.open(fileobj=io.BytesIO(content), mode="r:gz") as tar:
            for member in tar.getmembers():
                if not member.isfile() or not member.name.endswith("data.json"):
                    continue
                # A bundle's data.json is placed at its directory's path.
                path = [p for p in member.name.split("/")[:-1] if p and p != "."]
                extracted = tar.extractfile(member)
                assert extracted is not None
                value = json.load(extracted)
                target = document
                for key in path:
                    target = target.setdefault(key, {})
                target.update(value)
    else:
        document = json.loads(content)
    data = document.get("diamond", {}).get("data", document)
    if not isinstance(data, dict) or "subjects" not in data:
        raise ValueError("The bundle has no diamond.data document with subjects")
    return data


async def write_grants(engine: AsyncEngine, grants: Grants) -> None:
    await create_access_tags_tables(engine)
    # tiled warns about tags no longer compiled but still on nodes (e.g. the
    # old policy's, on runs nothing could place); log them.
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        await update_access_tags_tables(engine, grants, {}, {PUBLIC_TAG})
    for warning in caught:
        logger.warning("%s", warning.message)


class GrantCompiler:
    """Fetches the authz bundle and rewrites the grants when it changes."""

    def __init__(
        self,
        bundle_url: str,
        database_uri: str,
        headers: Mapping[str, str] | None = None,
    ):
        self.bundle_url = bundle_url
        self.engine = create_async_engine(ensure_specified_sql_driver(database_uri))
        self.headers = dict(headers or {})
        self.etag: str | None = None
        self.last_sync: float | None = None

    def _local_path(self) -> Path | None:
        if self.bundle_url.startswith("file://"):
            return Path(self.bundle_url.removeprefix("file://"))
        if "://" not in self.bundle_url:
            return Path(self.bundle_url)
        return None

    async def sync(self, client: httpx.AsyncClient) -> bool:
        """Fetch the bundle; if it changed, rewrite the grants. Returns whether
        the grants were rewritten. A local file (a path or file:// URL) stands
        in for the bundle server, with its mtime and size as the ETag."""
        if (path := self._local_path()) is not None:
            stat = path.stat()
            etag = f"{stat.st_mtime_ns}-{stat.st_size}"
            if etag == self.etag:
                self.last_sync = time.time()
                return False
            await write_grants(
                self.engine, compile_grants(data_from_bundle(path.read_bytes()))
            )
            self.etag, self.last_sync = etag, time.time()
            logger.info("Wrote grants from %s", path)
            return True
        headers = dict(self.headers)
        if self.etag is not None:
            headers["If-None-Match"] = self.etag
        response = await client.get(self.bundle_url, headers=headers)
        if response.status_code == 304:
            self.last_sync = time.time()
            logger.info("Authz bundle unchanged (ETag %s)", self.etag)
            return False
        response.raise_for_status()
        grants = compile_grants(data_from_bundle(response.content))
        await write_grants(self.engine, grants)
        # Only remembered once written, so a failed write is retried in full.
        self.etag = response.headers.get("ETag")
        self.last_sync = time.time()
        logger.info(
            "Wrote %d grants on %d tags (ETag %s)",
            sum(len(s) for p in grants.values() for s in p.values()),
            len(grants),
            self.etag,
        )
        return True

    async def close(self) -> None:
        await self.engine.dispose()

    async def run(self, interval: float = POLL_INTERVAL, once: bool = False) -> None:
        try:
            async with httpx.AsyncClient(timeout=60) as client:
                while True:
                    try:
                        await self.sync(client)
                    except Exception:
                        if once:
                            raise
                        logger.exception("Grant sync failed; retrying next interval")
                    if once:
                        return
                    await asyncio.sleep(interval)
        finally:
            await self.close()
