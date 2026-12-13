"""The policy against a real (SQLite) catalog, with grants from the compiler."""

import base64
import collections
import json
import uuid

import httpx
import pytest
from pydantic import SecretStr
from tiled.access_control.access_policies import ALL_ACCESS
from tiled.access_control.protocols import ApprovedAccessTags
from tiled.access_control.scopes import ALL_SCOPES
from tiled.catalog import from_uri
from tiled.server.schemas import Principal, PrincipalType
from tiled.server.utils import filter_for_access
from tiled.structures.core import StructureFamily

from authz_data import DATA
from dls_tiled import policy as policy_module
from dls_tiled.grants import (
    READ,
    USER_PROCESSED,
    WRITER_RAW,
    compile_grants,
    write_grants,
)
from dls_tiled.policy import DiamondAccessPolicy

pytestmark = pytest.mark.anyio

OPA = "http://opa.example:8181/v1/data/"

# key path -> the tag the policy stamps on it
TREE = {
    ("i22",): "i22",
    ("i22", "cm12345-1"): "12345-1",
    ("i22", "cm12345-1", "raw"): "raw",
    ("i22", "cm12345-1", "raw", "run1"): "raw",
    ("i22", "cm12345-1", "processed"): "processed",
    ("i22", "cm12345-1", "processed", "p1"): "processed",
    ("i22", "cm12345-2"): "12345-2",
    ("i22", "cm12345-2", "raw"): "raw",
    ("i22", "cm12345-2", "raw", "run2"): "raw",
    ("p46",): "p46",
    ("p46", "mx67890-1"): "67890-1",
    ("p46", "mx67890-1", "raw"): "raw",
    ("p46", "mx67890-1", "processed"): "processed",
}


def token(**claims) -> str:
    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    return f"{part({'alg': 'none'})}.{part(claims)}.sig"


def principal(**claims) -> Principal:
    return Principal(
        uuid=uuid.uuid4(),
        type=PrincipalType.user,
        access_token=SecretStr(token(**claims)),
    )


def user(fedid):
    return principal(fedid=fedid, azp="tiled-cli")


def writer(instrument):
    return principal(
        beamline=instrument,
        azp=f"{instrument}-blueapi",
        realm_access={"roles": ["instrument"]},
    )


@pytest.fixture
async def catalog(tmp_path):
    adapter = from_uri(
        f"sqlite:///{tmp_path}/catalog.db",
        writable_storage=str(tmp_path / "data"),
        init_if_not_exists=True,
    )
    await adapter.startup()
    await write_grants(adapter.context.engine, compile_grants(DATA))
    for path, tag in TREE.items():
        parent = await adapter.lookup_adapter(list(path[:-1]))
        await parent.create_node(
            StructureFamily.container,
            metadata={},
            key=path[-1],
            access_tags=ApprovedAccessTags({tag}),
        )
    yield adapter
    await adapter.shutdown()


@pytest.fixture
async def policy(catalog):
    policy = DiamondAccessPolicy(
        OPA, token_audience="tiled-testing", admin_clients=["tiled-sync"]
    )
    await policy.access_tags_parser.connect(catalog.context.database_settings)
    return policy


async def visible(catalog, policy, who, path=()) -> list[str]:
    """The children of path that `who` can list, walking down as tiled does."""
    metrics = collections.defaultdict(lambda: {"dur": 0})
    entry = catalog
    for segment in [None, *path]:
        if segment is not None:
            entry = await entry.lookup_adapter([segment])
        entry = await filter_for_access(
            entry, policy, who, None, set(), ["read:metadata"], metrics
        )
    if not hasattr(entry, "items_range"):  # tiled's EMPTY_NODE
        return []
    return sorted(key for key, _ in await entry.items_range(0, None))


async def test_user_sees_only_their_sessions(catalog, policy):
    alice = user("alice")
    assert await visible(catalog, policy, alice) == ["i22"]
    assert await visible(catalog, policy, alice, ["i22"]) == ["cm12345-1"]
    assert await visible(catalog, policy, alice, ["i22", "cm12345-1"]) == [
        "processed",
        "raw",
    ]
    assert await visible(catalog, policy, alice, ["i22", "cm12345-1", "raw"]) == [
        "run1"
    ]


async def test_proposal_member_and_instrument_admin(catalog, policy):
    assert await visible(catalog, policy, user("bob")) == ["p46"]
    carol = user("carol")
    assert await visible(catalog, policy, carol, ["i22"]) == ["cm12345-1", "cm12345-2"]


