"""ViSR tomography plugin: live views of tomography scans.

Enable it in the tiled config with
``routers: [dls_tiled.visr.tomography:tomography_router]``.

One tomography scan writes a group of runs (darks, flats and projections, in
any order and possibly repeated) sharing a ``tomography_group``; each run has
its ``tomography_group_index`` and the group's ``tomography_group_size``. Every
route takes the full catalog path of a projections run (e.g.
``b01-1/cm12345/cm12345-1/<uid>``) and finds the rest of its group by searching
the container it is in. Runs are looked up through Tiled's access policy, as
its own routes do.
"""

import asyncio
import functools
import json
import logging
import math
import os
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import NamedTuple

import anyio.to_thread
import numpy
from fastapi import APIRouter, Depends, HTTPException, Request
from starlette.status import (
    HTTP_404_NOT_FOUND,
    HTTP_422_UNPROCESSABLE_CONTENT,
    HTTP_503_SERVICE_UNAVAILABLE,
)
from tiled.adapters.utils import ShapeMismatchError
from tiled.queries import Eq
from tiled.server.core import NoEntry

from dls_tiled import api, bluesky, rendering

logger = logging.getLogger(__name__)

NOT_READY_RETRIES = api.env_count("DLS_TILED_TOMOGRAPHY_NOT_READY_RETRIES", 3)
NOT_READY_RETRY_DELAY = float(
    os.getenv("DLS_TILED_TOMOGRAPHY_NOT_READY_RETRY_DELAY", "0.2")
)
CROSS_CHANNEL_RETRIES = api.env_count("DLS_TILED_TOMOGRAPHY_CROSS_CHANNEL_RETRIES", 5)
CROSS_CHANNEL_RETRY_DELAY = float(
    os.getenv("DLS_TILED_TOMOGRAPHY_CROSS_CHANNEL_RETRY_DELAY", "0.1")
)
CACHE_SECONDS = float(os.getenv("DLS_TILED_TOMOGRAPHY_CACHE_SECONDS", "0.5"))
# Mean frames kept; a full Alvium frame as float32 is ~20 MB.
CALIBRATION_CACHE_SIZE = api.env_count("DLS_TILED_TOMOGRAPHY_CALIBRATION_CACHE_SIZE", 8)
# Raw sinogram rows kept (one per run and detector row); 1440 x 2500 uint16 ~7 MB.
SINOGRAM_CACHE_SIZE = api.env_count("DLS_TILED_TOMOGRAPHY_SINOGRAM_CACHE_SIZE", 16)
# Largest ``size``: JSON costs far more per pixel than PNG.
MAX_SIZE = {"json": 1024, "png": 4096}

CALIBRATION_KINDS = ("dark", "flat")
# Most runs read from one group; a group with more is refused.
MAX_GROUP_RUNS = api.env_count("DLS_TILED_TOMOGRAPHY_MAX_GROUP_RUNS", 100)

tomography_router = APIRouter(prefix="/tomography")

_results = api.SharedResults()


class Run(NamedTuple):
    """A run's catalog path and node, start document and stop document."""

    path: tuple[str, ...]
    node: object
    start: dict
    stop: dict | None

    @property
    def label(self) -> str:
        return api.label(self.path)

    @property
    def uid(self) -> str:
        return str(self.start.get("uid") or self.path[-1])

    @property
    def image_data_key(self) -> str:
        key = self.start.get("image_data_key")
        if not isinstance(key, str):
            raise api.unprocessable(f"Run '{self.label}' has no 'image_data_key'")
        return key

    async def lookup(self, *segments: str):
        return await self.node.lookup_adapter(list(segments))  # type: ignore

    async def read(self, *segments: str, slice: tuple | None = None):
        """An array under the run (or a slice of it), 503 while being written."""
        label = api.label((*self.path, *segments))
        adapter = await self.lookup(*segments)
        try:
            values = await bluesky.read_leaf(
                adapter,
                label,
                retries=NOT_READY_RETRIES,
                delay=NOT_READY_RETRY_DELAY,
                slice=slice,
            )
        except ShapeMismatchError as e:
            # the file stopped short of the catalog: an aborted write
            raise api.unprocessable(
                f"'{label}' is shorter than recorded: {e}"
            ) from None
        return numpy.asarray(values)

    async def shape(self, *segments: str) -> tuple[int, ...] | None:
        """An array's shape as the catalog records it, or None if absent."""
        try:
            return tuple((await self.lookup(*segments)).structure().shape)
        except NoEntry:
            return None


