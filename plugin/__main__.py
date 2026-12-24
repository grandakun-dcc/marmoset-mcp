"""Toolbag MCP plugin: runs inside Marmoset Toolbag and executes named actions for the
MCP server that runs outside (package ``toolbag_mcp``).

How it works
------------
* An HTTP server listens on 127.0.0.1:<port> (default 18770) in a background thread.
* Requests are queued; ``mset.callbacks.onPeriodicUpdate`` drains the queue on Toolbag's
  main thread. Frame ticks can take one allowlisted read from the head of the queue.
  Scene operations (new, load) run as the
  last thing of a tick and report in the next one: Toolbag 5.02 crashes otherwise.
* Toolbag runs these callbacks at full speed only while its window has focus; in the
  background a request waits seconds, minimized possibly for good. The MCP server brings
  Toolbag forward while a call waits, and hands the focus back once the action runs: the
  plugin names the running action in ``~/.toolbag-mcp/job.json`` (``id`` from the request,
  ``state`` running or done).
* Every request must carry ``X-Toolbag-MCP: 1``, ``X-Toolbag-MCP-Token: <token>`` and a
  ``Host`` of 127.0.0.1 or localhost. Browsers cannot send custom headers without a CORS
  preflight, and this server answers no preflight, so web pages cannot reach it.
* The token is generated per start and written, together with the port, to
  ``~/.toolbag-mcp/plugin.json`` (never under %LOCALAPPDATA%, which packaged apps see
  redirected). The file is removed when the plugin stops.
* Free Python (action ``python.exec``) only runs while the checkbox "Allow Python
  execution" in the plugin window is ticked. It is off at every start and not persisted.

Endpoints
---------
``GET /``          plugin status (no scene access, safe from any thread)
``GET /actions``   catalogue of actions with parameters and docstrings
``POST /call``     ``{"action": "scene.info", "params": {...}, "timeout": 60, "id": "..."}`` ->
                   ``{"ok": true, "result": ..., "log": "<stdout>", "ms": 12}`` or
                   ``{"ok": false, "error": {"type", "message", "traceback"}, ...}``

Start: Plugins -> Toolbag MCP, or ``toolbag.exe "<this file>"``. Stop: button in the window.
Never run it next to another plugin that sets ``onPeriodicUpdate``: both stop working.
"""

from __future__ import annotations

import contextlib
import importlib
import io
import json
import math
import os
import secrets
import sys
import threading
import time
import traceback
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import mset

PLUGIN_VERSION = "0.2.0"
DEFAULT_PORT = 18770
HEADER_MARK = "X-Toolbag-MCP"
HEADER_TOKEN = "X-Toolbag-MCP-Token"
STATE_DIR = os.path.join(os.path.expanduser("~"), ".toolbag-mcp")
STATE_FILE = os.path.join(STATE_DIR, "plugin.json")
CONFIG_FILE = os.path.join(STATE_DIR, "config.json")
JOB_FILE = os.path.join(STATE_DIR, "job.json")
MAX_BODY = 1 << 20  # 1 MiB of JSON is plenty for parameters
LOG_PREFIX = "[Toolbag MCP] "


def _plugin_dir():
    """Folder of this file: Toolbag reports the running plugin's path, ``__file__`` is the
    fallback when the plugin is started as a script argument."""
    path = None
    try:
        path = mset.getPluginPath()
    except Exception:
        pass
    if not path:
        path = globals().get("__file__")
    if path and os.path.isfile(path):
        return os.path.dirname(os.path.abspath(path))
    if path and os.path.isdir(path):
        return os.path.abspath(path)
    return os.getcwd()


_HERE = _plugin_dir()
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
import tbmcp_actions  # noqa: E402  (lives next to this file)

# A plugin restarted inside the same Toolbag session would otherwise keep the old module.
importlib.reload(tbmcp_actions)


def _read_port():
    """Port from TOOLBAG_MCP_PORT, else ~/.toolbag-mcp/config.json, else the default."""
    env = os.environ.get("TOOLBAG_MCP_PORT")
    if env and env.isdigit():
        return int(env)
    try:
        with open(CONFIG_FILE, encoding="utf-8") as handle:
            port = int(json.load(handle).get("port", DEFAULT_PORT))
            if 1024 <= port <= 65535:
                return port
    except (OSError, ValueError, AttributeError):
        pass
    return DEFAULT_PORT


