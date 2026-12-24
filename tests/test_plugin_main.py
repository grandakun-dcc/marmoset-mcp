"""The plugin core (plugin/__main__.py) against the fake Toolbag: it starts its HTTP server
on a free port, writes its state file into a temporary home, answers only with the right
headers, runs actions on the (simulated) main thread, performs scene operations and quitting
two-phased, and cleans up on shutdown."""

from __future__ import annotations

import importlib.util
import json
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import fake_mset
import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[1] / "plugin"


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def plugin(monkeypatch, tmp_path, request):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TOOLBAG_MCP_FRAME_READS", getattr(request, "param", "1"))
    monkeypatch.setenv("TOOLBAG_MCP_PORT", str(_free_port()))
    fake = fake_mset.build()
    fake.newScene()
    monkeypatch.setitem(sys.modules, "mset", fake)
    monkeypatch.delitem(sys.modules, "tbmcp_actions", raising=False)
    spec = importlib.util.spec_from_file_location("tbmcp_plugin_under_test",
                                                  PLUGIN_DIR / "__main__.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.fake = fake
    module.home = home
    yield module
    module._stop_server()


def _request(plugin, method, path, body=None, headers=None, token=None):
    state = json.loads((plugin.home / ".toolbag-mcp" / "plugin.json").read_text())
    base = {"X-Toolbag-MCP": "1", "X-Toolbag-MCP-Token": token or state["token"],
            "Content-Type": "application/json"}
    base.update(headers or {})
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request("http://127.0.0.1:%d%s" % (state["port"], path), data=data,
                                     method=method, headers=base)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=10) as response:
            return response.status, json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def _call(plugin, action, params=None, ticks=3, timeout=5):
    """POST /call in a thread while the test thread plays Toolbag's periodic callback."""
    box = {}

    def _post():
        box["result"] = _request(plugin, "POST", "/call",
                                 {"action": action, "params": params or {}, "timeout": timeout})

    worker = threading.Thread(target=_post)
    worker.start()
    for _ in range(ticks):
        worker.join(0.2)
        plugin.fake.callbacks.onPeriodicUpdate()
    worker.join(timeout)
    return box["result"]


def test_state_file_status_and_catalogue(plugin):
    state_file = plugin.home / ".toolbag-mcp" / "plugin.json"
    state = json.loads(state_file.read_text())
    assert state["port"] == plugin._port and len(state["token"]) > 30
    assert plugin.fake.callbacks.onPeriodicUpdate is plugin._drain
    assert plugin.fake.callbacks.onFrameUpdate is plugin._frame
    status, payload = _request(plugin, "GET", "/")
    assert status == 200 and payload["server"] == "toolbag-mcp" and payload["calls"] == 0
    status, payload = _request(plugin, "GET", "/actions")
    assert status == 200 and "scene.info" in payload["actions"]


def test_server_uses_interruptible_request_loop(plugin):
    assert plugin._server.timeout == 0.5
    assert isinstance(plugin._server.stop_event, threading.Event)
    assert plugin._server.worker.is_alive()


def test_requests_without_the_right_headers_are_refused(plugin):
    assert _request(plugin, "GET", "/", token="wrong")[0] == 403
    assert _request(plugin, "GET", "/", headers={"X-Toolbag-MCP": "0"})[0] == 403
    assert _request(plugin, "GET", "/", headers={"Host": "evil.example:1"})[0] == 403
    assert _request(plugin, "GET", "/nothing")[0] == 404
    status, payload = _request(plugin, "POST", "/call", {"params": {}})
    assert status == 400 and payload["error"]["type"] == "BadRequest"


def test_actions_run_on_the_callback_and_errors_come_back(plugin):
    status, payload = _call(plugin, "scene.info")
    assert status == 200 and payload["ok"] is True and payload["result"]["objects"] == 4
    assert payload["log"] == "" and payload["ms"] >= 0
    status, payload = _call(plugin, "object.get", {"ref": "Nobody"})
    assert payload["ok"] is False and payload["error"]["type"] == "ActionError"
    status, payload = _call(plugin, "scene.explode")
    assert "Unknown action" in payload["error"]["message"]
    assert plugin._calls == 3 and plugin.STATE["calls"] == 3


def test_timeout_when_nobody_drains(plugin):
    status, payload = _request(plugin, "POST", "/call",
                               {"action": "scene.info", "params": {}, "timeout": 0.3})
    assert status == 200 and payload["ok"] is False and payload["error"]["type"] == "Timeout"
    assert "not executed" in payload["error"]["message"]
    plugin._drain()
    assert not plugin._jobs and plugin._calls == 0


