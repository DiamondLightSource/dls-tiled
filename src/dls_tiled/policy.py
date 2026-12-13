"""Diamond Light Source tiled access policy.

What a caller may see and do is read from tiled's access grant tables, which
dls_tiled.grants fills from the authz data: listing is filtered with an
AccessGrantsFilter (a join on access_grants in SQL) and a node's scopes are the
scopes granted on its tags. OPA is asked only whether the caller may create a
node in a session (init_node) or change a node's tags (modify_node).

The caller's role comes from its (already verified) token:
    instrument  the token has the instrument role and an instrument claim (and
                no fedid): the writer service account of that instrument
    user        anyone with a fedid
Their tags and grants are described in dls_tiled.tags and dls_tiled.grants.
"""

import base64
import json
import logging
import time
from collections.abc import Iterable
from typing import Any

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, HttpUrl, TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.orm import aliased
from starlette.status import HTTP_401_UNAUTHORIZED
from tiled.access_control.access_policies import ALL_ACCESS, NO_ACCESS
from tiled.access_control.access_tags import AccessTagsParser
from tiled.access_control.protocols import AccessPolicy, normalize_access_tags
from tiled.access_control.scopes import ALL_SCOPES, PUBLIC_SCOPES
from tiled.adapters.protocols import BaseAdapter
from tiled.catalog import orm
from tiled.queries import AccessGrantsFilter
from tiled.server.schemas import Principal, PrincipalType
from tiled.type_aliases import AccessTags, Filters, Scopes

from .grants import writer_principal
from .tags import SUPER_ADMIN_TAG, Kind, Target, bare_session, parse_request

logger = logging.getLogger(__name__)

# How long a principal's super_admin status is reused before the grant tables
# are asked again.
ADMIN_TTL = 60  # seconds
OPA_TIMEOUT = 10  # seconds


class _Result(BaseModel):
    result: Any = None


class GrantsParser(AccessTagsParser):
    """AccessTagsParser (connected to the catalog database by tiled at
    startup) with the batched lookup the policy needs."""

    @property
    def engine(self) -> AsyncEngine:
        if self._engine is None:
            raise RuntimeError("Not connected to the catalog database")
        return self._engine

    async def get_scopes_on_tags(self, tags: Iterable[str], principal: str) -> set[str]:
        tags = list(tags)
        if not tags:
            return set()
        statement = (
            select(orm.AccessGrant.scope)
            .distinct()
            .join(orm.AccessTag, orm.AccessTag.id == orm.AccessGrant.tag_id)
            .join(
                orm.AccessTagsPrincipal,
                orm.AccessTagsPrincipal.id == orm.AccessGrant.principal_id,
            )
            .where(orm.AccessTag.name.in_(tags))
            .where(orm.AccessTagsPrincipal.name == principal)
        )
        async with self.engine.connect() as conn:
            return {str(scope) for scope in (await conn.execute(statement)).scalars()}

    async def instruments_of_session(self, reference: str) -> list[str]:
        """The instruments with a folder for this session (<instrument>/
        <reference>, directly under the root): one, or none if tiled has not
        made it."""
        session, instrument = aliased(orm.Node), aliased(orm.Node)
        statement = (
            select(instrument.key)
            .join(session, session.parent == instrument.id)
            .where(session.key == reference, instrument.parent == 0)
        )
        async with self.engine.connect() as conn:
            return [str(key) for key in (await conn.execute(statement)).scalars()]

    async def any_public(self, tags: Iterable[str]) -> bool:
        tags = list(tags)
        if not tags:
            return False
        statement = select(orm.AccessTag.id).where(
            orm.AccessTag.name.in_(tags), orm.AccessTag.is_public
        )
        async with self.engine.connect() as conn:
            return (await conn.execute(statement)).first() is not None


def token_claims(principal: Principal) -> dict[str, Any]:
    """The claims of the principal's access token. Read unverified: tiled has
    already verified the token to make the principal."""
    if principal.access_token is None:
        return {}
    try:
        payload = principal.access_token.get_secret_value().split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError, TypeError):
        return {}


def token_roles(claims: dict[str, Any]) -> set[str]:
    "Keycloak's realm and client roles."
    roles = set((claims.get("realm_access") or {}).get("roles") or [])
    for client in (claims.get("resource_access") or {}).values():
        roles.update(client.get("roles") or [])
    return roles


def _is_root(node: BaseAdapter) -> bool:
    return getattr(getattr(node, "node", None), "id", None) == 0


