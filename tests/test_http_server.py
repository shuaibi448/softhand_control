"""HTTP 服务层防护回归：Host 校验、seq 容错、请求体上限与急停快速路径。

这些门禁防的是两类事故——"浏览器之外的东西驱动实机"和"急停排在慢操作后面"。
只能用真实 socket 断言，mock 假装不了时序行为。
"""
import http.client
import json
import threading
import time

import pytest

from gesture_hand.ui import Backend, make_server


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("GESTURE_UI_STATE", str(tmp_path / "ui_state.json"))
    backend = Backend()
    httpd = make_server(backend)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield backend, httpd.server_address[1]
    backend.close()
    httpd.shutdown()
    httpd.server_close()


def request(port, method, path, host=None, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
    headers = dict(headers or {})
    if host is not None:
        headers["Host"] = host
    conn.request(method, path, body=body, headers=headers)
    response = conn.getresponse()
    payload = response.read()
    conn.close()
    return response.status, payload


def json_post(port, action, **extra):
    body = json.dumps({"action": action, **extra}).encode()
    return request(port, "POST", "/api/do", body=body,
                   headers={"Content-Type": "application/json"})


def test_normal_host_reads_state(server):
    _, port = server
    status, body = request(port, "GET", "/api/state?seq=0")
    assert status == 200
    assert "controller" in json.loads(body)


def test_foreign_host_rejected_on_get_and_post(server):
    _, port = server
    assert request(port, "GET", "/api/state?seq=0", host="evil.example:9999")[0] == 403
    status, _ = request(port, "POST", "/api/do", host="evil.example:9999", body=b"{}",
                        headers={"Content-Type": "application/json"})
    assert status == 403


def test_invalid_state_seq_falls_back_instead_of_erroring(server):
    _, port = server
    status, body = request(port, "GET", "/api/state?seq=garbage")
    assert status == 200
    assert "controller" in json.loads(body)


def test_oversized_body_rejected_without_reading(server):
    _, port = server
    # 虚报 Content-Length：服务必须在读 body 之前就拒绝，而不是先吞下 20MB。
    status, _ = request(port, "POST", "/api/do", body=b"{}",
                        headers={"Content-Type": "application/json",
                                 "Content-Length": str(20 * 1024 * 1024)})
    assert status == 413


def test_emergency_stop_skips_action_lock(server):
    backend, port = server
    locked_result = {}

    def slow_normal_action():
        start = time.monotonic()
        json_post(port, "refresh_ports")
        locked_result["elapsed"] = time.monotonic() - start

    backend.action_lock.acquire()
    try:
        worker = threading.Thread(target=slow_normal_action, daemon=True)
        worker.start()
        time.sleep(0.3)
        start = time.monotonic()
        status, body = json_post(port, "emergency_stop")
        estop_elapsed = time.monotonic() - start
        assert status == 200
        assert json.loads(body)["ok"] is True
        assert estop_elapsed < 1.0, "锁被占用时急停必须即时返回"
        assert "elapsed" not in locked_result, "对照：普通动作此刻仍应被锁阻塞"
    finally:
        backend.action_lock.release()
    worker.join(5)
    assert locked_result["elapsed"] >= 0.2, "释放锁之后普通动作才完成"