def _as_run(path: tuple[str, ...], node) -> Run | None:
    metadata = node.metadata() or {}
    start = metadata.get("start")
    if not isinstance(start, dict):
        return None
    return Run(path, node, start, metadata.get("stop") or None)


async def _projections_run(access: api.Access, path: tuple[str, ...]) -> Run:
    """The projections run at ``path``; 404 if there is none."""
    run = None
    if path:
        try:
            run = _as_run(path, await access.entry(path))
        except HTTPException as e:
            if e.status_code != HTTP_404_NOT_FOUND:
                raise
    if run is None:
        raise api.not_found(f"No run at '{api.label(path)}'")
    if run.start.get("image_type") != "projection":
        raise api.unprocessable(
            f"Run '{run.label}' is not a tomography projections run "
            f"(image_type {run.start.get('image_type')!r})"
        )
    return run


class Frames(NamedTuple):
    """A run's frames so far: how many, each one's (height, width), and how many
    length-1 dimensions sit between them (``(N, 1, H, W)`` has one)."""

    n: int
    shape: tuple[int, ...]
    singletons: int = 0

    def at(self, point, *within) -> tuple:
        """The slice of the frames array for ``point`` and ``within`` a frame."""
        return (point, *([0] * self.singletons), *within)


async def _frames(run: Run) -> Frames:
    shape = await run.shape("primary", run.image_data_key)
    if shape is None:
        # nothing written yet; a run that has stopped never will be
        if run.stop is not None:
            raise api.unprocessable(
                f"Run '{run.label}' has no '{run.image_data_key}' frames"
            )
        return Frames(0, ())
    if len(shape) < 3 or any(d != 1 for d in shape[1:-2]):
        raise api.unprocessable(
            f"'{run.image_data_key}' of run '{run.label}' has shape {list(shape)}, "
            "not one 2-D frame per point"
        )
    return Frames(shape[0], shape[-2:], len(shape) - 3)


@functools.lru_cache(maxsize=32)
def _spec_angles(spec_json: str) -> numpy.ndarray:
    """The setpoint angles of a projections spec (one axis)."""
    by_axis = bluesky.spec_midpoints(json.loads(spec_json))
    return numpy.asarray(next(iter(by_axis.values())), dtype=float)


def _setpoints(run: Run) -> numpy.ndarray | None:
    spec = run.start.get("spec")
    if spec is None:
        return None
    try:
        return _spec_angles(json.dumps(spec))
    except Exception as e:
        logger.info("Can't read the spec of '%s': %s", run.label, e)
        return None


def _expected(run: Run) -> int | None:
    """Projections the scan will take: the start document's ``shape``, else the
    spec's point count."""
    shape = run.start.get("shape")
    if isinstance(shape, list) and len(shape) == 1 and isinstance(shape[0], int):
        return shape[0]
    setpoints = _setpoints(run)
    return None if setpoints is None else len(setpoints)


# Where each run's angles were found, so later polls look in one place.
_angle_places: dict[tuple[str, ...], tuple[str, ...]] = {}


class Angles(NamedTuple):
    """A run's recorded angles (None if it records none) and its setpoints."""

    recorded: numpy.ndarray | None
    setpoints: numpy.ndarray | None

    def per_frame(self, n: int) -> tuple[numpy.ndarray, str | None]:
        """An angle for each of ``n`` frames: recorded where there is one, else
        the setpoint, else NaN; and where they came from (``readback``,
        ``setpoint``, ``readback+setpoint`` or None)."""
        angles = numpy.full(n, numpy.nan)
        recorded = 0 if self.recorded is None else min(n, len(self.recorded))
        if recorded:
            angles[:recorded] = self.recorded[:recorded]  # type: ignore
        filled = 0
        if self.setpoints is not None and recorded < n:
            filled = max(0, min(n, len(self.setpoints)) - recorded)
            angles[recorded : recorded + filled] = self.setpoints[recorded:n]
        sources = [s for s, k in (("readback", recorded), ("setpoint", filled)) if k]
        return angles, "+".join(sources) or None