def test_scene_operations_take_two_ticks(plugin, tmp_path):
    box = {}

    def _post():
        box["result"] = _request(plugin, "POST", "/call",
                                 {"action": "scene.new", "params": {}, "timeout": 5})

    worker = threading.Thread(target=_post)
    worker.start()
    worker.join(0.3)
    plugin._frame()
    assert plugin._scene_job is None
    plugin._drain()               # tick 1: only mset.newScene() runs
    assert worker.is_alive() and plugin._scene_job is not None
    plugin._frame()
    assert plugin._scene_job is not None
    plugin._drain()               # tick 2: scene.info is reported
    worker.join(5)
    status, payload = box["result"]
    assert payload["ok"] is True and payload["result"]["objects"] == 4
    status, payload = _call(plugin, "scene.load", {"path": str(tmp_path / "missing.tbscene")})
    assert payload["ok"] is False and "File not found" in payload["error"]["message"]


def test_job_file_names_the_running_action(plugin):
    job_file = plugin.home / ".toolbag-mcp" / "job.json"
    box = {}

    def _post():
        box["result"] = _request(plugin, "POST", "/call", {"action": "scene.new", "params": {},
                                                           "timeout": 5, "id": "abc123"})

    worker = threading.Thread(target=_post)
    worker.start()
    worker.join(0.3)
    plugin._drain()               # tick 1: the scene operation runs
    job = json.loads(job_file.read_text())
    assert job["id"] == "abc123" and job["state"] == "running" and job["action"] == "scene.new"
    plugin._drain()
    worker.join(5)
    assert box["result"][1]["ok"] is True
    assert json.loads(job_file.read_text())["state"] == "done"
    _call(plugin, "scene.info")   # no id: the file keeps naming the last job that had one
    assert json.loads(job_file.read_text())["id"] == "abc123"
    status, payload = _request(plugin, "POST", "/call",
                               {"action": "scene.info", "params": {}, "id": 5})
    assert status == 400 and "'id'" in payload["error"]["message"]
    assert plugin._Server.request_queue_size >= 32
    plugin._stop_server()
    assert not job_file.exists()


def test_python_switch_and_quit(plugin):
    status, payload = _call(plugin, "python.exec", {"code": "result = 1"})
    assert payload["ok"] is False and "disabled" in payload["error"]["message"]
    plugin._chk_python.value = True
    plugin._on_allow_change()
    status, payload = _call(plugin, "python.exec", {"code": "print('hi'); result = 2 + 2"})
    assert payload["ok"] is True and payload["result"] == {"result": 4} and payload["log"] == "hi\n"
    status, payload = _call(plugin, "toolbag.quit", ticks=1)
    assert payload["ok"] is True and payload["result"] == {"quitting": True}
    assert plugin.fake._state["quit"] is None
    plugin._frame()
    assert plugin.fake._state["quit"] is None
    plugin._drain()               # the next tick quits
    assert plugin.fake._state["quit"] == 0
    assert not (plugin.home / ".toolbag-mcp" / "plugin.json").exists()


def test_http_batch_and_health_without_focus(plugin, monkeypatch):
    from toolbag_mcp import client, focus

    monkeypatch.setattr(client, "STATE_DIR", str(plugin.home / ".toolbag-mcp"))
    monkeypatch.setattr(client, "STATE_FILE", str(plugin.home / ".toolbag-mcp/plugin.json"))
    monkeypatch.setattr(focus, "hold_front", lambda *a: pytest.fail("unexpected focus"))
    api = client.ToolbagClient(plugin._port, plugin._token, use_focus=True)
    assert api.health()["queued"] == 0
    api.use_focus = False
    params = {"requests": [{"action": "scene.info"}, {"action": "status"}]}
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(api.call, "read.batch", params, 5)
        _wait_pending(plugin, 1)
        second = pool.submit(api.call, "status", {}, 5)
        _wait_pending(plugin, 2)
        assert api.health()["queued"] == 2
        plugin.fake.callbacks.onFrameUpdate()
        data = first.result()
        assert len(data["result"]["results"]) == 2
        assert data["roundtrip_ms"] >= data["queue_ms"] >= 0
        assert api.health()["last"]["action"] == "read.batch"
        assert len(plugin._jobs) == 1 and not second.done()
        plugin._drain()
        assert second.result()["result"]["objects"] == 4
        assert plugin._calls == 2
    monkeypatch.setattr(client, "JOB_FILE", plugin.JOB_FILE)
    recent = json.loads(Path(plugin.JOB_FILE).read_text())["recent"]
    assert len(recent) == 2 and all(client.job_state(k) == "done" for k in recent)


