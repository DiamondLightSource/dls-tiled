import numpy
import pytest
from scanspec.specs import Line
from tiled.catalog import in_memory
from tiled.client import Context, from_context
from tiled.server.app import build_app

from dls_tiled.visr import tomography
from dls_tiled.visr.tomography import tomography_router

H, W = 4, 6
DETECTOR = "tomography_detector"
SESSION = "b01-1/cm1/cm1-1"
IMAGE_KEYS = {"dark": 2, "flat": 1, "projection": 0}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(tomography, "CACHE_SECONDS", 0.0)
    monkeypatch.setattr(tomography, "CROSS_CHANNEL_RETRY_DELAY", 0.0)
    for cache in (tomography._means, tomography._sinogram_rows):
        cache.clear()
    tomography._angle_places.clear()
    catalog = in_memory(writable_storage=str(tmp_path))
    app = build_app(catalog, include_routers=[tomography_router])
    with Context.from_app(app) as context:
        yield from_context(context)


@pytest.fixture
def session(client):
    node = client
    for key in SESSION.split("/"):
        node = node.create_container(key)
    return node


def write_run(
    session,
    uid,
    kind,
    index,
    frames=None,
    *,
    size=3,
    group="g",
    exposure: float | None = 0.075,
    stop=True,
    **start,
):
    """A run of a tomography group, its frames under primary/DETECTOR."""
    metadata = {
        "start": {
            "uid": uid,
            "tomography_group": group,
            "tomography_group_index": index,
            "tomography_group_size": size,
            "image_type": kind,
            "image_key": IMAGE_KEYS[kind],
            "image_data_key": DETECTOR,
            **start,
        }
    }
    if stop:
        metadata["stop"] = {"exit_status": "success"}
    config = {"data": {}}
    if exposure is not None:
        config["data"][f"{DETECTOR}-driver-acquire_time"] = exposure
    run = session.create_container(uid, metadata=metadata)
    primary = run.create_container(
        "primary", metadata={"configuration": {DETECTOR: config}}
    )
    if frames is not None:
        primary.write_array(frames, key=DETECTOR)
    return run, primary


def stop(run):
    run.update_metadata(metadata={**run.metadata, "stop": {"exit_status": "success"}})


def full(n, value):
    return numpy.full((n, H, W), float(value))


def ramp(n, start=10.0, step=10.0):
    """n frames, frame i all ``start + step * i``."""
    return numpy.stack([numpy.full((H, W), start + step * i) for i in range(n)])


def spec(n):
    return Line("tomography_stage-theta", 0, 360 * (n - 1) / n, n).serialize()


def write_projections(session, uid="p", index=2, n=5, angles=None, **kwargs):
    """A fly-scan projections run: frames 10, 20, ... and angles in THETA."""
    run, primary = write_run(
        session,
        uid,
        "projection",
        index,
        ramp(n),
        spec=spec(n),
        rotation_angle_key="THETA",
        shape=[n],
        **kwargs,
    )
    if angles is not None:
        primary.write_array(numpy.asarray(angles, dtype=float), key="THETA")
    return run, primary


def write_group(session, n=5):
    """Darks 10, flats 110, then projections 10, 20, ...: corrected i / 10."""
    write_run(session, "d", "dark", 0, full(3, 10))
    write_run(session, "f", "flat", 1, full(3, 110))
    return write_projections(session, n=n, angles=numpy.arange(n) * 72.0)


def get(client, route, uid="p", **params):
    return client.context.http_client.get(
        f"/api/v1/tomography/{route}/{SESSION}/{uid}", params=params
    )


def column(rows):
    return [row[0] for row in rows]


# --- key layouts -------------------------------------------------------------------


def test_fly_scan_reads_frames_and_theta_from_primary(client, session):
    write_group(session)

    summary = get(client, "summary").json()
    assert summary["group"]["complete"] is True
    assert [r["uid"] for r in summary["group"]["runs"]] == ["d", "f", "p"]
    assert summary["calibration"]["dark"] == {
        "runs": ["d"],
        "n_frames": 3,
        "exposure": 0.075,
    }
    assert summary["calibration_error"] is None
    assert summary["angles"] == [0.0, 72.0, 144.0, 216.0, 288.0]
    assert summary["angle_source"] == "readback"
    assert summary["frame_shape"] == [H, W]

    body = get(client, "projection", index=2).json()
    assert body["image"] == [[0.2] * W] * H
    assert body["angle"] == 144.0

    body = get(client, "sinogram", row=1).json()
    assert column(body["sinogram"]) == [0.0, 0.1, 0.2, 0.3, 0.4]
    assert body["angles"] == [0.0, 72.0, 144.0, 216.0, 288.0]


def test_step_scan_reads_angles_from_the_event_table(client, session):
    write_run(session, "d", "dark", 0, full(3, 10))
    write_run(session, "f", "flat", 1, full(3, 110))
    _, primary = write_run(
        session,
        "p",
        "projection",
        2,
        ramp(4),
        spec=spec(4),
        rotation_angle_key="tomography_stage-theta",
    )
    internal = primary.create_container("internal")
    internal.write_array(
        numpy.array([0.5, 90.5, 180.5, 270.5]), key="tomography_stage-theta"
    )

    body = get(client, "sinogram").json()
    assert body["angles"] == [0.5, 90.5, 180.5, 270.5]
    assert body["angle_source"] == "readback"
    assert get(client, "projection", angle=185).json()["index"] == 2


