"""neos75d: the HTTP API, the engine with the fake screen, the catalog and the neos75ctl CLI.

Everything runs against the protocol-level fake device and a temporary NEOS75_HOME, so the real
selection file and the real keyboard are never touched. Tests marked `browser` start headless Chrome.
"""
from __future__ import annotations

import contextlib
import json
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from neos75screen.live import cdp, library
from neos75screen.live import runner as runner_module
from neos75screen.service import catalog
from neos75screen.service import check as check_module
from neos75screen.service import cli as ctl
from neos75screen.service import engine as engine_module
from neos75screen.service.client import ApiFailure, Client, ServiceUnavailable
from neos75screen.service.engine import Engine
from neos75screen.service.paths import Settings
from neos75screen.service.server import Service

try:
    cdp.find_browser()
    HAS_BROWSER = True
except cdp.CDPError:
    HAS_BROWSER = False
def browser(fn):  # noqa: ANN001, ANN201
    return pytest.mark.browser(pytest.mark.skipif(not HAS_BROWSER, reason="needs Chrome or Edge")(fn))

_SHARED_BROWSER_ARGS = (
    "--allow-file-access-from-files",
    "--autoplay-policy=no-user-gesture-required",
    "--process-per-site",
)


class _SharedBrowserPool:
    """Reuses one headless Chrome process across test_service.py while isolating each borrower's tabs."""

    def __init__(self, real_launch) -> None:  # noqa: ANN001
        self._real_launch = real_launch
        self._lock = threading.Lock()
        self._browser: cdp.Browser | None = None

    def get(self) -> cdp.Browser:
        with self._lock:
            if self._browser is None or self._browser._closed:
                self._browser = self._real_launch(_SHARED_BROWSER_ARGS)
            return self._browser

    def shutdown(self) -> None:
        with self._lock:
            real, self._browser = self._browser, None
        if real is not None:
            with contextlib.suppress(Exception):
                real.close()


class _BorrowedBrowser:
    def __init__(self, pool: _SharedBrowserPool) -> None:
        self._pool = pool
        self._lock = threading.Lock()
        self._pages: set[cdp.Page] = set()

    def new_page(self, *args, **kwargs):  # noqa: ANN002, ANN003, ANN201
        page = self._pool.get().new_page(*args, **kwargs)
        orig_close = page.close

        def tracked_close() -> None:
            with self._lock:
                self._pages.discard(page)
            orig_close()

        page.close = tracked_close  # type: ignore[method-assign]
        with self._lock:
            self._pages.add(page)
        return page

    def close(self) -> None:
        with self._lock:
            pages = list(self._pages)
            self._pages.clear()
        for page in pages:
            with contextlib.suppress(Exception):
                page.close()


@pytest.fixture(scope="module", autouse=True)
def _shared_chrome() -> Iterator[None]:
    if not HAS_BROWSER:
        yield
        return
    real_launch = cdp.launch
    pool = _SharedBrowserPool(real_launch)
    mp = pytest.MonkeyPatch()

    def borrowed_launch(args=(), executable=None, timeout=30):  # noqa: ANN001, ANN202
        if executable is not None:
            return real_launch(args, executable=executable, timeout=timeout)
        pool.get()
        return _BorrowedBrowser(pool)

    mp.setattr(cdp, "launch", borrowed_launch)
    try:
        yield
    finally:
        mp.undo()
        pool.shutdown()


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("NEOS75_HOME", str(tmp_path))
    return tmp_path


@pytest.fixture
def service(home: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Service, Client]]:
    monkeypatch.setattr(engine_module, "RETRY_S", 0.05)
    monkeypatch.setattr(engine_module, "TICK_S", 0.05)
    monkeypatch.setattr(runner_module, "CONFIG_CHECK_S", 0.05)
    engine = Engine(Settings(run_on_start=False), fake=True, config=home / "pages.json",
                    settings_path=home / "settings.json", log_stdout=False)
    svc = Service(engine, port=0, discovery=home / "service.json", poll_interval=0.01)
    thread = svc.start_background()
    for _ in range(200):
        if (home / "service.json").exists():
            break
        time.sleep(0.005)
    client = Client.discover(home / "service.json", timeout=10)
    yield svc, client
    svc.shutdown()
    thread.join(10)


def wait_for(predicate, timeout: float = 30.0, step: float = 0.02):  # noqa: ANN001, ANN201
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = predicate()
        if value:
            return value
        time.sleep(step)
    raise AssertionError("timed out")


# --- catalog ---------------------------------------------------------------------------------------------

def test_entry_split_and_join_roundtrip() -> None:
    name, options = catalog.split("neos_photo?src=D:/pictures/a b.jpg&full=1")
    assert name == "neos_photo" and options == {"src": "D:/pictures/a b.jpg", "full": "1"}
    entry = catalog.join(name, {**options, "fit": ""})          # empty values are left out
    assert catalog.split(entry) == (name, options)
    assert "D:/pictures/a%20b.jpg" in entry                       # paths stay readable, spaces as %20
    from neos75screen.live.library import Widget
    assert Widget(Path("x.html").resolve(), entry.partition("?")[2]).url.endswith("src=D:/pictures/a%20b.jpg&full=1")
    assert catalog.join("neos_clock", {}) == "neos_clock"


def test_widgets_have_titles_groups_and_options() -> None:
    ordered = catalog.widgets()
    items = {w["name"]: w for w in ordered}
    assert items["neos_clock"]["title"] == "时钟" and items["neos_clock"]["group"] == "neos"
    assert items["neos_clock"]["category"] == "clock" and items["neos_clock"]["category_label"] == "时钟天气"
    assert items["hifi_clock"]["group"] == "classic" and items["hifi_clock"]["category"] == "clock"
    assert items["hifi_player"]["category"] == "music" and items["hifi_system"]["category"] == "system"
    # Every built-in page (neos + classic) belongs to an explicit functional category (not custom).
    builtin_cats = set(catalog.CATEGORY_LABELS) - {"custom"}
    for w in ordered:
        if w["group"] in ("neos", "classic"):
            assert w["category"] in builtin_cats, f"{w['name']} missing built-in category"
            assert w["category_label"] == catalog.CATEGORY_LABELS[w["category"]]
    # Within each functional category, Néos pages always precede classic pages.
    for cat in ("music", "clock", "system"):
        groups = [w["group"] for w in ordered if w["category"] == cat and w["group"] in ("neos", "classic")]
        assert "neos" in groups and "classic" in groups
        assert groups.index("classic") > max(i for i, g in enumerate(groups) if g == "neos")
    keys = [o["key"] for o in items["neos_photo"]["options"]]
    assert keys == ["src", "full", "fit", "pill"]
    assert items["neos_photo"]["status_bar"] is False and items["neos_hifi_player"]["fps"] == 20.0
    for name in ("neos_cassette", "retro_player"):
        assert items[name]["fps"] == 12 and items[name]["adaptive"]
    tape_options = items["neos_cassette"]["options"]
    assert [o["key"] for o in tape_options] == ["cover", "tint"]
    for opt in tape_options:
        assert opt["type"] == "bool" and opt["on"] == "1" and opt["off"] == "0" and opt["default"] is True


def test_page_meta_tags_describe_a_page(tmp_path: Path) -> None:
    page = tmp_path / "weather.html"
    page.write_text('<!doctype html><html><head><meta name="neos75:title" content="天气">'
                    '<meta name="neos75:description" content="今天的天气">'
                    '<meta name="neos75:category" content="Clock">'
                    """<meta name="neos75:options" content='[{"key": "city", "type": "text"}, {"bad": 1}]'>"""
                    '</head><body data-fps="5" data-status="off"></body></html>', encoding="utf-8")
    info = catalog.describe("weather", page, [tmp_path])
    assert info["title"] == "天气" and info["description"] == "今天的天气" and info["group"] == "extra"
    assert info["category"] == "clock" and info["category_label"] == "时钟天气"
    assert info["options"] == [{"key": "city", "type": "text"}] and info["fps"] == 5.0 and not info["status_bar"]
    assert "weather" in [w["name"] for w in catalog.widgets([tmp_path])]
    fallback = tmp_path / "unknown_cat.html"
    fallback.write_text('<!doctype html><html><head><meta name="neos75:category" content="bogus"></head><body></body></html>',
                        encoding="utf-8")
    fb_info = catalog.describe("unknown_cat", fallback, [tmp_path])
    assert fb_info["category"] == "custom" and fb_info["category_label"] == "我的页面"


@pytest.mark.parametrize(("attrs", "fps", "limit", "adaptive"), [
    ("", 12, None, True),
    ('data-fps="12" data-max-fps="30"', 12, 30, True),
    ("data-max-fps='24' data-fps='12.5'", 12.5, 24, True),
    ("data-fps=12 data-max-fps=60", 12, 60, True),
    ("data-fps=16", 16, None, True),
    ("data-max-fps=30", 12, 30, True),
    ("data-fps=0 data-max-fps=30", 12, 30, True),
    ("data-fps=12 data-max-fps=12", 12, None, False),
    ("data-fps=12 data-max-fps=8", 8, None, False),
    ("data-fps=12 data-max-fps=auto", 12, None, True),
    ("data-fps=30 data-max-fps=120", 30, None, True),
])
def test_catalog_adaptive_fps(tmp_path: Path, attrs: str, fps: float, limit: float | None, adaptive: bool) -> None:
    page = tmp_path / "speed.html"
    page.write_text(f"<body {attrs}></body>", encoding="utf-8")
    info = catalog.describe("speed", page)
    assert info["fps"] == fps and info["adaptive"] is adaptive
    if limit is None:
        assert "max_fps" not in info
    else:
        assert info["max_fps"] == limit


def test_selection_labels_follow_the_stock_pages() -> None:
    pages = catalog.selection(["neos_clock", "neos_photo?full=1", "nope"])
    assert [p["label"] for p in pages] == ["Page 7", "Page 8", "Page 9"]
    assert pages[1]["options"] == {"full": "1"} and pages[1]["title"] == "图片"
    assert pages[2]["known"] is False


def test_settings_validate_and_persist(home: Path) -> None:
    settings = Settings.load()
    assert settings.run_on_start is True and settings.quality == 88
    with pytest.raises(ValueError):
        Settings().update({"quality": 5})
    with pytest.raises(ValueError):
        Settings().update({"run_on_start": "yes"})
    settings.update({"interval": 2, "unknown": 1}).save()
    assert Settings.load().interval == 2.0
    (home / "settings.json").write_text("{broken", encoding="utf-8")
    assert Settings.load().interval == 1.0                      # a broken file falls back to defaults


# --- HTTP API --------------------------------------------------------------------------------------------

def _raw(port: int, path: str, headers: dict | None = None) -> int:
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code


def test_api_needs_the_token_and_a_local_host(service) -> None:  # noqa: ANN001
    svc, api = service
    assert _raw(svc.port, "/api/health") == 200
    assert _raw(svc.port, "/api/status") == 401
    assert _raw(svc.port, "/api/status", {"X-Neos75-Token": "wrong"}) == 401
    assert _raw(svc.port, f"/api/status?token={svc.token}") == 200
    assert _raw(svc.port, "/api/health", {"Host": "evil.example:80"}) == 403
    assert api.get("/api/status")["service"]["fake"] is True


def test_status_before_the_runner_starts(service) -> None:  # noqa: ANN001
    _, api = service
    status = api.get("/api/status")
    assert status["runner"]["state"] == "stopped" and status["device"]["state"] == "idle"
    assert [p["entry"] for p in status["pages"]] == library.DEFAULT_PAGES
    assert status["keyboard"] == {"reported": False, "simulated": True}


def test_pages_api_edits_the_selection_file(service, home: Path) -> None:  # noqa: ANN001
    _, api = service
    api.put("/api/pages", {"pages": ["neos_clock", "neos_system"]})
    assert json.loads((home / "pages.json").read_text(encoding="utf-8"))["pages"] == ["neos_clock", "neos_system"]
    api.post("/api/pages/add", {"entry": "neos_photo?full=1", "position": 0})
    api.post("/api/pages/move", {"from": 0, "to": 2})
    pages = api.post("/api/pages/remove", {"index": 0})
    assert [p["entry"] for p in pages] == ["neos_system", "neos_photo?full=1"]
    pages = api.post("/api/pages/replace", {"index": 1, "entry": "neos_photo?full=1&fit=contain"})
    assert pages[1]["options"] == {"full": "1", "fit": "contain"} and pages[1]["label"] == "Page 8"
    with pytest.raises(ApiFailure) as err:
        api.put("/api/pages", {"pages": ["nope"]})
    assert err.value.status == 400 and "unknown widget" in str(err.value)
    with pytest.raises(ApiFailure):
        api.put("/api/pages", {"pages": ["neos_clock"] * 9})
    with pytest.raises(ApiFailure):
        api.post("/api/pages/remove", {"index": 7})
    with pytest.raises(ApiFailure):
        api.put("/api/pages", {"pages": []})
    assert [p["entry"] for p in api.get("/api/pages")] == ["neos_system", "neos_photo?full=1&fit=contain"]


def test_settings_api(service, home: Path) -> None:  # noqa: ANN001
    _, api = service
    assert api.get("/api/settings")["skip_stock_pages"] is False
    with pytest.raises(ApiFailure) as err:
        api.put("/api/settings", {"skip_stock_pages": "false"})
    assert err.value.status == 400
    api.put("/api/settings", {"skip_stock_pages": True})
    assert Settings.load().skip_stock_pages is True
    assert api.put("/api/settings", {"quality": 80})["quality"] == 80
    assert json.loads((home / "settings.json").read_text(encoding="utf-8"))["quality"] == 80
    with pytest.raises(ApiFailure) as err:
        api.put("/api/settings", {"interval": 0})
    assert err.value.status == 400


def test_transfer_mode_settings(service, home: Path, monkeypatch) -> None:
    svc, api = service
    assert api.get("/api/settings")["transfer_mode"] == "auto"
    engine = svc.engine
    restarted = []
    monkeypatch.setattr(engine, "restart", lambda: restarted.append(engine.settings.transfer_mode))
    assert api.put("/api/settings", {"transfer_mode": "serial"})["transfer_mode"] == "serial"
    assert Settings.load().transfer_mode == "serial" and not restarted
    monkeypatch.setattr(engine, "_want_run", True)
    for mode in ("standard", "standard", "concurrent", "auto"):
        assert api.put("/api/settings", {"transfer_mode": mode})["transfer_mode"] == mode
    assert restarted == ["standard", "concurrent", "auto"]
    for bad in ("invalid", None, 1, {}):
        with pytest.raises(ApiFailure) as err:
            api.put("/api/settings", {"transfer_mode": bad})
        assert err.value.status == 400
    assert Settings.load().transfer_mode == engine.settings.transfer_mode == "auto"


def test_knob_and_screen_need_a_running_fake(service) -> None:  # noqa: ANN001
    _, api = service
    with pytest.raises(ApiFailure) as err:
        api.post("/api/knob", {"direction": 1})
    assert err.value.status == 409
    with pytest.raises(ApiFailure) as err:
        api.get("/api/screen.jpg", raw=True)
    assert err.value.status == 404
    with pytest.raises(ApiFailure) as err:
        api.get("/api/nothing")
    assert err.value.status == 404


@pytest.fixture
def display_check(service, home, monkeypatch):
    svc, api = service
    engine = svc.engine
    # Drive the ticker explicitly. No real runner thread or device is opened.
    engine._closed.set()
    engine._ticker.join(2)
    engine.clock = time.monotonic()
    monkeypatch.setattr(engine_module, "time", SimpleNamespace(time=time.time, monotonic=lambda: engine.clock))
    trace = dict(confirmed=4, dual_confirmed=3, cache_confirmed=10, first_error=None)
    screen = SimpleNamespace(display_trace=lambda: trace.copy(), dual_hid_active=True, dual_hid_error=None,
                             dual_hid_frames=3, dual_hid_serialized=True, capabilities=SimpleNamespace(host_pages=True))
    engine._screen = screen
    engine._runner = engine_module.ServiceRunner([home], screen=screen)
    engine._trace_id = "1111222233334444"
    engine.fake = False
    engine._want_run = engine.visible = True
    engine.runner_state, engine.device_state = "running", "connected"
    engine.device_info = dict(build="V1.0.3 Nov 11 2026 00:21:02", realtime=True,
                              capabilities=dict(proto_version=2, patch_version=6, dual_hid=True))
    yield engine, api, trace
    engine.fake = True
    engine._runner = engine._screen = None


def test_display_milestones_refresh_static_pages_only_on_first_ack_and_first_error(display_check):
    e, _, trace = display_check
    events = e.bus.subscribe()
    trace.update(confirmed=0, dual_confirmed=0)
    e._record_display("sample", e._screen)
    for count in (1, 2, 3):
        trace.update(confirmed=count, dual_confirmed=count)
        e._record_display("sample", e._screen)
    trace["first_error"] = {"kind": "Timeout"}
    e._record_display("sample", e._screen)
    assert [(ev["session_id"], ev["event"]) for ev in _drain(events) if ev["type"] == "display_trace"] == [
        (e._trace_id, "first_frame"), (e._trace_id, "transfer_error")]


@pytest.mark.parametrize("dual", [True, False])
def test_quick_verify_requires_a_new_foreground_ack_then_observes_in_service(display_check, home, dual):
    e, api, trace = display_check
    sid = e._trace_id
    if not dual:
        e._screen.dual_hid_active = False
        e.device_info["capabilities"].update(patch_version=5, dual_hid=False)
        trace["dual_confirmed"] = 0
    def start():
        return api.post("/api/screen/verify", {"session_id": sid})
    events = e.bus.subscribe()
    assert start()["state"] == "waiting"
    runner = e._runner
    assert runner._force.is_set() and runner._wake.is_set()
    runner._force.clear()
    trace["cache_confirmed"] += 1
    e._update_verification()
    assert start()["state"] == "waiting" and not runner._force.is_set()
    if dual:
        trace["confirmed"] += 1
        e._on_update(None)
        assert e._verification.state == "waiting"
        trace["dual_confirmed"] += 1
    e.clock += 0.2
    trace["confirmed"] += 1
    e._on_update(None)
    assert api.get("/api/status")["device"]["verification"]["state"] == "observing"
    assert start()["state"] == "observing"
    e.clock += 10
    e._update_verification()
    assert e._runner is runner and e._trace_id == sid and e.runner_state == "running"
    assert [ev["state"] for ev in _drain(events) if ev["type"] == "display_verification"] == [
        "waiting", "observing", "verified"]
    row = json.loads((home / "screen-history.jsonl").read_text(encoding="utf-8"))
    assert row["event"] == "quick_verify" and row["state"] == "verified" and row["observed_s"] == 10
    assert row["first_ms"] == 200


@pytest.mark.parametrize("problem", ["SESSION_ENDED", "CHANNEL_CHANGED", "TRANSFER_ERROR", "INVALID_COUNTERS",
                                     "FRAME_TIMEOUT"])
def test_quick_verify_never_passes_on_error_or_connection_change(display_check, home, problem):
    e, api, trace = display_check
    sid = e._trace_id
    api.post("/api/screen/verify", {"session_id": sid})
    if problem == "FRAME_TIMEOUT":
        e.clock += 4
    else:
        trace.update(confirmed=5, dual_confirmed=4)
        e._on_update(None)
        e.clock += 11
        if problem == "SESSION_ENDED":
            e._trace_id = None
        elif problem == "CHANNEL_CHANGED":
            e._screen.dual_hid_active = False
        elif problem == "TRANSFER_ERROR":
            trace["first_error"] = {"kind": "Timeout"}
        else:
            trace["confirmed"] -= 1
    e._update_verification()
    e._update_verification()
    row = json.loads((home / "screen-history.jsonl").read_text(encoding="utf-8"))
    assert row["session_id"] == sid and row["state"] == "failed" and row["code"] == problem


