"""Standalone child entrypoint. Only the standard library is required by this runtime."""
from __future__ import annotations

import concurrent.futures
import contextlib
import http.client
import json
import os
import runpy
import sys
import threading
import time
from pathlib import Path


class Context:
    """Callbacks run serially on the worker thread. Timers pause while the page is hidden."""

    def __init__(self, heartbeat=None):
        self.page = None
        self._visible = False
        self.options = {}
        self.cycle_options = None
        self._heartbeat = heartbeat
        self._executor = None
        self._next_heartbeat = 0.
        self._actions = {}
        self._timers = []
        self._cleanup = contextlib.ExitStack()
        self._data = {}

    @property
    def visible(self):
        return self._visible

    def publish(self, data, *, capability=None):
        if capability is None:
            self._data["data"] = data
        else:
            self._data.setdefault("outputs", {})[capability] = data

    def every(self, seconds, callback):
        if not callable(callback) or not 0.25 <= seconds <= 86400:
            raise ValueError("invalid timer")
        self._timers.append([0., seconds, callback])

    def on_action(self, name, callback):
        self._actions[name] = callback

    def on_stop(self, callback):
        self._cleanup.callback(callback)

    def run_io(self, fn, /, *args, **kwargs):
        """Wait for bounded I/O without losing the lease or replaying pending actions."""
        if self._heartbeat is None:
            return fn(*args, **kwargs)
        if self._executor is None:
            self._executor = self._cleanup.enter_context(concurrent.futures.ThreadPoolExecutor(max_workers=1))
        future = self._executor.submit(fn, *args, **kwargs)
        deadline = time.monotonic() + 45
        while True:
            wait = max(0., self._next_heartbeat - time.monotonic())
            if wait and concurrent.futures.wait([future], timeout=wait).done:
                break
            if time.monotonic() >= deadline:
                raise RuntimeError("plugin I/O timed out")
            self._heartbeat()
            self._next_heartbeat = time.monotonic() + 2
        return future.result()

    def _tick(self, state):
        self._next_heartbeat = time.monotonic() + 2
        changed = self.visible != state["visible"] or (self.page, self.options) != (state["page"], state["options"])
        changed |= self.cycle_options != state.get("cycle_options")
        self.cycle_options = state.get("cycle_options")
        self._visible = state["visible"]
        self.page, self.options = state["page"], state["options"]
        for event in state["actions"]:
            handler = self._actions.get(event["action"])
            if handler:
                handler(event)
        if self.visible:
            now = time.monotonic()
            for timer in self._timers:
                if changed or now >= timer[0]:
                    timer[0] = now + timer[1]
                    timer[2]()


def _sync(config, payload):
    conn = http.client.HTTPConnection("127.0.0.1", config["port"], timeout=2)
    try:
        conn.request("POST", "/api/companion/v1/sync", json.dumps(payload, allow_nan=False).encode(),
                     {"X-Neos75-Companion": config["token"], "Content-Type": "application/json"})
        reply = conn.getresponse()
        if reply.status in (429, 502, 503, 504):
            raise ConnectionError("sync temporarily busy")
        if reply.status != 200:
            raise RuntimeError("sync rejected")
        return json.loads(reply.read())
    finally:
        conn.close()


def _exchange(config, payload, stop):
    # Replay the same snapshot and acknowledgement, never the page callback.
    # The 3 x 2 s network budget plus backoff fits within the 10 s lease.
    for delay in (.25, .5, None):
        try:
            return _sync(config, payload)
        except (OSError, http.client.IncompleteRead):
            if delay is None:
                raise
            if stop.wait(delay):
                return None


def _watch(fd, stop):
    # Even if the parent crashes or the plugin blocks, the supervisor pipe reaches EOF.
    with contextlib.suppress(OSError):
        os.read(fd, 1)
    stop.set()
    time.sleep(2)
    os._exit(0)


def main():
    pipe = sys.stdin.buffer
    config = json.loads(pipe.readline())
    stop = threading.Event()
    threading.Thread(target=_watch, args=(pipe.fileno(), stop), daemon=True).start()
    sys.path.append(str(Path.cwd()))
    ctx = Context(lambda: _exchange(config, {}, stop))
    folder = Path.cwd()
    stage = 10
    try:
        with ctx._cleanup:
            apply = runpy.run_path(config["entry"])["apply"]
            stage = 11
            apply(ctx)
            ack = 0
            epoch = ""
            while not stop.is_set():
                stage = 13
                state = _exchange(config, {"epoch": epoch, "ack": ack, **ctx._data}, stop)
                ctx._data = {}
                if state is None or stop.is_set():
                    break
                stage = 12
                ctx._tick(state)
                epoch = state["epoch"]
                if state["actions"]:
                    ack = state["actions"][-1]["seq"]
                stop.wait(.25 if ctx.visible else 1)
        return 0
    except Exception as exc:
        # Report source location only. Exception messages and stack locals can hold private data.
        info = {"exception": type(exc).__name__}
        tb = exc.__traceback__
        while tb:
            source = Path(tb.tb_frame.f_code.co_filename)
            if source.parent == folder or (not source.is_absolute() and source.name == config["entry"]):
                info.update(file=source.name, line=tb.tb_lineno)
            tb = tb.tb_next
        with contextlib.suppress(OSError):
            (folder / (".error-" + config["entry"])).write_text(json.dumps(info), encoding="utf-8")
        return stage


if __name__ == "__main__":
    sys.exit(main())
