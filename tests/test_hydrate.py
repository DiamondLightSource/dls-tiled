import json

import httpx
import pytest
from tiled.catalog import from_uri

from dls_tiled.hydrate import hydrate
from dls_tiled.sessions import SessionService

pytestmark = pytest.mark.anyio

GRAPH = "http://graph.example/graphql"
SESSIONS = {
    "i22": [("cm12345", 12345, n) for n in range(1, 6)],
    "p46": [("MX67890", 67890, 1), (None, 1, 1)],
}


class FakeGraph:
    """Answers the two queries, two sessions a page."""

    def __init__(self):
        self.calls = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        variables = body.get("variables") or {}
        self.calls.append(variables)
        if "instruments" in body["query"] and "instrumentByName" not in body["query"]:
            return httpx.Response(
                200, json={"data": {"instruments": [{"name": n} for n in SESSIONS]}}
            )
        rows = SESSIONS.get(variables["name"])
        if rows is None:
            return httpx.Response(200, json={"data": {"instrumentByName": None}})
        start = int(variables["after"] or 0)
        page = rows[start : start + 2]
        edges = [
            {
                "node": {
                    "instrumentSessionNumber": visit,
                    "instrumentSessionReference": f"{code}-{visit}" if code else None,
                    "startTime": "2026-01-01T00:00:00+00:00",
                    "endTime": None,
                    "proposal": {
                        "proposalNumber": number,
                        "proposalReference": code,
                    },
                }
            }
            for code, number, visit in page
        ]
        more = start + 2 < len(rows)
        return httpx.Response(
            200,
            json={
                "data": {
                    "instrumentByName": {
                        "instrumentSessions": {
                            "edges": edges,
                            "pageInfo": {
                                "hasNextPage": more,
                                "endCursor": str(start + 2),
                            },
                        }
                    }
                }
            },
        )


async def fetch():
    graph = FakeGraph()
    async with SessionService(
        GRAPH, token="t", transport=httpx.MockTransport(graph.handler)
    ) as service:
        return await service.sessions(), graph


async def test_sessions_are_paged_for_every_instrument():
    sessions, graph = await fetch()
    assert [s.reference for s in sessions["i22"]] == [
        f"cm12345-{n}" for n in range(1, 6)
    ]
    # the reference is lower case, and a session with no reference is skipped
    assert [s.reference for s in sessions["p46"]] == ["mx67890-1"]
    assert sessions["p46"][0].bare == "67890-1"
    assert len([c for c in graph.calls if c.get("name") == "i22"]) == 3


async def test_hydrate_makes_tagged_folders_once(tmp_path):
    sessions, _ = await fetch()
    uri = f"sqlite:///{tmp_path}/catalog.db"
    catalog = from_uri(uri, writable_storage=str(tmp_path), init_if_not_exists=True)
    await catalog.startup()
    try:
        first = await hydrate(uri, sessions)
        assert first == {"instruments": 2, "sessions": 6, "folders": 12}
        await hydrate(uri, sessions)  # rerun: nothing new

        node = await catalog.lookup_adapter(["i22"])
        assert node.access_tags == {"i22"}
        assert sorted(k for k, _ in await node.items_range(0, None)) == [
            f"cm12345-{n}" for n in range(1, 6)
        ]
        session = await catalog.lookup_adapter(["p46", "mx67890-1"])
        assert session.access_tags == {"67890-1"}
        assert session.metadata()["instrument_session"] == "mx67890-1"
        for kind in ("raw", "processed"):
            folder = await catalog.lookup_adapter(["p46", "mx67890-1", kind])
            assert folder.access_tags == {kind}
        count = await catalog.context.execute("SELECT count(*) FROM nodes")
        assert count.scalar() == 1 + 2 + 6 + 12
    finally:
        await catalog.shutdown()
