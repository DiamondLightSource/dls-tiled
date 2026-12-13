"""Interface for ``python -m dls_tiled``.

dls-tiled grants URI --bundle-url URL [--interval 600] [--once]
    Keep tiled's access grants in step with the authz bundle.
dls-tiled hydrate URI --graph-url URL [...]
    First use: make every instrument/session/{raw,processed} folder in the
    catalog database, in batches.
dls-tiled sync-sessions TILED_URL --graph-url URL [--days 7] [...]
    Cronjob: make the folders of recent sessions through the tiled API.
"""

import asyncio
import logging
import os
from argparse import ArgumentParser, Namespace
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from . import __version__

__all__ = ["main"]


def _graph_arguments(parser: ArgumentParser) -> None:
    parser.add_argument("--graph-url", required=True, help="The graph's GraphQL URL")
    parser.add_argument("--token-url", help="OIDC token URL for the graph")
    parser.add_argument("--client-id", help="Client id for the graph")
    parser.add_argument(
        "--instrument",
        action="append",
        dest="instruments",
        help="Only this instrument (repeatable; default every one)",
    )


def _service(args: Namespace):
    from .sessions import SessionService

    return SessionService(args.graph_url, args.token_url, args.client_id)


async def _grants(args: Namespace) -> None:
    from .grants import GrantCompiler

    headers = {}
    if token := os.environ.get("BUNDLE_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    await GrantCompiler(args.bundle_url, args.uri, headers).run(
        args.interval, args.once
    )


async def _hydrate(args: Namespace) -> None:
    from .hydrate import hydrate

    async with _service(args) as service:
        sessions = await service.sessions(args.instruments)
    print(await hydrate(args.uri, sessions))


async def _sync_sessions(args: Namespace) -> None:
    from tiled.client import from_uri

    from .hydrate import sync_sessions

    since = datetime.now(UTC) - timedelta(days=args.days)
    async with _service(args) as service:
        sessions = await service.sessions(args.instruments, since=since)
    client = from_uri(args.tiled_url, api_key=os.environ.get("TILED_API_KEY"))
    print(f"Made {sync_sessions(client, sessions)} nodes")


def main(args: Sequence[str] | None = None) -> None:
    """Argument parser for the CLI."""
    parser = ArgumentParser(prog="dls-tiled")
    parser.add_argument("-v", "--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command")

    grants = commands.add_parser("grants", help="Sync access grants from authz")
    grants.add_argument("uri", help="The catalog database URI")
    grants.add_argument(
        "--bundle-url",
        required=True,
        help="The authz data bundle (tar.gz or JSON); BUNDLE_TOKEN for a bearer token",
    )
    grants.add_argument("--interval", type=float, default=600, help="Seconds")
    grants.add_argument("--once", action="store_true", help="Sync once and exit")

    hydrate = commands.add_parser("hydrate", help="Make every session's folders")
    hydrate.add_argument("uri", help="The catalog database URI")
    _graph_arguments(hydrate)

    sync = commands.add_parser(
        "sync-sessions", help="Make recent sessions' folders through tiled"
    )
    sync.add_argument(
        "tiled_url", help="tiled's URL; TILED_API_KEY or a stored login authenticates"
    )
    sync.add_argument("--days", type=int, default=7, help="Sessions starting since")
    _graph_arguments(sync)

    parsed = parser.parse_args(args)
    logging.basicConfig(level=logging.INFO)
    if parsed.command == "grants":
        asyncio.run(_grants(parsed))
    elif parsed.command == "hydrate":
        asyncio.run(_hydrate(parsed))
    elif parsed.command == "sync-sessions":
        asyncio.run(_sync_sessions(parsed))


if __name__ == "__main__":
    main()