def test_quick_verify_refuses_stale_hidden_and_flashing_sessions(display_check, home):
    e, api, trace = display_check
    sid = e._trace_id
    def rejected(payload, status=409):
        with pytest.raises(ApiFailure) as err:
            api.post("/api/screen/verify", payload)
        assert err.value.status == status and not e._runner._force.is_set()
    rejected({}, 400)
    rejected({"session_id": "other"})
    e.visible = False
    rejected({"session_id": sid})
    e.visible = True
    trace["first_error"] = {"stage": "EP0"}
    rejected({"session_id": sid})
    trace["first_error"] = None
    (home / "flashing.lock").write_text("busy", encoding="utf-8")
    rejected({"session_id": sid})


def test_event_stream_starts_with_status_and_reports_selection_changes(service) -> None:  # noqa: ANN001
    _, api = service
    events: list[dict] = []

    def listen() -> None:
        for event in api.events():
            events.append(event)
            if event["type"] == "selection":
                return

    thread = threading.Thread(target=listen, daemon=True)
    thread.start()
    wait_for(lambda: events)
    assert events[0]["type"] == "status" and "runner" in events[0]
    api.put("/api/pages", {"pages": ["neos_nixie"]})
    thread.join(10)
    assert events[-1]["type"] == "selection" and events[-1]["pages"][0]["entry"] == "neos_nixie"


def test_selection_file_edited_elsewhere_is_announced(service, home: Path) -> None:  # noqa: ANN001
    svc, _ = service
    sub = svc.engine.bus.subscribe()
    library.save(home / "pages.json", ["neos_cassette"])         # e.g. `neos75 pages` in another terminal
    event = wait_for(lambda: next((e for e in _drain(sub) if e["type"] == "selection"), None), timeout=5)
    assert event["pages"][0]["entry"] == "neos_cassette"


def test_mirror_announces_every_screen_update(service) -> None:  # noqa: ANN001
    svc, _ = service
    engine = svc.engine
    sub = engine.bus.subscribe()
    try:
        # Even a burst of completed updates must reach the mirror in order. It coalesces slow image loads itself.
        for _ in range(12):
            engine._on_update(None)
        versions = [e["frame_version"] for e in _drain(sub) if e["type"] == "frame"]
        assert versions == list(range(1, 13))
    finally:
        engine.bus.unsubscribe(sub)


def _drain(q) -> list[dict]:  # noqa: ANN001
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


def test_discovery_file_is_removed_on_shutdown(home: Path) -> None:
    engine = Engine(Settings(run_on_start=False), fake=True, config=home / "pages.json", log_stdout=False)
    svc = Service(engine, port=0, discovery=home / "service.json", poll_interval=0.01)
    thread = svc.start_background()
    wait_for(lambda: (home / "service.json").exists(), timeout=5)
    Client.discover(home / "service.json").post("/api/shutdown")
    thread.join(10)
    assert not (home / "service.json").exists()
    with pytest.raises(ServiceUnavailable):
        Client.discover(home / "service.json")


def test_desktop_sessions_end_with_last_control_page(service, home):
    svc, api = service
    engine = svc.engine
    observer = home / "observer.html"
    observer.write_text('<body data-feeds="radio" data-control="radio"></body>')
    engine.set_pages(["neos_radio", "neos_radio?style=list", "neos_pip", "neos_pomodoro"])
    engine._on_runner_subscriptions_changed({"radio", "pip", "timer"})
    engine._on_foreground_change(library.resolve(["neos_radio"])[0], True)
    session = api.post("/api/radio/action", {"action": "play"})["session"]
    url = api.post("/api/radio/playback")["sources"][0]["url"]
    engine._on_foreground_change(library.resolve(["neos_pip"])[0], True)
    grant = api.put("/api/pip", {"mode": "window", "source_id": "window:2", "source_name": "Video", "armed": True})
    assert grant["capture_id"]
    engine.set_pages(["neos_radio?style=list", "neos_pip", "neos_pomodoro"])
    assert engine.radio_provider().is_playing(session)
    assert engine.pip_provider().snapshot()["capture_id"] == grant["capture_id"]
    engine.invoke_capability("timer", "start")

    api.put("/api/pages", {"pages": [str(observer)]})
    engine._on_runner_subscriptions_changed({"radio", "pip", "timer"})
    engine._on_foreground_change(library.resolve(["neos_pip"])[0], True)
    for name in ("radio", "pip", "timer"):
        assert not engine.capabilities.get(name).in_cycle
        assert engine.feeds.get(name)["state"] == "empty"
    assert not engine.radio_provider().is_playing(session)
    assert not api.get("/api/radio")["session"]
    with pytest.raises(ApiFailure) as err:
        api.get(url)
    assert err.value.status == 404
    assert not any(api.get("/api/pip")[k] for k in ("armed", "want_capture", "source_id", "source_name"))
    for method, path, body in (
        (api.post, "/api/radio/action", {"action": "play"}),
        (api.post, "/api/radio/action", {"action": "select", "params": {"id": "cnr1", "play": True}}),
        (api.post, "/api/capabilities/radio/action", {"action": "toggle"}),
        (api.put, "/api/pip", {"armed": True}),
    ):
        with pytest.raises(ApiFailure) as err:
            method(path, body)
        assert err.value.status == 409
    engine.set_pages(["neos_radio", "neos_pip"])
    assert not api.get("/api/radio")["playing"]
    assert not api.get("/api/pip")["armed"]
    assert api.post("/api/radio/action", {"action": "play"})["session"] != session


@browser
def test_standby_preserves_real_slot_cache_and_brightness(service, monkeypatch):
    from neos75screen.service import standby
    svc, api = service
    engine = svc.engine
    api.put("/api/pages", {"pages": ["neos_clock", "neos_system"]})
    api.post("/api/runner/start")
    wait_for(lambda: engine._runner and engine._runner.frames, timeout=60)
    runner = engine._runner
    fake = engine._fake_device
    controller = runner.standby
    # Real browser, service, sender, page cache and fake protocol. Only OS event delivery is injected.
    monkeypatch.setattr(standby.render, "bridge_info", lambda: {"test": True})
    monkeypatch.setattr(standby.Inputs, "start", lambda self: self.owner.signal(self, locked=False))
    api.put("/api/screen/backlight", {"percent": 37})
    def configure(field, steps, enabled=True):
        trigger = dict(contract="desktop.session@1", field=field, enter=0, exit=0,
                       op="gte" if field == "idle" else "eq", value="300" if field == "idle" else "true")
        api.put("/api/settings", {"automation": {"enabled": enabled, "shortcuts": [
            {"trigger": trigger, "steps": steps}]}})
    end = [dict(action="wait", seconds=300), dict(action="off")]
    configure("inactive", [dict(action="saver", target="neos_aquarium"), *end])
    source = wait_for(lambda: controller.ready and controller.inputs)
    controller.signal(source, locked=True)
    wait_for(lambda: controller.stage == "aquarium" and (frame := runner.last_frame) is not None
             and frame.getbbox() and controller.scrubbed is not None)
    assert runner.last_frame.getbbox() and not controller.errors
    assert len(fake.cache_slots) == 2 and fake.cache_slots[0] == fake.cache_slots[1]
    assert runner._visit is None and fake.host_page == 0 and fake.pages == 2
    controller.signal(source, display_off=True)
    with controller.lock:
        controller.policy.since["inactive"] -= 301
        controller.rules.bindings[0][2].started -= 301
    runner._wake.set()
    wait_for(lambda: fake.bl_percent == 0 and controller.stage == "off")
    controller.signal(source, display_off=False)
    assert controller.policy.locked and fake.bl_percent == 0
    controller.signal(source, locked=False)
    wait_for(lambda: controller.stage is None and fake.bl_percent == 37)
    assert fake.bl_override and fake.host_page == 0
    controller.unavailable(source, "session", "test disconnect")
    wait_for(lambda: controller.stage == "mask" and runner.last_frame is not None)
    assert not runner.last_frame.getbbox()
    controller.signal(source, locked=False)
    wait_for(lambda: controller.stage is None and runner.last_frame is not None)
    assert not controller.errors and fake.bl_percent == 37
    api.put("/api/screen/backlight", {"restore": True})
    configure("inactive", [dict(action="off")])
    controller.signal(source, locked=True)
    wait_for(lambda: fake.bl_percent == 0)
    controller.signal(source, locked=False)
    wait_for(lambda: fake.bl_percent == fake.stock_bl_percent and not fake.bl_override)
    api.put("/api/screen/backlight", {"percent": 0})
    controller.signal(source, locked=True)
    wait_for(lambda: controller.stage == "manual")
    controller.signal(source, locked=False)
    configure("inactive", [dict(action="off")], False)
    wait_for(lambda: controller.stage is None and source.stopped.is_set())
    assert fake.bl_percent == 0 and engine._runner is runner
    api.put("/api/screen/backlight", {"restore": True})
    configure("idle", [dict(action="saver", target="neos_rain"), *end])
    idle = wait_for(lambda: controller.ready and controller.inputs)
    with controller.lock:
        controller.policy.last_input -= 301
    controller.signal(idle, locked=False, seconds=301)
    wait_for(lambda: controller.stage == "rain" and runner.last_frame is not None)
    api.post("/api/knob", {"direction": 1})
    wait_for(lambda: controller.stage is None and runner.index == 1 and runner.last_frame is not None)
    assert fake.pages == 2 and fake.host_page == 1 and not controller.errors
    api.post("/api/runner/stop")


@browser
def test_non_cycle_page_and_automation_share_rendering(service, home, monkeypatch):
    from neos75screen.service import standby

    svc, api = service
    engine = svc.engine
    api.put("/api/pages", {"pages": ["neos_clock", "neos_system"]})
    api.post("/api/runner/start")
    wait_for(lambda: engine._runner and engine._runner.frames, timeout=60)
    r = engine._runner
    controller = r.standby
    monkeypatch.setattr(standby.render, "bridge_info", lambda: {"test": True})
    monkeypatch.setattr(standby.Inputs, "start", lambda self: self.owner.signal(self, locked=False))
    original = (home / "pages.json").read_bytes()
    rule = dict(contract="agent.progress@1", field="state", value="waiting", enter=0, exit=0)
    api.put("/api/settings", {
        # Actual desktop media (including a radio stream) must not suppress this simulated idle event.
        "automation": {"enabled": True, "shortcuts": [
            {"trigger": dict(contract="desktop.session@1", field="idle", op="gte", value="300", enter=0, exit=0),
             "steps": [dict(action="saver", target="neos_calendar")]},
            {"trigger": rule, "steps": [
            {"action": "page", "target": "neos_hifi_clock"},
            {"action": "banner", "target": "请确认"},
            {"action": "status", "target": "meeting"},
        ]}]},
    })
    source = wait_for(lambda: controller.ready and controller.inputs)
    with controller.lock:
        controller.policy.last_input -= 301
    controller.signal(source, locked=False, seconds=301)
    wait_for(lambda: controller.stage == "saver" and r.last_frame is not None, timeout=10)
    assert r.temporary.stem == "neos_calendar" and "calendar" in r._authorized_source_keys()
    assert r._visit is None
    controller.signal(source, locked=True)
    wait_for(lambda: controller.stage == "mask" and r.last_frame is not None, timeout=10)
    assert not r.last_frame.getbbox() and not r.temporary
    controller.signal(source, locked=False, seconds=0)
    engine.feeds.push_external("agent", {"source": "demo", "state": "waiting", "title": "Test"})
    wait_for(lambda: controller.stage == "focus" and r.last_frame is not None, timeout=10)
    assert r.temporary.stem == "neos_hifi_clock" and controller.banner == "请确认"
    assert controller.presence == "meeting" and engine.feeds.get("status")["state"] == "empty"
    assert r.index == 0 and not r._visit and svc.engine._fake_device.pages == 2
    api.post("/api/knob", {"direction": 1})
    wait_for(lambda: controller.stage is None and r.index == 1 and r.last_frame is not None, timeout=10)
    assert not r.temporary and not controller.presence and controller.banner
    api.put("/api/settings", {"automation": {"enabled": False}})
    wait_for(lambda: not controller.banner and not controller.rules.topics)
    assert (home / "pages.json").read_bytes() == original
    api.post("/api/runner/stop")


@browser
def test_runner_on_the_fake_screen(service) -> None:  # noqa: ANN001
    """Start the real runner (headless Chrome) on the fake screen: frames, keyboard, knob, mirror, stop."""
    svc, api = service
    api.put("/api/pages", {"pages": ["neos_clock", "neos_system"]})
    api.post("/api/runner/start")
    status = wait_for(lambda: (s := api.get("/api/status"))["runner"]["frames"] > 0 and s, timeout=60)
    assert status["device"]["state"] == "connected" and status["runner"]["paged"] is True
    assert status["runner"]["page"] == "neos_clock" and status["runner"]["label"] == "Page 7"
    assert api.get("/api/screen.jpg", raw=True)[:2] == b"\xff\xd8"
    keyboard = api.get("/api/status")["keyboard"]
    assert keyboard["simulated"] is True and keyboard["reported"] is False   # a demo never invents a battery
    api.post("/api/fake/keyboard", {"battery": 55, "link": 5})
    svc.engine._runner._keyboard_at -= 10                        # next poll now, not in 5 s
    svc.engine._runner._wake.set()
    keyboard = wait_for(lambda: (k := api.get("/api/status")["keyboard"]).get("battery") == 55 and k, timeout=10)
    assert keyboard["simulated"] is True and keyboard["connection"] == "wired"
    api.post("/api/knob", {"direction": 1})                      # turn to Page 8
    wait_for(lambda: api.get("/api/status")["runner"]["page"] == "neos_system", timeout=10)
    api.post("/api/knob", {"direction": 1})                      # past the last host page: a stock page
    wait_for(lambda: api.get("/api/status")["runner"]["visible"] is False, timeout=10)
    api.post("/api/pages/add", {"entry": "neos_nixie"})          # hot reload: 3 pages registered
    wait_for(lambda: svc.engine._fake_device is not None and svc.engine._fake_device.pages == 3, timeout=20)
    api.post("/api/runner/stop")
    status = api.get("/api/status")
    assert status["runner"]["state"] == "stopped" and status["device"]["state"] == "idle"


@browser
def test_skip_stock_pages_on_fake_screen(service, monkeypatch) -> None:
    svc, api = service
    engine = svc.engine
    monkeypatch.setattr(engine.knobs, "pc_input", True)
    labels = []
    update = runner_module.render.update_widget

    def record_label(tab, data):
        labels.append(data.get("page_label"))
        return update(tab, data)

    monkeypatch.setattr(runner_module.render, "update_widget", record_label)
    api.put("/api/pages", {"pages": ["neos_clock", "neos_system", "neos_player"]})
    api.put("/api/settings", {"skip_stock_pages": True})
    api.post("/api/runner/start")
    wait_for(lambda: engine._runner and engine._runner.frames and engine._fake_device.takeover, timeout=60)
    fake = engine._fake_device
    assert fake.pages == 1 and api.get("/api/status")["runner"]["skip_stock_pages"]
    assert labels[-1] == "Page 1"
    assert api.get("/api/knobs")["status"]["takeover"]
    # A host-injected turn can hide the only slot even under takeover.
    # The next physical turn must restore live output as well as the index.
    fake.knob(1, from_host=True)
    wait_for(lambda: engine._runner._hidden and not fake.realtime)
    events = engine.bus.subscribe()
    fake.knob(-1)
    wait_for(lambda: fake.realtime and engine.host_page == 2 and labels[-1] == "Page 3")
    engine.bus.unsubscribe(events)
    event = next(e for e in events.queue if e["type"] == "page")
    assert event["index"] == 2 and event["label"] == "Page 3"
    assert api.get("/api/status")["runner"]["label"] == "Page 3"
    api.post("/api/knob", {"direction": 1})
    wait_for(lambda: engine.host_page == 0)
    api.put("/api/knobs", {"config": {"screen": {"cw": "page_prev"}}})
    fake.knob(1)
    wait_for(lambda: engine.host_page == 2)
    api.put("/api/knobs", {"config": {"enabled": False}})
    assert fake.takeover
    fake.knob(1)
    wait_for(lambda: engine.host_page == 0)
    assert fake.realtime and not fake.page_events
    api.put("/api/settings", {"skip_stock_pages": False})
    wait_for(lambda: engine._runner and engine._runner.frames, timeout=60)
    assert not fake.armed and not fake.takeover
    status = api.get("/api/status")
    assert status["runner"]["label"] == status["pages"][0]["label"] == "Page 7"
    assert engine._fake_device.pages == 3 and not engine._fake_device.takeover
    engine._fake_device.knob(-1)
    wait_for(lambda: engine.visible is False)


@browser
def test_a_lost_screen_is_opened_again(service) -> None:  # noqa: ANN001
    """Unplugging (the transport's reads fail) ends the session at once; the service then opens the screen again."""
    svc, api = service
    api.put("/api/pages", {"pages": ["neos_clock"]})
    api.post("/api/runner/start")
    wait_for(lambda: api.get("/api/status")["runner"]["frames"] > 0, timeout=60)
    lost = svc.engine._screen
    lost._t.disconnect()
    status = wait_for(lambda: (s := api.get("/api/status"))["device"]["state"] == "absent" and s, timeout=5)
    assert status["runner"]["state"] == "waiting"
    wait_for(lambda: svc.engine._screen not in (None, lost) and api.get("/api/status")["runner"]["frames"] > 0,
             timeout=60)
    assert api.get("/api/status")["device"]["state"] == "connected"


