[![CI](https://github.com/DiamondLightSource/dls-tiled/actions/workflows/ci.yml/badge.svg)](https://github.com/DiamondLightSource/dls-tiled/actions/workflows/ci.yml)
[![Coverage](https://codecov.io/gh/DiamondLightSource/dls-tiled/branch/main/graph/badge.svg)](https://codecov.io/gh/DiamondLightSource/dls-tiled)

[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](https://www.apache.org/licenses/LICENSE-2.0)

# dls_tiled

Tiled server with Diamond Light Source plugins

The upstream [Tiled](https://blueskyproject.io/tiled/) server image
(`ghcr.io/bluesky/tiled`) with Diamond Light Source plugins added to its
environment. Tiled itself is unmodified; the image is a drop-in replacement for
the upstream one in the [bluesky tiled helm chart](https://github.com/bluesky/tiled/tree/main/helm/tiled).

What            | Where
:---:           | :---:
Source          | <https://github.com/DiamondLightSource/dls-tiled>
Docker          | `docker run ghcr.io/diamondlightsource/dls-tiled:latest`
Releases        | <https://github.com/DiamondLightSource/dls-tiled/releases>

## Plugins

Plugins are FastAPI routers. Enable one by listing it under `routers:` in the
tiled server config.

### `dls_tiled.visr:visr_router`

`GET /api/v1/binned/{uid}` bins a ViSR scan into a 2-D image on the server and
returns the mean `RedTotal`, `GreenTotal` and `BlueTotal` in each bin as
matrices with one row per y bin and one column per x bin (`null` where no point
landed), the bin edges as `x_limits` and `y_limits`, and `n_points`/`n_total`,
the points used so far and the points the scan will have (`null` without a
spec). Positions come from the recorded readbacks, or from the ScanSpec
setpoints in the run's start document with `setpoints=true`.

Unless `width`/`height` or a full `xmin`/`xmax`/`ymin`/`ymax` range are given,
the bins follow the scan's setpoint grid from its spec (one cell per setpoint,
fixed from the first poll), provided the spec lays its points out on a grid
(any size, down to a line or a single point) and the recorded positions lie on
it. Positions that are off the grid by a constant
amount per axis (as fly scans currently record them) are first shifted onto it
by the median of each point's position minus its setpoint, and the shift is
returned as `position_offset`. Otherwise numpy's default 10×10 over the data.
Other query parameters: `x_dim_index`, `y_dim_index` and the repeatable
`slice_dim=dim:center:thickness`.

A file still behind the catalog is retried briefly and then answered with 503
and `Retry-After`. Identical requests share one result for a short while and
carry an `ETag`, so a repeated poll of an unchanged image gets a `304`.

| Environment variable | Default | |
|---|---|---|
| `DLS_TILED_VISR_NOT_READY_RETRIES` | `3` | retries before answering 503 |
| `DLS_TILED_VISR_NOT_READY_RETRY_DELAY` | `0.2` | seconds between those retries |
| `DLS_TILED_VISR_CACHE_SECONDS` | `0.5` | how long a result is shared; `0` turns sharing off |
| `DLS_TILED_VISR_MAX_GRID_CELLS` | `100000` | largest scan grid used by default |

```yaml
routers:
  - dls_tiled.visr:visr_router
```

Ported from Hiran Wijesinghe's [visr-tiled](https://github.com/hyperrealist/visr-tiled).

## DLS access policy

`dls_tiled.policy:DiamondAccessPolicy` reads what a caller may see and do from
tiled's own access grant tables (`access_tags`, `access_tags_principals`,
`access_grants`), which `dls-tiled grants` fills from the authz data. Listing
is filtered in SQL with an `AccessGrantsFilter` (a join on `access_grants`),
and a node's scopes are those granted on its tags. Open Policy Agent is asked
only when a node is created, whether the caller may write in that session.

The tree and its tags (`dls_tiled.tags`):

| Folder | Tag |
|---|---|
| `<instrument>` e.g. `i22` | `i22` |
| `<instrument>/<session>` e.g. `i22/cm12345-1` | `12345-1` |
| `.../raw/...` | `raw` |
| `.../processed/...` | `processed` |

tiled checks access at every level of a path, so a grant on `raw` reaches only
the raw folders of sessions the caller can reach.

Callers, by their (verified) token:

| Caller | Token | May |
|---|---|---|
| user | has `fedid` | read their sessions; create and write under `processed` |
| instrument writer | `instrument` role, `beamline` claim, no `fedid` | walk to and write under its instrument's `raw` (`read:metadata`, `write:metadata`, `write:data`, `create:node`, `register`); nothing under `processed` |
| admin | `super_admin` in authz, or a client in `admin_clients` | everything |

A client creating a node in a session sends one access tag naming the session
and kind, e.g. `cm12345-1:raw` (blueapi) or `cm12345-1:processed`. The policy
finds the instrument from the session's folder (`<instrument>/cm12345-1`, which
must exist) and replaces the tag with the folder's. The instrument and session
folders themselves are made (by `sync-sessions` or an admin) with a JSON object
instead: `{"instrument": "i22"}` or `{"instrument": "i22", "session":
"cm12345-1"}`. Tags are changed only by admins.

```yaml
authentication:
  providers:
    - provider: keycloak_oidc
      authenticator: tiled.authenticators:ProxiedOIDCAuthenticator
      args:
        audience: tiled-staging          # or tiled-testing
        client_id: tiled-ui-staging
        device_flow_client_id: tiled-cli-staging
        well_known_uri: https://authn.diamond.ac.uk/realms/master/.well-known/openid-configuration
        # Keycloak tokens have no "scp" claim, so every token gets all of
        # these; the policy decides per node.
        scopes_map:
          read: ["read:metadata", "read:data"]
          write: ["write:metadata", "write:data", "create:node", "register"]
access_control:
  access_policy: dls_tiled.policy:DiamondAccessPolicy
  args:
    authorization_provider: http://opa:8181/v1/data/  # OPA data API base URL
    token_audience: tiled-staging                     # OPA verifies tokens for it
    create_node_endpoint: tiled/user_session          # default
    instrument_role: instrument                       # default
    instrument_claim: beamline                        # default
    admin_clients: [tiled-sync-sessions]              # e.g. the cronjob's client
```

### Grants, folders and migration

```bash
# Keep the grants in step with the authz bundle (one process; polls every 10 min)
dls-tiled grants $CATALOG_URI --bundle-url $BUNDLE_URL

# First use: every instrument/session/{raw,processed} folder, from the graph
dls-tiled hydrate $CATALOG_URI --graph-url $GRAPH --token-url $TOKEN_URL --client-id $ID

# Cronjob: folders of sessions starting in the last week, through tiled
dls-tiled sync-sessions $TILED_URL --graph-url $GRAPH --token-url $TOKEN_URL --client-id $ID
```

`GRAPH_CLIENT_SECRET` and `BUNDLE_TOKEN` are read from the environment.
`sync-sessions` calls tiled with a client-credentials token of its own client
(`--tiled-client-id`, `--tiled-token-url` and `TILED_CLIENT_SECRET`, by default
the graph's), which must be in the policy's `admin_clients` and have tiled's
audience: the policy knows callers by their token, so an API key won't do.
Names of instruments or sessions that can't be folders are logged and skipped. A catalog in the beamline/proposal/session layout is moved into
session folders by `database_migration/migrate_to_session_folders.py` (see its
README).

## Helm chart

`Charts/tiled` is a generic Helm chart for the image, published on each tag to
`oci://ghcr.io/diamondlightsource/charts/tiled`. The chart version and appVersion
are both the git tag, and appVersion is the default image tag.

```bash
helm install tiled oci://ghcr.io/diamondlightsource/charts/tiled --version X.Y.Z
```

Plugins are off by default; see the `config.routers` comment in
`Charts/tiled/values.yaml`. The `TILED_SINGLE_USER_API_KEY` environment variable
is read from the optional secret `tiled-secrets`.

### Postgres databases

Tiled uses postgres for the catalog (`tiled`), the authentication database
(`auth`) and tabular data storage (`data`). Until this is done by an init
container in the chart, create and initialize them by hand.

Create the databases from the postgres pod:

```bash
kubectl exec -it tiled-testing-postgres-77669bf4c5-t8jmc -n tiled-staging -- psql -U postgres
```

```sql
CREATE DATABASE tiled;
CREATE DATABASE auth;
CREATE DATABASE data;
```

Then start a throwaway tiled pod, exec into it and create the tables:

```bash
kubectl run tiled-init -n tiled-staging --image=ghcr.io/bluesky/tiled:0.2.18 \
  --restart=Never --command \
  -- sleep infinity
kubectl exec -it tiled-init -n tiled-staging -- bash
```

```bash
export POSTGRESQL_PASSWORD="password"

tiled catalog init --if-not-exists postgresql+asyncpg://postgres:${POSTGRESQL_PASSWORD}@tiled-testing-postgres:5432/tiled

tiled admin initialize-database postgresql+asyncpg://postgres:${POSTGRESQL_PASSWORD}@tiled-testing-postgres:5432/auth

kubectl delete pod tiled-init -n tiled-staging --now
```

## Logging

tiled's default logging config has no handler for the plugin loggers, so their
INFO messages are dropped. The image includes `/deploy/log_config.yml`, which is
tiled's default plus the `dls_tiled` loggers. Select it by overriding the
container command, e.g. with the tiled helm chart:

```yaml
args: [tiled, serve, config, --host, 0.0.0.0, --port, "8000", --scalable,
       --log-config, /deploy/log_config.yml]
```

## Tiled version

`TILED_VERSION` at the top of the `Dockerfile` selects the upstream release.
Until `AccessGrantsFilter` and batched access tag syncs are released, the
Python sources of `TILED_PATCH_REF` (a commit of the branch adding them, the
same one `pyproject.toml`'s `[tool.uv.sources]` pins) are copied over the
release's; its built UI and version stay. The image build fails if the
version changed or the overlay is missing.