async def test_nobody_sees_nothing(catalog, policy):
    assert await visible(catalog, policy, user("dave")) == []
    assert await visible(catalog, policy, principal(azp="someone")) == []


async def test_writer_sees_raw_not_processed(catalog, policy):
    p46 = writer("p46")
    assert await visible(catalog, policy, p46) == ["p46"]
    assert await visible(catalog, policy, p46, ["p46", "mx67890-1"]) == ["raw"]


async def test_admins_see_everything(catalog, policy):
    for who in (user("admin"), principal(azp="tiled-sync")):
        assert (
            await policy.filters(catalog, who, None, set(), {"read:metadata"})
            == ALL_ACCESS
        )


async def test_instrument_role_needs_the_role(catalog, policy):
    # a beamline claim alone (e.g. blueapi's older service accounts) is no writer
    assert await visible(catalog, policy, principal(beamline="p46")) == []


async def scopes(catalog, policy, who, path):
    node = await catalog.lookup_adapter(list(path))
    return set(await policy.allowed_scopes(node, who, None, set()))


async def test_allowed_scopes_by_role_and_kind(catalog, policy):
    alice, p46 = user("alice"), writer("p46")
    assert await scopes(catalog, policy, alice, ["i22", "cm12345-1", "raw"]) == READ
    assert (
        await scopes(catalog, policy, alice, ["i22", "cm12345-1", "processed"])
        == USER_PROCESSED
    )
    assert await scopes(catalog, policy, alice, ["i22", "cm12345-1"]) == READ
    assert await scopes(catalog, policy, p46, ["p46", "mx67890-1", "raw"]) == WRITER_RAW
    assert (
        await scopes(catalog, policy, p46, ["p46", "mx67890-1", "processed"]) == set()
    )
    assert await scopes(catalog, policy, p46, ["p46", "mx67890-1"]) == {"read:metadata"}
    # the root carries the public tag
    assert await scopes(catalog, policy, user("dave"), []) == READ


class FakeOPA:
    def __init__(self, answer):
        self.answer = answer
        self.inputs: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert str(request.url) == OPA + "tiled/user_session"
        self.inputs.append(json.loads(request.content)["input"])
        return httpx.Response(200, json={"result": self.answer} if self.answer else {})


@pytest.fixture
def opa(monkeypatch):
    fake = FakeOPA(["some-tags"])
    real = httpx.AsyncClient
    monkeypatch.setattr(
        policy_module.httpx,
        "AsyncClient",
        lambda *a, **k: real(*a, transport=httpx.MockTransport(fake.handler), **k),
    )
    return fake


def blob(**fields):
    return frozenset({json.dumps(fields)})


PROCESSED = blob(instrument="i22", session="cm12345-1", kind="processed")
RAW_P46 = blob(instrument="p46", session="mx67890-1", kind="raw")


async def test_user_creates_processed(policy, opa):
    assert await policy.init_node(user("alice"), None, set(), PROCESSED) == (
        True,
        {"processed"},
    )
    (sent,) = opa.inputs
    assert sent["beamline"] == "i22"
    assert (sent["proposal"], sent["visit"]) == ("12345", 1)
    assert sent["audience"] == "tiled-testing"


@pytest.mark.parametrize(
    "tags",
    [
        blob(instrument="i22", session="cm12345-1", kind="raw"),
        blob(instrument="i22", session="cm12345-1"),
        blob(instrument="i22"),
        None,
    ],
)
async def test_user_creates_nothing_else(policy, opa, tags):
    with pytest.raises(ValueError):
        await policy.init_node(user("alice"), None, set(), tags)
    assert opa.inputs == []


async def test_opa_refusal_is_final(policy, opa):
    opa.answer = None
    with pytest.raises(ValueError):
        await policy.init_node(user("alice"), None, set(), PROCESSED)


async def test_writer_creates_its_raw(policy, opa):
    assert await policy.init_node(writer("p46"), None, set(), RAW_P46) == (
        True,
        {"raw"},
    )


@pytest.mark.parametrize(
    "tags",
    [
        blob(instrument="p46", session="mx67890-1", kind="processed"),
        blob(instrument="p46", session="mx67890-1"),
        blob(instrument="p46"),
        blob(instrument="i22", session="cm12345-1", kind="raw"),
    ],
)
async def test_writer_creates_nothing_else(policy, opa, tags):
    with pytest.raises(ValueError):
        await policy.init_node(writer("p46"), None, set(), tags)