def test_screen_driver_mismatch_clears_on_unplug(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from neos75screen import transport
    from neos75screen.errors import DeviceNotFound

    driver = "WinUSB"
    monkeypatch.setattr(engine_module, "RETRY_S", 0.02)
    monkeypatch.setattr(engine_module, "screen_driver_mismatch", lambda: driver)
    monkeypatch.setattr(transport, "screen_present", lambda: False)
    engine = Engine(Settings(run_on_start=False), fake=False, config=home / "pages.json", log_stdout=False)

    def absent():
        raise DeviceNotFound("screen not enumerated")

    monkeypatch.setattr(engine, "_open_screen", absent)
    try:
        engine.start()
        wait_for(lambda: engine.runner_error_code == "SCREEN_DRIVER_MISMATCH")
        assert engine.device_error_code == engine.runner_error_code
        assert "WinUSB" in engine.runner_error
        driver = None
        wait_for(lambda: engine.runner_error_code == "DEVICE_ABSENT")
        assert engine.device_error_code == "DEVICE_ABSENT"
    finally:
        engine.close()


def test_a_screen_that_appears_again_is_opened_after_its_boot(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """While the screen is missing it is looked for every RETRY_S; once it is enumerated again (it has just booted)
    it is opened only APPEAR_WAIT_S later."""
    from neos75screen import transport
    from neos75screen.errors import DeviceNotFound
    from neos75screen.service import engine as engine_module
    monkeypatch.setattr(engine_module, "RETRY_S", 0.02)
    monkeypatch.setattr(engine_module, "APPEAR_WAIT_S", 0.15)
    from types import SimpleNamespace

    present = iter([False, True, True, True])
    monkeypatch.setattr(transport, "screen_present", lambda: next(present))
    engine = Engine(Settings(run_on_start=False), fake=False, config=home / "pages.json", log_stdout=False)
    opened: list[float] = []
    closed = []
    booting = SimpleNamespace(realtime=False, close=lambda: closed.append("booting"))
    ready = SimpleNamespace(realtime=True, close=lambda: closed.append("ready"),
                            on_page=lambda cb: None, on_visibility=lambda cb: None, on_knob=lambda cb: None,
                            capabilities=SimpleNamespace(knob=False))

    def open_screen():
        # GetTickCount64 can report only 15 ms for an actual 20 ms retry on Windows.
        opened.append(time.perf_counter())
        if len(opened) == 1:
            raise DeviceNotFound("unplugged")
        if len(opened) == 2:
            raise TimeoutError("not ready")
        return booting if len(opened) == 3 else ready

    def finish_run(runner, seconds):
        assert engine.device_state == "connected"
        raise engine_module._Stop

    monkeypatch.setattr(engine, "_describe_device", lambda screen: {})
    monkeypatch.setattr(engine_module.ServiceRunner, "run", finish_run)
    monkeypatch.setattr(engine.knobs, "screen_session", lambda: None)
    engine._open_screen = open_screen
    try:
        engine.start()
        wait_for(lambda: closed == ["booting", "ready"], timeout=5)
        assert len(opened) == 4 and opened[1] - opened[0] >= 0.15
        assert opened[2] - opened[1] >= 0.02 and opened[3] - opened[2] >= 0.02
        messages = [entry["message"] for entry in engine.log_lines]
        assert sum("screen found" in m for m in messages) == 1
        assert not any("runner error" in m for m in messages)
        assert engine._screen is None
    finally:
        engine.close()


@pytest.mark.parametrize("version, feature, losses, expected, unstable", [
    # Each loss is (connected seconds, seconds until the next enumeration).
    # Expected opens are (monotonic seconds, dual active, BA ACK window).
    (6, True, [(1, 180), (2, 0)], [(0, True, 3), (266, True, 3)], True),
    (6, False, [(1, 0), (2, 0)], [(0, False, 3), (24, False, 3)], True),
    (6, True, [(1, 0), (12, 0), (1, 0)], [(0, True, 3), (24, True, 3), (59, True, 3), (83, True, 3)], False),
    (4, False, [(1, 0), (1, 0)], [(0, False, 2), (24, False, 2), (48, False, 2)], False),
])
def test_early_disconnect_guard(home, monkeypatch, version, feature, losses, expected, unstable):
    """A disconnect without a dual transfer error does not change the channel, even after a DFU timeout."""
    from dataclasses import replace
    from types import SimpleNamespace
    from neos75screen import transport
    from neos75screen.errors import DeviceLost
    from neos75screen.screen import Screen

    engine = Engine(Settings(run_on_start=False), fake=True, config=home / "pages.json", log_stdout=False)
    now = present_at = 0.0
    opened = []

    def advance(seconds):
        nonlocal now
        now += seconds
        return False

    def open_screen():
        fake = engine._fake_module.FakeScreen(profile="v6" if version == 6 else "v2-knob", host_pages=True)
        fake.profile = replace(fake.profile, patch_version=version)
        wire = transport.MockTransport(fake)
        wire.supports_dual_hid = lambda: feature
        return Screen.open(wire)

    def run(runner, seconds):
        nonlocal present_at
        screen = runner.screen
        opened.append((now, screen.dual_hid_active, screen.ack_window))
        if len(opened) > len(losses):
            raise engine_module._Stop
        uptime, missing = losses[len(opened) - 1]
        advance(uptime)
        present_at = now + missing
        raise DeviceLost(OSError(1167, "device disconnected"))

    monkeypatch.setattr(engine_module, "time", SimpleNamespace(monotonic=lambda: now, time=time.time))
    monkeypatch.setattr(engine._interrupt, "wait", advance)
    monkeypatch.setattr(transport, "screen_present", lambda: now >= present_at)
    monkeypatch.setattr(engine, "_open_screen", open_screen)
    monkeypatch.setattr(engine.knobs, "screen_session", lambda: None)
    monkeypatch.setattr(engine_module.ServiceRunner, "run", run)
    monkeypatch.setattr(engine, "fake", False)  # exercise boot delays with only the fake transports above
    try:
        engine.start()
        wait_for(lambda: engine.runner_state in ("error", "stopped"), timeout=5)
        assert opened == expected
        if unstable:
            state = engine.status()["runner"]
            assert state["state"] == "error" and state["error_code"] == "SCREEN_UNSTABLE"
            assert state["error"] == "屏幕启动后反复断开，已暂停自动重连。请保持供电，待屏幕稳定后再手动开始显示。"
            assert not engine._want_run and engine._screen is None and engine._runner is None
            assert any("双通道完成帧" in item["message"] for item in engine.log_lines)
            restart = now
            engine.start()
            wait_for(lambda: engine.runner_state == "stopped", timeout=5)
            assert opened[-1] == (restart + 20, feature, 3)
            history = [json.loads(line) for line in (home / "screen-history.jsonl").read_text().splitlines()]
            connections = [item["session_id"] for item in history if item["event"] == "connected"]
            assert len(set(connections)) == len(opened)
            assert sum(item["event"] == "lost" for item in history) == 2
            assert engine.status()["device"]["last_display_trace"]["confirmed"] == 0
        else:
            assert engine.runner_state == "stopped" and not engine.runner_error_code
    finally:
        engine.close()


def test_protected_boot_requires_continuous_presence_and_allows_stop(home, monkeypatch):
    from neos75screen import transport
    from neos75screen.errors import DeviceNotFound

    engine = Engine(Settings(run_on_start=False), fake=True, config=home / "pages.json", log_stdout=False)
    monkeypatch.setattr(transport, "screen_present", lambda: False)
    monkeypatch.setattr(engine_module, "RETRY_S", 0.01)
    try:
        engine._early_loss_at = time.monotonic() - 180
        with pytest.raises(DeviceNotFound):
            engine._wait_for_screen_boot()
        assert engine.runner_error_code == "SCREEN_BOOTING" and "85 秒" in engine.runner_error
        engine._interrupt.set()
        assert not engine._wait_for_screen_boot()
    finally:
        engine.close()


@browser
@pytest.mark.parametrize("entry", ["neos_cassette", "retro_player"])
def test_idle_cassette_is_pixel_stable_offline(entry: str) -> None:
    import hashlib
    import io
    from PIL import Image
    from contextlib import closing

    widget = library.resolve([entry])[0]
    with closing(cdp.launch(["--allow-file-access-from-files"])) as browser:
        tab = browser.new_page()
        tab.send("Network.enable")
        tab.send("Network.setBlockedURLs", {"urls": ["http://*", "https://*"]})
        tab.goto(widget.url)
        # Park the teeth at the fractional angle that produced six dirty clusters in Chrome.
        media = {"has_media": True, "playing": True, "pos": 134, "dur": 338}
        for now in (1, 1001, 2001, 2330.60846):
            cdp.update_widget(tab, {**media, "now": now})
        idle = {**media, "has_media": False, "playing": False}
        cdp.update_widget(tab, {**idle, "now": 3000})
        assert tab.evaluate("() => document.getElementById('title').textContent") == "No tape"
        assert tab.evaluate("""() => Array.from(document.fonts).some(
            f => f.family.includes('Shadows Into Light') && f.status === 'loaded')""")
        tab.evaluate("""() => {
            window.mutations = 0;
            new MutationObserver(list => window.mutations += list.length)
                .observe(document.body, {subtree:true, childList:true, attributes:true, characterData:true});
        }""")
        snapshots = set()
        for i in range(12):
            cdp.update_widget(tab, {**idle, "now": 4000 + i * 100})
            snapshots.add(hashlib.sha256(tab.screenshot()).digest())
        # The recessed lip must paint across both reels, including where they cover the window.
        x, y, width = tab.evaluate("""() => {
            const r = document.querySelector(".window").getBoundingClientRect(); return [r.x, r.y, r.width];
        }""")
        with Image.open(io.BytesIO(tab.screenshot())) as img:
            lip = {img.getpixel((px, round(y) + 3)) for px in range(round(x + width * .15), round(x + width * .85))}
            assert len(lip) == 1
            red, green, blue = lip.pop()[:3]
            assert red == green == blue and 80 < red < 200
        assert len(snapshots) == 1
        assert tab.evaluate("() => window.mutations") == 0
        cdp.update_widget(tab, {**media, "title": "Playing again", "now": 6000})
        assert tab.evaluate("() => document.getElementById('title').textContent") == "Playing again"
        assert hashlib.sha256(tab.screenshot()).digest() not in snapshots


def offline_tab(browser_instance, entry, events=None):
    tab = browser_instance.new_page()
    if events is not None:
        tab.on(lambda method, params: events.append((method, params)))
        tab.send("Runtime.enable")
    tab.send("Network.enable")
    tab.send("Network.setBlockedURLs", {"urls": ["http://*", "https://*"]})
    tab.goto(library.resolve([entry])[0].url)
    return tab


def page_frame(*gestures: str, active: bool = True, dt: int = 0,
               actions: list[dict] | None = None) -> dict:
    frame: dict = {"active": active, "dt_ms": dt, "inputs": [{"knob": "screen", "gesture": g} for g in gestures]}
    if actions is not None:
        frame["actions"] = actions
    return frame


@browser
def test_apple_music_ttml_follows_playback_and_seek() -> None:
    from neos75screen.live.ttml import parse_ttml

    track = {"app": "Apple Music", "title": "Tide", "artist": "Wave", "has_media": True, "dur": 180}
    lines = parse_ttml("""<tt xmlns="http://www.w3.org/ns/ttml"><body><div>
        <p begin="00:04.500"><span>Sea</span> <span>breeze</span><span role="x-translation">海风</span></p>
        <p begin="00:09.250">Sunset</p>
    </div></body></tt>""")
    feeds = {"lyrics": {"state": "ready", "value": {**track, "lines": lines}}}
    with contextlib.closing(cdp.launch(["--allow-file-access-from-files"])) as chrome:
        with contextlib.closing(offline_tab(chrome, "neos_lyrics?sample=0")) as tab:
            for pos, playing, expected in [(1, True, ["···", ""]), (4.5, True, ["Sea breeze", "海风"]),
                                           (10, False, ["Sunset", ""]), (6, False, ["Sea breeze", "海风"])]:
                cdp.update_widget(tab, {**track, "playing": playing, "pos": pos, "feeds": feeds})
                assert tab.evaluate("() => ['lyric','translation'].map(id => document.getElementById(id).textContent)") == expected


@browser
def test_hifi_lyrics_timing_and_layout_offline() -> None:
    track = {"title": "风吹过夏天的最后一列火车", "artist": "Wave"}
    lines = [
        {"t": 0, "text": "前奏"},
        {"t": 5, "text": "沿着海岸线走过整片沙滩直到远处那盏灯照亮回家的路", "trans": "A light along the coast"},
        {"t": 10, "text": "尾声"},
    ]
    feeds = {"lyrics": {"state": "ready", "value": {**track, "lines": lines}}}
    with contextlib.closing(cdp.launch(["--allow-file-access-from-files"])) as chrome:
        with contextlib.closing(offline_tab(chrome, "neos_hifi_lyrics?trim=0.2&cover=0")) as tab:
            def update(**data):
                cdp.update_widget(tab, {"frame": page_frame(dt=50), **data})
                return tab.evaluate("() => [lrcPrev, lrcNow, lrcTrans, lrcNext].map(el => el.textContent)")

            assert update(**track, pos=0, feeds=feeds) == ["", "···", "", "前奏"]
            assert update(pos=0.2)[1] == "前奏"
            assert update(pos=5.1)[1] == "前奏"
            # Live option edits reuse the cached artwork and lyrics, even while paused.
            tab.evaluate("() => window.neos75SetOptions({trim:'-0.2'})")
            assert update(pos=4.9, playing=False) == ["前奏", lines[1]["text"], lines[1]["trans"], "尾声"]
            tab.evaluate("async () => { await document.fonts.ready }")
            assert tab.evaluate("() => title.scrollWidth <= title.clientWidth")
            assert tab.evaluate("() => lrcNow.scrollHeight <= lrcNow.clientHeight")
            assert tab.evaluate("""() => {
                const [line, sub, next] = [lrcNow, lrcTrans, lrcNext].map(el => el.getBoundingClientRect());
                return line.bottom <= sub.top && sub.bottom <= next.top && next.bottom <= 360;
            }""")
            assert update(pos=1)[1] == "前奏"
            assert update(title="New track") == ["", "无歌词，请欣赏", "", ""]
            assert update(feeds={"lyrics": {"state": "disabled"}})[1] == "歌词已关闭"
            assert update(has_media=False) == ["", "", "", ""]


@browser
def test_lyrics_scroll_only_during_continuous_playback_offline() -> None:
    with contextlib.closing(cdp.launch(["--allow-file-access-from-files"])) as chrome:
        with contextlib.closing(offline_tab(chrome, "neos_lyrics")) as tab:
            lyrics = tab.evaluate("() => sampleLyrics")
            feeds = {"lyrics": {"state": "ready", "value": lyrics}}

            def frame(pos, dt=40, *, active=True, playing=True, **extra):
                cdp.update_widget(tab, {"pos": pos, "playing": playing, "frame": page_frame(active=active, dt=dt),
                                        **extra})
                return tab.evaluate("""() => {
                    const rect = $("lyric").getBoundingClientRect();
                    return {text: $("lyric").textContent, y: rect.y, size: rect.height,
                            moving: !$("outgoing").hidden, sub: +getComputedStyle($("translation")).opacity};
                }""")

            start = frame(131.9, 0, feeds=feeds)
            first = frame(132, 250)  # first change after an idle poll
            mid = frame(132.15, 150)
            end = frame(132.4, 250)
            assert first["moving"] and mid["moving"] and not end["moving"]
            assert first["text"] == mid["text"] == end["text"] == lyrics["lines"][2]["text"]
            assert first["y"] > mid["y"] > end["y"] == start["y"]
            assert first["size"] < mid["size"] < end["size"] == start["size"]
            assert first["sub"] < mid["sub"] < end["sub"] == 1
            assert frame(133) == end

            assert not frame(138)["moving"]  # seek to the next line
            assert frame(131.99) == start
            assert frame(132)["moving"]
            assert frame(132, playing=False) == end
            assert not frame(131.99, active=False)["moving"]
            assert frame(132) == end
            frame(131.99)
            assert frame(132, 0) == end  # resume
            frame(131.99)
            assert frame(132)["moving"]
            assert not frame(132.05, feeds={"lyrics": None})["moving"]


@browser
def test_pomodoro_wall_clock_and_gestures_offline() -> None:
    with contextlib.closing(cdp.launch(["--allow-file-access-from-files"])) as chrome:
        with contextlib.closing(offline_tab(chrome, "neos_pomodoro?work=10&rounds=2")) as tab:
            meta = tab.evaluate("""() => ({
                feeds: document.body.dataset.feeds,
                control: document.body.dataset.control,
                actions: JSON.parse(document.querySelector('meta[name="neos75:actions"]').content),
                options: JSON.parse(document.querySelector('meta[name="neos75:options"]').content),
            })""")
            assert meta["feeds"] == "timer"
            assert meta["control"] == "timer"
            assert [a["id"] for a in meta["actions"]] == ["toggle", "reset", "dec", "inc", "skip"]
            auto_opt = next(o for o in meta["options"] if o["key"] == "auto")
            assert auto_opt["default"] is False and auto_opt["on"] == "1" and auto_opt["off"] == ""

            def read(sec, *gestures, active=True, actions=None, feeds=None):
                payload: dict = {"now": 1000000 + sec * 1000,
                                 "frame": page_frame(*gestures, active=active, actions=actions)}
                if feeds is not None:
                    payload["feeds"] = feeds
                cdp.update_widget(tab, payload)
                return tab.evaluate("() => ['phase','digits','round'].map(id => document.getElementById(id).textContent)")

            # Default state is ready ("待开始") and never auto-starts just by entering the page.
            assert read(0, "press", active=False) == ["待开始", "10:00", "第 1 / 2 轮"]
            assert read(5) == ["待开始", "10:00", "第 1 / 2 轮"]
            # Legacy press starts; actions & inputs in the same frame deduplicate cleanly.
            assert read(10, "press", actions=[{"action": "toggle", "trigger": "knob:screen_press"}]) == ["专注", "10:00", "第 1 / 2 轮"]
            assert read(70, "press")[:2] == ["已暂停", "09:00"]
            assert read(90, "hold_cw", "press")[:2] == ["专注", "14:00"]
            assert read(150, "ccw")[:2] == ["专注", "12:00"]
            # A style change or preview must not consume the previous gesture again.
            tab.evaluate("o => neos75SetOptions(o)", {"work": "10", "rounds": "2", "auto": "1", "style": "mono"})
            assert read(870) == ["短休", "05:00", "第 1 / 2 轮"]
            assert read(1170) == ["专注", "10:00", "第 2 / 2 轮"]
            assert read(1770 + 40 * 60 * 80) == ["长休", "15:00", "第 2 / 2 轮"]
            # Standalone actions: skip / reset / inc / dec and default non-auto finish.
            tab.evaluate("o => neos75SetOptions(o)", {"work": "1", "rounds": "2"})
            assert read(200000) == ["待开始", "01:00", "第 1 / 2 轮"]
            assert read(200000, actions=[{"action": "toggle", "trigger": "screen:primary"}])[:2] == ["专注", "01:00"]
            assert read(200060)[:2] == ["专注结束", "00:00"]
            assert tab.evaluate("() => document.getElementById('sweep').style.visibility") == "hidden"
            assert read(200065, actions=[{"action": "toggle", "trigger": "screen:primary"}])[:2] == ["短休", "05:00"]
            assert read(200070, actions=[{"action": "skip", "trigger": "screen:up"}]) == ["待开始", "01:00", "第 2 / 2 轮"]
            assert read(200075, actions=[{"action": "reset", "trigger": "screen:secondary"}]) == ["待开始", "01:00", "第 1 / 2 轮"]

        # Live protocol mode driven directly by DATA.feeds.timer (0-latency end_at_ms ticking).
        with contextlib.closing(offline_tab(chrome, "neos_pomodoro")) as tab:
            base = 1700000000000
            timer_ready = {
                "state": "ready", "stage_index": 0, "phase": "work", "phase_label": "专注",
                "round": 1, "rounds": 4, "total_ms": 1500000, "remaining_ms": 1500000,
                "end_at_ms": None, "work": 25, "break": 5, "long": 15,
                "auto_advance": False, "completed_rounds": 0,
            }
            cdp.update_widget(tab, {"now": base, "feeds": {"timer": {"state": "ready", "value": timer_ready}}})
            assert tab.evaluate("() => ['phase','digits','round'].map(id => document.getElementById(id).textContent)") == [
                "待开始", "25:00", "第 1 / 4 轮"
            ]
            assert tab.evaluate("() => Array.from(document.querySelectorAll('#marks i'), e => e.className)") == [
                "at", "", "", ""
            ]
            timer_running = {
                **timer_ready, "state": "running", "stage_index": 2, "round": 2,
                "remaining_ms": 1500000, "end_at_ms": base + 1500000, "completed_rounds": 1,
            }
            cdp.update_widget(tab, {"now": base + 65000, "feeds": {"timer": {"state": "ready", "value": timer_running}}})
            assert tab.evaluate("() => ['phase','digits','round'].map(id => document.getElementById(id).textContent)") == [
                "专注", "23:55", "第 2 / 4 轮"
            ]
            assert tab.evaluate("() => Array.from(document.querySelectorAll('#marks i'), e => e.className)") == [
                "past", "at", "", ""
            ]
            # Subsequent wall-clock tick without resending feed still counts down smoothly from end_at_ms.
            cdp.update_widget(tab, {"now": base + 66000})
            assert tab.evaluate("() => document.getElementById('digits').textContent") == "23:54"
            timer_paused = {**timer_running, "state": "paused", "remaining_ms": 1434000, "end_at_ms": None}
            cdp.update_widget(tab, {"now": base + 120000, "feeds": {"timer": {"state": "ready", "value": timer_paused}}})
            assert tab.evaluate("() => ['phase','digits'].map(id => document.getElementById(id).textContent)") == [
                "已暂停", "23:54"
            ]
            timer_finished = {
                **timer_running, "state": "finished", "stage_index": 1, "phase": "break",
                "phase_label": "短休", "round": 1, "total_ms": 300000, "remaining_ms": 0, "end_at_ms": None,
            }
            cdp.update_widget(tab, {"now": base + 125000, "feeds": {"timer": {"state": "ready", "value": timer_finished}}})
            assert tab.evaluate("() => ['phase','digits'].map(id => document.getElementById(id).textContent)") == [
                "短休结束", "00:00"
            ]
            assert tab.evaluate("() => document.getElementById('sweep').style.visibility") == "hidden"
            cdp.update_widget(tab, {"now": base + 130000, "feeds": {"timer": {"state": "disabled", "value": None}}})
            assert tab.evaluate("() => document.getElementById('phase').textContent") == "已停用"


@browser
def test_worldclock_offsets_overnight_and_bad_zone_offline() -> None:
    import datetime

    with contextlib.closing(cdp.launch(["--allow-file-access-from-files"])) as chrome, \
            contextlib.closing(offline_tab(chrome, "neos_worldclock")) as tab:
        tab.send("Emulation.setTimezoneOverride", {"timezoneId": "Asia/Shanghai"})
        tab.evaluate("o => neos75SetOptions(o)", {"zones": "America/Los_Angeles,Europe/London,Asia/Kathmandu,Invalid/Zone"})
        for month, expected in ((1, "18:00"), (7, "19:00")):
            at = datetime.datetime(2026, month, 1, 2, tzinfo=datetime.timezone.utc)
            cdp.update_widget(tab, {"now": at.timestamp() * 1000})
            rows = tab.evaluate("""() => Array.from(document.querySelectorAll('.city'), e =>
                [e.querySelector('time').textContent,e.querySelector('.delta').textContent])""")
            assert rows[0][0] == expected and "昨天" in rows[0][1]
            assert rows[2] == ["07:45", "−2:15"]
            assert rows[3] == ["—", "时区无效"]
        tab.evaluate("o => neos75SetOptions(o)", {"layout": "dual", "h12": "1"})
        assert tab.evaluate("() => Array.from(document.querySelectorAll('.half'), e => e.textContent)") == ["AM", "AM"]


@browser
def test_pipboy_controls_and_mascot_offline(tmp_path: Path) -> None:
    info = next(w for w in catalog.widgets() if w["name"] == "neos_pipboy")
    assert info["category"] == "system"
    assert [v["options"]["color"] for v in info["variants"]] == ["green", "amber", "blue"]
    assert {a["id"]: a["triggers"] for a in info["actions"]} == {
        "next_tab": ["screen:next"], "prev_tab": ["screen:prev"], "next_color": ["screen:primary"],
    }
    sprite = Path(info["path"]).with_name("pipboy-walk.png")
    custom = tmp_path / "头像 #1.png"
    custom.write_bytes(sprite.read_bytes())
    with contextlib.closing(cdp.launch(["--allow-file-access-from-files"])) as chrome, \
            contextlib.closing(offline_tab(chrome, "neos_pipboy")) as tab:
        state = "() => document.body.className"
        health = "() => document.getElementById('v-health').textContent"
        position = "() => document.getElementById('mascot-sprite').style.backgroundPosition"
        initial = tab.evaluate(position)
        cdp.update_widget(tab, {"has_media": False, "frame": page_frame("cw", dt=125, active=False)})
        assert tab.evaluate(state) == "t-stat c-green" and tab.evaluate(position) == initial
        assert tab.evaluate(health) == "SYS NOMINAL"
        cdp.update_widget(tab, {"kb_charging": True, "frame": page_frame(dt=125)})
        assert tab.evaluate(position) != initial and "CHARGING" in tab.evaluate(health)
        cdp.update_widget(tab, {"temp": 86})
        assert tab.evaluate(health) == "OVERHEAT!"
        cdp.update_widget(tab, {"frame": page_frame("cw", actions=[{"action": "next_tab"}])})
        assert tab.evaluate(state) == "t-data c-green"
        cdp.update_widget(tab, {"frame": page_frame("cw", "press")})
        assert tab.evaluate(state) == "t-radio c-amber"
        assert tab.evaluate("() => document.getElementById('r-title').textContent") == "NO RADIO SIGNAL"
        cdp.update_widget(tab, {"frame": page_frame(actions=[{"action": "prev_tab"}, {"action": "next_color"}])})
        assert tab.evaluate(state) == "t-data c-blue"
        tab.evaluate("o => neos75SetOptions(o)", {"tab": "stat", "color": "green", "mascot": str(custom)})
        assert tab.evaluate(state) == "t-stat c-green"
        visible = "() => document.getElementById('mascot-sprite').hidden && !document.getElementById('mascot-img').hidden"
        assert tab.evaluate(visible)
        tab.evaluate("() => neos75SetOptions({})")
        assert tab.evaluate("() => !document.getElementById('mascot-sprite').hidden")


@browser
def test_onair_and_audio_variants_offline() -> None:
    with contextlib.closing(cdp.launch(["--allow-file-access-from-files"])) as chrome:
        with contextlib.closing(offline_tab(chrome, "neos_onair")) as tab:
            mode = "() => document.body.dataset.mode"
            assert tab.evaluate("() => [!document.getElementById('case'), !document.getElementById('rim')]") == [True, True]
            onair_actions = tab.evaluate("() => JSON.parse(document.querySelector('meta[name=\"neos75:actions\"]').content)")
            assert [a["id"] for a in onair_actions] == ["next", "prev"]
            cdp.update_widget(tab, {"frame": page_frame("ccw", active=False)})
            assert tab.evaluate(mode) == "onair"
            cdp.update_widget(tab, {"frame": page_frame(active=False, actions=[{"action": "next", "trigger": "screen:primary"}])})
            assert tab.evaluate(mode) == "onair"
            cdp.update_widget(tab, {"frame": page_frame("hold_ccw")})
            assert tab.evaluate(mode) == "away"
            cdp.update_widget(tab, {"frame": page_frame("press", "cw")})
            assert tab.evaluate(mode) == "meeting"
            # Actions step forward/backward and deduplicate when paired with legacy inputs in one frame.
            cdp.update_widget(tab, {"frame": page_frame("cw", actions=[{"action": "next", "trigger": "knob:screen_cw"}])})
            assert tab.evaluate(mode) == "focus"
            cdp.update_widget(tab, {"frame": page_frame(actions=[{"action": "prev", "trigger": "screen:prev"}])})
            assert tab.evaluate(mode) == "meeting"
            tab.evaluate("o => neos75SetOptions(o)", {"mode": "focus", "sub": "<b>hello</b>"})
            assert tab.evaluate(mode) == "focus"
            assert tab.evaluate("() => document.querySelector('#caption').textContent") == "<b>hello</b>"
        with contextlib.closing(offline_tab(chrome, "neos_vu")) as tab:
            read = "() => Array.from(document.querySelectorAll('.meter g'), el => el.getAttribute('transform'))"
            cdp.update_widget(tab, {"lvl_l": 0, "lvl_r": 1, "spec": [], "frame": page_frame()})
            left, right = tab.evaluate(read)
            assert left != right
            cdp.update_widget(tab, {"lvl_r": 0, "frame": page_frame(dt=2000)})
            assert tab.evaluate(read) == [left, left]
            tab.evaluate("o => neos75SetOptions(o)", {"spec": "0", "style": "blue"})
            assert tab.evaluate("() => document.querySelector('#analyzer').offsetHeight") == 0


@browser
def test_keymap_order_and_actions_offline() -> None:
    with contextlib.closing(cdp.launch(["--allow-file-access-from-files"])) as chrome, \
            contextlib.closing(offline_tab(chrome, "neos_keymap")) as tab:
        assert tab.evaluate("() => Array.from(document.querySelectorAll('#knobs strong'), e => e.textContent)") == [
            "屏幕旋钮", "音量旋钮"
        ]
        km_actions = tab.evaluate("() => JSON.parse(document.querySelector('meta[name=\"neos75:actions\"]').content)")
        assert [a["id"] for a in km_actions] == ["next", "prev"]
        snap = {
            "enabled": True, "viaReady": True,
            "screenTurn": "切换页面", "screenPress": "切换样式", "screenHold": "",
            "volumeTurn": "调节音量", "volumePress": "静音", "volumeHold": "",
            "macros": [["M1", "截图"]], "layerIndex": 1, "layer": [["F1", "静音"]],
        }
        feeds = {"keymap": {"state": "ready", "value": snap}}
        panel = "() => document.getElementById('panel').textContent"
        cdp.update_widget(tab, {"feeds": feeds, "frame": page_frame("cw", active=False)})
        assert tab.evaluate(panel) == "电脑端映射"
        cdp.update_widget(tab, {"feeds": feeds, "frame": page_frame(active=False, actions=[{"action": "next", "trigger": "screen:next"}])})
        assert tab.evaluate(panel) == "电脑端映射"
        # Both actions and legacy inputs in the same frame step once (knobs -> macros).
        cdp.update_widget(tab, {"feeds": feeds, "frame": page_frame("cw", actions=[{"action": "next", "trigger": "knob:screen_cw"}])})
        assert tab.evaluate(panel) == "宏与高级键"
        # Pure action next (macros -> layer) and prev (layer -> macros).
        cdp.update_widget(tab, {"feeds": feeds, "frame": page_frame(actions=[{"action": "next", "trigger": "screen:primary"}])})
        assert tab.evaluate(panel) == "查看层 1"
        cdp.update_widget(tab, {"feeds": feeds, "frame": page_frame(actions=[{"action": "prev", "trigger": "screen:prev"}])})
        assert tab.evaluate(panel) == "宏与高级键"
        # Legacy inputs still work when actions is absent (macros -> knobs).
        cdp.update_widget(tab, {"feeds": feeds, "frame": page_frame("ccw")})
        assert tab.evaluate(panel) == "电脑端映射"


@browser
def test_coverflow_local_history_offline() -> None:
    with contextlib.closing(cdp.launch(["--allow-file-access-from-files"])) as chrome, \
            contextlib.closing(offline_tab(chrome, "neos_cover?style=coverflow")) as tab:
        def show(title, art):
            tab.evaluate("""async ([title, id]) => neos75Update({title, artwork_id: id,
                artwork: SAMPLE_ARTWORK + '#' + id, frame: {active:true, dt_ms:0, inputs:[]}})""", [title, art])
            return tab.evaluate("() => Array.from(document.querySelectorAll('#wings img[src]'), i => i.src.split('#').pop())")

        assert show("A", "a") == []
        assert show("A", "hd") == []  # same track, better image
        assert show("B", "b") == ["hd"]
        assert show("A", "hd") == ["b"]
        for name in "CDEF":
            show(name, name)
        # DOM wings order is [L1, R1, L2, R2] = [F, C, E, D] so visual left-to-right [L2, L1, C, R1, R2] = [E, F, G, C, D].
        assert show("G", "G") == ["F", "C", "E", "D"]
        cdp.update_widget(tab, {"has_media": False})
        assert tab.evaluate("() => document.querySelectorAll('#wings img').length") == 0


@browser
def test_coverflow_media_history_feed_offline() -> None:
    with contextlib.closing(cdp.launch(["--allow-file-access-from-files"])) as chrome, \
            contextlib.closing(offline_tab(chrome, "neos_cover")) as tab:
        assert tab.evaluate("() => document.body.dataset.feeds") == "media_history"
        assert tab.evaluate("() => document.body.classList.contains('flow')") is True

        def read_wings() -> list[str]:
            return tab.evaluate(
                "() => Array.from(document.querySelectorAll('#wings img[src]'), i => i.src.split('#').pop())"
            )

        def read_visual() -> list[str]:
            # Visual left-to-right [L2, L1, C, R1, R2] from DOM wings [L1, R1, L2, R2] + center #artImg.
            return tab.evaluate("""() => {
                const tag = el => (el?.getAttribute('src') || '').split('#').pop() || '';
                const w = Array.from(document.querySelectorAll('#wings img'), tag);
                return [w[2], w[0], tag(document.getElementById('artImg')), w[1], w[3]];
            }""")

        def read_motion() -> tuple[int, int | None]:
            return tuple(tab.evaluate("""() => {
                const c = document.getElementById('art-frame');
                const o = document.getElementById('art-out');
                const inSlide = parseInt(getComputedStyle(c).getPropertyValue('--slide'), 10) || 0;
                const outSlide = o.classList.contains('active')
                    ? (parseInt(getComputedStyle(o).getPropertyValue('--slide'), 10) || 0)
                    : null;
                return [inSlide, outSlide];
            }"""))

        # Populate media_history feed: current track E (with older artwork_id), an artwork-less entry, and 4 older tracks.
        tab.evaluate("""async () => {
            const item = (title, id, art = SAMPLE_ARTWORK + '#' + id) => ({
                key: `spotify|${title.toLowerCase()}|band|album`,
                title, artist: 'Band', album: 'Album', app: 'Spotify',
                artwork_id: id, artwork: art, artwork_color: '#3e77cc', played_at: 1700000000,
            });
            await neos75Update({
                has_media: true, playing: true,
                app: 'Spotify', title: 'E', artist: 'Band', album: 'Album',
                artwork_id: 'e-hd', artwork: SAMPLE_ARTWORK + '#e-hd',
                frame: {active: true, dt_ms: 0, inputs: []},
                feeds: {
                    media_history: {
                        v: 1, rev: 1, state: 'ready',
                        value: {
                            items: [
                                item('E', 'e-old'),
                                item('NoArt', 'noart', ''),
                                item('D', 'd'),
                                item('C', 'c'),
                                item('B', 'b'),
                                item('A', 'a'),
                                item('Z', 'z'),
                            ],
                        },
                    },
                },
            });
        }""")
        # Seeded clockwise ring [L2, L1, C, R1, R2] = [C, D, E, A, B].
        assert read_visual() == ["c", "d", "e-hd", "a", "b"]
        assert read_wings() == ["d", "a", "c", "b"]
        assert read_motion() == (0, None)

        # 1) Forward switch to a new track F rotates clockwise (right -> left):
        #    Old cover E (#art-out) glides LEFT (0 -> -143px) AT THE SAME TIME new cover F glides in from RIGHT (+143px -> 0).
        tab.evaluate("""async () => neos75Update({
            has_media: true, playing: true,
            app: 'Spotify', title: 'F', artist: 'Band', album: 'Album',
            artwork_id: 'f', artwork: SAMPLE_ARTWORK + '#f',
            frame: {active: true, dt_ms: 250, inputs: []},
        })""")
        fwd = [read_motion()]
        for _ in range(4):
            tab.evaluate("async () => neos75Update({frame: {active: true, dt_ms: 64, inputs: []}})")
            fwd.append(read_motion())
        # Incoming slides monotonically positive -> 0 while outgoing slides simultaneously negative -> L1, then hides at landing.
        assert fwd[0][0] > fwd[1][0] > fwd[2][0] > fwd[3][0] > 0
        assert fwd[0][1] < 0 and fwd[3][1] < fwd[2][1] < fwd[1][1] < fwd[0][1]
        assert fwd[4] == (0, None)
        assert read_visual() == ["d", "e-old", "f", "b", "c"]

        # 2) Backward switch back to L1 (E) auto-detects counter-clockwise direction (left -> right):
        #    Old cover F glides RIGHT (0 -> +143px) while previous cover E glides in from LEFT (-143px -> 0).
        tab.evaluate("""async () => neos75Update({
            has_media: true, playing: true,
            app: 'Spotify', title: 'E', artist: 'Band', album: 'Album',
            artwork_id: 'e-hd', artwork: SAMPLE_ARTWORK + '#e-hd',
            frame: {active: true, dt_ms: 250, inputs: []},
        })""")
        bwd = [read_motion()]
        for _ in range(4):
            tab.evaluate("async () => neos75Update({frame: {active: true, dt_ms: 64, inputs: []}})")
            bwd.append(read_motion())
        assert bwd[0][0] < bwd[1][0] < bwd[2][0] < bwd[3][0] < 0
        assert bwd[0][1] > 0 and bwd[3][1] > bwd[2][1] > bwd[1][1] > bwd[0][1]
        assert bwd[4] == (0, None)
        assert read_visual() == ["c", "d", "e-hd", "f", "b"]

        # has_media: false -> true clears wing DOM while idle and immediately restores all 4 wings from feed on return.
        cdp.update_widget(tab, {"has_media": False})
        assert tab.evaluate("() => document.querySelectorAll('#wings img').length") == 0
        tab.evaluate("""async () => neos75Update({
            has_media: true, playing: true,
            app: 'Spotify', title: 'E', artist: 'Band', album: 'Album',
            artwork_id: 'e-hd', artwork: SAMPLE_ARTWORK + '#e-hd',
            frame: {active: true, dt_ms: 0, inputs: []},
        })""")
        assert read_visual() == ["c", "d", "e-hd", "a", "b"]

        # Switching styles coverflow -> platter -> coverflow preserves all 4 wing covers immediately (even with frame=null).
        tab.evaluate("o => neos75SetOptions(o)", {"style": "platter"})
        assert tab.evaluate("() => document.querySelectorAll('#wings img').length") == 0
        tab.evaluate("o => neos75SetOptions(o)", {"style": "coverflow"})
        assert read_visual() == ["c", "d", "e-hd", "a", "b"]

        # Clearing / disabling the feed clears side-wing images cleanly back to abstract jackets.
        cdp.update_widget(tab, {"feeds": {"media_history": {"v": 1, "rev": 2, "state": "empty", "value": None}}})
        assert read_wings() == []
        assert tab.evaluate("() => document.querySelectorAll('#wings .wing').length") == 4


@browser
def test_coverflow_artwork_upgrade_does_not_rotate_or_downgrade_offline() -> None:
    with contextlib.closing(cdp.launch(["--allow-file-access-from-files"])) as chrome, \
            contextlib.closing(offline_tab(chrome, "neos_cover")) as tab:
        def show(title, album, incoming, best):
            return tab.evaluate("""async ([title, album, incoming, best]) => {
                const row = (title, id, cover_id) => ({
                    app: "NetEaseMusic", title, artist: "Band", album, cover_id,
                    artwork_id: id, artwork: SAMPLE_ARTWORK + "#" + id,
                });
                const items = [{...row(title, best, "thumb"), source_artwork_id: incoming},
                               row("other song", "thumb", "thumb"), row("next", "b", "b")];
                await neos75Update({ ...row(title, incoming, "thumb"), artwork: incoming ? SAMPLE_ARTWORK + "#" + incoming : "", has_media: true,
                    feeds: {media_history: {state:"ready", value:{items}}},
                    frame: {active:true, dt_ms:32, inputs:[]} });
                return [artImg, backdrop, ...document.querySelectorAll("#wings img[src]")]
                    .map(img => img.src.split("#").pop()).concat(artOut.classList.contains("active"));
            }""", [title, album, incoming, best])

        assert show("A", "", "thumb", "thumb") == ["thumb", "thumb", "b", False]
        assert show("A", "LP", "hd", "hd") == ["hd", "hd", "b", False]
        assert show("A", "LP", "", "hd") == ["hd", "hd", "b", False]
        assert show("A", "LP", "thumb", "hd") == ["hd", "hd", "b", False]
        assert show("B", "LP", "thumb", "hd") == ["hd", "hd", "b", False]


@browser
def test_renamed_cassettes_load_as_custom_pages_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil
    from tempfile import TemporaryDirectory

    design = library.ROOT / "design"
    # A sibling of custom/ has the same relative URLs. Reuse the shared artwork in place,
    # without copying the vendor tree or requiring permission to create links on Windows.
    with TemporaryDirectory(dir=design) as folder:
        custom = Path(folder)
        shutil.copyfile(design / "neos/neos_cassette.html", custom / "my_tape.html")
        shutil.copyfile(design / "widgets/retro_player.html", custom / "my_retro.html")
        monkeypatch.setattr(library, "CUSTOM_DIR", custom)
        monkeypatch.setattr(library, "LIBRARY_DIRS", [custom])
        monkeypatch.setattr(check_module, "SETTLE_S", 0.01)
        assert catalog.cycle_entry_variant("my_tape") == ("my_tape?tint=0", "仅封面")
        for name, title in (("my_tape", "磁带"), ("my_retro", "经典 · 磁带播放")):
            report = check_module.check(name)
            assert report["ok"] and report["has_update"], report["problems"]
            assert report["meta"]["group"] == "custom" and report["meta"]["title"] == title


@browser
def test_custom_page_example_animates_and_accepts_mapped_input(tmp_path: Path, connect) -> None:
    from neos75screen.live.pacing import MAX_FPS

    readme = (library.ROOT / "design/custom/README.md").read_text(encoding="utf-8")
    path = tmp_path / "dial.html"
    path.write_text(readme.split("```html", 1)[1].split("```", 1)[0], encoding="utf-8")
    screen, _, _ = connect(profile="v2-knob")
    runner = runner_module.WidgetRunner([path], screen=screen)
    widget = runner.pages[0]
    with contextlib.closing(cdp.launch(["--allow-file-access-from-files"])) as chrome:
        with contextlib.closing(offline_tab(chrome, str(path))) as tab:
            runner._read_page_attrs(tab, widget)
            assert widget not in runner._fps and runner._max_fps[widget] == MAX_FPS

            def update(t: float) -> float:
                runner._update_tab(tab, {"frame": runner._active_frame(widget, t)})
                return tab.evaluate("() => document.getElementById('needle').getBoundingClientRect().left")

            start = update(1)
            assert update(1.25) == start + 20
            assert runner.page_input("volume", "ccw")
            update(1.5)
            assert update(2) == start
            assert runner.page_input("screen", "press")
            paused = update(2.25)
            assert update(3) == paused
            tab.evaluate("() => { delete window.neos75Update }")
            runner._read_page_attrs(tab, widget)
            assert not runner.page_input("screen", "press")


@browser
@pytest.mark.parametrize("entry", ["neos_cassette", "retro_player"])
def test_cassette_reels_share_the_hub_axes_offline(entry: str) -> None:
    with contextlib.closing(cdp.launch(["--allow-file-access-from-files"])) as chrome:
        with contextlib.closing(offline_tab(chrome, entry)) as tab:
            for pos in (0, 37, 64, 128):
                cdp.update_widget(tab, {"pos": pos, "dur": 128, "has_media": True, "playing": True,
                                        "now": 10000 + pos * 1000})
                # Measure the full circles behind the cropped window, including the core's border.
                errors = tab.evaluate("""() => ['.reelOne', '.reelTwo'].map((selector, i) => {
                    const hub = document.querySelectorAll('.circle')[i];
                    const reel = document.querySelector(selector);
                    const h = hub.getBoundingClientRect(), r = reel.getBoundingClientRect();
                    const t = hub.querySelector('.teethBox').getBoundingClientRect();
                    const s = getComputedStyle(reel, '::after');
                    const px = k => parseFloat(s[k]);
                    const border = s.boxSizing === 'border-box' ? 0 : px('borderLeftWidth');
                    const x = h.x + h.width/2, y = h.y + h.height/2;
                    return [h.width - h.height, r.width - r.height,
                            t.x + t.width/2 - x, t.y + t.height/2 - y,
                            r.x + r.width/2 - x, r.y + r.height/2 - y,
                            r.x + px('left') + px('marginLeft') + px('width')/2 + border - x,
                            r.y + px('top') + px('marginTop') + px('height')/2 + border - y];
                })""")
                assert all(abs(error) < 0.05 for side in errors for error in side), (entry, pos, errors)


@browser
def test_cassette_rotation_stays_in_two_small_regions_offline() -> None:
    from contextlib import closing
    from neos75screen.live import regions, render

    with closing(cdp.launch(["--allow-file-access-from-files"])) as chrome:
        with closing(offline_tab(chrome, "neos_cassette")) as tab:
            previous = None
            for i in range(5):
                # Stay between two time ticks and below one visible step of the tape packs.
                cdp.update_widget(tab, {"now": 10000 + i * 1000 / 12, "pos": 134.1 + i / 12, "dur": 338,
                                        "playing": True, "has_media": True, "artwork_color": "#3278df"})
                frame = render.screenshot_image(tab)
                if previous is not None:
                    assert regions.dirty_regions(previous, frame) == [(128, 144, 32, 32), (320, 144, 32, 32)]
                previous = frame
            # The blue opening must end inside the cream rim, even along its lower edge.
            for cx in (144, 336):
                red, _, blue = frame.getpixel((cx, 160))
                assert blue > red + 20
                for y in range(-22, 22):
                    for x in range(-22, 22):
                        if (x + .5) ** 2 + (y + .5) ** 2 >= 15 ** 2:
                            red, _, blue = frame.getpixel((cx + x, 160 + y))
                            assert blue <= red + 15, (cx + x, 160 + y)


@browser
def test_cover_spectrum_follows_live_style_offline(tmp_path: Path) -> None:
    platter, coverflow, stage = library.resolve(["neos_cover?style=platter", "neos_cover", "neos_cover?style=stage"])
    runner = runner_module.WidgetRunner([platter], out_dir=tmp_path)
    visible = """() => getComputedStyle(document.getElementById('mini-spec')).visibility === 'visible'"""
    with contextlib.closing(cdp.launch(["--allow-file-access-from-files"])) as chrome:
        with contextlib.closing(offline_tab(chrome, platter.name)) as tab:
            tabs = {platter: tab}
            runner._read_page_attrs(tab, platter)
            assert not runner._audio and not tab.evaluate(visible)
            assert tab.evaluate("() => document.querySelectorAll('#mini-spec i').length") == 0
            for widget in (coverflow, stage, coverflow, platter, stage):
                runner._apply_inplace_option_updates([widget], tabs)
                cdp.update_widget(tab, {"playing": True, "has_media": True, "spec": [0.75] * 24})
                assert runner._audio == ({stage} if widget == stage else set())
                assert tab.evaluate(visible) == (widget == stage)
                if widget == stage:
                    assert tab.evaluate("() => document.querySelector('#mini-spec i').offsetHeight") == 18
                cdp.update_widget(tab, {"playing": False})
                assert not tab.evaluate(visible)
                assert tab.evaluate("() => document.getElementById('state').textContent") == "Paused"


@browser
def test_cached_music_pages_follow_track_and_late_artwork_during_animation_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    import base64
    import io
    from types import SimpleNamespace

    from PIL import Image

    from neos75screen.live import render
    from neos75screen.live.providers import ExternalMedia

    now = 100.0
    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr(runner_module, "time", clock)
    media = ExternalMedia(now=clock.monotonic)
    slots = {}

    def cache_page(index: int, jpeg: bytes) -> SimpleNamespace:
        assert len(jpeg) <= screen.cache_slot_bytes
        slots[index] = jpeg
        return SimpleNamespace(shown=True)

    screen = SimpleNamespace(capabilities=SimpleNamespace(host_pages=True, page_cache=True),
                             cache_slot_bytes=18176, cache_page=cache_page)
    pages = library.resolve(["neos_player", "neos_cover?style=platter"])
    runner = runner_module.WidgetRunner(pages, screen=screen)
    centers = [(97, 176), (240, 142)]  # Sleeve and record label.
    with contextlib.closing(cdp.launch(["--allow-file-access-from-files"])) as chrome:
        tabs = {page: offline_tab(chrome, page.name) for page in pages}
        for page, tab in tabs.items():
            runner._read_page_attrs(tab, page)
        # The second cover for B arrives without a change to the track metadata.
        for title, color in [("A", (255, 0, 0)), ("B", (0, 0, 255)), ("B", (0, 255, 0))]:
            raw = io.BytesIO()
            Image.new("RGB", (64, 64), color).save(raw, "PNG")
            media.push({"title": title, "playing": True, "dur": 180,
                        "artwork": "data:image/png;base64," + base64.b64encode(raw.getvalue()).decode()})
            # The visible tab has already received the new cover when the runner checks the cache.
            active = tabs[pages[runner.index]]
            runner._update_tab(active, media.snapshot())
            runner._last_frame = render.screenshot_image(active)
            runner._last_capture = runner._last_frame.tobytes()
            for _ in range(48):
                now += 1 / 12
                runner._changed_at = now
                runner._refresh_cache(tabs, media.snapshot(), 1 / 12, animating=True)

            # Turn away and back without a live frame in between. Only the stored JPEG is visible.
            for index in (1, 0):
                runner._on_page(SimpleNamespace(page=index))
                runner.index = runner._next_index()
                assert runner.index == index
                with Image.open(io.BytesIO(slots[index])) as image:
                    assert image.format == "JPEG" and image.size == (480, 360)
                    pixel = image.getpixel(centers[index])
                    assert max(abs(a - b) for a, b in zip(pixel, color)) < 25, (title, index, pixel, color)


@browser
def test_rotating_artwork_keeps_static_background_off_the_wire() -> None:
    from neos75screen.live import regions, render

    with contextlib.closing(cdp.launch(["--allow-file-access-from-files"])) as chrome:
        with contextlib.closing(offline_tab(chrome, "neos_cover?style=platter")) as tab:
            shown = None
            for i in range(10):
                cdp.update_widget(tab, {"now": 10000 + 250 * i, "playing": True, "has_media": True,
                                        "pos": 65 + 0.25 * i, "dur": 190, "page_label": "Page 10",
                                        "spec": [0.2 if i % 2 else 0.8] * 24})
                frame = render.screenshot_image(tab)
                rects, shown = regions.live_regions(shown, frame)
                if i >= 2:  # Fonts and artwork can still settle after navigation.
                    assert rects and any(x <= 240 < x + w and y <= 142 < y + h for x, y, w, h in rects)


@browser
def test_live_page_state_is_scoped_and_restored(tmp_path, monkeypatch):
    monkeypatch.setenv("NEOS75_HOME", str(tmp_path))
    config = tmp_path / "pages.json"
    entries = ["neos_pet?namespace=other", "neos_arcade?game=breakout"]
    pet, game = library.resolve(entries)
    live = {"active": True, "dt_ms": 0}
    with contextlib.closing(cdp.launch(["--allow-file-access-from-files"])) as chrome:
        tab = chrome.new_page()
        for restart in (False, True):
            with contextlib.closing(Engine(Settings(run_on_start=False), fake=True, config=config,
                                           log_stdout=False)) as engine:
                engine.set_pages(entries)
                runner = runner_module.WidgetRunner([pet, game], out_dir=tmp_path, feeds=engine.feeds,
                                                     feed_policy=engine.feed_policy,
                                                     on_state_patch=engine._on_state_patch)
                for page in (pet, game):
                    runner._resolve_widget_feeds(page, "")
                    assert runner._feed_subs[page]["state"] == ("state:" + page.stem, True)
                tab.goto(pet.url)
                runner._update_tab(tab, {"frame": live}, widget=pet)
                if restart:
                    assert tab.evaluate('() => widgetFeed("state").data.xp') == 58
                    runner._update_tab(tab, {"frame": {**live, "inputs": [{"gesture": "press"}]}}, widget=pet)
                    assert engine.widget_state_get(pet.stem)["data"]["xp"] == 76
                    assert engine.widget_state_get(game.stem)["data"]["breakout"] == 10
                    break
                assert not engine.widget_state_list()
                runner._update_tab(tab, {"frame": {**live, "actions": [{"action": "feed"}]}}, widget=pet)
                assert engine.widget_state_get(pet.stem)["data"]["xp"] == 58
                assert engine.widget_state_list() == [pet.stem]
                tab.goto(game.url)
                runner._update_tab(tab, {"frame": {**live, "actions": [{"action": "primary"}]}}, widget=game)
                for _ in range(12):
                    runner._update_tab(tab, {"frame": {**live, "dt_ms": 64}}, widget=game)
                assert engine.widget_state_get(game.stem)["data"]["breakout"] == 10
                # Neither a preview nor an untrusted page can return an arbitrary patch.
                tab.evaluate("() => { window.screenUpdate = () => ({statePatch: {breakout: 999}}); }")
                runner._update_tab(tab, {"frame": {"active": False}}, widget=game)
                custom = library.Widget(tmp_path / "neos_arcade.html", "namespace=neos_arcade")
                custom.path.write_text('<body data-optional="page.state@1" data-feeds="state:{namespace}">')
                runner._resolve_widget_feeds(custom, "state:{namespace}")
                runner._update_tab(tab, {"frame": live}, widget=custom)
                assert engine.widget_state_get(game.stem)["data"]["breakout"] == 10


@browser
def test_community_page_timing_and_live_options():
    with contextlib.closing(cdp.launch(["--allow-file-access-from-files"])) as chrome:
        tab = chrome.new_page()
        tab.goto(library.resolve(["neos_metronome"])[0].url)
        assert tab.evaluate("""async () => {
            const text = [], dots = [];
            const ctx = document.querySelector("canvas").getContext("2d");
            ctx.fillText = s => text.push(s);
            ctx.arc = (x, y, r) => { if (y === 184 && r > 7) dots.push(x); };
            await neos75SetOptions({bpm: "120", beats: "3"});
            await neos75Update({frame:{active:true, dt_ms:0, actions:[{action:"toggle"}]}});
            for (let i = 0; i < 10; i++) await neos75Update({frame:{active:true, dt_ms:100}});
            return [text[1], text[2], dots[0], dots.at(-1)];
        }""") == ["3 / 4", "120", 198, 282]
        tab.goto(library.resolve(["neos_prompter"])[0].url)
        assert tab.evaluate("""async () => {
            await neos75SetOptions({speed:"55"});
            await neos75Update({frame:{active:true, dt_ms:0, actions:[{action:"toggle"}]}});
            await neos75Update({frame:{active:true, dt_ms:1000}});
            return ["spd","elapsed"].map(id => document.getElementById(id).textContent);
        }""") == ["55 px/s", "00:01"]
        tab.goto(library.resolve(["neos_qrcode"])[0].url)
        assert tab.evaluate("""async () => {
            const c = document.querySelector("canvas"), msgs = [];
            c.getContext("2d").fillText = s => msgs.push(s);
            const prefix = "https://example.org/" + "a".repeat(130);
            await neos75SetOptions({card1_url:prefix+"1"});
            await neos75Update({frame:{actions:[{action:"next"}]}});
            const first = c.toDataURL();
            await neos75SetOptions({card1_url:prefix+"2"});
            const different = first !== c.toDataURL();
            await neos75SetOptions({card1_url:"中".repeat(91)});
            return [different, msgs.length];
        }""") == [True, 2]


@browser
def test_community_plugin_reset_and_sixth_device():
    with contextlib.closing(cdp.launch(["--allow-file-access-from-files"])) as chrome:
        tab = chrome.new_page()
        for name in ("ci_status/ci_status_lamp", "home_assistant/ha_panel", "market_ticker/market_ticker"):
            tab.goto((library.ROOT / "examples" / (name + ".html")).as_uri())
            if name.startswith("home_assistant/"):
                devices = [{"domain": "light", "name": str(i)} for i in range(6)]
                cdp.update_widget(tab, {"feeds": {"home.devices": {"value": {
                    "devices": devices, "selected": 5, "connected": True}}}})
                assert tab.evaluate("() => document.querySelector('.sel .t-name').textContent") == "5"
            cdp.update_widget(tab, {"feeds_reset": True, "feeds": {}})
            assert tab.evaluate("() => document.body.innerText.includes('等待连接')")


@browser
def test_builtin_geometry_and_media_states_offline() -> None:
    from contextlib import closing
    from neos75screen.service.check import SAMPLE

    tape = ".sticker,.stripe,.middle,.window,.circle,.a-side,.c90,.logo,#title,#artist"
    structure = {
        "neos_cassette": tape, "retro_player": tape + ",.bar",
        "hifi_system": ".vu-meter,#eq,.fader,.fader .track",
        "neos_system": ".row,.track,.foot > div,.foot span",
        "neos_pipboy": ".tabs,.limb,.limb-bar,#mascot-sprite,#fx-canvas,.hud-blk",
        "neos_clock": ".bg,.pill,.big",
        "neos_hifi_clock": "svg,#ticks,#nums",
        "neos_hifi_meters": ".vu,.fader,.fader .track",
        "neos_hifi_player": "#title,#artist,#state,.spec,.track,.scale,.tr",
        "neos_hifi_lyrics": "#title,#artist,.spec,.vmeter,.lrc-prev,.lrc-now",
        "neos_cover": "#art-frame,#title,#artist,#state,#track,#mini-spec",
        "neos_pomodoro": "#dial,#digits,#round,#phase,#marks",
        "neos_vu": ".meter,.pivot,#analyzer",
        "neos_worldclock": "#cities,.city,.ribbon,time",
        "neos_onair": "#glass,#sign,#caption",
        "neos_arcade": "canvas",
        "neos_metronome": "canvas",
        "neos_pet": "canvas",
        "neos_prompter": ".viewport,.guide,.top,.foot",
        "neos_qrcode": ".qr-box,canvas,.info",
        "neos_aquarium": "canvas",
        "neos_rain": "canvas",
        "neos_pip": ".stage,.top,.center,.foot",
        "neos_radio": "#v-tuner,#dial-svg,#t-name,#t-vu-bars",
        "neos_keymap": "#knobs,.dial,#volumeTurn,#screenTurn",
        "neos_network": "#rates,#downVal,#upVal,#frame,#scope",
        "neos_agent": "#task,#status,#progress,#bar,#quota",
        "neos_weather": "#temp,#minor,#symbol,#hourly,#chart",
        "neos_calendar": "#date,#days,#next,#at,#event",
        "neos_meeting": "#audio,#mic,#muted,#vol,#network,#scope,#speeds",
        "neos_lyrics": "#shade,#verses,#prev,#middle,#after",
        "neos_typing": "#reading,#unit,footer,#peak,#total,#streak",
        "neos_nixie": ".veil,.ghost,.digits,.sec",
        "neos_media": ".strip,.empty,.badge-row",
        "neos_photo": ".strip,.empty",
        "neos_player": "#title,#artist,#state,.track",
        "hifi_clock": ".clock,.side,.rule,.next,.dial__center",
        "hifi_player": ".panel,.title,.row,.track",
        "retro_clock": ".clock,.base,.display,.row,.col,.glass-tube",
    }
    assert structure.keys() == {p.stem for d in library.LIBRARY_DIRS[:2] for p in d.glob("*.html")}
    cases = {
        "sample_en": {},
        "idle_no_media": {"has_media": False, "playing": False},  # includes stale sample metadata
        "no_artist": {"artist": "", "cpu": 0, "mem": 0, "disk": 0, "net": 0, "temp": 0},
        "empty_title_with_media": {"title": ""},
        "cjk_ja_titles": {"title": "月明かりの帰り道" * 6, "artist": "星の旅人" * 6},
        "extreme_numbers": {"cpu": 100, "gpu": 100, "mem": 100, "disk": 100, "temp": None, "net": 123.4},
    }
    with closing(cdp.launch(["--allow-file-access-from-files"])) as chrome:
        def check_entry(item: tuple[str, str]) -> None:
            entry, selectors = item
            events = []
            with closing(offline_tab(chrome, entry, events)) as tab:
                # Cover slots collapse on missing art. Exercise every metadata case within each
                # layout, explicitly restoring artwork after the idle case clears the cache.
                baselines = {}
                empty = {"artwork": "", "artwork_id": "", "artwork_color": ""}
                samples = [(False, name, {**empty, **row}) for name, row in cases.items()]
                if entry in ("neos_player", "neos_hifi_player", "neos_hifi_lyrics", "neos_cassette", "neos_cover", "neos_lyrics"):
                    art = tab.evaluate("keys => Object.fromEntries(keys.map(key => [key, DATA[key]]))", list(empty))
                    assert art["artwork"]
                    samples.extend((True, name, {**art, **row}) for name, row in cases.items()
                                   if row.get("has_media", True))
                for covered, case, overrides in samples:
                    cdp.update_widget(tab, {**SAMPLE, **overrides, "page_label": "Page 7", "now": 1234567890})
                    boxes = tab.evaluate("""sels => sels.split(',').map(s =>
                        Array.from(document.querySelectorAll(s), e => {
                            const {x,y,width,height} = e.getBoundingClientRect(); return [x,y,width,height];
                        }))""", selectors)
                    assert all(boxes), (entry, selectors)
                    baseline_key = (
                        (covered, tab.evaluate("() => document.getElementById('verses').classList.contains('idle')"))
                        if entry == "neos_lyrics"
                        else covered
                    )
                    assert boxes == baselines.setdefault(baseline_key, boxes), (entry, covered, case, selectors)
                    if entry == "neos_lyrics":
                        lyrics_state = tab.evaluate("""() => ({
                            idle: document.getElementById('verses').classList.contains('idle'),
                            muted: document.getElementById('verses').classList.contains('muted'),
                            headingHidden: document.getElementById('heading').hidden,
                            thumbHasSrc: document.getElementById('thumb').hasAttribute('src'),
                            trackHidden: document.getElementById('track').hidden,
                            lyric: document.getElementById('lyric').textContent,
                        })""")
                        if case == "idle_no_media":
                            assert lyrics_state["idle"] and lyrics_state["headingHidden"] and lyrics_state["trackHidden"]
                            assert not lyrics_state["thumbHasSrc"]
                            assert lyrics_state["lyric"] == "暂无播放"
                        elif case == "sample_en":
                            assert not lyrics_state["idle"] and not lyrics_state["muted"]
                            assert not lyrics_state["headingHidden"] and not lyrics_state["trackHidden"]
                            assert lyrics_state["thumbHasSrc"] == covered
                        elif case in ("no_artist", "empty_title_with_media", "cjk_ja_titles"):
                            assert not lyrics_state["idle"] and lyrics_state["muted"]
                            assert not lyrics_state["headingHidden"] and not lyrics_state["trackHidden"]
                            assert lyrics_state["thumbHasSrc"] == covered
                            assert lyrics_state["lyric"] == "无歌词，请欣赏"
                    if entry == "neos_hifi_player" and covered:
                        # Only the strip artwork changes. Metadata and spectrum must not move.
                        assert boxes == baselines[False], (entry, case, selectors)
                    if entry in ("neos_cassette", "retro_player"):
                        assert tab.evaluate("""() => {
                            const r = s => document.querySelector(s).getBoundingClientRect();
                            const text = document.querySelector(".sticker .artist") ? "#artist" : "#title";
                            const shadow = parseFloat(getComputedStyle(document.querySelector(".middle")).fontSize) / 2;
                            return r("#title").top >= r(".sticker").top && r("#title").left > r(".a-side").right &&
                                r(text).bottom < r(".middle").top - shadow &&
                                r(".middle").bottom + shadow < r(".c90").top;
                        }"""), (entry, case)
                    if case == "idle_no_media" and entry in ("neos_cassette", "neos_player", "neos_hifi_player",
                                                             "neos_cover", "retro_player", "hifi_player"):
                        assert tab.evaluate("""() => {
                            const el = id => document.getElementById(id);
                            const bar = el("bar") || el("prog");
                            return el("pos").textContent === "0:00" && (el("dur") || el("rem")).textContent === "--:--" &&
                                ["", "Nothing playing"].includes(el("artist").textContent) &&
                                (!bar || bar.style.width === "0%") && (!el("tape") || el("tape").style.getPropertyValue("--p") === "0");
                        }"""), entry
                requests = [p for m, p in events if m == "Network.requestWillBeSent"]
                assert not [p["request"]["url"] for p in requests if p["type"] in ("Stylesheet", "Font")
                            and p["request"]["url"].startswith(("http://", "https://"))], entry
                assert not [p for m, p in events if m == "Runtime.exceptionThrown"], entry

        with ThreadPoolExecutor(max_workers=6) as pool:
            for fut in [pool.submit(check_entry, item) for item in structure.items()]:
                fut.result()


@browser
def test_music_cover_variants_and_fallback_offline() -> None:
    """A style change must reuse the last image, and clearing it must restore the entire stock layout."""
    from contextlib import closing

    with closing(cdp.launch(["--allow-file-access-from-files"])) as chrome:
        for entry, option, off in (("neos_player", "", "off"), ("neos_hifi_player", "", "0"),
                                   ("neos_hifi_lyrics", "", "0"),
                                   ("neos_cassette", "stamp", "off"), ("neos_cover", "platter", None)):
            with closing(offline_tab(chrome, entry)) as tab:
                key = "style" if entry == "neos_cover" else "cover"
                opts = {key: option} if option else {}
                change = "opts => window.neos75SetOptions(opts)"
                cdp.update_widget(tab, {"now": 1000, "title": "长歌名" * 14, "artist": "Artist", "playing": False})
                tab.evaluate(change, opts)
                assert tab.evaluate("""() => {
                    const photo = document.querySelector('#artImg, #stampImg');
                    const box = el => el.getBoundingClientRect();
                    return document.body.classList.contains('has-art') && photo.naturalWidth > 0 &&
                        ['title', 'artist'].every(id => {
                            const a = box(photo), b = box(document.getElementById(id));
                            return a.right <= b.left || b.right <= a.left || a.bottom <= b.top || b.bottom <= a.top;
                        });
                }"""), entry
                # Compare actual layout and colours, independent of subpixel antialiasing
                # on the rounded cassette shell when the stamp casts a shadow.
                layout = """() => [...document.querySelectorAll(
                    '#title,#artist,#album,#track,#stamp,.sleeve,.stripe,.circle'
                )].map(el => {
                    const {x, y, width, height} = el.getBoundingClientRect();
                    const s = getComputedStyle(el);
                    return [x, y, width, height, s.fontSize, s.color, s.background, s.borderTopColor];
                })"""
                if off:
                    tab.evaluate(change, {key: off})
                    original = tab.evaluate(layout)
                    tab.evaluate(change, opts)
                    assert tab.evaluate(layout) != original, entry
                if entry == "neos_hifi_player":
                    assert tab.evaluate("""() => {
                        const art = artImg.getBoundingClientRect();
                        const strip = document.querySelector('.strip').getBoundingClientRect();
                        const spectrum = document.querySelector('.spec').getBoundingClientRect();
                        return art.left <= strip.left && art.right >= strip.right &&
                            art.top === spectrum.top && art.right <= Math.floor(spectrum.left / 16) * 16;
                    }""")
                if entry == "neos_player":
                    assert tab.evaluate("""() => {
                        const disc = document.querySelector('.vinyl').getBoundingClientRect();
                        const sleeve = artImg.getBoundingClientRect();
                        const exposed = (disc.right - sleeve.right) / disc.width;
                        return Math.abs(exposed - 0.42) < 0.005 &&
                            labelImg.getBoundingClientRect().right > sleeve.right &&
                            disc.right < document.getElementById('title').getBoundingClientRect().left &&
                            labelImg.naturalWidth > 0 && labelImg.src === artImg.src;
                    }""")
                    tab.evaluate(change, {"cover": "card"})
                    assert tab.evaluate("() => !labelImg.hasAttribute('src') && artImg.naturalWidth > 0")
                    tab.evaluate(change, opts)
                if entry in ("neos_cover", "neos_player"):
                    rotation = "() => getComputedStyle(document.querySelector('#disc, #artImg')).transform"
                    start = tab.evaluate(rotation)
                    cdp.update_widget(tab, {"now": 1200, "playing": True})
                    cdp.update_widget(tab, {"now": 1300})
                    moving = tab.evaluate(rotation)
                    assert moving != start
                    if entry == "neos_cover":
                        # Rotation expands the bounding box, but keeps its centre and the label diameter.
                        assert tab.evaluate("""() => {
                            const disc = document.querySelector('.vinyl').getBoundingClientRect();
                            const art = artImg.getBoundingClientRect();
                            return Math.abs(artImg.offsetWidth / disc.width - 0.68) < 0.005 &&
                                artImg.offsetWidth === artImg.offsetHeight &&
                                Math.abs(art.x + art.width / 2 - disc.x - disc.width / 2) < 0.01 &&
                                Math.abs(art.y + art.height / 2 - disc.y - disc.height / 2) < 0.01 &&
                                !document.querySelector('#spindle')?.offsetWidth;
                        }""")
                    cdp.update_widget(tab, {"now": 1500, "playing": False})
                    cdp.update_widget(tab, {"now": 2500})
                    assert tab.evaluate(rotation) == moving
                    cdp.update_widget(tab, {"now": 9500, "playing": True})
                    assert tab.evaluate(rotation) == moving
                    cdp.update_widget(tab, {"now": 9600})
                    assert tab.evaluate(rotation) != moving
                    cdp.update_widget(tab, {"now": 9700, "playing": False})
                    if entry == "neos_cover":
                        tab.evaluate(change, {"style": "stage"})
                        assert tab.evaluate("() => [artImg.offsetWidth, artImg.offsetHeight]") == [252, 252]
                        tab.evaluate(change, opts)
                cdp.update_widget(tab, {"artwork": "", "artwork_id": "", "artwork_color": ""})
                assert tab.evaluate("""() => !document.body.classList.contains('has-art') &&
                    !document.querySelector('#artImg[src], #labelImg[src], #stampImg[src], #backdrop[src]')"""), entry
                if off:
                    assert tab.evaluate(layout) == original, entry


@browser
def test_cassette_stamp_and_tint_switch_independently_offline() -> None:
    stock, first, second = "rgb(253, 97, 57)", "rgb(18, 52, 86)", "rgb(52, 86, 120)"
    appearance = """() => [
        document.getElementById('stamp').offsetWidth > 0,
        getComputedStyle(document.querySelector('.stripe')).borderTopColor
    ]"""
    change = "opts => window.neos75SetOptions(opts)"
    with contextlib.closing(cdp.launch(["--allow-file-access-from-files"])) as chrome:
        with contextlib.closing(offline_tab(chrome, "neos_cassette")) as tab:
            cdp.update_widget(tab, {"playing": False, "artwork_color": "#123456"})
            assert tab.evaluate(appearance) == [True, first]
            for opts, stamp, stripe in (
                ({"cover": "1", "tint": "1"}, True, first),
                ({"cover": "1", "tint": "0"}, True, stock),
                ({"cover": "0", "tint": "0"}, False, stock),
                ({"cover": "0", "tint": "1"}, False, first),
                ({"tint": "0"}, True, stock),
            ):
                tab.evaluate(change, opts)
                assert tab.evaluate(appearance) == [stamp, stripe], opts

            # The host may send a colour change without resending the image.
            tab.evaluate(change, {"cover": "0"})
            assert tab.evaluate(appearance) == [False, first]
            cdp.update_widget(tab, {"artwork_color": "#345678"})
            assert tab.evaluate(appearance) == [False, second]
            tab.evaluate(change, {})
            assert tab.evaluate(appearance) == [True, second]
            assert tab.evaluate("() => document.getElementById('stampImg').naturalWidth > 0")
            # Even with a stale colour, missing artwork must restore the original tape.
            cdp.update_widget(tab, {"artwork": "", "artwork_id": ""})
            assert tab.evaluate(appearance) == [False, stock]
            tab.evaluate(change, {"cover": "0"})
            assert tab.evaluate(appearance) == [False, stock]

        for legacy, stamp, stripe in (("stamp", True, stock), ("off", False, stock), ("theme", True, first)):
            with contextlib.closing(offline_tab(chrome, f"neos_cassette?cover={legacy}")) as tab:
                cdp.update_widget(tab, {"playing": False, "artwork_color": "#123456"})
                assert tab.evaluate(appearance) == [stamp, stripe], legacy


@browser
def test_cassette_platform_fonts_offline() -> None:
    from contextlib import closing

    cases = (
        ("Moonlight", "Moonlight", "Shadows Into Light", "Shadows Into Light"),
        ("春风", "春风", "Yozai", "Yozai"),
        ("春の月", "春月", "Yozai", "Yozai"),
        ("Lemon", "米津玄師", "Shadows Into Light", "Yozai"),
        ("さよーならまたいつか！", "米津玄师", "Yozai", "Yozai"),
        ("感電", "米津玄師", "Yozai", "Yozai"),
        ("紅蓮華", "LiSA", "Yozai", "Shadows Into Light"),
        ("富士山下", "陳奕迅", "Yozai", "Yozai"),
    )
    with closing(cdp.launch(["--allow-file-access-from-files"])) as chrome:
        for entry in ("neos_cassette", "retro_player"):
            with closing(offline_tab(chrome, entry)) as tab:
                tab.send("DOM.enable")
                tab.send("CSS.enable")
                root = tab.send("DOM.getDocument")["root"]["nodeId"]
                for title, artist, title_font, artist_font in cases:
                    cdp.update_widget(tab, {"has_media": True, "title": title, "artist": artist})
                    expected = {"#title": title_font, ".c90": "Lato"}
                    if entry == "retro_player":
                        expected["#pos"] = "VT323"
                        if title == "春の月":
                            expected["#artist"] = "DotGothic16"
                    else:
                        expected["#artist"] = artist_font
                    for selector, family in expected.items():
                        node = tab.send("DOM.querySelector", {"nodeId": root, "selector": selector})["nodeId"]
                        fonts = tab.send("CSS.getPlatformFontsForNode", {"nodeId": node})["fonts"]
                        assert fonts and all(f["isCustomFont"] and family in f["familyName"]
                                             for f in fonts if f["glyphCount"]), (entry, title, artist, selector, fonts)


def test_media_session_closure_resets_snapshot_and_local_clock() -> None:
    import asyncio
    from types import SimpleNamespace
    from neos75screen.live.providers import MediaProvider

    provider = MediaProvider()
    from neos75screen.live.platform_win import WindowsMediaSource

    provider._publish({"title": "Old", "pos": 134, "dur": 338, "playing": True}, "ok")
    row = asyncio.run(WindowsMediaSource().sample(SimpleNamespace(get_current_session=lambda: None)))
    provider._publish(row, "not_running")
    assert provider.snapshot() == {"title": "", "artist": "", "album": "", "app": "", "pos": 0, "dur": 0,
                                   "playing": False, "has_media": False,
                                   "artwork": "", "artwork_id": "", "artwork_color": ""}


@browser
def test_check_reports_offline_font_and_idle_only_problems(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from neos75screen.service.check import check
    monkeypatch.setattr(check_module, "SETTLE_S", 0.01)

    path = tmp_path / "idle_check.html"
    path.write_text("""<link rel="stylesheet" href="http://127.0.0.1:1/fonts.css">
        <body><script>window.neos75Update = d => {
            if (!d.has_media) document.body.style.width = "600px";
        };</script></body>""", encoding="utf-8")
    report = check(str(path))
    assert any("离线" in w and "/fonts.css" in w for w in report["warnings"])
    assert any("idle content is" in w for w in report["warnings"])
    assert not any("idle content" in w for w in check(str(path), sample_overrides={})["warnings"])
    path.write_text("<body><script>window.neos75Update=d=>{if(!d.has_media)throw Error('idle failed')}</script>")
    assert any("idle failed" in p for p in check(str(path))["problems"])


@browser
def test_preview_endpoint_renders_and_caches(home: Path) -> None:
    from neos75screen.service.preview import Previewer
    previewer = Previewer(home / "previews", log=lambda *_: None)
    engine = Engine(Settings(run_on_start=False), fake=True, config=home / "pages.json", previewer=previewer,
                    log_stdout=False)
    svc = Service(engine, port=0, discovery=home / "service.json", poll_interval=0.01)
    thread = svc.start_background()
    try:
        api = wait_for(lambda: (home / "service.json").exists() and Client.discover(home / "service.json"), timeout=5)
        png = api.preview("neos_clock", width=240)
        assert png[:4] == b"\x89PNG"
        from PIL import Image
        import io
        assert Image.open(io.BytesIO(png)).size == (240, 180)
        # The API can return the thumbnail before the worker's done callback
        # atomically publishes the full-size PNG.
        cached = wait_for(lambda: list((home / "previews").glob("*.png")), timeout=5)
        assert len(cached) == 1
        with Image.open(cached[0]) as full:
            assert full.size == (480, 360)
        with pytest.raises(ApiFailure) as err:
            api.preview("nope")
        assert err.value.status == 404
    finally:
        svc.shutdown()
        thread.join(15)


# --- neos75ctl -------------------------------------------------------------------------------------------

def run_cli(capsys: pytest.CaptureFixture, *argv: str) -> tuple[int, object]:
    code = ctl.main(["--json", *argv] if argv[0] != "--text" else list(argv[1:]))
    out = capsys.readouterr().out
    try:
        return code, json.loads(out)
    except ValueError:
        return code, out


def test_cli_pages_without_a_service_edit_the_file(home: Path, capsys: pytest.CaptureFixture) -> None:
    code, status = run_cli(capsys, "status")
    assert code == 0 and status["service"] is None
    code, pages = run_cli(capsys, "pages", "set", "neos_clock,neos_system", "neos_player")
    assert code == 0 and [p["entry"] for p in pages] == ["neos_clock", "neos_system", "neos_player"]
    code, pages = run_cli(capsys, "pages", "add", "neos_nixie", "--at", "8")
    assert [p["entry"] for p in pages] == ["neos_clock", "neos_nixie", "neos_system", "neos_player"]
    code, pages = run_cli(capsys, "pages", "move", "Page 10", "7")
    assert [p["entry"] for p in pages][0] == "neos_player"
    code, pages = run_cli(capsys, "pages", "remove", "neos_nixie")
    assert "neos_nixie" not in [p["entry"] for p in pages]
    code, pages = run_cli(capsys, "pages", "add", "neos_photo")
    code, pages = run_cli(capsys, "pages", "options", "10", "src=D:/a.jpg", "full=1")
    assert pages[3]["entry"] == "neos_photo?src=D:/a.jpg&full=1"
    code, pages = run_cli(capsys, "pages", "options", "10", "full=")
    assert pages[3]["entry"] == "neos_photo?src=D:/a.jpg"
    assert library.load(home / "pages.json")[3] == "neos_photo?src=D:/a.jpg"


def test_cli_pages_use_display_numbers_offline(home: Path, capsys: pytest.CaptureFixture) -> None:
    Settings(skip_stock_pages=True).save()
    code, pages = run_cli(capsys, "pages", "set", "neos_clock", "neos_system")
    assert code == 0 and [p["position"] for p in pages] == [1, 2]
    code, pages = run_cli(capsys, "pages", "move", "Page 2", "1")
    assert code == 0 and pages[0]["entry"] == "neos_system"
    code, status = run_cli(capsys, "status")
    assert code == 0 and status["pages"][0]["label"] == "Page 1"
    code, error = run_cli(capsys, "pages", "remove", "7")
    assert code == ctl.EXIT_USAGE and "Page 1..Page 2" in error["error"]


def test_page_numbers_follow_effective_cycle(service, capsys: pytest.CaptureFixture) -> None:
    svc, api = service
    api.put("/api/settings", {"skip_stock_pages": True})
    pages = api.put("/api/pages", {"pages": ["neos_clock"] * 6 + ["neos_system", "neos_player"]})
    assert [p["label"] for p in pages] == [f"Page {n}" for n in range(1, 9)]
    code, pages = run_cli(capsys, "pages", "remove", "7")
    assert code == 0 and pages[0]["entry"] == "neos_clock" and pages[6]["entry"] == "neos_player"
    svc.engine.device_info = {"capabilities": {"knob_takeover": False}}
    svc.engine._set_device("connected")
    code, pages = run_cli(capsys, "pages")
    assert code == 0 and pages[0]["label"] == "Page 7" and pages[-1]["position"] == 13
    assert api.get("/api/settings")["skip_stock_pages"] is True


def test_cli_errors_are_json_with_exit_codes(home: Path, capsys: pytest.CaptureFixture) -> None:
    code, err = run_cli(capsys, "pages", "set", "nope")
    assert code == ctl.EXIT_USAGE and "unknown widget" in err["error"]
    code, err = run_cli(capsys, "pages", "remove", "20")
    assert code == ctl.EXIT_USAGE and "Page 7" in err["error"]
    code, err = run_cli(capsys, "start")
    assert code == ctl.EXIT_NO_SERVICE and "neos75d" in err["error"]
    code, err = run_cli(capsys, "knob", "next")
    assert code == ctl.EXIT_NO_SERVICE


def test_cli_through_the_service(service, capsys: pytest.CaptureFixture) -> None:  # noqa: ANN001
    _, api = service
    code, status = run_cli(capsys, "status")
    assert code == 0 and status["service"]["fake"] is True and status["runner"]["state"] == "stopped"
    code, widgets = run_cli(capsys, "widgets", "--group", "neos")
    assert code == 0 and {w["group"] for w in widgets} == {"neos"} and len(widgets) >= 9
    code, music = run_cli(capsys, "widgets", "--category", "music")
    assert code == 0 and {w["category"] for w in music} == {"music"}
    assert "neos_player" in {w["name"] for w in music} and "hifi_player" in {w["name"] for w in music}
    code, by_cat_text = run_cli(capsys, "widgets", "--search", "效率状态")
    assert code == 0 and "neos_pomodoro" in {w["name"] for w in by_cat_text}
    code, pages = run_cli(capsys, "pages", "set", "neos_cassette", "neos_clock")
    assert [p["entry"] for p in api.get("/api/pages")] == ["neos_cassette", "neos_clock"]
    code, settings = run_cli(capsys, "settings", "interval=0.5", "run_on_start=false")
    assert settings["interval"] == 0.5 and settings["run_on_start"] is False
    code, err = run_cli(capsys, "knob", "next")
    assert code == ctl.EXIT_ERROR and "start the runner" in err["error"]
    code, text = run_cli(capsys, "--text", "status")
    assert code == 0 and "Page 7" in text and "neos_cassette" in text


def test_cli_new_page_from_the_template(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    folder = tmp_path / "custom"
    code, made = run_cli(capsys, "new", "my_cpu", "--title", "我的 CPU", "--folder", str(folder))
    assert code == 0 and Path(made["path"]).is_file()
    info = catalog.describe("my_cpu", Path(made["path"]))
    assert info["adaptive"] and "data-fps" not in Path(made["path"]).read_text(encoding="utf-8")
    assert info["title"] == "我的 CPU" and info["options"][0]["key"] == "label"
    code, err = run_cli(capsys, "new", "my_cpu", "--folder", str(folder))
    assert code == ctl.EXIT_USAGE and "exists" in err["error"]
    code, err = run_cli(capsys, "new", "neos_clock", "--folder", str(folder))
    assert code == ctl.EXIT_USAGE and "already exists" in err["error"]
    code, err = run_cli(capsys, "new", "9bad name")
    assert code == ctl.EXIT_USAGE


@browser
def test_cli_check_reports_a_good_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                       capsys: pytest.CaptureFixture) -> None:
    monkeypatch.setattr(check_module, "SETTLE_S", 0.01)
    code, report = run_cli(capsys, "check", "neos_clock", "-o", str(tmp_path / "clock.png"))
    assert code == 0 and report["ok"] and report["has_update"] and (tmp_path / "clock.png").stat().st_size > 1000


@browser
def test_check_reports_declared_and_effective_fps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(check_module, "SETTLE_S", 0.01)
    page = tmp_path / "speed.html"
    page.write_text('<body data-fps="12" data-max-fps="60"></body>', encoding="utf-8")
    report = check_module.check(str(page))
    assert report["body"]["fps"] == "12" and report["body"]["max_fps"] == "60"
    assert report["meta"]["fps"] == 12 and report["meta"]["max_fps"] == 60


@browser
def test_cli_check_reports_script_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                         capsys: pytest.CaptureFixture) -> None:
    monkeypatch.setattr(check_module, "SETTLE_S", 0.01)
    bad = tmp_path / "bad.html"
    bad.write_text("<html><body><script>window.neos75Update = d => { throw new Error('boom') }</script></body></html>",
                   encoding="utf-8")
    code, report = run_cli(capsys, "check", str(bad))
    assert code == ctl.EXIT_ERROR and not report["ok"] and any("boom" in p for p in report["problems"])


def test_knob_from_the_pc_on_the_keyboard(home: Path) -> None:
    """Without --fake the knob turns through Screen.inject_knob when the firmware can (HELLO test_knob)."""
    from types import SimpleNamespace
    engine = Engine(Settings(run_on_start=False), fake=False, config=home / "pages.json", log_stdout=False)
    try:
        with pytest.raises(RuntimeError):
            engine.turn_knob(1)                       # no screen yet
        steps: list[int] = []
        screen = SimpleNamespace(capabilities=SimpleNamespace(test_knob=True), inject_knob=steps.append)
        engine._screen = screen
        engine.turn_knob(1); engine.turn_knob(-1)
        assert steps == [1, -1]
        with pytest.raises(PermissionError):
            engine.turn_knob(0)                       # a press is fake-device only
        with pytest.raises(ValueError):
            engine.turn_knob(2)
        screen.capabilities.test_knob = False
        with pytest.raises(PermissionError):
            engine.turn_knob(1)                       # older firmware
        assert steps == [1, -1]
        local_steps = []
        engine._runner = SimpleNamespace(skip_stock_pages=True, step_page=local_steps.append)
        engine.turn_knob(-1)                          # bypass firmware injection in the shared slot
        assert local_steps == [-1] and steps == [1, -1]
    finally:
        engine._runner = None
        engine._screen = None
        engine.close()


def test_previews_serve_the_cache_and_refresh_stale_ones_in_the_background(tmp_path: Path, monkeypatch) -> None:  # noqa: ANN001
    """A cached preview is returned at once; an old one too, and it is rendered again behind the scenes."""
    import io as _io
    import os as _os
    import time as _time

    from PIL import Image as _Image

    from neos75screen.service import preview as pv

    renders: list[tuple[str, int]] = []

    def fake_work(self) -> None:  # noqa: ANN001 - stands in for the browser worker
        while True:
            priority, _, item = self._queue.get()
            if item is None:
                return
            widget, label, data, future = item
            if future.set_running_or_notify_cancel():
                renders.append((widget.name, priority))
                out = _io.BytesIO(); _Image.new("RGB", (480, 360), (len(renders), 0, 0)).save(out, "PNG")
                future.set_result(out.getvalue())

    monkeypatch.setattr(pv.Previewer, "_work", fake_work)
    p = pv.Previewer(tmp_path)
    try:
        first = p.render("neos_clock")
        assert renders == [("neos_clock", pv.WAIT)]
        wait_for(lambda: list(tmp_path.glob("*.png")), timeout=5)
        assert p.render("neos_clock") == first and len(renders) == 1          # cached: no render
        cached = next(tmp_path.glob("*.png"))
        old = _time.time() - pv.REFRESH_S - 10
        _os.utime(cached, (old, old))
        assert p.render("neos_clock") == first                                 # stale: served at once...
        wait_for(lambda: cached.stat().st_mtime > old + 5, timeout=5)          # ...and refreshed behind
        assert renders[-1] == ("neos_clock", pv.REFRESH) and cached.read_bytes() != first
        assert p.warm([("neos_clock", "Page 7"), ("neos_system", "Page 8"), ("no_such_page", "x")]) == 1
        wait_for(lambda: renders[-1] == ("neos_system", pv.WARM), timeout=5)
    finally:
        p.close()


def test_knob_settings_api(service, home: Path) -> None:  # noqa: ANN001
    svc, api = service
    data = api.get("/api/knobs")
    assert data["config"]["screen"]["cw"] == {"action": "default"} and data["config"]["enabled"] is True
    assert {"keys", "run", "page_next"} <= {a["id"] for a in data["catalog"]["actions"]}
    assert data["status"]["hook"] is False and data["status"]["takeover"] is False
    saved = api.put("/api/knobs", {"config": {"screen": {"cw": "page_prev", "ccw": "page_next"}}})
    assert saved["config"]["screen"]["cw"] == {"action": "page_prev"}
    assert json.loads((home / "knobs.json").read_text(encoding="utf-8"))["screen"]["ccw"] == {"action": "page_next"}
    with pytest.raises(ApiFailure) as err:
        api.put("/api/knobs", {"config": {"volume": {"cw": {"action": "keys", "keys": "ctrl+nope"}}}})
    assert err.value.status == 400
    assert svc.engine.knobs.config["screen"]["cw"] == {"action": "page_prev"}   # the bad one changed nothing


def test_screen_knob_turns_mapped_on_the_fake_screen(home: Path, monkeypatch) -> None:
    """Without the runner: the engine's knob mapper takes the fake screen's knob over and pages backwards."""
    from neos75screen import knobmap
    from neos75screen.screen import Screen
    from neos75screen.transport import MockTransport

    monkeypatch.setattr(knobmap, "PC_INPUT_SUPPORTED", True)  # simulate a host that supports takeover
    engine = Engine(Settings(run_on_start=False), fake=True, config=home / "pages.json", log_stdout=False)
    try:
        engine.set_knob_settings({"screen": {"cw": "page_prev", "ccw": "page_next"}})
        fake_module = engine._fake_module or __import__("neos75screen.service.engine", fromlist=["x"])._load_fake_module()
        fake = fake_module.FakeScreen(profile="v2-knob", host_pages=True, knob_takeover=True)
        transport = MockTransport(fake)
        fake.attach(transport)
        screen = Screen.open(transport)
        screen.on_knob(engine._on_knob)
        screen.enter()
        screen.set_pages(3)
        engine._screen, engine._fake_device = screen, fake
        engine.knobs.screen_session()
        wait_for(lambda: fake.takeover, timeout=5)
        fake.knob(-1)                                    # counter-clockwise: mapped to "next page"
        wait_for(lambda: fake.host_page == 1, timeout=5)
        fake.knob(+1)
        wait_for(lambda: fake.host_page == 0, timeout=5)
        engine.set_knob_settings(knobmap.default_config())
        wait_for(lambda: not fake.takeover, timeout=5)
        fake.knob(+1)                                    # stock paging again
        wait_for(lambda: fake.host_page == 1, timeout=5)
        screen.close()
        fake.stop()
    finally:
        engine._screen = engine._fake_device = None
        engine.close()


def test_thumbnail_passthrough_lru_and_preview_etag(home: Path, monkeypatch) -> None:  # noqa: ANN001
    import io as _io
    from PIL import Image as _Image
    from neos75screen.service import preview as pv

    buf = _io.BytesIO()
    _Image.new("RGB", (480, 360), (20, 40, 60)).save(buf, "PNG")
    png = buf.getvalue()
    # Full-width request returns the exact bytes without decoding
    assert pv.thumbnail(png, 480) is png
    small1 = pv.thumbnail(png, 240)
    small2 = pv.thumbnail(png, 240)
    assert small1 is small2 and _Image.open(_io.BytesIO(small1)).size == (240, 180)

    def fake_work(self) -> None:  # noqa: ANN001
        while True:
            _, _, item = self._queue.get()
            if item is None:
                return
            _, _, _, future = item
            if future.set_running_or_notify_cancel():
                future.set_result(png)

    monkeypatch.setattr(pv.Previewer, "_work", fake_work)
    previewer = pv.Previewer(home / "previews", log=lambda *_: None)
    engine = Engine(Settings(run_on_start=False), fake=True, config=home / "pages.json", previewer=previewer,
                    log_stdout=False)
    svc = Service(engine, port=0, discovery=home / "service.json", poll_interval=0.01)
    thread = svc.start_background()
    try:
        req1 = urllib.request.Request(f"http://127.0.0.1:{svc.port}/api/preview?entry=neos_clock&width=240",
                                      headers={"X-Neos75-Token": svc.token})
        with urllib.request.urlopen(req1, timeout=5) as resp:
            etag = resp.headers.get("ETag")
            assert resp.status == 200 and etag
        req2 = urllib.request.Request(f"http://127.0.0.1:{svc.port}/api/preview?entry=neos_clock&width=240",
                                      headers={"X-Neos75-Token": svc.token, "If-None-Match": etag})
        assert _raw(svc.port, "/api/preview?entry=neos_clock&width=240",
                    {"X-Neos75-Token": svc.token, "If-None-Match": etag}) == 304
    finally:
        svc.shutdown()
        thread.join(10)


def test_catalog_describe_cache_invalidates_on_edit(tmp_path: Path) -> None:
    page = tmp_path / "cached_widget.html"
    page.write_text('<!doctype html><html><head><meta name="neos75:title" content="V1"></head><body></body></html>',
                    encoding="utf-8")
    assert catalog.describe("cached_widget", page, [tmp_path])["title"] == "V1"
    assert catalog.describe("cached_widget", page, [tmp_path])["title"] == "V1"
    page.write_text('<!doctype html><html><head><meta name="neos75:title" content="Updated Title"></head><body></body></html>',
                    encoding="utf-8")
    assert catalog.describe("cached_widget", page, [tmp_path])["title"] == "Updated Title"


def test_keycodes_parse_supports_hex_names_combos_and_specials() -> None:
    from neos75screen import keycodes
    assert keycodes.parse("0x0004") == 0x0004
    assert keycodes.parse("4") == 4
    assert keycodes.parse("A") == 0x0004
    assert keycodes.parse("esc") == 0x0029
    assert keycodes.parse("Mute") == 0x00A8
    assert keycodes.parse("LCD+") == keycodes.QK_KB + 15
    assert keycodes.parse("NO") == 0x0000
    assert keycodes.parse("TRNS") == 0x0001
    assert keycodes.parse("M1") == keycodes.QK_MACRO
    assert keycodes.parse("MACRO1") == keycodes.QK_MACRO
    assert keycodes.parse("M16") == keycodes.QK_MACRO + 15
    assert keycodes.parse("Mouse1") == 0x00D1
    assert keycodes.parse("TD1") == keycodes.QK_TAP_DANCE
    assert keycodes.parse("MO(1)") == keycodes.QK_MOMENTARY + 1
    assert keycodes.parse("Ctrl+C") == (0x0100 | 0x06)
    assert keycodes.parse("Ctrl+Shift+T") == (0x0300 | 0x17)
    with pytest.raises(ValueError):
        keycodes.parse("no_such_key_xyz")


def test_cli_custom_pages_lifecycle_and_layouts(home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                capsys: pytest.CaptureFixture) -> None:
    custom_dir = tmp_path / "custom_dir"
    extra_dir = tmp_path / "extra_dir"
    extra_dir.mkdir()
    monkeypatch.setattr(library, "CUSTOM_DIR", custom_dir)
    monkeypatch.setattr(library, "LIBRARY_DIRS", [library.ROOT / "design" / "neos",
                                                  library.ROOT / "design" / "widgets", custom_dir])

    code, info = run_cli(capsys, "custom", "dir")
    assert code == 0 and info["custom_dir"] == str(custom_dir)

    code, made_full = run_cli(capsys, "new", "my_full", "--title", "全底图", "--layout", "full", "--fps", "5", "--audio")
    assert code == 0 and made_full["layout"] == "full" and Path(made_full["path"]).is_file()
    html_full = Path(made_full["path"]).read_text(encoding="utf-8")
    assert 'data-fps="5"' in html_full and "data-audio" in html_full and "page1_bg.jpg" in html_full

    code, made_blank = run_cli(capsys, "custom", "new", "my_blank", "--title", "画布", "--layout", "blank")
    assert code == 0 and 'data-pill="off"' in Path(made_blank["path"]).read_text(encoding="utf-8")

    code, listed = run_cli(capsys, "custom", "list")
    assert code == 0 and {p["name"] for p in listed["pages"]} == {"my_full", "my_blank"}

    code, _ = run_cli(capsys, "pages", "set", "neos_clock", "my_full")
    assert code == 0
    code, replaced = run_cli(capsys, "pages", "replace", "7", "neos_system")
    assert code == 0 and [p["entry"] for p in replaced] == ["neos_system", "my_full"]

    # Deleting a page still in the cycle refuses without --force, succeeds with --force
    code, err = run_cli(capsys, "custom", "delete", "my_full")
    assert code == ctl.EXIT_USAGE and "--force" in err["error"]
    code, deleted = run_cli(capsys, "custom", "delete", "my_full", "--force")
    assert code == 0 and deleted["removed_from_cycle"] == 1 and not Path(made_full["path"]).exists()
    assert library.load(home / "pages.json") == ["neos_system"]

    # Extra dirs management
    code, added = run_cli(capsys, "custom", "dirs", "add", str(extra_dir))
    assert code == 0 and str(extra_dir.resolve()) in added["extra_dirs"]
    code, removed = run_cli(capsys, "custom", "dirs", "remove", str(extra_dir))
    assert code == 0 and removed["extra_dirs"] == []

    # Offline status exposes paths
    code, status = run_cli(capsys, "status")
    assert code == 0 and status["paths"]["custom_dir"] == str(custom_dir)


def test_swap_current_bindings(service):
    _, api = service
    path = "/api/keyboard/via"
    old = api.get(path)["keymap"]
    pair = {"layer": 1, "first": {"row": 0, "col": 10, "code": old[1][0][10]},
            "second": {"row": 0, "col": 9, "code": old[1][0][9]}}
    assert api.put(path + "/swap", pair) == {"ok": True}
    old[1][0][9], old[1][0][10] = old[1][0][10], old[1][0][9]
    assert api.get(path)["keymap"] == old
    with pytest.raises(ApiFailure):
        api.put(path + "/swap", pair)


def test_cli_kb_full_via_and_vial_coverage(service, capsys: pytest.CaptureFixture) -> None:  # noqa: ANN001
    code, status = run_cli(capsys, "status")
    assert code == 0 and "paths" in status and "custom_dir" in status["paths"]

    code, kb = run_cli(capsys, "kb", "status")
    assert code == 0 and kb["simulated"] is True and kb["layers"] >= 2

    code, cat = run_cli(capsys, "kb", "catalog", "--section", "effects", "--search", "呼吸")
    assert code == 0 and any(e["id"] == 6 for e in cat["effects"])

    code, bat = run_cli(capsys, "kb", "battery")
    assert code == 0 and "battery" in bat

    code, key = run_cli(capsys, "kb", "key", "0", "3", "1", "B")
    assert code == 0 and key["code"] == 0x0005

    code, bad = run_cli(capsys, "kb", "key", "0", "3", "1", "0x7C00")
    assert code == ctl.EXIT_ERROR and "error" in bad

    code, kn = run_cli(capsys, "kb", "knob", "0", "volume", "cw", "Vol+")
    assert code == 0 and kn["code"] == 0x00A9

    code, light = run_cli(capsys, "kb", "lighting", "brightness=180", "effect=纯色", "speed=100")
    assert code == 0 and light["brightness"] == 180 and light["effect"] == 2
    code, light_read = run_cli(capsys, "kb", "lighting")
    assert code == 0 and light_read["brightness"] == 180

    code, sys_set = run_cli(capsys, "kb", "system", "sleep", "15")
    assert code == 0 and sys_set["item"] == 7 and sys_set["value"] == 15
    code, sys_list = run_cli(capsys, "kb", "system")
    assert code == 0 and any(i["item"] == 7 and i["value"] == 15 for i in sys_list)

    code, mac = run_cli(capsys, "kb", "macros", "set", "0", '[{"type":"text","text":"hi"},{"type":"tap","code":40}]')
    assert code == 0 and mac["macros"][0][0] == {"type": "text", "text": "hi"}
    code, mac_show = run_cli(capsys, "kb", "macros", "show")
    assert code == 0 and mac_show["macros"][0][0]["text"] == "hi"
    code, mac_clr = run_cli(capsys, "kb", "macros", "clear", "0")
    assert code == 0 and mac_clr["macros"][0] == []

    code, td = run_cli(capsys, "kb", "tapdance", "set", "0", "tap=Esc", "hold=LCtrl", "term=220")
    assert code == 0 and td["tap"] == 0x0029 and td["hold"] == 0x00E0 and td["term"] == 220
    code, td_show = run_cli(capsys, "kb", "tapdance", "show")
    assert code == 0 and td_show["tap_dances"][0]["term"] == 220
    code, td_clr = run_cli(capsys, "kb", "tapdance", "clear", "0")
    assert code == 0 and td_clr["tap"] == 0

    code, lbl = run_cli(capsys, "kb", "label", "macros", "0", "问候")
    assert code == 0 and lbl["macros"]["0"] == "问候"
    code, lbl_clr = run_cli(capsys, "kb", "label", "macros", "0")
    assert code == 0 and "0" not in lbl_clr["macros"]

    code, restored = run_cli(capsys, "kb", "restore")
    assert code == 0 and restored["changed"] >= 1


@browser
def test_cli_check_detects_broken_image_and_bad_options_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                             capsys: pytest.CaptureFixture) -> None:
    monkeypatch.setattr(check_module, "SETTLE_S", 0.01)
    bad = tmp_path / "broken_img.html"
    bad.write_text(
        '<!doctype html><html><head><meta name="neos75:options" content="not-json"></head>'
        '<body><img src="./does_not_exist_12345.png"><script>window.neos75Update = () => {};</script></body></html>',
        encoding="utf-8",
    )
    code, report = run_cli(capsys, "check", str(bad), "--data", '{"cpu":99}')
    assert code == ctl.EXIT_ERROR and not report["ok"]
    assert any("neos75:options" in p for p in report["problems"])
    assert any("does_not_exist_12345.png" in p for p in report["problems"])


def test_runner_hot_reloads_edited_html_file(tmp_path: Path) -> None:
    from neos75screen.live.runner import WidgetRunner
    page_file = tmp_path / "hot.html"
    page_file.write_text('<body data-fps="2">v1</body>', encoding="utf-8")
    widget = library.Widget(page_file.resolve())
    runner = WidgetRunner([widget], out_dir=tmp_path / "out", log=lambda *_: None)

    reloads: list[str] = []

    class FakeTab:
        def evaluate(self, expr: str, arg=None):  # noqa: ANN001, ANN201
            if "dataset.fps" in expr:
                return 10.0 if len(reloads) else 2.0
            if "'audio'" in expr:
                return bool(reloads)
            if "dataset.quality" in expr:
                return 0
            return None

    tab = FakeTab()
    runner._open = lambda p, w: reloads.append(w.stem)  # type: ignore[method-assign]
    runner._file_stamps[widget] = runner._file_stamp(page_file)
    runner._file_check_at -= 5.0
    assert runner._reload_edited_tabs({widget: tab}) is False

    page_file.write_text('<body data-fps="10" data-audio>v2 updated content</body>', encoding="utf-8")
    runner._file_check_at -= 5.0
    assert runner._reload_edited_tabs({widget: tab}) is True
    assert reloads == ["hot"] and runner._fps[widget] == 10.0 and widget in runner._audio


def test_cli_follows_running_service_custom_dir_when_env_unset(home: Path, tmp_path: Path,
                                                               monkeypatch: pytest.MonkeyPatch,
                                                               capsys: pytest.CaptureFixture) -> None:
    service_custom = tmp_path / "appdata_custom"
    service_custom.mkdir()
    monkeypatch.delenv("NEOS75_CUSTOM", raising=False)

    class FakeClient:
        def get(self, path: str):
            if path == "/api/status":
                return {"paths": {"custom_dir": str(service_custom)}}
            if path == "/api/settings":
                return {"run_on_start": True, "interval": 1.0, "quality": 88, "extra_dirs": []}
            if path == "/api/widgets":
                return []
            if path == "/api/pages":
                return []
            raise AssertionError(path)

    monkeypatch.setattr(ctl, "_client", lambda required=True: FakeClient())
    code, info = run_cli(capsys, "custom", "dir")
    assert code == 0 and info["custom_dir"] == str(service_custom)

    code, created = run_cli(capsys, "new", "from_service_dir", "--title", "服务目录页")
    assert code == 0 and Path(created["path"]) == service_custom / "from_service_dir.html"
    assert (service_custom / "from_service_dir.html").is_file()

    code, deleted = run_cli(capsys, "custom", "delete", "from_service_dir")
    assert code == 0 and Path(deleted["deleted"]) == (service_custom / "from_service_dir.html").resolve()
    assert not (service_custom / "from_service_dir.html").exists()


def test_stock_firmware_reports_connected_with_stock_error_code(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Stock firmware is a connected healthy USB screen needing the patch — never `device.state == 'error'`."""
    from types import SimpleNamespace
    from neos75screen.service import engine as engine_module

    monkeypatch.setattr(engine_module, "RETRY_S", 0.03)
    engine = Engine(Settings(run_on_start=False), fake=False, config=home / "pages.json", log_stdout=False)
    opens = 0

    def open_stock():
        nonlocal opens
        opens += 1
        return SimpleNamespace(realtime=False, close=lambda: None)

    monkeypatch.setattr(
        engine,
        "_describe_device",
        lambda _screen: {
            "fake": False,
            "realtime": False,
            "model": "ZG06_2.31_V2.0",
            "build": "V1.0.3 Sep  6 2026 23:18:16",
            "capabilities": {"proto_version": 0, "patch_version": 0},
        },
    )
    engine._open_screen = open_stock
    try:
        engine.start()
        wait_for(lambda: opens >= 3 and engine.runner_error_code == "STOCK_FIRMWARE", timeout=5)
        st = engine.status()
        assert st["device"]["state"] == "connected"
        assert st["device"]["error"] is None
        assert st["device"]["model"] == "ZG06_2.31_V2.0"
        assert st["device"]["realtime"] is False
        assert st["runner"]["state"] == "waiting"
        assert st["runner"]["error_code"] == "STOCK_FIRMWARE"
        # Repeated retry ticks should not spam the log buffer.
        stock_logs = [e["message"] for e in engine.log_lines if "stock firmware detected" in e["message"]]
        assert len(stock_logs) == 1
    finally:
        engine.close()


def test_runner_error_classification_separates_browser_and_screen_faults(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PC-side browser errors keep device_state='connected'; screen HID timeouts mark device_state='error'."""
    from types import SimpleNamespace
    from neos75screen.errors import Timeout
    from neos75screen.service import engine as engine_module

    monkeypatch.setattr(engine_module, "RETRY_S", 0.03)
    engine = Engine(Settings(run_on_start=False), fake=False, config=home / "pages.json", log_stdout=False)
    fault: list[Exception] = [cdp.CDPError("no browser to render pages: install Google Chrome (or Microsoft Edge)")]

    def open_patched():
        return SimpleNamespace(
            realtime=True,
            close=lambda: None,
            on_page=lambda cb: None,
            on_visibility=lambda cb: None,
            on_knob=lambda cb: None,
            capabilities=SimpleNamespace(knob=False),
        )

    def fail_run(runner, seconds):  # noqa: ANN001
        raise fault[0]

    monkeypatch.setattr(engine, "_describe_device", lambda _s: {"fake": False, "realtime": True, "model": "ZG06_2.31_V2.0"})
    monkeypatch.setattr(engine_module.ServiceRunner, "run", fail_run)
    monkeypatch.setattr(engine.knobs, "screen_session", lambda: None)
    engine._open_screen = open_patched
    try:
        engine.start()
        wait_for(lambda: engine.runner_error_code == "BROWSER_MISSING", timeout=5)
        assert engine.device_state == "connected"
        assert engine.device_error is None

        fault[0] = Timeout("no reply to 3B 06")
        wait_for(
            lambda: (
                engine.runner_error_code == "SCREEN_TIMEOUT"
                and engine.device_state == "error"
                and engine.device_error_code == "SCREEN_TIMEOUT"
            ),
            timeout=5,
        )
    finally:
        engine.close()


def test_cli_status_labels_model_and_stock_firmware_clearly(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    class FakeClient:
        def get(self, path: str):
            assert path == "/api/status"
            return {
                "service": {"pid": 123, "port": 47575, "fake": False},
                "device": {"state": "connected", "error": None, "realtime": False, "model": "ZG06_2.31_V2.0"},
                "keyboard": {"reported": False},
                "runner": {
                    "state": "waiting",
                    "error": "当前为原厂固件，尚未解锁实时显示",
                    "error_code": "STOCK_FIRMWARE",
                    "fps": 0.0,
                    "frames": 0,
                    "visible": None,
                },
                "pages": [{"label": "Page 7", "entry": "neos_clock", "title": "时钟"}],
            }

    monkeypatch.setattr(ctl, "_client", lambda required=True: FakeClient())
    rc = ctl.main(["status"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "已连接（原厂固件）" in out
    assert "型号 ZG06_2.31_V2.0" in out
    assert "出错  ZG06" not in out


def test_api_permissions_refresh_retries_knobs_and_audio(service, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN001
    svc, client = service
    knob_calls: list[bool] = []
    monkeypatch.setattr(svc.engine.knobs, "refresh_permissions", lambda: knob_calls.append(True))

    with pytest.raises(ApiFailure) as exc:
        client.post("/api/permissions/refresh", {"pane": "invalid_pane"})
    assert exc.value.status == 400

    res = client.post("/api/permissions/refresh", {"pane": "input_monitoring"})
    assert res["ok"] is True
    assert res["retried"] == ["knobs"]
    assert len(knob_calls) == 1

    # Audio capture retries only when a runner's spectrum stopped on permission_denied.
    class FakeSpectrum:
        def __init__(self, state: str) -> None:
            self.status = {"backend": "core_audio_tap", "state": state, "error": None, "signal_active": False}

    runner = runner_module.WidgetRunner.__new__(runner_module.WidgetRunner)
    runner._retry_audio = threading.Event()
    runner._wake = threading.Event()
    runner.media = None
    runner.spectrum = FakeSpectrum("running")
    monkeypatch.setattr(svc.engine, "_runner", runner)
    try:
        res_running = client.post("/api/permissions/refresh", {"pane": "audio_capture"})
        assert res_running["retried"] == []
        assert not runner._retry_audio.is_set()

        runner.spectrum = FakeSpectrum("permission_denied")
        res_denied = client.post("/api/permissions/refresh", {"pane": "audio_capture"})
        assert res_denied["retried"] == ["audio"]
        assert runner._retry_audio.is_set()
        assert runner._wake.is_set()
    finally:
        svc.engine._runner = None


def test_builtin_widget_credits_cover_msh_coolmanman_and_third_party() -> None:
    by_name = {w["name"]: w for w in catalog.widgets()}
    msh_pages = {
        "neos_clock", "neos_system", "neos_player", "neos_hifi_clock", "neos_hifi_meters",
        "neos_hifi_player", "neos_nixie", "neos_media", "neos_photo",
    }
    coolmanman_pages = {
        "neos_cover", "neos_pomodoro", "neos_vu", "neos_worldclock", "neos_onair",
        "neos_network", "neos_agent", "neos_weather", "neos_calendar", "neos_meeting",
        "neos_keymap", "neos_lyrics", "neos_typing", "neos_aquarium", "neos_rain", "neos_pipboy",
    }
    third_party_authors = {
        "neos_cassette": ("Tom Hazledine", "https://codepen.io/tomhazledine/pen/RwxeVw"),
        "retro_player": ("Tom Hazledine", "https://codepen.io/tomhazledine/pen/RwxeVw"),
        "neos_hifi_clock": ("Paul Noble", "https://codepen.io/paulnoble/pen/gbPGMZZ"),
        "hifi_clock": ("Paul Noble", "https://codepen.io/paulnoble/pen/gbPGMZZ"),
        "neos_hifi_meters": ("J Lopes", "https://codepen.io/offeringofpie/pen/ogveLjq"),
        "hifi_system": ("J Lopes", "https://codepen.io/offeringofpie/pen/ogveLjq"),
        "neos_nixie": ("K Rajtilak", "https://github.com/rajtilak-2020/nixie-tube-clock"),
        "retro_clock": ("K Rajtilak", "https://github.com/rajtilak-2020/nixie-tube-clock"),
        "hifi_player": ("Jordan Eldredge", "https://github.com/captbaritone/webamp"),
    }

    for name in msh_pages:
        credits = by_name[name]["credits"]
        assert any("MSH" in item["text"] for item in credits), f"{name} missing MSH credit: {credits}"
    for name in coolmanman_pages:
        credits = by_name[name]["credits"]
        assert any("coolmanman" in item["text"] for item in credits), f"{name} missing coolmanman credit: {credits}"
    for name, (author, url) in third_party_authors.items():
        credits = by_name[name]["credits"]
        assert any(author in item["text"] and item.get("url") == url for item in credits), (
            f"{name} missing third-party credit ({author}, {url}): {credits}"
        )


def test_catalog_custom_credits_parsing_and_url_sanitization(tmp_path: Path) -> None:
    plain_page = tmp_path / "plain_credit.html"
    plain_page.write_text(
        '<!doctype html><html><head>'
        '<meta name="neos75:title" content="Plain">'
        '<meta name="neos75:credit" content="灵感来自社区朋友">'
        '</head><body></body></html>',
        encoding="utf-8",
    )
    info = catalog.describe("plain_credit", plain_page, [tmp_path])
    assert info["credits"] == [{"text": "灵感来自社区朋友"}]

    structured = tmp_path / "structured_credit.html"
    structured.write_text(
        '<!doctype html><html><head>'
        '<meta name="neos75:title" content="Structured">'
        '<meta name="neos75:credits" content=\'['
        '{"label":"作者","text":"Alice","url":"https://example.com/alice"},'
        '{"label":"作者","text":"Alice","url":"https://example.com/alice"},'
        '{"label":"bad1","text":"JS URL","url":"javascript:alert(1)"},'
        '{"label":"bad2","text":"HTTP URL","url":"http://example.com"},'
        '{"label":"bad3","text":"File URL","url":"file:///C:/Windows"},'
        '{"label":"bad4","text":"Cred URL","url":"https://user:pass@example.com"}'
        ']\'>'
        '</head><body></body></html>',
        encoding="utf-8",
    )
    info2 = catalog.describe("structured_credit", structured, [tmp_path])
    assert info2["credits"] == [
        {"label": "作者", "text": "Alice", "url": "https://example.com/alice"},
        {"label": "bad1", "text": "JS URL"},
        {"label": "bad2", "text": "HTTP URL"},
        {"label": "bad3", "text": "File URL"},
        {"label": "bad4", "text": "Cred URL"},
    ]


@browser
def test_session_and_notifications_use_same_rules_and_respect_lock(service, monkeypatch):
    from neos75screen.service import standby

    svc, api = service
    api.put("/api/pages", {"pages": ["neos_clock"]})
    api.post("/api/runner/start")
    wait_for(lambda: svc.engine._runner and svc.engine._runner.frames, timeout=60)
    r = svc.engine._runner
    controller = r.standby
    monkeypatch.setattr(standby.render, "bridge_info", lambda: {"test": True})
    monkeypatch.setattr(standby.Inputs, "start", lambda self: self.owner.signal(self, locked=False))
    cfg = {"enabled": True, "shortcuts": [
        dict(trigger=dict(contract="desktop.notification@1", field="event", op="event", value="tests"),
             steps=[dict(action="banner", target="{text}", seconds=1)]),
        dict(trigger=dict(contract="desktop.session@1", field="display_off", value="true", enter=0, exit=0),
             steps=[dict(action="saver", target="neos_hifi_clock")]),
        dict(trigger=dict(contract="desktop.session@1", field="locked", value="true", enter=0, exit=0),
             steps=[dict(action="off")]),
    ]}
    api.put("/api/settings", {"automation": cfg})
    source = wait_for(lambda: controller.ready and controller.rules.bindings and controller.inputs)
    assert source.display
    assert not api.post("/api/notify", {"text": "ignored"})["accepted"]
    assert api.post("/api/notify", {"source": "tests", "text": "完成"})["accepted"]
    wait_for(lambda: controller.banner == "完成" and r._banner)
    wait_for(lambda: not controller.banner and not r._banner)
    controller.signal(source, display_off=True)
    wait_for(lambda: r.temporary and r.temporary.stem == "neos_hifi_clock")
    controller.signal(source, locked=True)
    wait_for(lambda: controller.stage == "off" and not r.temporary)
    assert not api.post("/api/notify", {"source": "tests", "text": "private"})["accepted"]
    controller.signal(source, locked=False, display_off=False)
    wait_for(lambda: controller.stage is None and r.last_frame is not None)
    assert not controller.banner and not controller.errors
    api.post("/api/runner/stop")
