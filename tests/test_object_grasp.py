"""Synthetic image and fake-device tests; no camera or servo hardware is accessed."""
import json
import threading
import time
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import cv2
import numpy as np
import pytest

from object_grasp.app import Handler, Workbench, make_server
from object_grasp.core import PlaneCalibration, detect


POINTS = [[100, 80], [700, 80], [700, 420], [100, 420]]


def target_frame():
    frame = np.zeros((500,800,3), np.uint8)
    cv2.circle(frame, (330,250), 25, (40,50,220), -1)
    return frame


def calibration():
    return PlaneCalibration.create(POINTS, 300, 170, (800, 500), 1)


def observation(stamp=10, center=None, count=1):
    return {"stamp": stamp, "center": center or [330, 250], "colour": "red", "count": count}


def wait_for(predicate):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.02)
    raise AssertionError("Timed out waiting for source")


def test_independent_plane_point_and_frame_identity():
    mapped = calibration().locate([400, 250], (800, 500), 1)
    assert mapped["x_mm"] == pytest.approx(150)
    assert mapped["y_mm"] == pytest.approx(85)
    assert mapped["robot_pose_available"] is False
    with pytest.raises(ValueError, match="区域"):
        calibration().locate([750, 250], (800, 500), 1)
    with pytest.raises(ValueError, match="来源"):
        calibration().locate([400, 250], (800, 500), 2)
    with pytest.raises(ValueError, match="尺寸"):
        calibration().locate([400, 250], (1600, 1000), 1)


def test_perspective_mapping_on_independent_projected_point():
    # An independent projective camera projection supplies all correspondences.
    world = np.float32([[0, 0], [200, 0], [200, 100], [0, 100]])
    projection = np.float64([[2, .2, 100], [.1, 2, 60], [.001, .0005, 1]])
    pixels = cv2.perspectiveTransform(world[None], projection)[0]
    cal = PlaneCalibration.create(pixels.tolist(), 200, 100, (800, 500), 5)
    pixel = cv2.perspectiveTransform(np.float32([[[75, 40]]]), projection)[0, 0]
    result = cal.locate(pixel.tolist(), (800, 500), 5)
    assert result["x_mm"] == pytest.approx(75, abs=.02)
    assert result["y_mm"] == pytest.approx(40, abs=.02)


@pytest.mark.parametrize("points", [
    [[10, 10], [20, 20], [30, 30], [40, 40]],
    [[100, 80], [700, 420], [700, 80], [100, 420]],
    [[100, 80], [100, 420], [700, 420], [700, 80]],
    [[-1, 80], [700, 80], [700, 420], [100, 420]],
    [[100, 80], [100, 80], [700, 420], [100, 420]],
])
def test_bad_calibration_geometry_is_rejected(points):
    with pytest.raises(ValueError):
        PlaneCalibration.create(points, 300, 170, (800, 500), 1)


@pytest.mark.parametrize("dimension", [0, -3, True, float("nan"), float("inf"), "300"])
def test_invalid_measurement_is_not_silently_converted(dimension):
    with pytest.raises(ValueError):
        PlaneCalibration.create(POINTS, dimension, 170, (800, 500), 1)


def test_detection_and_same_colour_ambiguity():
    frame = target_frame()
    red = detect(frame, "red")
    assert len(red) == 1 and red[0]["center"] == pytest.approx([330, 250], abs=1)
    cv2.circle(frame, (200, 150), 30, (40, 50, 220), -1)
    assert len(detect(frame, "red")) == 2
    assert detect(np.zeros_like(frame), "red") == []


def test_camera_preview_never_runs_simulation_or_uses_demo_calibration(monkeypatch):
    class FakeCapture:
        def __init__(self, index):
            self.released = False
        def isOpened(self):
            return True
        def read(self):
            time.sleep(.02)
            return True, target_frame()
        def release(self):
            self.released = True
    monkeypatch.setattr(cv2, "VideoCapture", FakeCapture)
    work = Workbench()
    try:
        work.start("camera", 0)
        wait_for(lambda: work.snapshot()["observation"] is not None)
        state = work.snapshot()
        with pytest.raises(ValueError, match="未知"):
            work.action("demo_calibrate", {"epoch": state["epoch"], "image_size": state["image_size"]})
        work.action("calibrate", {"epoch": state["epoch"], "image_size": state["image_size"],
            "points": POINTS, "width_mm": 300, "height_mm": 170, "plane_confirmed": True})
        assert work.snapshot()["location"]["frame"] == "measured_plane"
        assert work.trials.current is None
        with pytest.raises(ValueError, match="未知"):
            work.action("run", {"scenario": "success"})
        work.halt()
        assert work.snapshot()["location"] is None
    finally:
        work.close()


@pytest.mark.parametrize('disconnect_at', [1, 2], ids=['headers', 'body'])
def test_workbench_send_tolerates_closed_browser(disconnect_at):
    handler = Handler.__new__(Handler)
    handler.requestline = 'GET /api/state HTTP/1.1'
    handler.request_version = 'HTTP/1.1'
    writes = []

    def write(data):
        writes.append(data)
        if len(writes) == disconnect_at:
            raise ConnectionAbortedError('TEST_ONLY: browser closed')

    handler.wfile = SimpleNamespace(write=write)
    handler.json({'ok': True})
    assert len(writes) == disconnect_at and handler.close_connection is True