def test_angles_fall_back_to_the_spec_setpoints(client, session):
    write_run(session, "d", "dark", 0, full(3, 10))
    write_run(session, "f", "flat", 1, full(3, 110))
    write_projections(session, n=4)  # no THETA written

    body = get(client, "sinogram").json()
    assert body["angles"] == [0.0, 90.0, 180.0, 270.0]
    assert body["angle_source"] == "setpoint"


def test_lagging_theta_is_filled_from_setpoints(client, session):
    write_run(session, "d", "dark", 0, full(3, 10))
    write_run(session, "f", "flat", 1, full(3, 110))
    write_projections(session, n=4, angles=[0.0, 90.0], stop=False)

    body = get(client, "sinogram").json()
    assert body["angles"] == [0.0, 90.0, 180.0, 270.0]
    assert body["angle_source"] == "readback+setpoint"
    assert body["n_angles_recorded"] == 2
    # the frame nearest 270 has no recorded angle yet, but its setpoint counts
    assert get(client, "projection", angle=270).json()["index"] == 3


# --- groups in other orders -----------------------------------------------------


def test_flats_after_the_projections(client, session):
    write_run(session, "d", "dark", 0, full(3, 10))
    write_projections(session, index=1, n=3, angles=[0.0, 120.0, 240.0])
    write_run(session, "f", "flat", 2, full(3, 110))

    summary = get(client, "summary").json()
    assert [r["image_type"] for r in summary["group"]["runs"]] == [
        "dark",
        "projection",
        "flat",
    ]
    assert column(get(client, "sinogram").json()["sinogram"]) == [0.0, 0.1, 0.2]


def test_runs_are_ordered_by_group_index_not_catalog_order(client, session):
    write_run(session, "f", "flat", 2, full(3, 110))
    write_projections(session, index=1, n=3)
    write_run(session, "d", "dark", 0, full(3, 10))

    runs = get(client, "summary").json()["group"]["runs"]
    assert [r["index"] for r in runs] == [0, 1, 2]


def test_repeated_flats_are_averaged_by_frame_count(client, session):
    write_run(session, "d", "dark", 0, full(3, 10), size=4)
    write_run(session, "f1", "flat", 1, full(3, 100), size=4)
    write_projections(session, index=2, n=3, size=4)
    write_run(session, "f2", "flat", 3, full(1, 140), size=4)

    summary = get(client, "summary").json()
    assert summary["calibration"]["flat"]["runs"] == ["f1", "f2"]
    assert summary["calibration"]["flat"]["n_frames"] == 4
    # flat mean (3 * 100 + 140) / 4 = 110, so frame 10 + 10 i corrects to i / 10
    assert column(get(client, "sinogram").json()["sinogram"]) == [0.0, 0.1, 0.2]


def test_groups_sharing_a_container_stay_apart(client, session):
    write_group(session)
    write_run(session, "d2", "dark", 0, full(3, 50), group="other")

    summary = get(client, "summary").json()
    assert [r["uid"] for r in summary["group"]["runs"]] == ["d", "f", "p"]


# --- incomplete groups ---------------------------------------------------------


def test_incomplete_group_without_flats_yet_is_not_ready(client, session):
    write_run(session, "d", "dark", 0, full(3, 10))
    write_projections(session, index=1, n=3, stop=False)

    for route in ("projection", "sinogram"):
        response = get(client, route)
        assert response.status_code == 503, response.text
        assert response.headers["Retry-After"]
        assert "no finished flats yet" in response.json()["detail"]
    summary = get(client, "summary").json()
    assert summary["group"]["complete"] is False
    assert "no finished flats yet" in summary["calibration_error"]


def test_flats_run_still_being_written_is_not_used_until_it_stops(client, session):
    write_run(session, "d", "dark", 0, full(3, 10))
    write_projections(session, index=1, n=3)
    flats, _ = write_run(session, "f", "flat", 2, full(3, 110), stop=False)

    assert get(client, "sinogram").status_code == 503
    stop(flats)
    assert column(get(client, "sinogram").json()["sinogram"]) == [0.0, 0.1, 0.2]


def test_incomplete_group_with_darks_and_flats_is_corrected_live(client, session):
    write_run(session, "d", "dark", 0, full(3, 10), size=4)
    write_run(session, "f", "flat", 1, full(3, 110), size=4)
    write_projections(session, index=2, n=3, size=4, stop=False)

    response = get(client, "sinogram")
    assert response.status_code == 200, response.text
    assert get(client, "summary").json()["group"]["complete"] is False


def test_projections_not_written_yet_is_not_ready(client, session):
    write_run(session, "d", "dark", 0, full(3, 10))
    write_run(session, "f", "flat", 1, full(3, 110))
    write_run(session, "p", "projection", 2, stop=False, spec=spec(3))

    for route in ("projection", "sinogram"):
        response = get(client, route)
        assert response.status_code == 503, response.text
        assert response.headers["Retry-After"]