def _check_principal(principal: Principal | None) -> None:
    if not isinstance(principal, Principal):
        raise HTTPException(
            status_code=HTTP_401_UNAUTHORIZED,
            detail="Principal is None",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if principal.type != PrincipalType.user:
        raise HTTPException(
            status_code=HTTP_401_UNAUTHORIZED,
            detail=f"Principal of type {PrincipalType.user}"
            f" required but given {principal.type}",
            headers={"WWW-Authenticate": "Bearer"},
        )


class DiamondAccessPolicy(AccessPolicy):
    """
    Parameters
    ----------
    authorization_provider
        OPA's data API, e.g. http://opa:8181/v1/data/
    token_audience
        The audience OPA verifies tokens against, e.g. tiled-staging
    create_node_endpoint
        The OPA rule saying whether the caller may create a node for an
        instrument, or a session of it (non-empty result: yes)
    instrument_role
        The token role of an instrument's writer service account
    instrument_claim
        The token claim naming that service account's instrument
    admin_clients
        Client ids (azp) of service accounts given full access, such as the
        one the session sync cronjob uses
    """

    def __init__(
        self,
        authorization_provider: HttpUrl | str,
        token_audience: str,
        create_node_endpoint: str = "tiled/user_session",
        instrument_role: str = "instrument",
        instrument_claim: str = "beamline",
        admin_clients: list[str] | None = None,
    ):
        self._create_node = str(authorization_provider) + create_node_endpoint
        self._token_audience = token_audience
        self._instrument_role = instrument_role
        self._instrument_claim = instrument_claim
        self._admin_clients = set(admin_clients or [])
        # tiled connects this to the catalog database at startup.
        self.access_tags_parser = GrantsParser()
        # principal name -> (monotonic expiry, is super_admin)
        self._admin_cache: dict[str, tuple[float, bool]] = {}
        self._opa: httpx.AsyncClient | None = None

    # Who is calling

    def principal_name(self, claims: dict[str, Any]) -> str | None:
        """The caller's name in the grant tables: their fedid, or for an
        instrument's writer service account instrument:<instrument>."""
        if fedid := claims.get("fedid"):
            return str(fedid)
        if self.instrument(claims) is not None:
            return writer_principal(claims[self._instrument_claim])
        return None

    def instrument(self, claims: dict[str, Any]) -> str | None:
        "The instrument of a writer service account's token, else None."
        if (
            not claims.get("fedid")
            and self._instrument_role in token_roles(claims)
            and isinstance(claims.get(self._instrument_claim), str)
        ):
            return claims[self._instrument_claim]
        return None

    async def is_admin(self, claims: dict[str, Any]) -> bool:
        if claims.get("azp") in self._admin_clients and not claims.get("fedid"):
            return True
        name = self.principal_name(claims)
        if name is None:
            return False
        now = time.monotonic()
        if (cached := self._admin_cache.get(name)) and cached[0] > now:
            return cached[1]
        admin = "read:metadata" in await self.access_tags_parser.get_scopes_on_tags(
            [SUPER_ADMIN_TAG], name
        )
        if len(self._admin_cache) > 10_000:
            self._admin_cache = {
                k: v for k, v in self._admin_cache.items() if v[0] > now
            }
        self._admin_cache[name] = (now + ADMIN_TTL, admin)
        return admin

    # Reading

    async def filters(
        self,
        node: BaseAdapter,
        principal: Principal,
        authn_access_tags: AccessTags | None,
        authn_scopes: Scopes,
        scopes: Scopes,
    ) -> Filters:
        _check_principal(principal)
        claims = token_claims(principal)
        if await self.is_admin(claims):
            return ALL_ACCESS
        name = self.principal_name(claims)
        if name is None:
            return NO_ACCESS  # type: ignore[return-value]
        return [AccessGrantsFilter(name, sorted(scopes))]

    async def allowed_scopes(
        self,
        node: BaseAdapter,
        principal: Principal,
        authn_access_tags: AccessTags | None,
        authn_scopes: Scopes,
    ) -> Scopes:
        _check_principal(principal)
        tags = getattr(node, "access_tags", None)
        claims = token_claims(principal)
        if await self.is_admin(claims):
            return set(ALL_SCOPES)
        if tags is None:
            # Not a catalog node, e.g. inside a registered HDF5 file: tiled
            # got here through a tagged ancestor the caller can read. Never
            # writable; readable as the caller's grants make tagged data:
            # users read it, writer service accounts only walk.
            if self.instrument(claims) is not None:
                return {"read:metadata"}
            if self.principal_name(claims) is not None:
                return set(PUBLIC_SCOPES)
            return set()
        allowed: set[str] = set()
        if _is_root(node) or await self.access_tags_parser.any_public(tags):
            # The root's tags come from the server config, not the database,
            # so it is readable whatever they are; only admins write there.
            allowed.update(PUBLIC_SCOPES)
        if (name := self.principal_name(claims)) is not None:
            allowed.update(await self.access_tags_parser.get_scopes_on_tags(tags, name))
        return allowed

    # Writing

    async def _opa_allows(self, claims_token: str, target: Target) -> bool:
        _input: dict[str, Any] = {
            "audience": self._token_audience,
            "token": claims_token,
            "beamline": target.instrument,
        }
        if target.session is not None:
            # The rule wants a proposal label; it strips the letters itself.
            _input["proposal"] = str(target.proposal_number)
            _input["visit"] = target.visit
        if self._opa is None:
            self._opa = httpx.AsyncClient(timeout=OPA_TIMEOUT)
        try:
            response = await self._opa.post(self._create_node, json={"input": _input})
            response.raise_for_status()
        except httpx.HTTPError as e:
            # Unanswered is refused: a 403 to the caller, not a 500.
            logger.warning("OPA did not answer for %s: %r", target, e)
            raise ValueError(f"Could not check access to {target}; try again") from e
        try:
            return bool(TypeAdapter(_Result).validate_json(response.text).result)
        except ValidationError:
            return False

    async def _may_create(self, principal: Principal, target: Target) -> None:
        """Raise ValueError unless the caller may make a node at the target."""
        claims = token_claims(principal)
        if await self.is_admin(claims):
            return
        instrument = self.instrument(claims)
        if instrument is not None:
            # The writer writes scans under its instrument's raw folders (which
            # are made beforehand), nothing else.
            if target.instrument != instrument:
                raise ValueError(
                    f"An instrument:{instrument} service account cannot write "
                    f"to {target.instrument}"
                )
            if target.kind is not Kind.raw:
                raise ValueError("Instrument service accounts may only create raw data")
        elif claims.get("fedid"):
            # People make processed data only.
            if target.kind is not Kind.processed:
                raise ValueError("Users may only create nodes under processed")
        else:
            raise ValueError("The token names neither a user nor an instrument")
        assert principal.access_token is not None
        if not await self._opa_allows(
            principal.access_token.get_secret_value(), target
        ):
            raise ValueError(f"Not permitted to write to {target}")

    async def _target(self, access_tags: AccessTags | None) -> Target:
        request = parse_request(access_tags)
        if isinstance(request, Target):
            return request
        instruments = await self.access_tags_parser.instruments_of_session(
            request.reference
        )
        if len(instruments) != 1:
            raise ValueError(
                f"No instrument has a folder for session {request.reference}"
                if not instruments
                else f"Session {request.reference} is in {sorted(instruments)}"
            )
        return request.target(instruments[0])

    async def _check_place(self, target: Target, parent: BaseAdapter) -> None:
        """Raise ValueError unless the parent is in the target's folder:
        <instrument>/<session>/<kind>, or below it. The tag a node gets (raw,
        processed) is the same in every session, so without this a caller
        could name a session it may write to and create the node in another.
        """
        path_segments = getattr(parent, "path_segments", None)
        if path_segments is None:
            raise ValueError("Nodes can only be created in the catalog")
        segments = list(await path_segments())
        place = segments[:3]
        try:
            session = bare_session(place[1]) if len(place) > 1 else None
        except ValueError:
            session = None
        if (
            len(place) < 3
            or place[0] != target.instrument
            or session != target.session
            or place[2] != str(target.kind)
        ):
            raise ValueError(
                f"A node for {target.instrument}, session {target.session}, "
                f"{target.kind} must be created in that session's "
                f"{target.kind} folder, not in /{'/'.join(segments)}"
            )

    async def init_node(
        self,
        principal: Principal,
        authn_access_tags: AccessTags | None,
        authn_scopes: Scopes,
        access_tags: AccessTags | None = None,
        parent: BaseAdapter | None = None,
    ) -> tuple[bool, AccessTags]:
        """parent is the node the new one goes in (tiled gives it; see
        tiled.access_control.protocols.parent_kwarg). Admins may create
        anywhere; anyone else only in the folder their tag names."""
        _check_principal(principal)
        target = await self._target(access_tags)
        await self._may_create(principal, target)
        if parent is not None and not await self.is_admin(token_claims(principal)):
            await self._check_place(target, parent)
        return True, normalize_access_tags(target.tags())

    async def modify_node(
        self,
        node: BaseAdapter,
        principal: Principal,
        authn_access_tags: AccessTags | None,
        authn_scopes: Scopes,
        access_tags: AccessTags | None,
    ) -> tuple[bool, AccessTags]:
        _check_principal(principal)
        current = normalize_access_tags(getattr(node, "access_tags", None) or ())
        if access_tags is None or normalize_access_tags(access_tags) == current:
            return False, current
        target = await self._target(access_tags)
        if target.tags() == current:
            return False, current
        # A node is not moved between instruments, sessions or raw and
        # processed by retagging it.
        if not await self.is_admin(token_claims(principal)):
            raise ValueError(
                f"Only an admin may change a node's access tags from {sorted(current)}"
            )
        return True, normalize_access_tags(target.tags())