async def test_admin_creates_without_opa(policy, opa):
    assert await policy.init_node(
        principal(azp="tiled-sync"), None, set(), PROCESSED
    ) == (
        True,
        {"processed"},
    )
    assert opa.inputs == []


async def test_retagging_is_admin_only(catalog, policy):
    node = await catalog.lookup_adapter(["i22", "cm12345-1", "processed"])
    assert await policy.modify_node(node, user("alice"), None, set(), PROCESSED) == (
        False,
        {"processed"},
    )
    raw = blob(instrument="i22", session="cm12345-1", kind="raw")
    with pytest.raises(ValueError):
        await policy.modify_node(node, user("alice"), None, set(), raw)
    assert await policy.modify_node(node, user("admin"), None, set(), raw) == (
        True,
        {"raw"},
    )


async def test_user_creates_processed_by_session(policy, opa):
    # The instrument comes from the session's folder, i22/cm12345-1
    assert await policy.init_node(
        user("alice"), None, set(), {"cm12345-1:processed"}
    ) == (True, {"processed"})
    (sent,) = opa.inputs
    assert sent["beamline"] == "i22"
    assert (sent["proposal"], sent["visit"]) == ("12345", 1)


async def test_writer_creates_its_raw_by_session(policy, opa):
    assert await policy.init_node(writer("p46"), None, set(), {"mx67890-1:raw"}) == (
        True,
        {"raw"},
    )


@pytest.mark.parametrize(
    "who,tags",
    [
        (user("alice"), "cm12345-1:raw"),  # users don't write raw
        (writer("p46"), "mx67890-1:processed"),  # writers don't write processed
        (writer("p46"), "cm12345-1:raw"),  # another instrument's session
        (writer("p46"), "mx99999-1:raw"),  # no folder for the session
    ],
)
async def test_session_requests_are_checked(policy, opa, who, tags):
    with pytest.raises(ValueError):
        await policy.init_node(who, None, set(), {tags})


async def test_node_must_go_in_the_folder_its_tag_names(catalog, policy, opa):
    async def init(who, tags, *path):
        parent = await catalog.lookup_adapter(list(path))
        return await policy.init_node(who, None, set(), {tags}, parent=parent)

    alice = user("alice")
    assert await init(alice, "cm12345-1:processed", "i22", "cm12345-1", "processed")
    # deeper in the same folder
    assert await init(
        alice, "cm12345-1:processed", "i22", "cm12345-1", "processed", "p1"
    )
    for path in [
        ("p46", "mx67890-1", "processed"),  # another session
        ("i22", "cm12345-1", "raw"),  # the other kind
        ("i22", "cm12345-1"),  # the session folder itself
        ("i22",),
        (),
    ]:
        with pytest.raises(ValueError, match="must be created in"):
            await init(alice, "cm12345-1:processed", *path)

    p46 = writer("p46")
    assert await init(p46, "mx67890-1:raw", "p46", "mx67890-1", "raw")
    with pytest.raises(ValueError, match="must be created in"):
        await init(p46, "mx67890-1:raw", "p46", "mx67890-1", "processed")

    # admins make folders anywhere
    admin = principal(azp="tiled-sync")
    parent = await catalog.lookup_adapter(["i22"])
    blob_tags = blob(instrument="i22", session="cm12345-9")
    assert await policy.init_node(admin, None, set(), blob_tags, parent=parent)


async def test_opa_failure_is_a_refusal(policy, monkeypatch):
    def down(request):
        raise httpx.ConnectError("OPA is down", request=request)

    real = httpx.AsyncClient
    monkeypatch.setattr(
        policy_module.httpx,
        "AsyncClient",
        lambda *a, **k: real(*a, transport=httpx.MockTransport(down), **k),
    )
    with pytest.raises(ValueError, match="Could not check access"):
        await policy.init_node(user("alice"), None, set(), PROCESSED)


async def test_untagged_nodes_are_never_writable(policy):
    class Untagged:  # e.g. inside a registered HDF5 file
        pass

    node = Untagged()
    assert await policy.allowed_scopes(node, user("alice"), None, set()) == {
        "read:metadata",
        "read:data",
    }
    assert await policy.allowed_scopes(node, writer("p46"), None, set()) == {
        "read:metadata"
    }
    assert await policy.allowed_scopes(node, user("admin"), None, set()) == set(
        ALL_SCOPES
    )