async def _angles(run: Run) -> Angles:
    """The angles recorded under ``rotation_angle_key``, in ``primary`` (fly
    scans) or its ``internal`` event table (step scans). Angles still being
    written count as none recorded yet."""
    setpoints = _setpoints(run)
    key = run.start.get("rotation_angle_key")
    if not isinstance(key, str):
        return Angles(None, setpoints)
    known = _angle_places.get(run.path)
    places = [known] if known else [("primary", key), ("primary", "internal", key)]
    for place in places:
        try:
            recorded = (await run.read(*place)).astype(float).ravel()
        except NoEntry:
            continue
        except HTTPException as e:
            if e.status_code != HTTP_503_SERVICE_UNAVAILABLE:
                raise
            return Angles(numpy.empty(0), setpoints)
        if len(_angle_places) > 1000:
            _angle_places.clear()
        _angle_places[run.path] = place
        return Angles(recorded, setpoints)
    return Angles(None, setpoints)


async def _angles_for(run: Run, n: int) -> Angles:
    """The run's angles, given a moment to catch up with ``n`` frames (fly-scan
    angles come from the PandA and can lag the camera)."""

    async def fetch():
        angles = await _angles(run)
        got = n if angles.recorded is None else min(n, len(angles.recorded))
        return angles, {"frames": n, "angles": got}

    angles, _, _ = await bluesky.reconcile_lengths(
        fetch,
        await fetch(),
        run.label,
        retries=CROSS_CHANNEL_RETRIES,
        delay=CROSS_CHANNEL_RETRY_DELAY,
    )
    return angles


def _acquire_time(stream_metadata: dict, detector: str) -> float | None:
    """The detector's ``acquire_time`` from a stream's descriptor configuration."""
    data = (
        ((stream_metadata or {}).get("configuration") or {}).get(detector) or {}
    ).get("data") or {}
    for key, value in data.items():
        if key.endswith("acquire_time") and isinstance(value, (int, float)):
            return float(value)
    return None


async def _exposure(run: Run) -> float | None:
    try:
        stream = await run.lookup("primary")
    except NoEntry:
        return None
    return _acquire_time(stream.metadata(), run.image_data_key)


def _group_size(run: Run) -> int | None:
    size = run.start.get("tomography_group_size")
    return size if isinstance(size, int) and size > 0 else None


class Group(NamedTuple):
    """A projections run's tomography group: its runs so far, by
    ``tomography_group_index``."""

    id: str
    size: int
    runs: tuple[Run, ...]

    @property
    def complete(self) -> bool:
        """All its runs have been taken and have stopped: no more will come."""
        return len(self.runs) == self.size and all(r.stop for r in self.runs)

    @property
    def state(self) -> tuple:
        """What changes as runs are added and stop, for result keys."""
        return tuple((r.path, r.stop is not None) for r in self.runs)


async def _group(access: api.Access, projections: Run) -> Group:
    """The projections run's group, found by searching its container for its
    ``tomography_group``; 422 if it has none or the group is inconsistent."""
    group = projections.start.get("tomography_group")
    size = _group_size(projections)
    if not isinstance(group, str) or not group or size is None:
        raise api.unprocessable(
            f"Run '{projections.label}' has no 'tomography_group' and "
            "'tomography_group_size', so its darks and flats can't be found"
        )
    parent = projections.path[:-1]
    found = (await access.search(parent)).search(Eq("start.tomography_group", group))
    runs = [
        run
        for key, node in await found.items_range(0, MAX_GROUP_RUNS + 1)
        if (run := _as_run((*parent, key), node)) is not None
    ]
    if len(runs) > min(size, MAX_GROUP_RUNS):
        raise api.unprocessable(
            f"Tomography group {group!r} of '{projections.label}' has more runs "
            f"than its tomography_group_size {size}"
        )
    runs.sort(key=lambda r: (r.start.get("tomography_group_index", size), r.path))
    return Group(group, size, tuple(runs))


