# Deployments

The main Tiled servers at Diamond, the versions they run, and where each is
deployed from.

| Deployment | Address                                                                                               | Tiled  | Glazed                                     | Deployed from                                                    |
| ---------- | ----------------------------------------------------------------------------------------------------- | ------ | ------------------------------------------ | ---------------------------------------------------------------- |
| Production | <https://tiled.diamond.ac.uk>                                                                         | 0.2.18 | 0.2.0                                      | `main` of [`athena-app`][athena-app]                             |
| Staging    | <https://tiled-staging.diamond.ac.uk> (API), <https://tiled-staging-ui.diamond.ac.uk> (UI and Glazed) | 0.2.18 | 0.1.3 (custom build)                       | The same commit as `main` of [`athena-app`][athena-app]          |
| Testing    | <https://tiled-testing.diamond.ac.uk>                                                                 | 0.2.18 | [`tiled-ws-3689db0`](#custom-glazed-build) | `add-tiled-testing` of [`athena-app`][athena-app]                |
| p46        | <https://p46-tiled.diamond.ac.uk>                                                                     | 0.2.18 | [`tiled-ws-3689db0`](#custom-glazed-build) | `atlas-ui-tiled-subscriptions` of [`p46-services`][p46-services] |

Versions are as of 11 December 2026. The Tiled versions were reported by the
servers, and the Glazed versions are the ones set in each deployment's
configuration.

To see which version of Tiled a server runs now, read `library_version` from its
API. This doesn't need a login:

```bash
curl -s https://tiled.diamond.ac.uk/api/v1/ | jq -r .library_version
```

[`athena-app`][athena-app] is on Diamond's internal GitLab. Argo CD applies changes to the
branch that each deployment follows.

## Custom Glazed build

Testing and p46 run a build of Glazed from a fork, so that the Atlas UI can show
live data. [Compare the fork with Glazed's `main`][glazed-compare] to see the
changes.

Tiled has supported [streaming over WebSockets](../how-to/stream-live-data.md) for
a long time. The difficulty is authentication:

- Tiled 0.2.18, which the servers run, rejects an `Authorization: Bearer` header on
  a WebSocket. It expects the access token in the first message instead:
  `{"type": "auth", "access_token": "..."}`.
- The Atlas UI can't send that message, because it never has the access token. The
  login proxy holds the token and adds it to requests as a bearer header.

So the Atlas UI subscribes [through Glazed](../how-to/search.md#live-events). Glazed
takes the token from the header that the proxy adds, and passes it to Tiled as the
first message:

```
Atlas UI → login proxy (adds the bearer header) → Glazed (sends it as the first message) → Tiled
```

The fork also:

- reads Tiled 0.2.18 events that used to end the subscription: new tables and other
  non-array data, table rows, and references to file-backed arrays, such as camera
  images
- adds a `start` argument to `nodeEvents`, so that a client can catch up after a
  reconnect. It replays events from a sequence number for as long as Tiled's
  streaming cache holds them.

### See it working on p46

The p46 Atlas UI at <https://p46-blueapi.diamond.ac.uk> is a test deployment that uses
this route. The address was blueapi's. The UI uses it until it has one of its own, and
blueapi is still available under `/api/blueapi/`.

Run a plan from the Count page, and the events appear under *Live updates* as Tiled
receives the data:

![The Count page of the p46 Atlas UI after a run with one detector. Live updates shows "Plan completed" and 12 events, including ArrayRef, StreamTableData and ChildMetadataUpdated, with the detector image and the table row below them.](../images/p46-live-updates.png)

This run, from 11 December 2026, includes the table and file-backed array events
(`StreamTableData` and `ArrayRef`) that used to end a subscription.

The UI is deployed from [`p46-ui`][p46-ui], on the same branch as p46's Tiled.

### When it can be removed

Tiled accepts the bearer header on WebSockets from [version 0.2.21][tiled-release],
released on 2 November 2026, which includes
[bluesky/tiled#1486][tiled-pr]. Once a server runs 0.2.21 or later, Glazed no longer
needs to move the token into the first message.

The other two changes are still needed after that, so testing and p46 can go back to
the official image once those are in a Glazed release.

[athena-app]: https://gitlab.diamond.ac.uk/daq/athena-app
[glazed-compare]: https://github.com/DiamondLightSource/glazed/compare/main...ZohebShaikh:glazed:tiled-ws-first-frame-auth
[p46-services]: https://github.com/epics-containers/p46-services/tree/atlas-ui-tiled-subscriptions/services/p46-tiled
[p46-ui]: https://github.com/epics-containers/p46-services/tree/atlas-ui-tiled-subscriptions/services/p46-ui
[tiled-pr]: https://github.com/bluesky/tiled/pull/1486
[tiled-release]: https://github.com/bluesky/tiled/releases/tag/v0.2.21