# ---------------------------------------------------------------- state and job queue

class _Job(object):
    __slots__ = ("action", "params", "id", "done", "result", "started", "queued", "deadline")

    def __init__(self, action, params, job_id=None):
        self.action = action
        self.params = params
        self.id = job_id
        self.done = threading.Event()
        self.result = None
        self.queued = time.monotonic()
        self.started = None
        self.deadline = float("inf")


_jobs = deque()
_lock = threading.Lock()
_dispatch = threading.Lock()
_active = None
_recent = {}
_last = None
_server = None
_token = secrets.token_urlsafe(32)
_port = _read_port()
_calls = 0
_toolbag_version = mset.getToolbagVersion()  # read once on the main thread, served by GET /
_background_dispatch = _toolbag_version == 5007
STATE = tbmcp_actions.STATE
STATE.update({
    "plugin_version": PLUGIN_VERSION,
    "port": _port,
    "allow_python": False,
    "calls": 0,
    "started": time.strftime("%Y-%m-%dT%H:%M:%S"),
    "plugin_dir": _HERE,
})


def _run_job(job):
    """Runs one action on the main thread and wraps the outcome into the response payload."""
    out = io.StringIO()
    started = time.monotonic()
    payload = {"ok": True, "result": None}
    try:
        with contextlib.redirect_stdout(out):
            payload["result"] = tbmcp_actions.run(job.action, job.params)
    except tbmcp_actions.ActionError as exc:
        payload = {"ok": False, "error": {"type": "ActionError", "message": str(exc)}}
    except (Exception, SystemExit, KeyboardInterrupt) as exc:
        # Embedded scripts may exit or be interrupted without ending the host session.
        payload = {"ok": False, "error": {"type": type(exc).__name__, "message": str(exc),
                                          "traceback": traceback.format_exc()}}
    payload["log"] = out.getvalue()
    payload["ms"] = int((time.monotonic() - started) * 1000)
    return payload


def _mark(job, state):
    """Name the job in JOB_FILE: the client hands the focus back while an action runs. Only
    jobs that brought an id; a failed write costs the client nothing but the hand-back."""
    if not job.id:
        return
    try:
        _recent[job.id] = state
        if len(_recent) > 32:
            del _recent[next(iter(_recent))]
        tmp = JOB_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump({"id": job.id, "action": job.action, "state": state,
                       "pid": os.getpid(), "recent": _recent}, handle)
        os.replace(tmp, JOB_FILE)
    except OSError:
        pass


def _complete(job, payload):
    global _calls, _active, _last
    payload["queue_ms"] = round((job.started - job.queued) * 1000, 2)
    _last = {"action": job.action, "queue_ms": payload["queue_ms"], "run_ms": payload["ms"]}
    _mark(job, "done")
    _active = None
    job.result = payload
    job.done.set()
    if _background_dispatch:
        time.sleep(0.001)
    _calls += 1
    STATE["calls"] = _calls
    _lbl_calls.text = "Calls: %d" % _calls
    _lbl_last.text = "Last: %s (%d ms%s)" % (
        job.action, payload.get("ms", 0), "" if payload.get("ok") else ", failed")


_scene_job = None  # job whose scene operation ran in the previous tick
_quit_pending = False


def _frame():
    # Leave scene transitions, writes and quit entirely on periodic ticks.
    if _jobs and _active is None and not _quit_pending and _server is not None:
        _drain(frame=True)


def _drain(frame=False):
    # A scene operation can pump nested UI callbacks before it returns.
    if not _dispatch.acquire(blocking=False):
        return
    try:
        if _background_dispatch and not frame and _server is not None:
            # On Toolbag 5.00.7, yield the GIL so HTTP workers can accept
            # and decode incoming requests before draining the main-thread queue.
            time.sleep(0.002)
        _dispatch_tick(frame)
    finally:
        _dispatch.release()


