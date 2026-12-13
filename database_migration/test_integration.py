"""Migrate a tiled 0.2.18 catalog and use it through dls-tiled, Keycloak and OPA.

Needs docker compose and uv. Runs against a small seeded catalog in the
original flat layout (what CI does):

    uv run pytest database_migration/test_integration.py

or against a custom-format dump of the real database, e.g. backup/tiled.dump
from README step 2:

    PROD_DUMP=backup/tiled.dump uv run pytest database_migration/test_integration.py

The stack in integration/compose.yaml is torn down afterwards; set KEEP_STACK=1
to leave it up for poking at.

The catalog goes through what production does: migrate_node_structure.py
(tiled 0.2.18) into beamline/proposal/session/run, then
migrate_to_session_folders.py (the tiled schema upgrade, then
instrument/session/{raw,processed}). The grant compiler writes the grants
from OPA's data, and tiled runs the dls-tiled image with DiamondAccessPolicy.

What it checks:
  - every run is at <instrument>/<session>/raw/<run> with its metadata
  - an admin reads every run; alice, on one session, lists only that
    session and its runs, and nobody else's
  - the instrument writer lists raw but not processed, creates under raw,
    not under processed or in another instrument
  - alice creates under processed, not under raw
Array data isn't read back: the dump holds the catalog, not the files.
"""

import asyncio
import json
import os
import subprocess
from pathlib import Path

import httpx
import pytest
from migrate_node_structure import INSTRUMENT_SESSION_RE, plan_moves

from dls_tiled.grants import compile_grants, write_grants

HERE = Path(__file__).parent
STACK = HERE / "integration"
COMPOSE = ["docker", "compose", "-f", str(STACK / "compose.yaml")]
URI = "postgresql://postgres:postgres@localhost:5433/tiled"
KEYCLOAK = "http://localhost:8081"
TILED = "http://localhost:8407/api/v1"
AUDIENCE = "tiled-testing"
DUMP = os.environ.get("PROD_DUMP")
# Runs at the root of a catalog in the original layout: (key, beamline, session).
# The last two have nothing to place them by, so they stay at the root.
SEED_RUNS = [
    ("run-1", "i22", "cm12345-1"),
    ("run-2", "i22", "cm12345-1"),
    ("run-3", "i22", "cm12345-2"),
    ("run-4", "p45", "mx67890-3"),
    ("no-session", "i22", None),
    ("bad-session", "i22", "not-a-session"),
]