class Calibration(NamedTuple):
    """A darks or flats run of a projections run's group, checked against it."""

    kind: str
    run: Run
    frames: Frames
    exposure: float


async def _calibration(
    run: Run, projections: Run, frame_shape: tuple, exposure: float | None
) -> Calibration:
    """A stopped darks or flats run, or 422 saying why it can't be used."""
    kind = run.start["image_type"]
    frames = await _frames(run)
    if frames.n == 0:
        raise api.unprocessable(f"The {kind}s run '{run.label}' has no frames")
    if frame_shape and frames.shape != frame_shape:
        raise api.unprocessable(
            f"The {kind}s of '{run.label}' are {list(frames.shape)}, but the "
            f"projections of '{projections.label}' are {list(frame_shape)}"
        )
    run_exposure = await _exposure(run)
    for checked, value in ((projections, exposure), (run, run_exposure)):
        if value is None:
            raise api.unprocessable(
                f"Run '{checked.label}' records no {checked.image_data_key} "
                "acquire_time in its primary stream's configuration, so the "
                f"{kind}s' exposure can't be checked against the projections"
            )
    assert exposure is not None and run_exposure is not None
    if not math.isclose(exposure, run_exposure, rel_tol=1e-6):
        raise api.unprocessable(
            f"The {kind}s of '{run.label}' were exposed for {run_exposure} s, "
            f"but the projections of '{projections.label}' for {exposure} s"
        )
    return Calibration(kind, run, frames, run_exposure)


async def _calibrations(
    group: Group, projections: Run, frames: Frames, exposure: float | None
) -> dict[str, list[Calibration]]:
    """The group's stopped darks and flats runs (runs still being written join
    once they stop). With none of a kind: 503 while the group is incomplete,
    422 once it is complete."""
    found = {}
    for kind in CALIBRATION_KINDS:
        runs = [r for r in group.runs if r.start.get("image_type") == kind and r.stop]
        if not runs:
            if group.complete:
                raise api.unprocessable(
                    f"Tomography group {group.id!r} of '{projections.label}' is "
                    f"complete but has no {kind}s, so it can't be {kind}-corrected"
                )
            raise api.not_ready(
                f"Tomography group {group.id!r} of '{projections.label}' has no "
                f"finished {kind}s yet"
            )
        found[kind] = [
            await _calibration(r, projections, frames.shape, exposure) for r in runs
        ]
    return found


_means: "OrderedDict[tuple, asyncio.Task]" = OrderedDict()


def _forget_failure(cache: OrderedDict, key: tuple, task: asyncio.Task) -> None:
    """Drop a failed or cancelled task from its cache, so it is never served."""
    if (task.cancelled() or task.exception() is not None) and cache.get(key) is task:
        del cache[key]


async def _run_mean(calibration: Calibration) -> numpy.ndarray:
    """The mean of a stopped darks or flats run's frames, kept for reuse by run
    uid. Read one frame at a time; concurrent callers share one read."""
    key = (calibration.run.uid,)
    task = _means.get(key)
    if task is None:
        run, frames = calibration.run, calibration.frames

        async def compute():
            total = numpy.zeros(frames.shape, dtype=numpy.float64)
            for i in range(frames.n):
                data_key = run.image_data_key
                total += await run.read("primary", data_key, slice=frames.at(i))
            return (total / frames.n).astype(numpy.float32)

        task = asyncio.ensure_future(compute())
        task.add_done_callback(functools.partial(_forget_failure, _means, key))
        _means[key] = task
        while len(_means) > max(1, CALIBRATION_CACHE_SIZE):
            _means.popitem(last=False)
    else:
        _means.move_to_end(key)
    return await asyncio.shield(task)


