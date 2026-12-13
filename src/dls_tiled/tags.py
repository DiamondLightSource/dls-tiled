"""Access tags for the instrument/session/{raw,processed} tree.

Each folder is tagged with its own name:

    <instrument>                  i22
    <instrument>/<session>        12345-1
    .../<session>/raw/...         raw
    .../<session>/processed/...   processed

Sessions are named in tags by bare proposal number and visit ("12345-1"),
as the authz data names them; the tree's keys use the full reference
("cm12345-1").

raw and processed are the same tag in every session, so a grant on them is a
grant on that kind of folder in every session the principal can reach. What
keeps it to their own sessions is that tiled checks access at every level of
a path (and, in deep search, on every container between the search root and a
match): nobody reaches .../12345-1/raw without a grant on 12345-1. raw and
processed being different tags is how a writer service account gets raw and
not processed.

A client asks for a node's tags by sending a JSON object as its only access
tag, saying where the node belongs:

    {"instrument": "i22"}
    {"instrument": "i22", "session": "cm12345-1"}
    {"instrument": "i22", "session": "cm12345-1", "kind": "raw"}

or, for a node in a session's raw or processed folder (what blueapi and users
make), just the session and kind:

    cm12345-1:raw
    cm12345-1:processed

The policy finds the instrument from the session's folder, <instrument>/
<session>, which must exist, and replaces the request with the tag above,
after checking the caller may create a node there.
"""

import json
import re
from dataclasses import dataclass
from enum import StrEnum

# Same as blueapi's INSTRUMENT_SESSION_RE, e.g. "cm12345-1"
INSTRUMENT_SESSION_RE = re.compile(
    r"^(?P<proposal>[a-z]{2}(?P<number>\d+))-(?P<visit>\d+)$"
)
# A session as tags name it, e.g. "12345-1"
BARE_SESSION_RE = re.compile(r"^(?P<number>\d+)-(?P<visit>\d+)$")
INSTRUMENT_RE = re.compile(r"^[a-z][a-z0-9-]*$")
# A node in a session's raw or processed folder, e.g. "cm12345-1:raw"
SESSION_KIND_RE = re.compile(
    r"^(?P<session>[a-zA-Z]{2}\d+-\d+):(?P<kind>raw|processed)$"
)

PUBLIC_TAG = "public"
# Granted (with read:metadata) to every super_admin; no node carries it.
SUPER_ADMIN_TAG = "diamond:super_admin"


class Kind(StrEnum):
    raw = "raw"
    processed = "processed"


# `str in Kind` raises TypeError before Python 3.12
KIND_NAMES = frozenset(kind.value for kind in Kind)


@dataclass(frozen=True)
class Target:
    """Where in the tree a node belongs: the instrument, and below that
    optionally the session ("12345-1") and below that the kind."""

    instrument: str
    session: str | None = None
    kind: Kind | None = None

    def __post_init__(self):
        if not INSTRUMENT_RE.match(self.instrument) or self.instrument in KIND_NAMES:
            raise ValueError(f"Invalid instrument {self.instrument!r}")
        if self.session is not None and not BARE_SESSION_RE.match(self.session):
            raise ValueError(f"Invalid session {self.session!r}")
        if self.kind is not None and self.session is None:
            raise ValueError("A kind needs a session")

    @property
    def proposal_number(self) -> int:
        assert self.session is not None
        return int(self.session.split("-")[0])

    @property
    def visit(self) -> int:
        assert self.session is not None
        return int(self.session.split("-")[1])

    def tags(self) -> frozenset[str]:
        "The tags of a node at this target."
        if self.kind is not None:
            return frozenset({str(self.kind)})
        if self.session is not None:
            return frozenset({self.session})
        return frozenset({self.instrument})


def bare_session(reference: str) -> str:
    """'cm12345-1' -> '12345-1'; a bare session is returned as is."""
    if match := BARE_SESSION_RE.match(reference):
        return f"{int(match['number'])}-{int(match['visit'])}"
    match = INSTRUMENT_SESSION_RE.match(reference.lower())
    if match is None:
        raise ValueError(f"Invalid instrument session {reference!r}")
    return f"{int(match['number'])}-{int(match['visit'])}"


@dataclass(frozen=True)
class SessionKind:
    """A request for a node in a session's raw or processed folder, naming the
    session by its full reference ("cm12345-1") and not the instrument."""

    reference: str
    kind: Kind

    @property
    def session(self) -> str:
        return bare_session(self.reference)

    def target(self, instrument: str) -> Target:
        return Target(instrument, self.session, self.kind)


def parse_request(access_tags) -> Target | SessionKind:
    """Where the node asking for these access tags belongs: a SessionKind for
    "<session>:<kind>", otherwise as parse_target."""
    tags = list(access_tags or ())
    if len(tags) == 1 and (match := SESSION_KIND_RE.match(tags[0].strip())):
        return SessionKind(match["session"].lower(), Kind(match["kind"]))
    return parse_target(tags)


def parse_target(access_tags) -> Target:
    """Where the node asking for these access tags belongs.

    Raises ValueError unless they are a single JSON object naming the
    instrument and optionally the session and kind.
    """
    tags = list(access_tags or ())
    if len(tags) != 1 or not tags[0].lstrip().startswith("{"):
        raise ValueError(
            'Send one access tag, such as "cm12345-1:processed", or a JSON '
            'object such as {"instrument": "i22", "session": "cm12345-1"}; '
            f"got {sorted(tags)}"
        )
    try:
        blob = json.loads(tags[0])
    except json.JSONDecodeError as e:
        raise ValueError(f"Invalid JSON in access tag {tags[0]!r}") from e
    if not isinstance(blob, dict) or not blob.keys() <= {
        "instrument",
        "session",
        "kind",
    }:
        raise ValueError(
            "The access tag must be a JSON object with keys from "
            f"instrument, session and kind; got {blob!r}"
        )
    if not isinstance(blob.get("instrument"), str):
        raise ValueError(f"No instrument in {blob!r}")
    session, kind = blob.get("session"), blob.get("kind")
    return Target(
        blob["instrument"],
        bare_session(str(session)) if session is not None else None,
        Kind(kind) if kind is not None else None,
    )