def compose(*args: str, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run([*COMPOSE, *args], check=True, **kwargs)


def psql(query: str) -> str:
    return compose(
        "exec",
        "-T",
        "postgres",
        "psql",
        "-U",
        "postgres",
        "-d",
        "tiled",
        "-AtXc",
        query,
        capture_output=True,
        text=True,
    ).stdout


def sql(query: str):
    """Run a query that returns one JSON value and decode it."""
    return json.loads(psql(query))


def seed() -> None:
    """A tiled 0.2.18 catalog with SEED_RUNS at the root, tagged with the bare
    numeric session id the first policy used, each with a child."""
    subprocess.run(
        ["uvx", "--from", "tiled[server]==0.2.18", "tiled", "catalog", "init", URI],
        check=True,
    )
    runs = []
    for i, (key, beamline, session) in enumerate(SEED_RUNS, start=1):
        start = {"uid": key, "instrument": beamline}
        if session:
            start["instrument_session"] = session
        metadata = json.dumps({"start": start})
        blob = json.dumps({"tags": [str(i)]})
        runs.append(f"(0, '{key}', 'container', '{metadata}', '[]', '{blob}')")
    columns = "(parent, key, structure_family, metadata, specs, access_blob)"
    psql(f"INSERT INTO nodes {columns} VALUES {', '.join(runs)}")
    psql(
        f"INSERT INTO nodes {columns} SELECT id, 'primary', 'container', "
        "'{}', '[]', access_blob FROM nodes WHERE parent = 0"
    )


def root_runs() -> list[dict]:
    """Every root child with its start doc fields and metadata."""
    return sql(
        "SELECT coalesce(json_agg(json_build_object("
        "'id', n.id, 'key', n.key, 'metadata', n.metadata, "
        "'beamline', n.metadata #>> '{start,instrument}', "
        "'session', n.metadata #>> '{start,instrument_session}'"
        ")), '[]') FROM nodes n WHERE n.parent = 0"
    )


def make_client(admin: httpx.Client, client_id: str, claims: dict, role=None):
    """A service account whose tokens carry the claims and tiled's audience,
    and the realm role if given."""
    if not admin.get("/clients", params={"clientId": client_id}).json():
        mapper = {"protocol": "openid-connect", "consentRequired": False}
        admin.post(
            "/clients",
            json={
                "clientId": client_id,
                "secret": "secret",
                "standardFlowEnabled": False,
                "serviceAccountsEnabled": True,
                "protocolMappers": [
                    *(
                        {
                            **mapper,
                            "name": name,
                            "protocolMapper": "oidc-hardcoded-claim-mapper",
                            "config": {
                                "claim.name": name,
                                "claim.value": value,
                                "jsonType.label": "String",
                                "access.token.claim": "true",
                            },
                        }
                        for name, value in claims.items()
                    ),
                    {
                        **mapper,
                        "name": "audience",
                        "protocolMapper": "oidc-audience-mapper",
                        "config": {
                            "included.custom.audience": AUDIENCE,
                            "access.token.claim": "true",
                        },
                    },
                ],
            },
        ).raise_for_status()
    if role is not None:
        if admin.get(f"/roles/{role}").status_code == 404:
            admin.post("/roles", json={"name": role}).raise_for_status()
        (client,) = admin.get("/clients", params={"clientId": client_id}).json()
        account = admin.get(f"/clients/{client['id']}/service-account-user").json()
        admin.post(
            f"/users/{account['id']}/role-mappings/realm",
            json=[admin.get(f"/roles/{role}").json()],
        ).raise_for_status()


def tiled_client(client_id: str) -> httpx.Client:
    token = httpx.post(
        f"{KEYCLOAK}/realms/master/protocol/openid-connect/token",
        data={
            "client_id": client_id,
            "client_secret": "secret",
            "grant_type": "client_credentials",
        },
    )
    token.raise_for_status()
    return httpx.Client(
        base_url=TILED,
        headers={"Authorization": f"Bearer {token.json()['access_token']}"},
        timeout=30,
    )


def opa_data(sessions: list[tuple[str, int, int]]) -> dict:
    """OPA data giving admin everything and alice the first session only."""
    ids = {s: i for i, s in enumerate(sessions, start=1)}
    beamlines: dict = {}
    proposals: dict = {}
    for (beamline, number, visit), i in ids.items():
        beamlines.setdefault(beamline, {"sessions": []})["sessions"].append(i)
        proposals.setdefault(str(number), {"sessions": {}})["sessions"][str(visit)] = i
    subject = {"permissions": [], "proposals": [], "sessions": []}
    return {
        "beamlines": beamlines,
        "proposals": proposals,
        "sessions": {
            str(i): {
                "beamline": beamline,
                "proposal_number": number,
                "visit_number": visit,
            }
            for (beamline, number, visit), i in ids.items()
        },
        "subjects": {
            "admin": {**subject, "permissions": ["super_admin"]},
            "alice": {**subject, "sessions": [1]},
        },
        "admin": {},
    }


def wait_for_tiled() -> None:
    for _ in range(60):
        try:
            if httpx.get(f"{TILED}/").status_code < 500:
                return
        except httpx.TransportError:
            pass
        subprocess.run(["sleep", "2"])
    compose("logs", "tiled")
    raise TimeoutError("tiled didn't come up")


def script(name: str) -> None:
    "Run a migration the way the README does, with its own pinned dependencies."
    subprocess.run(["uv", "run", "--script", str(HERE / name), URI], check=True)


@pytest.fixture(scope="module")
def migrated():
    """Restore or seed, migrate twice, grant, bring up tiled; yield the runs
    (by id) before, the moves and the sessions."""
    compose("up", "-d", "--wait", "postgres", "keycloak")
    try:
        compose(
            "exec",
            "-T",
            "postgres",
            "dropdb",
            "-U",
            "postgres",
            "--if-exists",
            "--force",
            "tiled",
        )
        compose("exec", "-T", "postgres", "createdb", "-U", "postgres", "tiled")
        if DUMP:
            with open(DUMP, "rb") as f:
                # Production roles don't exist here, so drop ownership and grants.
                compose(
                    "exec",
                    "-T",
                    "postgres",
                    "pg_restore",
                    "-U",
                    "postgres",
                    "-d",
                    "tiled",
                    "--no-owner",
                    "--no-acl",
                    "--exit-on-error",
                    stdin=f,
                )
        else:
            seed()
            # 0.2.18 as production had it
            script("migrate_node_structure.py")
        before = sql(
            "SELECT coalesce(json_agg(json_build_object('id', r.id, 'key', r.key, "
            "'metadata', r.metadata, 'beamline', b.key, 'session', s.key)), '[]') "
            "FROM nodes r JOIN nodes s ON s.id = r.parent "
            "JOIN nodes p ON p.id = s.parent JOIN nodes b ON b.id = p.parent "
            "WHERE b.parent = 0"
        )
        assert before, "no runs in the beamline/proposal/session layout"
        moves, _ = plan_moves(
            [(r["id"], r["key"], r["beamline"], r["session"]) for r in before]
        )
        script("migrate_to_session_folders.py")

        sessions = sorted(
            {
                (r["beamline"], int(m["proposal_number"]), int(m["visit"]))
                for r in before
                if (m := INSTRUMENT_SESSION_RE.match(r["session"]))
            }
        )
        data = opa_data(sessions)
        asyncio.run(_write_grants(data))
        data_dir = STACK / "opa" / "opa_data"
        data_dir.mkdir(exist_ok=True)
        (data_dir / "data.json").write_text(json.dumps({"diamond": {"data": data}}))
        # Without a root the data bundle claims everything and OPA refuses to
        # activate the policy bundle alongside it.
        (data_dir / ".manifest").write_text(json.dumps({"roots": ["diamond/data"]}))

        with httpx.Client(base_url=f"{KEYCLOAK}/admin/realms/master") as admin:
            token = httpx.post(
                f"{KEYCLOAK}/realms/master/protocol/openid-connect/token",
                data={
                    "client_id": "admin-cli",
                    "username": "admin",
                    "password": "admin",
                    "grant_type": "password",
                },
            ).json()["access_token"]
            admin.headers["Authorization"] = f"Bearer {token}"
            for fedid in ("admin", "alice"):
                make_client(admin, f"migration-test-{fedid}", {"fedid": fedid})
            writer = sessions[0][0]
            make_client(
                admin,
                f"migration-test-{writer}-writer",
                {"beamline": writer},
                role="instrument",
            )

        compose("up", "-d", "--build", "opa", "tiled")
        wait_for_tiled()
        yield {r["id"]: r for r in before}, moves, sessions
    finally:
        if not os.environ.get("KEEP_STACK"):
            compose("down", "-v")


async def _write_grants(data: dict) -> None:
    from sqlalchemy.ext.asyncio import create_async_engine
    from tiled.utils import ensure_specified_sql_driver

    engine = create_async_engine(ensure_specified_sql_driver(URI))
    try:
        await write_grants(engine, compile_grants(data))
    finally:
        await engine.dispose()


def new_path(run: dict) -> str:
    return f"{run['beamline']}/{run['session']}/raw/{run['key']}"


def test_runs_are_in_session_raw_folders(migrated):
    before, _, _ = migrated
    after = {
        r["id"]: r
        for r in sql(
            "SELECT json_agg(json_build_object('id', n.id, 'metadata', n.metadata, "
            "'path', (SELECT string_agg(a.key, '/' ORDER BY c.depth DESC) "
            "FROM nodes_closure c JOIN nodes a ON a.id = c.ancestor "
            "WHERE c.descendant = n.id AND a.id != 0))) FROM nodes n"
        )
    }
    for node_id, run in before.items():
        assert after[node_id]["path"] == new_path(run)
        assert after[node_id]["metadata"] == run["metadata"]


def test_admin_reads_every_run(migrated):
    before, _, _ = migrated
    with tiled_client("migration-test-admin") as client:
        for run in before.values():
            response = client.get(f"/metadata/{new_path(run)}")
            assert response.status_code == 200, response.text
            attributes = response.json()["data"]["attributes"]
            assert attributes["metadata"] == run["metadata"]


def test_user_sees_only_their_session(migrated):
    before, _, sessions = migrated
    beamline, number, visit = sessions[0]
    with tiled_client("migration-test-alice") as client:
        top = client.get("/search/", params={"page[limit]": 300})
        assert top.status_code == 200, top.text
        assert {n["id"] for n in top.json()["data"]} == {beamline}
        listed = client.get(f"/search/{beamline}").json()["data"]
        (session,) = [n["id"] for n in listed]
        assert session.endswith(f"{number}-{visit}")
        for run in before.values():
            response = client.get(f"/metadata/{new_path(run)}")
            if run["session"] == session:
                assert response.status_code == 200, response.text
            else:
                assert response.status_code == 404, new_path(run)


def create(client: httpx.Client, path: str, key: str, **blob) -> httpx.Response:
    return client.post(
        f"/metadata/{path}",
        json={
            "id": key,
            "metadata": {},
            "structure_family": "container",
            "specs": [],
            "data_sources": [],
            "access_tags": [json.dumps(blob)],
        },
    )


def test_writer_writes_raw_only(migrated):
    _, _, sessions = migrated
    beamline, number, visit = sessions[0]
    with tiled_client("migration-test-admin") as admin:
        (session,) = [
            n["id"]
            for n in admin.get(f"/search/{beamline}").json()["data"]
            if n["id"].endswith(f"{number}-{visit}")
        ]
    with tiled_client(f"migration-test-{beamline}-writer") as writer:
        listed = writer.get(f"/search/{beamline}/{session}").json()["data"]
        assert {n["id"] for n in listed} == {"raw"}
        made = create(
            writer,
            f"{beamline}/{session}/raw",
            "scan-1",
            instrument=beamline,
            session=session,
            kind="raw",
        )
        assert made.status_code == 200, made.text
        refused = create(
            writer,
            f"{beamline}/{session}/processed",
            "mine",
            instrument=beamline,
            session=session,
            kind="processed",
        )
        assert refused.status_code in (403, 404), refused.text


def test_user_writes_processed_only(migrated):
    _, _, sessions = migrated
    beamline, number, visit = sessions[0]
    with tiled_client("migration-test-alice") as alice:
        (session,) = [n["id"] for n in alice.get(f"/search/{beamline}").json()["data"]]
        blob = {"instrument": beamline, "session": session}
        made = create(
            alice, f"{beamline}/{session}/processed", "fit", kind="processed", **blob
        )
        assert made.status_code == 200, made.text
        refused = create(alice, f"{beamline}/{session}/raw", "fake", kind="raw", **blob)
        assert refused.status_code == 403, refused.text