async def _mean_frame(calibrations: list[Calibration]) -> numpy.ndarray:
    """The mean frame of several darks or flats runs, each weighted by its
    frame count."""
    means = [await _run_mean(c) for c in calibrations]
    counts = [c.frames.n for c in calibrations]
    if len(means) == 1:
        return means[0]

    def combine():
        weights = numpy.asarray(counts, dtype=numpy.float64) / sum(counts)
        return numpy.tensordot(weights, numpy.stack(means), axes=1).astype(
            numpy.float32
        )

    return await anyio.to_thread.run_sync(combine)


@dataclass
class _RawRows:
    """One detector row of every frame read so far, for a sinogram."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    rows: numpy.ndarray | None = None


_sinogram_rows: "OrderedDict[tuple, _RawRows]" = OrderedDict()


async def _raw_sinogram(run: Run, frames: Frames, row: int) -> numpy.ndarray:
    """Detector ``row`` of the first ``frames.n`` frames, uncorrected. Frames are
    only ever appended, so each call reads just the frames added since the last
    (a frame's row can't be read without reading its whole chunk)."""
    key = (run.path, row, frames.shape)
    kept = _sinogram_rows.get(key)
    if kept is None:
        kept = _sinogram_rows[key] = _RawRows()
        while len(_sinogram_rows) > max(1, SINOGRAM_CACHE_SIZE):
            _sinogram_rows.popitem(last=False)
    else:
        _sinogram_rows.move_to_end(key)
    async with kept.lock:
        have = 0 if kept.rows is None else len(kept.rows)
        if have > frames.n:  # rewritten shorter: start again
            kept.rows, have = None, 0
        if have < frames.n:
            new = await run.read(
                "primary",
                run.image_data_key,
                slice=frames.at(slice(have, frames.n), row),
            )
            if kept.rows is not None:
                new = numpy.concatenate([kept.rows, new])
            kept.rows = new
        assert kept.rows is not None
        return kept.rows[: frames.n]


def _correct(raw, dark, flat) -> numpy.ndarray:
    """``(raw - dark) / (flat - dark)``, NaN where that isn't finite."""
    with numpy.errstate(divide="ignore", invalid="ignore"):
        corrected = (numpy.asarray(raw, dtype=numpy.float32) - dark) / (flat - dark)
    corrected[~numpy.isfinite(corrected)] = numpy.nan
    return corrected


