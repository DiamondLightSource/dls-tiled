"""Make the instrument/session/{raw,processed} folders.

hydrate: for first use, straight into the catalog database in batches with
SQLAlchemy (run after `tiled catalog upgrade-database`, with tiled stopped or
not: inserts that lose a race to tiled are skipped).

sync_sessions: for a cronjob, through the tiled API with an admin service
account, making only what is missing.

Both are safe to rerun. hydrate also sets the folders' tags to what their
place in the tree calls for, replacing any left from an earlier policy.
"""

import json
import logging
from collections.abc import Iterable, Mapping, Sequence

from sqlalchemy import Table, and_, or_, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from tiled.access_control.protocols import ApprovedAccessTags
from tiled.catalog import orm
from tiled.catalog.core import register_tag_rows
from tiled.utils import ensure_specified_sql_driver

from .sessions import Session
from .tags import Kind, Target

logger = logging.getLogger(__name__)

ROOT_ID = 0
BATCH = 1000

nodes: Table = orm.Node.__table__  # type: ignore[assignment]
node_tags: Table = orm.NodeAccessTagAssociation.__table__  # type: ignore[assignment]
access_tags: Table = orm.AccessTag.__table__  # type: ignore[assignment]


def _insert(connection: AsyncConnection, table: Table):
    if connection.dialect.name == "postgresql":
        return postgresql_insert(table)
    return sqlite_insert(table)


def _batches(rows: Sequence, size: int = BATCH):
    for i in range(0, len(rows), size):
        yield rows[i : i + size]


async def _ensure_children(
    connection: AsyncConnection,
    children: Sequence[tuple[int, str, dict, frozenset[str]]],
) -> dict[tuple[int, str], int]:
    """Insert container nodes (parent id, key, metadata, tags) that don't exist,
    tag the new ones, and return the id of every (parent, key).

    Done a batch at a time, so no statement has more parameters than the
    driver allows (asyncpg: 32767).
    """
    ids: dict[tuple[int, str], int] = {}
    for batch in _batches(children):
        await connection.execute(
            _insert(connection, nodes)
            .values(
                [
                    {
                        "parent": parent,
                        "key": key,
                        "structure_family": "container",
                        "metadata": metadata,
                        "specs": [],
                    }
                    for parent, key, metadata, _ in batch
                ]
            )
            .on_conflict_do_nothing(index_elements=["key", "parent"])
        )
        found = await connection.execute(
            select(nodes.c.id, nodes.c.parent, nodes.c.key).where(
                or_(
                    *(
                        and_(nodes.c.parent == parent, nodes.c.key == key)
                        for parent, key, _, _ in batch
                    )
                )
            )
        )
        batch_ids = {(parent, key): id_ for id_, parent, key in found}
        ids.update(batch_ids)

        tag_names = {tag for *_, tags in batch for tag in tags}
        await register_tag_rows(connection, ApprovedAccessTags(tag_names))
        tag_ids = dict(
            (
                await connection.execute(
                    select(access_tags.c.name, access_tags.c.id).where(
                        access_tags.c.name.in_(list(tag_names))
                    )
                )
            ).all()
        )
        # Each folder gets exactly the tags its place in the tree calls for,
        # replacing any it has (e.g. an earlier policy's on a folder the
        # migration didn't reach). Only the folders: what is under them is
        # the migration's to retag.
        current: dict[int, set[int]] = {}
        for node_id, tag_id in await connection.execute(
            select(node_tags.c.node_id, node_tags.c.tag_id).where(
                node_tags.c.node_id.in_(list(batch_ids.values()))
            )
        ):
            current.setdefault(node_id, set()).add(tag_id)
        stale, rows = [], []
        for parent, key, _, tags in batch:
            node_id = batch_ids[(parent, key)]
            wanted = {tag_ids[tag] for tag in tags}
            have = current.get(node_id, set())
            if have == wanted:
                continue
            if have:
                stale.append(node_id)
                logger.info("Retagging %s/%s", parent, key)
            rows.extend({"node_id": node_id, "tag_id": tag_id} for tag_id in wanted)
        if stale:
            await connection.execute(
                node_tags.delete().where(node_tags.c.node_id.in_(stale))
            )
        if rows:
            await connection.execute(
                _insert(connection, node_tags)
                .values(rows)
                .on_conflict_do_nothing(index_elements=["node_id", "tag_id"])
            )
    return ids


async def hydrate_connection(
    connection: AsyncConnection, sessions: Mapping[str, Iterable[Session]]
) -> dict[str, int]:
    "Make the folders for these sessions (by instrument). Returns counts."
    instruments = sorted(valid_instruments(sessions))
    instrument_ids = await _ensure_children(
        connection,
        [(ROOT_ID, name, {}, Target(name).tags()) for name in instruments],
    )
    session_rows = [
        (
            instrument_ids[(ROOT_ID, name)],
            session.reference,
            session.metadata(),
            Target(name, session.bare).tags(),
        )
        for name in instruments
        for session in sessions[name]
    ]
    session_ids = await _ensure_children(connection, session_rows)
    kind_rows = [
        (
            session_ids[(parent, key)],
            str(kind),
            {},
            Target(metadata["instrument"], tags_bare(metadata), kind).tags(),
        )
        for parent, key, metadata, _ in session_rows
        for kind in Kind
    ]
    await _ensure_children(connection, kind_rows)
    return {
        "instruments": len(instruments),
        "sessions": len(session_rows),
        "folders": len(kind_rows),
    }


def valid_instruments(names: Iterable[str]) -> list[str]:
    """The names that can be instrument folders; the others are logged and
    left out, so one odd name in the graph doesn't stop every other
    instrument's folders being made."""
    valid = []
    for name in names:
        try:
            Target(name)
        except ValueError:
            logger.warning("Skipping instrument %r: not a valid folder name", name)
            continue
        valid.append(name)
    return valid


def tags_bare(metadata: Mapping) -> str:
    return f"{metadata['proposal_number']}-{metadata['visit']}"


async def hydrate(database_uri: str, sessions: Mapping[str, Iterable[Session]]):
    engine = create_async_engine(ensure_specified_sql_driver(database_uri))
    try:
        async with engine.begin() as connection:
            counts = await hydrate_connection(connection, sessions)
    finally:
        await engine.dispose()
    logger.info("Hydrated %s", counts)
    return counts


def sync_sessions(client, sessions: Mapping[str, Iterable[Session]]) -> int:
    """Make any missing instrument/session/raw/processed folders through the
    tiled API. `client` is a tiled client for the root, authenticated as an
    admin service account (see the policy's admin_clients). Returns how many
    nodes were made."""
    made = 0

    def child(parent, key: str, target: Target, metadata: dict | None = None):
        nonlocal made
        if key in parent:
            return parent[key]
        made += 1
        blob = {"instrument": target.instrument}
        if target.session is not None:
            blob["session"] = target.session
        if target.kind is not None:
            blob["kind"] = str(target.kind)
        return parent.create_container(
            key=key, metadata=metadata or {}, access_tags=[json.dumps(blob)]
        )

    for name in valid_instruments(sessions):
        instrument_sessions = sessions[name]
        instrument = child(client, name, Target(name))
        for session in instrument_sessions:
            node = child(
                instrument,
                session.reference,
                Target(name, session.bare),
                session.metadata(),
            )
            for kind in Kind:
                child(node, str(kind), Target(name, session.bare, kind))
    return made
