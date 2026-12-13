"""A client-credentials token for calling tiled as a service account.

tiled's DiamondAccessPolicy knows a caller by its OIDC token (an API key
carries none), so the session sync authenticates to tiled with a token from
its own Keycloak client, one listed in the policy's admin_clients.
"""

import time
from collections.abc import Generator

# tiled's client is built on httpx2, a separate package from httpx
import httpx2 as httpx


class ClientCredentials(httpx.Auth):
    """Bearer auth with a client-credentials token, fetched again shortly
    before it expires and once after a 401."""

    requires_response_body = True

    def __init__(self, token_url: str, client_id: str, client_secret: str):
        self.token_url = token_url
        self.client_id = client_id
        self.client_secret = client_secret
        self.token: str | None = None
        self.expires = 0.0

    def _fetch(self) -> httpx.Request:
        return httpx.Request(
            "POST",
            self.token_url,
            data={
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            },
        )

    def _store(self, response: httpx.Response) -> None:
        response.raise_for_status()
        body = response.json()
        self.token = body["access_token"]
        lifetime = float(body.get("expires_in", 300))
        self.expires = time.monotonic() + lifetime - min(30, lifetime / 2)

    def auth_flow(
        self, request: httpx.Request
    ) -> Generator[httpx.Request, httpx.Response, None]:
        if self.token is None or time.monotonic() >= self.expires:
            self._store((yield self._fetch()))
        request.headers["Authorization"] = f"Bearer {self.token}"
        response = yield request
        if response.status_code == 401:
            self._store((yield self._fetch()))
            request.headers["Authorization"] = f"Bearer {self.token}"
            yield request