def _bin(image: numpy.ndarray, rows: int, columns: int) -> numpy.ndarray:
    """Mean over ``rows`` x ``columns`` blocks, ignoring NaN; edge blocks may be
    partial."""
    if rows == columns == 1:
        return image
    h, w = image.shape
    padded = numpy.full(
        (math.ceil(h / rows) * rows, math.ceil(w / columns) * columns),
        numpy.nan,
        dtype=numpy.float32,
    )
    padded[:h, :w] = image
    blocks = padded.reshape(padded.shape[0] // rows, rows, -1, columns)
    finite = numpy.isfinite(blocks)
    counts = finite.sum(axis=(1, 3))
    sums = numpy.where(finite, blocks, 0).sum(axis=(1, 3))
    with numpy.errstate(divide="ignore", invalid="ignore"):
        return numpy.where(counts > 0, sums / counts, numpy.nan)


def _factor(length: int, size: int) -> int:
    return max(1, math.ceil(length / size))


def _check_view(format: str, size: int, vmin, vmax) -> None:
    if format not in MAX_SIZE:
        raise api.bad_request("format must be json or png")
    if not 1 <= size <= MAX_SIZE[format]:
        raise api.bad_request(f"size must be 1..{MAX_SIZE[format]} for {format}")
    if any(v is not None and not math.isfinite(v) for v in (vmin, vmax)):
        raise api.bad_request("vmin and vmax must be finite")


def _rows(image: numpy.ndarray) -> list[list[float | None]]:
    """JSON rows, rounded so float32 noise doesn't bloat them."""
    return rendering.to_rows(numpy.round(image.astype(numpy.float64), 5))


def _finite_list(values) -> list[float | None]:
    return [float(v) if numpy.isfinite(v) else None for v in values]


async def _respond(request: Request, key: tuple, compute):
    """Share ``compute()`` (returning ``(payload, media)``) and answer with an
    ETag. The key leaves out who is asking, so access must already have been
    checked (``api.Access.entry``)."""

    async def tagged():
        payload, media = await compute()
        return payload, media, api.etag(payload)

    payload, media, tag = await _results.get(key, tagged, CACHE_SECONDS)
    return api.conditional(request, payload, media, tag)


def _key(
    name: str, request: Request, run: Run, frames: Frames, group: Group | None
) -> tuple:
    """A shared result's key: it changes as frames arrive and as the group's
    runs are added and stop, so a result is never reused once the scan has
    moved on."""
    return (
        name,
        run.path,
        tuple(sorted(request.query_params.multi_items())),
        run.stop is not None,
        frames,
        None if group is None else group.state,
    )


@tomography_router.get("/summary/{path:path}")
async def summary(  # type: ignore
    path: str,
    request: Request,
    access: api.Access = Depends(api.access),  # noqa: B008
    _=api.READ_DATA,
):
    """A projections run's progress, group and calibration.

    Returns its ``tomography_group``, ``group`` (``size``, ``complete``: all its
    runs taken and stopped, and ``runs`` by index, or ``null`` if it can't be
    found), the data keys, ``n_projections`` (frames so far) and ``n_expected``
    (``null`` if unknown), an angle per frame so far with ``angle_source`` and
    ``n_angles_recorded``, ``frame_shape``, ``finished`` (stop document
    present) and ``exit_status``. ``calibration`` gives the darks and flats
    runs used, or is ``null`` with ``calibration_error`` saying why they can't
    be used yet (or at all).
    """
    run = await _projections_run(access, api.segments(path))
    frames = await _frames(run)
    group, error = None, None
    try:
        group = await _group(access, run)
    except HTTPException as e:
        if e.status_code != HTTP_422_UNPROCESSABLE_CONTENT:
            raise
        error = e.detail

    async def compute():
        angles = await _angles(run)
        per_frame, angle_source = angles.per_frame(frames.n)
        exposure = await _exposure(run)
        calibration, calibration_error = None, error
        if group is not None:
            try:
                calibration = {
                    kind: {
                        "runs": [c.run.uid for c in found],
                        "n_frames": sum(c.frames.n for c in found),
                        "exposure": found[0].exposure,
                    }
                    for kind, found in (
                        await _calibrations(group, run, frames, exposure)
                    ).items()
                }
            except HTTPException as e:
                if e.status_code not in (
                    HTTP_422_UNPROCESSABLE_CONTENT,
                    HTTP_503_SERVICE_UNAVAILABLE,
                ):
                    raise
                calibration_error = e.detail
        output = {
            "path": run.label,
            "tomography_group": run.start.get("tomography_group"),
            "group": None
            if group is None
            else {
                "size": group.size,
                "complete": group.complete,
                "runs": [
                    {
                        "uid": r.uid,
                        "index": r.start.get("tomography_group_index"),
                        "image_type": r.start.get("image_type"),
                        "finished": r.stop is not None,
                    }
                    for r in group.runs
                ],
            },
            "image_data_key": run.image_data_key,
            "rotation_angle_key": run.start.get("rotation_angle_key"),
            "n_projections": frames.n,
            "n_expected": _expected(run),
            "angles": _finite_list(per_frame),
            "angle_source": angle_source,
            "n_angles_recorded": None
            if angles.recorded is None
            else len(angles.recorded),
            "frame_shape": list(frames.shape) or None,
            "finished": run.stop is not None,
            "exit_status": (run.stop or {}).get("exit_status"),
            "exposure": exposure,
            "calibration": calibration,
            "calibration_error": calibration_error,
        }
        return api.encode_json(output), "application/json"

    key = _key("summary", request, run, frames, group)
    return await _respond(request, key, compute)


def _nearest(angles: numpy.ndarray, angle: float) -> int:
    """Index of the angle nearest ``angle``, in degrees modulo 360."""
    distance = numpy.abs((angles - angle + 180.0) % 360.0 - 180.0)
    return int(numpy.nanargmin(distance))


@tomography_router.get("/projection/{path:path}")
async def projection(  # type: ignore
    path: str,
    request: Request,
    index: int | None = None,
    angle: float | None = None,
    size: int = 512,
    format: str = "json",
    vmin: float | None = None,
    vmax: float | None = None,
    access: api.Access = Depends(api.access),  # noqa: B008
    _=api.READ_DATA,
):
    """One projection, flat- and dark-corrected: ``(P - D) / (F - D)`` with D and
    F the mean frames of all the group's finished darks and flats runs.

    The frame is ``index``, else the one nearest ``angle`` (degrees; a frame
    whose angle isn't recorded yet counts at its setpoint), else the latest. It
    is binned down (mean of blocks) to at most ``size`` pixels on its longer
    side (1024 for JSON, 4096 for PNG). ``format=json`` returns ``image`` as rows
    (``null`` where the correction isn't finite) with ``index``, ``angle``,
    ``angle_source``, ``frame_shape`` and ``binning``; ``format=png`` a greyscale
    image scaled to ``vmin``/``vmax``, else to the 0.5 to 99.5 percentiles.
    """
    _check_view(format, size, vmin, vmax)
    if index is not None and angle is not None:
        raise api.bad_request("give index or angle, not both")
    if index is not None and index < 0:
        raise api.bad_request("index must be >= 0")
    if angle is not None and not math.isfinite(angle):
        raise api.bad_request("angle must be finite")
    run = await _projections_run(access, api.segments(path))
    frames = await _frames(run)
    group = await _group(access, run)

    async def compute():
        calibrations = await _calibrations(group, run, frames, await _exposure(run))
        expected = _expected(run)
        if frames.n == 0:
            raise api.not_ready(f"Run '{run.label}' has no projections yet")
        found = await _angles(run)
        angles, _ = found.per_frame(frames.n)
        if angle is not None:
            if not numpy.isfinite(angles).any():
                if run.stop is not None:
                    raise api.unprocessable(f"Run '{run.label}' has no angles")
                raise api.not_ready(f"Run '{run.label}' has no angles yet")
            chosen = _nearest(angles, angle)
        elif index is None:
            chosen = frames.n - 1
        elif index < frames.n:
            chosen = index
        elif run.stop is None and (expected is None or index < expected):
            raise api.not_ready(
                f"Projection {index} of '{run.label}' hasn't been taken yet"
            )
        else:
            raise api.not_found(f"Run '{run.label}' has {frames.n} projections")
        raw = await run.read("primary", run.image_data_key, slice=frames.at(chosen))
        dark = await _mean_frame(calibrations["dark"])
        flat = await _mean_frame(calibrations["flat"])
        factor = _factor(max(frames.shape), size)
        # this frame's own source: readback, or its setpoint while that lags
        source = (
            "readback"
            if found.recorded is not None and chosen < len(found.recorded)
            else ("setpoint" if numpy.isfinite(angles[chosen]) else None)
        )

        def produce():
            image = _bin(_correct(raw, dark, flat), factor, factor)
            if format == "png":
                return rendering.to_grey_png(image, vmin, vmax), "image/png"
            output = {
                "index": chosen,
                "angle": _finite_list([angles[chosen]])[0],
                "angle_source": source,
                "n_projections": frames.n,
                "n_expected": expected,
                "frame_shape": list(frames.shape),
                "binning": factor,
                "image": _rows(image),
            }
            return api.encode_json(output), "application/json"

        return await anyio.to_thread.run_sync(produce)

    key = _key("projection", request, run, frames, group)
    return await _respond(request, key, compute)


@tomography_router.get("/sinogram/{path:path}")
async def sinogram(  # type: ignore
    path: str,
    request: Request,
    row: int | None = None,
    size: int = 512,
    format: str = "json",
    vmin: float | None = None,
    vmax: float | None = None,
    access: api.Access = Depends(api.access),  # noqa: B008
    _=api.READ_DATA,
):
    """The flat- and dark-corrected sinogram of detector ``row`` (default: the
    middle one): one row per projection received so far, one column per
    detector column, binned down to at most ``size`` rows and columns (1024 for
    JSON, 4096 for PNG).

    Fly-scan angles can lag the frames: they are given a moment to catch up,
    then a frame without a recorded angle takes its setpoint (``angle_source``
    says which were used, and ``n_angles_recorded`` how many were recorded).
    ``format=json`` returns ``sinogram`` as rows with ``angles`` (one per
    sinogram row, averaged over binned rows), ``row``, ``n_projections``,
    ``n_expected``, ``binning`` and ``row_binning``; ``format=png`` a greyscale
    image (rows are projections) scaled as for ``/projection``.
    """
    _check_view(format, size, vmin, vmax)
    run = await _projections_run(access, api.segments(path))
    frames = await _frames(run)
    group = await _group(access, run)

    async def compute():
        calibrations = await _calibrations(group, run, frames, await _exposure(run))
        if frames.n == 0:
            raise api.not_ready(f"Run '{run.label}' has no projections yet")
        height, width = frames.shape
        chosen = height // 2 if row is None else row
        if not 0 <= chosen < height:
            raise api.bad_request(f"row must be 0..{height - 1}")
        raw = await _raw_sinogram(run, frames, chosen)
        angles = await _angles_for(run, frames.n)
        per_frame, angle_source = angles.per_frame(frames.n)
        dark = await _mean_frame(calibrations["dark"])
        flat = await _mean_frame(calibrations["flat"])
        factor = _factor(width, size)
        row_factor = _factor(frames.n, size)

        def produce():
            image = _bin(_correct(raw, dark[chosen], flat[chosen]), row_factor, factor)
            if format == "png":
                return rendering.to_grey_png(image, vmin, vmax), "image/png"
            binned_angles = _bin(per_frame[:, None], row_factor, 1)[:, 0]
            output = {
                "row": chosen,
                "angles": _finite_list(binned_angles),
                "angle_source": angle_source,
                "n_angles_recorded": None
                if angles.recorded is None
                else len(angles.recorded),
                "n_projections": frames.n,
                "n_expected": _expected(run),
                "binning": factor,
                "row_binning": row_factor,
                "sinogram": _rows(image),
            }
            return api.encode_json(output), "application/json"

        return await anyio.to_thread.run_sync(produce)

    key = _key("sinogram", request, run, frames, group)
    return await _respond(request, key, compute)


# --- Reconstruction workflow (not implemented) -----------------------------------
# Still to decide: the workflow system and template, its auth (service account),
# its inputs (file paths, Tiled URIs, run uids, angles), where a submission is
# recorded, and whether Tiled serves the result. The route's path also needs
# adding to envoy.pathPrefixes in Charts/tiled/values.yaml.
#
# @tomography_router.post("/reconstruct/{path:path}")
# async def reconstruct(  # type: ignore
#     path: str,
#     request: Request,
#     access: api.Access = Depends(api.access),  # noqa: B008
#     _=api.READ_DATA,  # scope TBD
# ):
#     """Submit the reconstruction of a projections run's group, once per group:
#     a repeat call returns the existing submission."""
#     run = await _projections_run(access, api.segments(path))
#     group = await _group(access, run)
#     if not group.complete:
#         raise api.not_ready(f"Tomography group {group.id!r} isn't complete yet")
#     # Complete, so _calibrations answers 422 (nothing submitted) unless the
#     # group has darks and flats matching every projections run's frames.
#     projections = [r for r in group.runs if r.start.get("image_type") == "projection"]
#     calibrations = [
#         await _calibrations(group, p, await _frames(p), await _exposure(p))
#         for p in projections
#     ]
#     existing = await _find_submission(group)  # keyed by group.id
#     if existing is not None:
#         return existing
#     submission = await _submit_workflow(group, projections, calibrations)
#     await _record_submission(group, submission)
#     return submission