def _dispatch_tick(frame):
    """Main-thread callback: execute every queued job.

    Scene operations (new, load) tear the scene down under the running callback, and
    Toolbag 5.02 crashes (access violation) when more Python runs in that same tick. So the
    Toolbag call is the last thing this tick does; the next tick reports the new scene.
    Quitting works the same way: answer first, quit in the next tick."""
    global _scene_job, _quit_pending, _active
    if _active is not None and (frame or _scene_job is None):
        return
    if _quit_pending:
        _quit_pending = False
        print(LOG_PREFIX + "quitting Toolbag on request")
        _stop_server()
        mset.quit()
        return
    if _scene_job is not None:
        job, _scene_job = _scene_job, None
        # The old scene's preview is irrelevant only after a successful transition.
        tbmcp_actions._SKEW_PREVIEW.clear()
        payload = _run_job(_Job("scene.info", {}))
        payload["ms"] = int((time.monotonic() - job.started) * 1000)
        _complete(job, payload)
    while True:
        with _lock:
            if not _jobs:
                return
            job = _jobs[0]
            if frame and job.action not in tbmcp_actions.FRAME_READS and job.action != "read.batch":
                return
            _jobs.popleft()
            if time.monotonic() >= job.deadline:
                job.result = _timeout(False)
                job.done.set()
                continue
            job.started = time.monotonic()
            _active = job
        if job.action == tbmcp_actions.QUIT_ACTION:
            _complete(job, {"ok": True, "result": {"quitting": True}, "log": "", "ms": 0})
            _quit_pending = True
            return
        if job.action in tbmcp_actions.SCENE_ACTIONS:
            try:
                operation = tbmcp_actions.prepare_scene_op(job.action, job.params)
            except (Exception, SystemExit, KeyboardInterrupt) as exc:
                _complete(job, {"ok": False, "log": "", "ms": 0,
                                "error": {"type": type(exc).__name__, "message": str(exc)}})
                continue
            _mark(job, "running")
            if time.monotonic() >= job.deadline:
                _complete(job, _timeout(False))
                continue
            _scene_job = job
            try:
                operation()
            except (Exception, SystemExit, KeyboardInterrupt) as exc:
                _scene_job = None
                _complete(job, {"ok": False, "log": "", "ms": 0,
                                "error": {"type": type(exc).__name__, "message": str(exc)}})
            return
        _mark(job, "running")
        _complete(job, _timeout(False) if time.monotonic() >= job.deadline else _run_job(job))
        if frame:
            return  # at most one queued request per frame


def _timeout(started):
    message = ("Action started and may still complete. Check its result before retrying."
               if started else "Deadline expired. Action was not executed.")
    return {"ok": False, "log": "", "ms": 0,
            "error": {"type": "Timeout", "message": message}}


def _fail_pending(message):
    while True:
        with _lock:
            if not _jobs:
                return
            job = _jobs.popleft()
            job.result = {"ok": False, "log": "", "ms": 0,
                          "error": {"type": "PluginStopped", "message": message}}
            job.done.set()


def _status():
    active = _active
    return {
        "ok": True,
        "server": "toolbag-mcp",
        "plugin_version": PLUGIN_VERSION,
        "toolbag_version": _toolbag_version,
        "port": _port,
        "pid": os.getpid(),
        "allow_python": bool(STATE.get("allow_python")),
        "calls": _calls,
        "queued": len(_jobs),
        "frame_reads": _frame_reads,
        "background_dispatch": _background_dispatch,
        "active": active.action if active else None,
        "last": _last,
        "started": STATE.get("started"),
        "python": sys.version.split()[0],
    }


# ---------------------------------------------------------------- HTTP