def test_http_session_validation_and_bad_json():
    work = Workbench()
    server = make_server(work)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}"
    try:
        with urlopen(url + "/api/state") as response:
            assert json.load(response)["token"] == work.token
        with pytest.raises(HTTPError) as denied:
            urlopen(Request(url + "/api/do", data=b'{"action":"pause"}', headers={"Content-Type": "application/json"}))
        assert denied.value.code == 403
        for payload in (b'[]', b'null', b'{"action":2}', b'not json'):
            request = Request(url + "/api/do", data=payload,
                headers={"Content-Type": "application/json", "X-Workbench-Token": work.token})
            with pytest.raises(HTTPError) as bad:
                urlopen(request)
            assert bad.value.code == 400
        with pytest.raises(HTTPError) as foreign:
            urlopen(Request(url + "/api/state", headers={"Host": "foreign.invalid"}))
        assert foreign.value.code == 403
    finally:
        work.close()
        server.shutdown()
        server.server_close()


def test_single_frame_cannot_mature_into_a_stable_target(monkeypatch):
    work = Workbench()
    work.running, work.source, work.epoch = True, "camera", 1
    work._ingest(target_frame(), 10)
    work.calibration, work.plane_confirmed = calibration(), True
    monkeypatch.setattr("object_grasp.app.time.monotonic", lambda: 10.7)
    assert work.snapshot()["stable_seconds"] == 0
    with pytest.raises(ValueError, match="未知"):
        work.action("run", {"scenario": "success"})


def test_stale_frame_cannot_be_calibrated(monkeypatch):
    work = Workbench()
    work.running, work.source, work.epoch = True, "camera", 1
    work._ingest(target_frame(), 10)
    monkeypatch.setattr("object_grasp.app.time.monotonic", lambda: 12)
    with pytest.raises(ValueError, match="画面"):
        work.action("calibrate", {"epoch": 1, "image_size": [800, 500]})


def test_checkpoint_errors_include_known_bias_without_certifying_accuracy():
    cal = calibration()
    original = cal.matrix.copy()
    cal.check_point([400, 250], [147, 81], (800, 500), 1)  # 3/4/5 triangle
    cal.check_point([300, 180], [100, 50], (800, 500), 1)  # exact
    report = cal.summary()
    assert report["independent_validation"] is True
    assert report["simulated"] is False
    assert report["validation"]["count"] == 2
    assert report["validation"]["max_error_mm"] == 5
    assert report["validation"]["rmse_mm"] == pytest.approx(3.536)
    assert report["validation"]["accuracy_accepted"] is False
    np.testing.assert_array_equal(cal.matrix, original)


@pytest.mark.parametrize("pixel,measured", [
    ([100, 80], [0, 0]),  # fitted corner cannot validate itself
    ([750, 200], [150, 85]),  # extrapolation
    ([400, 250], [float("nan"), 85]),
    ([400, 250], [True, 85]),
    ([400, 250], [-1, 85]),
    ([400, 250], [150]),
])
def test_invalid_independent_checks_are_rejected(pixel, measured):
    cal = calibration()
    with pytest.raises(ValueError):
        cal.check_point(pixel, measured, (800, 500), 1)
    assert cal.summary()["validation"]["count"] == 0


def test_duplicate_check_does_not_inflate_sample_count():
    cal = calibration()
    cal.check_point([400, 250], [150, 85], (800, 500), 1)
    with pytest.raises(ValueError, match="新位置"):
        cal.check_point([402, 251], [150, 85], (800, 500), 1)
    assert cal.summary()["validation"]["count"] == 1


def test_checkpoints_follow_mapping_revision_freshness_and_saved_record(monkeypatch, tmp_path):
    monkeypatch.setattr("object_grasp.app.ROOT", tmp_path)
    monkeypatch.setattr("object_grasp.app.time.monotonic", lambda: 10)
    work = Workbench()
    work.running, work.source, work.epoch = True, "camera", 1
    work._ingest(target_frame(), 10)
    identity = {"epoch": 1, "image_size": [800, 500]}
    work.action("calibrate", dict(identity, points=POINTS, width_mm=300, height_mm=170, plane_confirmed=True))
    request = dict(identity, revision=work.snapshot()["calibration"]["revision"], pixel=[400, 250], measured_mm=[147, 81])
    work.action("check_point", request)
    record = json.loads(open(work.action("save_record", {})["path"], encoding="utf-8").read())
    assert record["calibration"]["validation"]["points"][0]["error_mm"] == 5
    assert "token" not in record and "jpeg" not in record
    work.action("clear_checks", request)
    assert work.snapshot()["calibration"]["validation"]["count"] == 0
    work.action("check_point", request)
    work.action("calibrate", dict(identity, points=POINTS, width_mm=300, height_mm=170, plane_confirmed=True))
    assert work.snapshot()["calibration"]["validation"]["count"] == 0
    with pytest.raises(ValueError, match="标定已改变"):
        work.action("check_point", request)
    request["revision"] = work.calibration_revision
    monkeypatch.setattr("object_grasp.app.time.monotonic", lambda: 12)
    with pytest.raises(ValueError, match="新鲜画面"):
        work.action("check_point", request)
    assert work.snapshot()["frame_fresh"] is False
    assert work.snapshot()["frame_age_ms"] == 2000


def test_resolution_change_invalidates_plane_calibration():
    work = Workbench()
    work.running, work.source, work.epoch = True, "camera", 1
    work.calibration = calibration()
    work._ingest(np.zeros((250, 400, 3), dtype=np.uint8), time.monotonic())
    assert work.calibration is None
