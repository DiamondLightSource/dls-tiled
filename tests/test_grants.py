import io
import json
import tarfile

import httpx
import pytest

from authz_data import DATA
from dls_tiled.grants import (
    READ,
    USER_PROCESSED,
    WRITER_RAW,
    GrantCompiler,
    compile_grants,
    data_from_bundle,
)
from dls_tiled.tags import PUBLIC_TAG, SUPER_ADMIN_TAG

pytestmark = pytest.mark.anyio


def test_session_members_read_their_sessions():
    grants = compile_grants(DATA)
    assert grants["12345-1"]["alice"] == READ
    assert grants["i22"]["alice"] == READ
    assert "alice" not in grants["12345-2"]
    assert "alice" not in grants["p46"]
    # via proposal
    assert grants["67890-1"]["bob"] == READ
    assert grants["p46"]["bob"] == READ


def test_members_read_raw_and_write_processed():
    grants = compile_grants(DATA)
    for user in ("alice", "bob", "carol"):
        assert grants["raw"][user] == READ
        assert grants["processed"][user] == USER_PROCESSED
    # no sessions, no data
    assert "dave" not in grants["raw"]
    assert "dave" not in grants["processed"]


def test_instrument_admin_gets_every_session_of_the_instrument():
    grants = compile_grants(DATA)
    assert grants["12345-1"]["carol"] == READ
    assert grants["12345-2"]["carol"] == READ
    assert "carol" not in grants["67890-1"]


def test_writer_writes_raw_on_its_instrument_only():
    grants = compile_grants(DATA)
    writer = "instrument:p46"
    assert grants["p46"][writer] == {"read:metadata"}
    assert grants["67890-1"][writer] == {"read:metadata"}
    assert grants["raw"][writer] == WRITER_RAW
    assert writer not in grants["processed"]
    assert writer not in grants["i22"]
    assert writer not in grants["12345-1"]


def test_super_admin_is_marked_not_expanded():
    grants = compile_grants(DATA)
    assert grants[SUPER_ADMIN_TAG] == {"admin": {"read:metadata"}}
    assert not any(
        "admin" in principals
        for tag, principals in grants.items()
        if tag != SUPER_ADMIN_TAG
    )


def test_every_node_tag_is_defined():
    assert {
        PUBLIC_TAG,
        "raw",
        "processed",
        "i22",
        "p46",
        "12345-1",
        "12345-2",
        "67890-1",
    } <= set(compile_grants(DATA))


def bundle(document: dict) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        content = json.dumps(document).encode()
        info = tarfile.TarInfo("/diamond/data/data.json")
        info.size = len(content)
        tar.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def test_data_from_bundle_and_json():
    assert data_from_bundle(bundle(DATA)) == DATA
    assert data_from_bundle(json.dumps({"diamond": {"data": DATA}}).encode()) == DATA
    assert data_from_bundle(json.dumps(DATA).encode()) == DATA
    with pytest.raises(ValueError):
        data_from_bundle(b"{}")


async def test_compiler_rewrites_only_when_the_etag_changes(tmp_path):
    from sqlalchemy import text

    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.headers.get("If-None-Match"))
        if request.headers.get("If-None-Match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(200, content=bundle(DATA), headers={"ETag": '"v1"'})

    compiler = GrantCompiler(
        "http://bundles/authz.tar.gz", f"sqlite:///{tmp_path}/c.db"
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await compiler.sync(client) is True
        assert await compiler.sync(client) is False
    assert requests == [None, '"v1"']
    async with compiler.engine.connect() as conn:
        count = (
            await conn.execute(text("SELECT count(*) FROM access_grants"))
        ).scalar()
    await compiler.close()
    assert count == sum(
        len(s) for p in compile_grants(DATA).values() for s in p.values()
    )


async def test_compiler_reads_a_local_file(tmp_path):
    path = tmp_path / "data.json"
    path.write_text(json.dumps({"diamond": {"data": DATA}}))
    compiler = GrantCompiler(str(path), f"sqlite:///{tmp_path}/c.db")
    async with httpx.AsyncClient() as client:
        assert await compiler.sync(client) is True
        assert await compiler.sync(client) is False
    await compiler.close()


def test_a_malformed_session_is_skipped_not_fatal():
    import copy

    data = copy.deepcopy(DATA)
    data["sessions"]["99"] = {
        "beamline": "i22",
        "proposal_number": None,
        "visit_number": 1,
    }
    data["sessions"]["98"] = {"proposal_number": 1, "visit_number": 1}
    data["beamlines"]["i22"]["sessions"].append(99)
    grants = compile_grants(data)
    assert grants["12345-1"]["alice"] == {"read:metadata", "read:data"}
