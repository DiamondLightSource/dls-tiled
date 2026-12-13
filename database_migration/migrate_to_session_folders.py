#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "tiled[server] @ git+https://github.com/ZohebShaikh/tiled@be33111759721b6a8cdc19e8a499e3d546360eb0",
# ]
# ///
"""Move runs from the beamline/proposal/session tree into session folders.

Before:  root/<beamline>/<proposal>/<instrument session>/<run>
After:   root/<instrument>/<instrument session>/raw/<run>
         root/<instrument>/<instrument session>/processed/
         e.g. root/i22/cm12345-1/raw/<run uid>

This is the layout of migrate_node_structure.py's output, which production
is already in. The tiled schema is upgraded first (to --revision, default
head): from tiled 0.2.18 that includes moving access tags out of the nodes'
access_blob into the access_tags tables, which this script writes.

Every folder is retagged as dls_tiled.tags describes -- the instrument with
its name, the session with its bare session ("12345-1"), everything under
raw with "raw" and under processed with "processed" -- replacing the tags of
the old policy (beamline:..., visible:...). Nodes that had no tags get them
too.

A session folder that already exists under the instrument (made by dls-tiled
hydrate, or by blueapi since) is merged into: the runs go into its raw
folder. A run whose key is already taken in raw is left where it is, and
listed. Proposal folders left empty are deleted. Runs at the root (which
migrate_node_structure.py could not place) are not touched.

The whole move is one transaction. Safe to rerun: a moved session is no
longer under a proposal.

Postgres only.

Example:
    uv run --script database_migration/migrate_to_session_folders.py \\
        postgresql://user:pass@host:5432/tiled --dry-run
"""

import argparse
import asyncio
import re

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from tiled.alembic_utils import get_current_revision, upgrade
from tiled.catalog.alembic_constants import ALEMBIC_DIR, ALEMBIC_INI_TEMPLATE_PATH
from tiled.catalog.core import ALL_REVISIONS
from tiled.utils import ensure_specified_sql_driver

ROOT_ID = 0
# Same as blueapi's INSTRUMENT_SESSION_RE, e.g. "cm12345-1"
INSTRUMENT_SESSION_RE = re.compile(
    r"^(?P<proposal>[a-z]{2}(?P<number>\d+))-(?P<visit>\d+)$"
)
FOLDERS = ("raw", "processed")


def bare_session(reference: str) -> str | None:
    "'cm12345-1' -> '12345-1', as dls_tiled.tags.bare_session."
    match = INSTRUMENT_SESSION_RE.match(reference.lower())
    if match is None:
        return None
    return f"{int(match['number'])}-{int(match['visit'])}"


async def current_revision(uri: str) -> str | None:
    engine = create_async_engine(uri)
    try:
        return await get_current_revision(engine, ALL_REVISIONS)
    finally:
        await engine.dispose()


async def move(conn: AsyncConnection, moves: list[dict]) -> None:
    """Reparent nodes (node_id -> new_parent), fixing nodes_closure, which
    only an insert trigger maintains: the links from each moved subtree to
    its old ancestors go, links to every ancestor of the new parent come."""
    if not moves:
        return
    await conn.execute(
        text(
            "CREATE TEMP TABLE moves (node_id integer PRIMARY KEY, "
            "new_parent integer NOT NULL) ON COMMIT DROP"
        )
    )
    await conn.execute(text("INSERT INTO moves VALUES (:node_id, :new_parent)"), moves)
    await conn.execute(
        text(
            "DELETE FROM nodes_closure nc USING moves m, nodes_closure sub "
            "WHERE sub.ancestor = m.node_id AND nc.descendant = sub.descendant "
            "AND nc.ancestor IN (SELECT ancestor FROM nodes_closure "
            "WHERE descendant = m.node_id AND ancestor != m.node_id)"
        )
    )
    await conn.execute(
        text(
            "INSERT INTO nodes_closure (ancestor, descendant, depth) "
            "SELECT p.ancestor, c.descendant, p.depth + c.depth + 1 "
            "FROM moves m "
            "JOIN nodes_closure c ON c.ancestor = m.node_id "
            "JOIN nodes_closure p ON p.descendant = m.new_parent"
        )
    )
    # node_access_tags_association.parent_id follows by trigger.
    await conn.execute(
        text(
            "UPDATE nodes n SET parent = m.new_parent "
            "FROM moves m WHERE n.id = m.node_id"
        )
    )
    await conn.execute(text("DROP TABLE moves"))


