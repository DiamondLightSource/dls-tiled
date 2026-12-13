"""migrate_to_session_folders.py on the database production has.

Production was made by tiled 0.2.18 and migrated by migrate_node_structure.py
into beamline/proposal/session/run. This test builds exactly that -- a 0.2.18
catalog with runs at the root, then the old migration, each with their own
pinned tiled -- and runs the new migration on it.

Needs uv and a PostgreSQL server; give one whose user can create databases:

    MIGRATION_TEST_POSTGRES=postgresql://postgres:secret@localhost:5432 \\
        uv run pytest database_migration/test_migrate_to_session_folders.py
"""

import asyncio
import json
import os
import subprocess
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

HERE = Path(__file__).parent
SERVER = os.environ.get("MIGRATION_TEST_POSTGRES")
pytestmark = pytest.mark.skipif(not SERVER, reason="MIGRATION_TEST_POSTGRES not set")

# Runs at the root of a 0.2.18 catalog: (key, beamline, session)
RUNS = [
    ("run-1", "i22", "cm12345-1"),
    ("run-2", "i22", "cm12345-1"),
    ("run-3", "i22", "cm12345-2"),
    ("run-4", "p46", "mx67890-3"),
    ("clash", "p46", "mx67890-3"),
    ("no-session", "i22", None),
]


def sql(uri: str, statement: str, **params):
    async def run():
        engine = create_async_engine(
            uri.replace("postgresql://", "postgresql+asyncpg://")
        )
        try:
            async with engine.begin() as conn:
                result = await conn.execute(text(statement), params)
                return result.all() if result.returns_rows else []
        finally:
            await engine.dispose()

    return asyncio.run(run())


@pytest.fixture
def database():
    name = f"migration_{uuid.uuid4().hex[:8]}"
    subprocess.run(
        ["psql", f"{SERVER}/postgres", "-qc", f"CREATE DATABASE {name}"], check=True
    )
    yield f"{SERVER}/{name}"
    subprocess.run(
        ["psql", f"{SERVER}/postgres", "-qc", f"DROP DATABASE {name} WITH (FORCE)"],
        check=True,
    )


def tiled_0_2_18(*args: str) -> None:
    subprocess.run(
        ["uvx", "--from", "tiled[server]==0.2.18", "tiled", *args], check=True
    )


def script(name: str, *args: str) -> str:
    return subprocess.run(
        ["uv", "run", "--script", str(HERE / name), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


PATH = (
    "(SELECT string_agg(a.key, '/' ORDER BY c.depth DESC) "
    "FROM nodes_closure c JOIN nodes a ON a.id = c.ancestor "
    "WHERE c.descendant = n.id AND a.id != 0)"
)


def paths(uri: str) -> set[str]:
    return {path for (path,) in sql(uri, f"SELECT {PATH} FROM nodes n WHERE n.id != 0")}


def tree(uri: str) -> dict[str, list[str]]:
    "Every node's path and tags (tiled's current schema)."
    rows = sql(
        uri,
        f"SELECT {PATH}, "
        "(SELECT coalesce(json_agg(t.name ORDER BY t.name), '[]') "
        "FROM node_access_tags_association x JOIN access_tags t ON t.id = x.tag_id "
        "WHERE x.node_id = n.id) FROM nodes n WHERE n.id != 0",
    )
    return dict(rows)


def test_migrates_production_layout(database):
    tiled_0_2_18("catalog", "init", database)
    for i, (key, beamline, session) in enumerate(RUNS, start=1):
        start = {"uid": key, "instrument": beamline}
        if session:
            start["instrument_session"] = session
        sql(
            database,
            "INSERT INTO nodes (parent, key, structure_family, metadata, specs, "
            "access_blob) VALUES (0, :key, 'container', CAST(:md AS jsonb), '[]', "
            "CAST(:blob AS jsonb))",
            key=key,
            md=json.dumps({"start": start}),
            blob=json.dumps({"tags": [str(i)]}),
        )
        sql(
            database,
            "INSERT INTO nodes (parent, key, structure_family, metadata, specs, "
            "access_blob) SELECT id, 'primary', 'container', '{}', '[]', '{}' "
            "FROM nodes WHERE parent = 0 AND key = :key",
            key=key,
        )
    script("migrate_node_structure.py", database)
    assert "i22/cm12345/cm12345-1/run-1" in paths(database)

    # A session folder hydrate made before the migration, with a run of the
    # same key as one being moved in.
    tiled_0_2_18("catalog", "upgrade-database", database)
    p46 = sql(database, "SELECT id FROM nodes WHERE parent = 0 AND key = 'p46'")[0][0]
    for parent_key, key in ((None, "mx67890-3"), ("mx67890-3", "raw")):
        parent = (
            p46
            if parent_key is None
            else sql(
                database,
                "SELECT id FROM nodes WHERE parent = :p AND key = :k",
                p=p46,
                k=parent_key,
            )[0][0]
        )
        sql(
            database,
            "INSERT INTO nodes (parent, key, structure_family, metadata, specs, "
            "access_blob) VALUES (:p, :k, 'container', '{}', '[]', '{}')",
            p=parent,
            k=key,
        )
    raw = sql(
        database,
        "SELECT r.id FROM nodes r JOIN nodes s ON s.id = r.parent "
        "WHERE s.parent = :p AND r.key = 'raw'",
        p=p46,
    )[0][0]
    sql(
        database,
        "INSERT INTO nodes (parent, key, structure_family, metadata, specs, "
        "access_blob) VALUES (:p, 'clash', 'container', '{}', '[]', '{}')",
        p=raw,
    )

    # A session folder keyed in upper case: it comes out lower case, where
    # the policy, hydrate and blueapi look for it.
    sql(database, "UPDATE nodes SET key = 'CM12345-2' WHERE key = 'cm12345-2'")

    out = script("migrate_to_session_folders.py", database)
    assert "Left in place, key already in raw: mx67890-3/clash" in out
    after = tree(database)
    assert not any("CM12345" in path for path in after)

    for key, beamline, session in RUNS[:4]:
        assert after[f"{beamline}/{session}/raw/{key}"] == ["raw"]
        assert after[f"{beamline}/{session}/raw/{key}/primary"] == ["raw"]
    assert after["i22"] == ["i22"]
    assert after["i22/cm12345-1"] == ["12345-1"]
    assert after["i22/cm12345-2/processed"] == ["processed"]
    assert after["p46/mx67890-3"] == ["67890-3"]
    # proposal folders are gone, except the one still holding the clash
    assert not any(path.startswith("i22/cm12345/") for path in after)
    assert "i22/cm12345" not in after
    assert "p46/mx67890/mx67890-3/clash" in after
    # root runs are untouched
    assert "no-session" in after
    # closure: every moved run has itself, raw, session, instrument, root
    depth = sql(
        database,
        "SELECT count(*) FROM nodes_closure c JOIN nodes n ON n.id = c.descendant "
        "WHERE n.key = 'run-1'",
    )[0][0]
    assert depth == 5

    # rerun: nothing left to do
    again = script("migrate_to_session_folders.py", database)
    assert "runs moved: 0" in again
    assert tree(database) == after