class _Handler(BaseHTTPRequestHandler):
    server_version = "ToolbagMCP/" + PLUGIN_VERSION
    sys_version = ""

    def _authorized(self):
        host = self.headers.get("Host", "")
        hostname = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
        token = self.headers.get(HEADER_TOKEN, "")
        return (self.headers.get(HEADER_MARK) == "1"
                and hostname in ("127.0.0.1", "localhost")
                and secrets.compare_digest(token, _token))

    def _send(self, code, data):
        body = json.dumps(data, default=repr).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _error(self, code, kind, message):
        self._send(code, {"ok": False, "error": {"type": kind, "message": message}})

    def do_OPTIONS(self):  # noqa: N802  (http.server naming)
        # No CORS preflight is ever answered: that is what keeps browsers out.
        self.send_response(403)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):  # noqa: N802
        if not self._authorized():
            return self._error(403, "Forbidden", "missing or wrong headers")
        if self.path == "/":
            return self._send(200, _status())
        if self.path == "/actions":
            return self._send(200, {"ok": True, "actions": tbmcp_actions.describe()})
        return self._error(404, "NotFound", self.path)

    def do_POST(self):  # noqa: N802
        if not self._authorized():
            return self._error(403, "Forbidden", "missing or wrong headers")
        if self.path != "/call":
            return self._error(404, "NotFound", self.path)
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > MAX_BODY:
                raise ValueError("body must be 1 byte to %d bytes, got %d" % (MAX_BODY, length))
            data = json.loads(self.rfile.read(length).decode("utf-8"))
            action = data["action"]
            params = data.get("params") or {}
            timeout = float(data.get("timeout", 60))
            if not math.isfinite(timeout) or not 0 < timeout <= threading.TIMEOUT_MAX:
                raise ValueError("invalid timeout")
            deadline = float(data.get("deadline_monotonic", time.monotonic() + timeout))
            if not math.isfinite(deadline):
                raise ValueError("invalid deadline")
            job_id = data.get("id")
            if not isinstance(action, str) or not isinstance(params, dict):
                raise ValueError("'action' must be a string and 'params' an object")
            if job_id is not None and not (isinstance(job_id, str) and 0 < len(job_id) <= 64):
                raise ValueError("'id' must be a string of 1 to 64 characters")
        except Exception as exc:  # noqa: BLE001
            return self._error(400, "BadRequest", str(exc))
        job = _Job(action, params, job_id)
        job.deadline = min(job.queued + timeout, deadline)
        with _lock:
            active = _active
            if _server is not self.server:
                error = (503, "PluginStopped", "the plugin is shutting down")
            elif job_id and (job_id in _recent or (active and active.id == job_id)
                             or any(pending.id == job_id for pending in _jobs)):
                error = (409, "DuplicateRequest", "Request already accepted. Check its outcome.")
            elif job.deadline <= time.monotonic():
                error = (200, "Timeout", "Deadline expired. Action was not executed.")
            else:
                error = None
                _jobs.append(job)
        if error:
            return self._error(*error)
        if job.done.wait(max(0, job.deadline - time.monotonic())):
            return self._send(200, job.result)
        with _lock:
            if not job.done.is_set() and job.started is None:
                _jobs.remove(job)
            result = job.result or _timeout(job.started is not None)
        return self._send(200, result)

    def log_message(self, fmt, *args):
        pass  # keep Toolbag's log clean


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    # http.server defaults this to True; on Windows that lets a second plugin instance bind
    # the same port silently, and requests then land in whichever instance. Fail loudly.
    allow_reuse_address = False
    # While Toolbag is busy (loading a large scene) the plugin's threads stand still and new
    # connections wait in the socket's queue; with the default of 5 the port then refuses
    # connections and looks dead.
    request_queue_size = 64

    def handle_error(self, request, client_address):
        # A client that gave up (timeout) closes its socket before the answer is written;
        # socketserver would print a full traceback into Toolbag's log for that.
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)):
            return
        print(LOG_PREFIX + "request from %s failed: %r" % (client_address, exc))


# ---------------------------------------------------------------- lifecycle

def _write_state():
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump({"token": _token, "port": _port, "pid": os.getpid(),
                       "plugin_version": PLUGIN_VERSION, "toolbag_version": _toolbag_version,
                       "background_dispatch": _background_dispatch,
                       "started": STATE.get("started")}, handle, indent=1)
        os.replace(tmp, STATE_FILE)
    except OSError as exc:
        print(LOG_PREFIX + "cannot write %s: %s" % (STATE_FILE, exc))


def _remove_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as handle:
            mine = json.load(handle).get("pid") == os.getpid()
    except (OSError, ValueError, AttributeError):
        mine = False
    if mine:
        for path in (STATE_FILE, JOB_FILE):
            try:
                os.remove(path)
            except OSError:
                pass


def _start_server(port):
    global _server, _port
    srv = _Server(("127.0.0.1", port), _Handler)
    srv.timeout = 0.5
    srv.stop_event = threading.Event()

    def _serve():
        # Recreate the selector per request and check the stop flag between requests.
        while not srv.stop_event.is_set():
            srv.handle_request()

    srv.worker = threading.Thread(target=_serve, daemon=True, name="toolbag-mcp-http")
    _server = srv
    _port = port
    srv.worker.start()
    STATE["port"] = port
    _write_state()
    _lbl_status.text = "Listening on 127.0.0.1:%d" % port
    print(LOG_PREFIX + "listening on 127.0.0.1:%d (plugin %s)" % (port, PLUGIN_VERSION))