def _wait_pending(plugin, count):
    deadline = time.monotonic() + 3
    while len(plugin._jobs) < count and time.monotonic() < deadline:
        time.sleep(0.005)
    assert len(plugin._jobs) == count


def test_frame_never_overtakes_writes_or_reenters(plugin, monkeypatch):
    first = plugin._Job("selection.clear", {})
    second = plugin._Job("status", {})
    plugin._jobs.extend([first, second])
    plugin._frame()
    assert len(plugin._jobs) == 2
    seen = []

    def nested(action, params):
        seen.append(action)
        plugin._frame()
        plugin._drain()
        assert not second.done.is_set()

    monkeypatch.setattr(plugin.tbmcp_actions, "run", nested)
    plugin._drain()
    assert seen == ["selection.clear", "status"]
    assert first.result["ok"] and second.result["ok"]


def test_expired_write_skipped_and_running_timeout_distinguished(plugin):
    expired = plugin._Job("scene.new", {})
    expired.deadline = time.monotonic() - 1
    plugin._jobs.append(expired)
    plugin._drain()
    assert expired.done.is_set() and plugin._scene_job is None
    with ThreadPoolExecutor(1) as pool:
        reply = pool.submit(_request, plugin, "POST", "/call",
                            {"action": "scene.new", "timeout": 0.5})
        _wait_pending(plugin, 1)
        plugin._drain()
        assert "may still complete" in reply.result()[1]["error"]["message"]
        plugin._frame()
        assert plugin._calls == 0
        plugin._drain()
        assert plugin._calls == 1


def test_shutdown_preserves_foreign_frame_handler(plugin):
    def foreign():
        pass

    plugin.fake.callbacks.onFrameUpdate = foreign
    plugin._on_shutdown()
    assert plugin.fake.callbacks.onFrameUpdate is foreign


@pytest.mark.parametrize("plugin", ["0"], indirect=True)
def test_periodic_only_fallback(plugin):
    assert plugin.fake.callbacks.onFrameUpdate is None
    assert _request(plugin, "GET", "/")[1]["frame_reads"] is False
    assert _call(plugin, "status")[1]["result"]["objects"] == 4


def test_scene_failure_releases_queue(plugin, monkeypatch):
    def fail():
        raise RuntimeError("load failed")

    monkeypatch.setattr(plugin.fake, "newScene", fail)
    job = plugin._Job("scene.new", {})
    read = plugin._Job("status", {})
    plugin._jobs.extend([job, read])
    plugin._drain()
    assert job.result["error"]["message"] == "load failed"
    plugin._frame()
    assert read.result["ok"] and plugin._scene_job is None


def test_scene_nested_periodic_cannot_publish_early(plugin, monkeypatch):
    scene = plugin._Job("scene.new", {})
    following = plugin._Job("status", {})
    during = []

    def new_scene():
        plugin.fake.callbacks.onPeriodicUpdate()
        plugin.fake.callbacks.onFrameUpdate()
        during.append((scene.done.is_set(), following.done.is_set()))

    monkeypatch.setattr(plugin.fake, "newScene", new_scene)
    plugin._jobs.extend((scene, following))
    plugin._drain()
    assert during == [(False, False)]
    plugin._drain()
    assert scene.result["ok"] and following.result["ok"] and plugin._calls == 2


def test_prepare_exception_unblocks_next_job(plugin, monkeypatch):
    def fail(*args):
        raise OSError("prepare error")

    monkeypatch.setattr(plugin.tbmcp_actions, "prepare_scene_op", fail)
    job = plugin._Job("scene.load", {})
    read = plugin._Job("status", {})
    plugin._jobs.extend((job, read))
    plugin._drain()
    plugin._frame()
    assert job.result["error"]["type"] == "OSError"
    assert read.result["ok"] and plugin._active is None


def test_client_deadline_includes_transport(plugin, monkeypatch):
    from toolbag_mcp import client

    monkeypatch.setattr(client, "STATE_FILE", plugin.STATE_FILE)
    api = client.ToolbagClient(plugin._port, plugin._token, use_focus=False)
    original = api._request

    def delayed(*args, **kwargs):
        time.sleep(0.12)
        return original(*args, **kwargs)

    monkeypatch.setattr(api, "_request", delayed)
    with ThreadPoolExecutor(1) as pool:
        reply = pool.submit(api.call, "selection.clear", {}, 0.08)
        while not reply.done():
            plugin._drain()
            time.sleep(0.005)
        with pytest.raises(client.PluginError, match="not executed"):
            reply.result()
    assert plugin._calls == 0 and not plugin._jobs