def test_projection_not_taken_yet_is_not_ready(client, session):
    write_run(session, "d", "dark", 0, full(3, 10))
    write_run(session, "f", "flat", 1, full(3, 110))
    write_run(session, "p", "projection", 2, ramp(2), stop=False, shape=[5])

    response = get(client, "projection", index=3)
    assert response.status_code == 503
    assert response.headers["Retry-After"]
    assert get(client, "projection", index=7).status_code == 404  # beyond shape


def test_sinogram_grows_across_polls(client, session):
    write_run(session, "d", "dark", 0, full(3, 10))
    write_run(session, "f", "flat", 1, full(3, 110))
    _, primary = write_run(
        session,
        "p",
        "projection",
        2,
        stop=False,
        spec=spec(4),
        rotation_angle_key="THETA",
    )
    frames = primary.write_array(ramp(2), key=DETECTOR)

    first = get(client, "sinogram").json()
    assert column(first["sinogram"]) == [0.0, 0.1]
    assert first["n_projections"] == 2

    frames.patch(ramp(1, start=30.0), offset=(2,), extend=True)
    second = get(client, "sinogram").json()
    assert column(second["sinogram"]) == [0.0, 0.1, 0.2]
    assert second["angles"] == [0.0, 90.0, 180.0]


# --- errors ----------------------------------------------------------------------


@pytest.mark.parametrize("missing", ["dark", "flat"])
def test_complete_group_without_darks_or_flats_is_refused(client, session, missing):
    kinds = [k for k in ("dark", "flat") if k != missing]
    for i, kind in enumerate(kinds):
        write_run(session, kind[0], kind, i, full(3, 10), size=2)
    write_projections(session, index=1, size=2)

    for route in ("projection", "sinogram"):
        response = get(client, route)
        assert response.status_code == 422, response.text
        detail = response.json()["detail"]
        assert f"complete but has no {missing}s" in detail and SESSION in detail
    assert "complete but has no" in get(client, "summary").json()["calibration_error"]


def test_calibration_frame_shape_mismatch_is_refused(client, session):
    write_run(session, "d", "dark", 0, numpy.full((3, H, W + 1), 10.0))
    write_run(session, "f", "flat", 1, full(3, 110))
    write_projections(session)

    response = get(client, "sinogram")
    assert response.status_code == 422
    assert f"are [{H}, {W + 1}]" in response.json()["detail"]


def test_calibration_exposure_mismatch_is_refused(client, session):
    write_run(session, "d", "dark", 0, full(3, 10))
    write_run(session, "f", "flat", 1, full(3, 110), exposure=0.2)
    write_projections(session)

    response = get(client, "projection")
    assert response.status_code == 422
    assert "exposed for 0.2 s" in response.json()["detail"]


@pytest.mark.parametrize("uid", ["f", "p"])
def test_missing_exposure_is_refused(client, session, uid):
    write_run(session, "d", "dark", 0, full(3, 10))
    write_run(
        session, "f", "flat", 1, full(3, 110), exposure=None if uid == "f" else 0.075
    )
    write_projections(session, exposure=None if uid == "p" else 0.075)

    response = get(client, "projection")
    assert response.status_code == 422
    assert f"Run '{SESSION}/{uid}' records no" in response.json()["detail"]


def test_run_without_a_group_is_refused(client, session):
    session.create_container(
        "p",
        metadata={"start": {"image_type": "projection", "image_data_key": DETECTOR}},
    ).create_container("primary").write_array(ramp(3), key=DETECTOR)

    response = get(client, "sinogram")
    assert response.status_code == 422
    assert "no 'tomography_group'" in response.json()["detail"]
    summary = get(client, "summary").json()
    assert summary["group"] is None
    assert "no 'tomography_group'" in summary["calibration_error"]


def test_group_with_more_runs_than_its_size_is_refused(client, session):
    write_group(session)
    write_run(session, "f2", "flat", 3, full(3, 110))

    assert get(client, "sinogram").status_code == 422


def test_calibration_run_is_not_a_projections_run(client, session):
    write_group(session)

    response = get(client, "summary", uid="d")
    assert response.status_code == 422
    assert "not a tomography projections run" in response.json()["detail"]


@pytest.mark.usefixtures("session")
def test_missing_run_is_not_found(client):
    assert get(client, "summary", uid="nope").status_code == 404


# --- caching ---------------------------------------------------------------------


def test_mean_frames_are_kept_per_run_uid(client, session):
    write_group(session)

    get(client, "sinogram")
    assert set(tomography._means) == {("d",), ("f",)}
    get(client, "projection")
    assert len(tomography._means) == 2


def test_repeat_poll_is_answered_304(client, session):
    write_group(session)

    first = get(client, "sinogram")
    second = client.context.http_client.get(
        f"/api/v1/tomography/sinogram/{SESSION}/p",
        headers={"If-None-Match": first.headers["ETag"]},
    )
    assert second.status_code == 304