def _stop_server(window_alive=True, *, restarting=False):
    global _server
    srv = _server
    _server = None
    _remove_state()
    _fail_pending("the plugin was stopped")
    if srv is not None:
        srv.stop_event.set()

        def _close():
            srv.worker.join(1.5)
            srv.server_close()

        if restarting:
            _close()  # release the listener before binding the same port
        else:
            threading.Thread(target=_close, daemon=True).start()
        if window_alive:
            _lbl_status.text = "Stopped"
        print(LOG_PREFIX + "stopped.")


def _on_restart():
    port = int(_port_field.value or 0)
    if not 1024 <= port <= 65535:
        _lbl_status.text = "Port must be between 1024 and 65535"
        return
    if _active is not None or _quit_pending:
        _lbl_status.text = "Busy. Retry after the current action completes."
        return
    _stop_server(restarting=True)
    try:
        _start_server(port)
    except OSError as exc:
        _lbl_status.text = "Cannot listen on port %d: %s" % (port, exc)
        print(LOG_PREFIX + "ERROR: %s" % exc)


def _on_allow_change():
    STATE["allow_python"] = bool(_chk_python.value)
    print(LOG_PREFIX + "Python execution %s" % ("ALLOWED" if _chk_python.value else "blocked"))


def _on_shutdown():
    # Also reached through the window's close button, when Toolbag is already tearing the
    # window down: touching a label then crashes Toolbag (access violation). Unhook the
    # callbacks first so no later tick reaches the dead window either.
    for name in ("onPeriodicUpdate", "onFrameUpdate", "onShutdownPlugin"):
        try:
            if name != "onFrameUpdate" or getattr(mset.callbacks, name, None) is _frame:
                setattr(mset.callbacks, name, None)
        except Exception:  # noqa: BLE001
            pass
    try:
        if _scene_job is None:
            tbmcp_actions.skew_preview_restore()
    except Exception:  # noqa: BLE001  (the scene may be gone already)
        pass
    _stop_server(window_alive=False)


def _on_stop_click():
    _stop_server()
    mset.shutdownPlugin()


# ---------------------------------------------------------------- window

_window = mset.UIWindow("Toolbag MCP")
_lbl_status = mset.UILabel("Starting...")
_window.addElement(_lbl_status)
_window.addReturn()

_window.addElement(mset.UILabel("Port"))
_port_field = mset.UITextFieldInt()
_port_field.value = _port
_window.addElement(_port_field)
_btn_restart = mset.UIButton("Restart server")
_btn_restart.onClick = _on_restart
_window.addElement(_btn_restart)
_window.addReturn()

_chk_python = mset.UICheckBox()
_chk_python.label = "Allow Python execution (this session only)"
_chk_python.value = False
_chk_python.onChange = _on_allow_change
_window.addElement(_chk_python)
_window.addReturn()

_lbl_calls = mset.UILabel("Calls: 0")
_window.addElement(_lbl_calls)
_window.addReturn()
_lbl_last = mset.UILabel("Last: -")
_window.addElement(_lbl_last)
_window.addReturn()

_btn_stop = mset.UIButton("Stop")
_btn_stop.onClick = _on_stop_click
_window.addElement(_btn_stop)

# ---------------------------------------------------------------- start

# Keep an existing frame handler intact. Periodic ticks can service all requests.
_frame_reads = False
if os.environ.get("TOOLBAG_MCP_FRAME_READS", "1") != "0":
    try:
        if getattr(mset.callbacks, "onFrameUpdate", None) is None:
            mset.callbacks.onFrameUpdate = _frame
            _frame_reads = True
    except (AttributeError, RuntimeError, TypeError):
        pass  # periodic dispatch remains available on older hosts
mset.callbacks.onPeriodicUpdate = _drain
mset.callbacks.onShutdownPlugin = _on_shutdown

try:
    _start_server(_port)
except OSError as exc:
    _lbl_status.text = "Cannot listen on port %d: %s" % (_port, exc)
    print(LOG_PREFIX + "ERROR: cannot listen on 127.0.0.1:%d: %s" % (_port, exc))
