"""Instruments and instrument sessions from the session service (the graph).

Used to build the instrument/session/{raw,processed} folders: by hydrate
(batch, straight into the database) and sync-sessions (cronjob, through the
tiled API).

The graph pages with opaque cursors, so a list can't be fetched as page
ranges in parallel; instead every instrument is paged at the same time, a
bounded number at once.
"""

import asyncio
import logging
import os
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx

from .tags import bare_session

logger = logging.getLogger(__name__)

PAGE_SIZE = 500
CONCURRENCY = 8

INSTRUMENTS = "query Instruments { instruments { name } }"
SESSIONS = """
query InstrumentSessions($name: String!, $first: Int!, $after: String) {
  instrumentByName(name: $name) {
    instrumentSessions(first: $first, after: $after) {
      edges {
        node {
          instrumentSessionNumber
          instrumentSessionReference
          startTime
          endTime
          proposal { proposalNumber proposalReference }
        }
      }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""


@dataclass(frozen=True)
class Session:
    instrument: str
    # The tree key, e.g. "cm12345-1": the graph's reference, lower case as
    # blueapi writes it.
    reference: str
    proposal_number: int
    visit: int
    start_time: str | None = None
    end_time: str | None = None

    @property
    def bare(self) -> str:
        "The session as tags name it, e.g. '12345-1'."
        return f"{self.proposal_number}-{self.visit}"

    def metadata(self) -> dict:
        return {
            "instrument": self.instrument,
            "instrument_session": self.reference,
            "proposal_number": self.proposal_number,
            "visit": self.visit,
            "start_time": self.start_time,
            "end_time": self.end_time,
        }


def _utc(timestamp: str) -> datetime:
    "A graph timestamp, taken as UTC if it has no offset."
    parsed = datetime.fromisoformat(timestamp)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _session(instrument: str, node: dict) -> Session | None:
    proposal = node.get("proposal") or {}
    reference = node.get("instrumentSessionReference")
    if not reference and proposal.get("proposalReference"):
        reference = f"{proposal['proposalReference']}-{node['instrumentSessionNumber']}"
    if not reference:
        return None
    reference = reference.lower()
    try:
        bare = bare_session(reference)
    except ValueError:
        logger.warning("Skipping session %r on %s", reference, instrument)
        return None
    number, visit = (int(part) for part in bare.split("-"))
    return Session(
        instrument=instrument,
        reference=reference,
        proposal_number=number,
        visit=visit,
        start_time=node.get("startTime"),
        end_time=node.get("endTime"),
    )


class SessionService:
    """
    Parameters
    ----------
    url
        The graph's GraphQL endpoint
    token_url, client_id, client_secret
        For a client-credentials token. client_secret defaults to the
        GRAPH_CLIENT_SECRET environment variable.
    token
        A bearer token to use instead (GRAPH_TOKEN), e.g. in tests
    """

    def __init__(
        self,
        url: str,
        token_url: str | None = None,
        client_id: str | None = None,
        client_secret: str | None = None,
        token: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.url = url
        self.token_url = token_url
        self.client_id = client_id
        self.client_secret = client_secret or os.environ.get("GRAPH_CLIENT_SECRET")
        self.token = token or os.environ.get("GRAPH_TOKEN")
        # A fixed token is used as it is; a client-credentials one is fetched
        # again shortly before it expires (or after a 401).
        self._fetches_token = self.token is None and bool(token_url)
        self._expires = 0.0
        self._token_lock = asyncio.Lock()
        self._client = httpx.AsyncClient(timeout=120, transport=transport)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self._client.aclose()

    async def _fetch_token(self, stale: str | None) -> None:
        async with self._token_lock:
            if self.token != stale:  # another query fetched one meanwhile
                return
            assert self.token_url is not None
            response = await self._client.post(
                self.token_url,
                data={
                    "grant_type": "client_credentials",
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                },
            )
            response.raise_for_status()
            body = response.json()
            self.token = body["access_token"]
            lifetime = float(body.get("expires_in", 300))
            self._expires = time.monotonic() + lifetime - min(30, lifetime / 2)

    async def _headers(self) -> dict[str, str]:
        if self._fetches_token and (
            self.token is None or time.monotonic() >= self._expires
        ):
            await self._fetch_token(self.token)
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    async def _post(
        self, query: str, variables: dict
    ) -> tuple[httpx.Response, str | None]:
        headers = await self._headers()
        used = self.token
        response = await self._client.post(
            self.url, json={"query": query, "variables": variables}, headers=headers
        )
        return response, used

    async def query(self, query: str, **variables) -> dict:
        response, used = await self._post(query, variables)
        if response.status_code == 401 and self._fetches_token:
            # Revoked or expired early: fetch a new token and try once more
            await self._fetch_token(used)
            response, _ = await self._post(query, variables)
        response.raise_for_status()
        body = response.json()
        if body.get("errors"):
            raise RuntimeError(f"Graph query failed: {body['errors']}")
        return body["data"]

    async def instruments(self) -> list[str]:
        data = await self.query(INSTRUMENTS)
        return sorted(i["name"] for i in data["instruments"])

    async def sessions_of(
        self, instrument: str, since: datetime | None = None
    ) -> list[Session]:
        """Every session of the instrument (starting at or after since)."""
        sessions: list[Session] = []
        after = None
        while True:
            data = await self.query(
                SESSIONS, name=instrument, first=PAGE_SIZE, after=after
            )
            found = data.get("instrumentByName")
            if found is None:
                return sessions
            connection = found["instrumentSessions"]
            for edge in connection["edges"]:
                if (session := _session(instrument, edge["node"])) is None:
                    continue
                if since is not None and (
                    session.start_time is None or _utc(session.start_time) < since
                ):
                    continue
                sessions.append(session)
            if not connection["pageInfo"]["hasNextPage"]:
                return sessions
            after = connection["pageInfo"]["endCursor"]

    async def sessions(
        self,
        instruments: Iterable[str] | None = None,
        since: datetime | None = None,
        concurrency: int = CONCURRENCY,
    ) -> dict[str, list[Session]]:
        """Sessions of each instrument (all of them by default), paged for
        every instrument at once."""
        names = (
            list(instruments) if instruments is not None else await self.instruments()
        )
        limit = asyncio.Semaphore(concurrency)

        async def one(name: str) -> list[Session]:
            async with limit:
                found = await self.sessions_of(name, since)
                logger.info("%s: %d sessions", name, len(found))
                return found

        results = await asyncio.gather(*(one(name) for name in names))
        return dict(zip(names, results, strict=True))