def test_duplicate_request_queued_and_completed(plugin):
    body = {"id": "same", "action": "selection.clear", "timeout": 1}
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(_request, plugin, "POST", "/call", body)
        _wait_pending(plugin, 1)
        assert _request(plugin, "POST", "/call", body)[1]["error"]["type"] == "DuplicateRequest"
        plugin._drain()
        assert first.result()[1]["ok"]
    assert _request(plugin, "POST", "/call", body)[1]["error"]["type"] == "DuplicateRequest"
    body["deadline_monotonic"] = time.monotonic() - 1
    assert _request(plugin, "POST", "/call", body)[0] == 409
    assert plugin._calls == 1


def test_same_port_restart(plugin):
    port = plugin._port
    for _ in range(2):
        old = plugin._server
        plugin._on_restart()
        assert plugin._server is not None and not old.worker.is_alive()
        assert _request(plugin, "GET", "/")[1]["port"] == port


@pytest.mark.parametrize("kind", ["SystemExit", "KeyboardInterrupt"])
def test_interrupted_script_cannot_strand_queue(plugin, kind):
    plugin.STATE["allow_python"] = True
    script = plugin._Job("python.exec", {"code": "raise " + kind})
    read = plugin._Job("status", {})
    plugin._jobs.extend((script, read))
    plugin._drain()
    assert script.result["error"]["type"] == kind
    assert read.result["ok"] and plugin._active is None


def test_restart_fails_pending_and_serves_new_calls(plugin):
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(_request, plugin, "POST", "/call",
                              {"action": "selection.clear", "timeout": 3})
        _wait_pending(plugin, 1)
        plugin._on_restart()
        assert pending.result()[1]["error"]["type"] == "PluginStopped"
        assert _request(plugin, "GET", "/")[1]["queued"] == 0
        assert plugin._calls == 0


def test_deadline_expiring_during_prepare(plugin, monkeypatch):
    job = plugin._Job("scene.new", {})
    executed = []

    def prepare(*args):
        job.deadline = time.monotonic() - 1
        return lambda: executed.append(True)

    monkeypatch.setattr(plugin.tbmcp_actions, "prepare_scene_op", prepare)
    plugin._jobs.append(job)
    plugin._drain()
    assert not executed and job.result["error"]["type"] == "Timeout"
    assert plugin._active is None and plugin._scene_job is None


def test_duplicate_while_running_and_busy_restart(plugin):
    body = {"action": "scene.new", "id": "one", "timeout": 3}
    server = plugin._server
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(_request, plugin, "POST", "/call", body)
        _wait_pending(plugin, 1)
        plugin._drain()
        plugin._on_restart()
        assert plugin._server is server
        assert _request(plugin, "POST", "/call", body)[0] == 409
        plugin._drain()
        assert first.result()[1]["ok"] and plugin._calls == 1


def test_scene_preview_retained_until_success(plugin, tmp_path, monkeypatch):
    preview = plugin.tbmcp_actions._SKEW_PREVIEW
    preview["Body"] = ("base", "blue")
    missing = plugin._Job("scene.load", {"path": str(tmp_path / "missing.tbscene")})
    plugin._jobs.append(missing)
    plugin._drain()
    assert not missing.result["ok"] and "Body" in preview

    def fail():
        raise RuntimeError("failed")

    with monkeypatch.context() as patch:
        patch.setattr(plugin.fake, "newScene", fail)
        plugin._jobs.append(plugin._Job("scene.new", {}))
        plugin._drain()
        assert "Body" in preview

    plugin._jobs.append(plugin._Job("scene.new", {}))
    plugin._drain()
    plugin._drain()
    assert not preview


def test_legacy_background_dispatch_yields_to_http(plugin, monkeypatch):
    pauses = []
    monkeypatch.setattr(plugin, "_background_dispatch", True)
    monkeypatch.setattr(plugin.time, "sleep", pauses.append)
    plugin._jobs.append(plugin._Job("status", {}))
    plugin._drain()
    assert pauses == [0.002, 0.001]
    assert plugin._status()["background_dispatch"]
    plugin._write_state()
    assert json.loads(Path(plugin.STATE_FILE).read_text())["background_dispatch"]
