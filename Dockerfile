# The upstream tiled release that the runtime image extends
ARG TILED_VERSION=0.2.24
# Commit of the tiled branch adding AccessGrantsFilter and batched access tag
# syncs, overlaid on the release until they are in one (see pyproject.toml's
# [tool.uv.sources]). Its Python sources replace the release's; the release's
# built UI and version stay.
ARG TILED_PATCH_REPO=https://github.com/ZohebShaikh/tiled.git
ARG TILED_PATCH_REF=be33111759721b6a8cdc19e8a499e3d546360eb0

# The devcontainer should use the developer target and run as root with podman
# or docker with user namespaces.
FROM ghcr.io/diamondlightsource/ubuntu-devcontainer:resolute AS developer

# Add any system dependencies for the developer/build environment here
RUN apt-get update -y && apt-get install -y --no-install-recommends \
    graphviz \
    && apt-get dist-clean

# The build stage makes a wheel of the plugins
FROM developer AS build

WORKDIR /app
COPY . /app
RUN uv build --wheel --out-dir /dist

# The tiled sources to overlay
FROM developer AS tiled-patch
ARG TILED_PATCH_REPO
ARG TILED_PATCH_REF
RUN git init -q /tiled && cd /tiled \
    && git fetch -q --depth 1 "${TILED_PATCH_REPO}" "${TILED_PATCH_REF}" \
    && git checkout -q FETCH_HEAD

# The runtime stage is the upstream tiled image with the plugins added to its venv
FROM ghcr.io/bluesky/tiled:${TILED_VERSION} AS runtime
ARG TILED_VERSION

USER root
RUN --mount=from=ghcr.io/astral-sh/uv:0.13,source=/uv,target=/bin/uv \
    --mount=from=build,source=/dist,target=/dist \
    --mount=from=tiled-patch,source=/tiled/tiled,target=/tiled-patch \
    uv pip install --python /app/bin/python --no-cache /dist/*.whl \
    && TILED_DIR=$(/app/bin/python -c "import os, tiled; print(os.path.dirname(tiled.__file__))") \
    && cp -r /tiled-patch/. "$TILED_DIR"/ \
    && find "$TILED_DIR" -name __pycache__ -prune -exec rm -rf {} + \
    && chown -R app:app /app
USER app

# Logging config that also shows the plugin loggers: use with
# tiled serve config ... --log-config /deploy/log_config.yml
COPY log_config.yml /deploy/log_config.yml

# Check the plugins import, the overlay is in, and tiled's release is the expected one
RUN python -c "import dls_tiled.visr, dls_tiled.policy, tiled; \
from tiled.queries import AccessGrantsFilter; \
assert tiled.__version__ == '${TILED_VERSION}', tiled.__version__"