async def child(conn: AsyncConnection, parent: int, key: str, metadata="{}") -> int:
    "The id of the container parent/key, made if missing."
    node_id = await conn.scalar(
        text(
            "INSERT INTO nodes (parent, key, structure_family, metadata, specs) "
            "VALUES (:parent, :key, 'container', CAST(:metadata AS jsonb), '[]') "
            "ON CONFLICT ON CONSTRAINT key_parent_unique_constraint DO NOTHING "
            "RETURNING id"
        ),
        {"parent": parent, "key": key, "metadata": metadata},
    )
    if node_id is None:
        node_id = await conn.scalar(
            text("SELECT id FROM nodes WHERE parent = :parent AND key = :key"),
            {"parent": parent, "key": key},
        )
    return node_id


async def migrate(conn: AsyncConnection) -> dict[str, int]:
    sessions = (
        await conn.execute(
            text(
                "SELECT b.id, b.key, p.id, p.key, s.id, s.key FROM nodes b "
                "JOIN nodes p ON p.parent = b.id JOIN nodes s ON s.parent = p.id "
                "WHERE b.parent = :root AND s.structure_family = 'container'"
            ),
            {"root": ROOT_ID},
        )
    ).all()
    session_moves, merges, folders = [], [], []
    instruments: set[tuple[int, str]] = set()
    proposals: set[int] = set()
    planned: dict[tuple[int, str], int] = {}  # (instrument, key) -> session folder
    renames: list[dict] = []
    for bl_id, bl_key, p_id, p_key, s_id, s_key in sessions:
        match = INSTRUMENT_SESSION_RE.match(s_key.lower())
        # Only a session under its own proposal: anything else isn't the
        # old layout.
        if match is None or match["proposal"] != p_key.lower():
            print(f"Skipping {bl_key}/{p_key}/{s_key}: not a session of {p_key}")
            continue
        instruments.add((bl_id, bl_key))
        proposals.add(p_id)
        # Session folders are keyed in lower case, as the policy, hydrate and
        # blueapi name them: CM12345-1 becomes cm12345-1.
        key = s_key.lower()
        existing = planned.get((bl_id, key)) or await conn.scalar(
            text("SELECT id FROM nodes WHERE parent = :parent AND key = :key"),
            {"parent": bl_id, "key": key},
        )
        if existing is None:
            session_moves.append({"node_id": s_id, "new_parent": bl_id})
            if key != s_key:
                renames.append({"node_id": s_id, "key": key})
            planned[(bl_id, key)] = s_id
            folders.append((s_id, key, s_id))
        else:
            merges.append(s_id)
            folders.append((existing, key, s_id))
    await move(conn, session_moves)
    if renames:
        await conn.execute(
            text("UPDATE nodes SET key = :key WHERE id = :node_id"), renames
        )

    # Each session's runs go into its raw folder: the old session folder's
    # children (the folder itself, if moved, else merged from).
    run_moves, collisions = [], []
    session_tags: list[dict] = []
    for session_id, s_key, old_id in folders:
        ids = {kind: await child(conn, session_id, kind) for kind in FOLDERS}
        session_tags.append(
            {"node_id": session_id, "tag": bare_session(s_key), "subtree": False}
        )
        for kind, folder_id in ids.items():
            session_tags.append({"node_id": folder_id, "tag": kind, "subtree": True})
        runs = (
            await conn.execute(
                text(
                    "SELECT r.id, r.key, EXISTS (SELECT 1 FROM nodes t "
                    "WHERE t.parent = :raw AND t.key = r.key) FROM nodes r "
                    "WHERE r.parent = :old AND NOT (r.parent = :session "
                    "AND r.key IN ('raw', 'processed'))"
                ),
                {"raw": ids["raw"], "old": old_id, "session": session_id},
            )
        ).all()
        for run_id, run_key, taken in runs:
            if taken:
                collisions.append(f"{s_key}/{run_key}")
            else:
                run_moves.append({"node_id": run_id, "new_parent": ids["raw"]})
    await move(conn, run_moves)

    # Retag: instruments and sessions themselves, raw and processed with
    # everything under them.
    rows = [
        {"node_id": bl_id, "tag": bl_key, "subtree": False}
        for bl_id, bl_key in instruments
    ] + session_tags
    await conn.execute(
        text(
            "CREATE TEMP TABLE folder_tags (node_id integer, tag text, "
            "subtree boolean) ON COMMIT DROP"
        )
    )
    if rows:
        await conn.execute(
            text("INSERT INTO folder_tags VALUES (:node_id, :tag, :subtree)"), rows
        )
    await conn.execute(
        text(
            "CREATE TEMP TABLE new_tags ON COMMIT DROP AS "
            "SELECT DISTINCT c.descendant AS node_id, f.tag FROM folder_tags f "
            "JOIN nodes_closure c ON c.ancestor = f.node_id "
            "WHERE f.subtree OR c.descendant = f.node_id"
        )
    )
    await conn.execute(
        text(
            "INSERT INTO access_tags (name, is_public) "
            "SELECT DISTINCT tag, false FROM new_tags "
            "ON CONFLICT (name) DO NOTHING"
        )
    )
    await conn.execute(
        text(
            "DELETE FROM node_access_tags_association a USING new_tags n "
            "WHERE a.node_id = n.node_id"
        )
    )
    retagged = await conn.execute(
        text(
            "INSERT INTO node_access_tags_association (node_id, tag_id) "
            "SELECT n.node_id, t.id FROM new_tags n "
            "JOIN access_tags t ON t.name = n.tag"
        )
    )

    # Merged session folders and proposals left empty go.
    emptied = await conn.execute(
        text(
            "DELETE FROM nodes n WHERE n.id = ANY(:ids) "
            "AND NOT EXISTS (SELECT 1 FROM nodes c WHERE c.parent = n.id)"
        ),
        {"ids": merges},
    )
    deleted_proposals = await conn.execute(
        text(
            "DELETE FROM nodes n WHERE n.id = ANY(:ids) "
            "AND NOT EXISTS (SELECT 1 FROM nodes c WHERE c.parent = n.id)"
        ),
        {"ids": sorted(proposals)},
    )
    for where in collisions:
        print(f"Left in place, key already in raw: {where}")
    return {
        "instruments": len(instruments),
        "sessions moved": len(session_moves),
        "sessions merged": len(merges),
        "runs moved": len(run_moves),
        "runs left (key taken)": len(collisions),
        "nodes retagged": retagged.rowcount,
        "merged sessions deleted": emptied.rowcount,
        "proposals deleted": deleted_proposals.rowcount,
    }


async def run(uri: str, dry_run: bool) -> dict[str, int]:
    engine = create_async_engine(uri)
    try:
        async with engine.connect() as conn:
            transaction = await conn.begin()
            counts = await migrate(conn)
            for name, count in counts.items():
                print(f"{name}: {count}")
            if dry_run:
                await transaction.rollback()
                print("Dry run: rolled back, nothing changed.")
            else:
                await transaction.commit()
            return counts
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("database_uri", help="e.g. postgresql://user:pass@host/db")
    parser.add_argument(
        "--revision",
        default="head",
        help="tiled catalog schema revision to upgrade to first (default: head)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Skip the upgrade (the schema must already be at head), migrate in a "
        "transaction, print what changed and roll it back",
    )
    args = parser.parse_args()
    uri = ensure_specified_sql_driver(args.database_uri)

    if (revision := asyncio.run(current_revision(uri))) is None:
        raise SystemExit("Database is not a tiled catalog; run `tiled catalog init`.")
    if not args.dry_run:
        # Alembic runs its own event loop, so this has to sit outside asyncio.run.
        upgrade(ALEMBIC_INI_TEMPLATE_PATH, ALEMBIC_DIR, uri, args.revision)
        revision = asyncio.run(current_revision(uri))
    print(f"Catalog schema at revision {revision}")
    if revision != ALL_REVISIONS[0]:
        raise SystemExit(
            f"Revision {revision} is not tiled's latest ({ALL_REVISIONS[0]}); "
            "run without --dry-run to upgrade first."
        )
    asyncio.run(run(uri, args.dry_run))


if __name__ == "__main__":
    main()
