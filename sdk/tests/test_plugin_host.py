import json
import secrets
import shutil
import threading
import time
from pathlib import Path

import pytest

from neos75screen.live import contracts, distribution, feeds, library, plugins
from neos75screen.service import cli
from neos75screen.service.client import ApiFailure, Client
from neos75screen.service.engine import Engine
from neos75screen.service.paths import Settings
from neos75screen.service.server import Service

EXAMPLE = Path(__file__).resolve().parents[2] / "examples/storage"


def wait_for(check):
    until = time.monotonic() + 8
    while time.monotonic() < until:
        if check():
            return
        time.sleep(.05)
    assert check()


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("NEOS75_HOME", str(tmp_path))
    instances = []

    def start():
        engine = Engine(Settings(run_on_start=False), fake=True, config=tmp_path / "pages.json", log_stdout=False)
        service = Service(engine, port=0, poll_interval=.01)
        thread = service.start_background()
        client = Client(service.port, service.token)
        instances.append((service, thread))
        return service, client

    yield start
    for service, thread in instances:
        service.shutdown()
        thread.join(4)
        service.httpd.server_close()


def install(client, folder=EXAMPLE):
    body = {"folder": str(folder)}
    spec = client.post("/api/plugins/inspect", body)
    client.post("/api/plugins/install", {**body, "digest": spec["digest"]})
    return spec


def receipt(service, spec):
    ticket = secrets.token_hex(24)
    path = service.engine.state_dir / (".consent-" + ticket)
    path.write_text(json.dumps({"digest": spec["digest"], "id": spec["id"], "at": time.time()}))
    return {"ticket": ticket}


def test_run_managed_example_auto_resume_stop_and_revoke(app):
    svc, api = app()
    spec = install(api)
    a, b = library.resolve(["storage_meter", "storage_free"])
    key = feeds.companion_id(a.path)
    assert key == feeds.companion_id(b.path)
    with pytest.raises(ApiFailure, match="无需配对"):
        api.post("/api/companions/pair", {"page": a.stem})
    route = "/api/plugins/storage/"
    with pytest.raises(ApiFailure, match="授权"):
        api.post(route + "start")
    with pytest.raises(ApiFailure, match="授权"):
        api.post(route + "authorize", {"ticket": "a" * 48})
    svc.engine.set_pages([a.stem, b.stem])
    svc.engine._on_foreground_change(a, True)
    ticket = receipt(svc, spec)
    assert api.post(route + "authorize", ticket)["enabled"]
    with pytest.raises(ApiFailure):
        api.post(route + "authorize", ticket)
    host = svc.plugins
    topic = "companion:" + key
    wait_for(lambda: (svc.engine.feeds.get(topic)["value"] or {}).get("unit") == "GiB")
    wait_for(lambda: host.status("storage")["state"] == "running")
    assert not api.get("/api/companions")["links"]
    old = host.runs["storage"].children[0]
    svc.engine._on_foreground_change(b, True)
    api.post("/api/screen/action", {"trigger": "screen:primary"})
    wait_for(lambda: svc.engine.feeds.get(topic)["value"]["unit"] == "GB")
    assert api.post(route + "start")["state"] == "running"
    assert old.proc == host.runs["storage"].children[0].proc
    svc.engine.set_pages([b.stem])
    assert host.status("storage")["state"] == "running" and old.proc.poll() is None
    with plugins.LOCK:
        svc.engine.set_pages(["neos_clock"])
        svc.engine.set_pages([b.stem])
    wait_for(lambda: old.proc.poll() is not None)
    wait_for(lambda: host.status("storage")["state"] == "running")
    assert host.runs["storage"].children[0].proc != old.proc
    svc.shutdown()
    assert old.proc.poll() is not None and key not in svc.engine.companions.links
    svc, api = app()
    wait_for(lambda: svc.plugins.status("storage")["state"] == "running")
    api.post(route + "stop")
    assert svc.plugins.status("storage") == {"state": "stopped", "enabled": False, "authorized": True, "error": None}
    svc.shutdown()
    svc, api = app()
    assert not svc.plugins.runs
    api.post(route + "start")
    api.post(route + "restart")
    api.post(route + "revoke")
    assert not svc.plugins.runs and not svc.plugins.grants
    with pytest.raises(ApiFailure):
        api.post(route + "start")
    svc.engine.set_pages(["neos_clock"])
    api.delete("/api/plugins/storage")


def test_unused_worker_is_killed_even_when_cleanup_blocks(app, tmp_path):
    svc, api = app()
    folder = tmp_path / "slow"
    plugins.scaffold(folder)
    (folder / "clock.py").write_text(
        "import time\ndef apply(ctx):\n    ctx.on_stop(lambda: time.sleep(60))\n")
    spec = install(api, folder)
    route = "/api/plugins/slow/"
    assert api.post(route + "authorize", receipt(svc, spec))["state"] == "idle"
    assert api.post(route + "restart")["state"] == "idle"
    assert not svc.plugins.runs
    svc.engine.set_pages(["slow_main"])
    wait_for(lambda: svc.plugins.status("slow")["state"] == "running")
    child, = svc.plugins.runs["slow"].children
    svc.engine.set_pages(["neos_clock"])
    wait_for(lambda: svc.plugins.status("slow")["state"] == "idle")
    assert child.proc.poll() is not None and child.key not in svc.engine.companions.links
    assert svc.plugins.grants["slow"]["enabled"]
    svc.shutdown()
    svc, api = app()
    wait_for(lambda: svc.plugins.status("slow")["state"] == "idle")
    assert not svc.plugins.runs
    (plugins.root() / "slow" / "clock.py").write_text("def apply(ctx): pass")
    svc.engine.set_pages(["slow_main"])
    wait_for(lambda: svc.plugins.status("slow")["state"] == "error")
    assert not svc.plugins.runs


def test_temporary_page_can_share_a_worker_until_display_ends(app, tmp_path):
    from neos75screen.live.runner import WidgetRunner

    svc, api = app()
    spec = install(api)
    engine = svc.engine
    engine.set_pages(["storage_meter"])
    api.post("/api/plugins/storage/authorize", receipt(svc, spec))
    wait_for(lambda: svc.plugins.status("storage")["state"] == "running")
    child, = svc.plugins.runs["storage"].children
    widget, = library.resolve(["storage_meter"])
    runner = WidgetRunner([widget], out_dir=tmp_path, feed_policy=engine.feed_policy,
                          on_subscriptions_changed=engine._on_runner_subscriptions_changed)
    engine._runner = runner
    try:
        runner._resolve_widget_feeds(widget, "companion")
        runner._notify_subscriptions_changed()
        runner.temporary = widget
        runner._notify_subscriptions_changed()
        engine.set_pages(["neos_clock"])
        assert child.key in engine.companions.demand()
        assert child.proc.poll() is None
        # Even if the old slot still reports the same combined subscriptions.
        runner.temporary = None
        runner._notify_subscriptions_changed()
        wait_for(lambda: svc.plugins.status("storage")["state"] == "idle")
        assert child.proc.poll() is not None
    finally:
        engine._runner = None


def test_changes_invalidate_grant_and_receipt(app):
    service, api = app()
    spec = install(api)
    route = "/api/plugins/storage/"
    api.post(route + "authorize", receipt(service, spec))
    api.post(route + "stop")
    (plugins.root() / "storage" / "disk.py").write_text("def apply(ctx): raise ValueError()")
    with pytest.raises(ApiFailure, match="授权"):
        api.post(route + "start")
    assert not service.plugins.grants
    with pytest.raises(ApiFailure, match="变更"):
        api.post(route + "authorize", receipt(service, spec))
    current = api.post(route + "review")
    service.engine.set_pages(["storage_meter"])
    api.post(route + "authorize", receipt(service, current))
    wait_for(lambda: service.plugins.status("storage")["state"] == "error")
    assert "初始化" in service.plugins.status("storage")["error"]
    assert api.get("/api/plugins")["plugins"][0]["host"]["diagnostic"] == {
        "entry": "disk.py", "file": "disk.py", "exception": "ValueError", "line": 1}
    assert not service.plugins.runs
    assert not service.plugins.status("storage")["enabled"]


def test_starter_is_the_union_of_independent_parts(tmp_path, capsys):
    def make(index, *templates):
        folder = tmp_path / str(index) / "desk"
        flags = [arg for name in templates for arg in ("--template", name)]
        assert cli.main(["plugin", "new", str(folder), *flags, "--json"]) == 0
        capsys.readouterr()
        manifest = folder / "plugin.json"
        spec = json.loads(manifest.read_bytes())
        assets = {p.name: p.read_bytes() for p in folder.iterdir() if p != manifest}
        for key in ("pages", "services"):
            if not spec[key]:
                del spec[key]
        manifest.write_text(json.dumps(spec))
        assert plugins.bundle(folder)[0]["id"] == "desk"
        return spec, assets

    page, html = make(0, "page")
    service, code = make(1, "provider")
    assert "services" not in page and "pages" not in service
    assert "type" not in page and "type" not in service
    expected = (dict(page, **service), dict(html, **code))
    assert make(2, "page", "provider") == make(3, "provider", "page") == expected
    assert make(4) == make(5, "bundle") == expected


@pytest.mark.parametrize("reverse", [False, True])
def test_same_package_multiple_sources_require_choice(app, tmp_path, reverse):
    svc, api = app()
    folder = tmp_path / "dual"
    plugins.scaffold(folder)
    path = folder / "plugin.json"
    spec = json.loads(path.read_bytes())
    spec["services"].append(dict(spec["services"][0], id="alt", entry="alt.py", name="Second clock"))
    (folder / "alt.py").write_bytes((folder / "clock.py").read_bytes())
    if reverse:
        spec["services"].reverse()
    path.write_text(json.dumps(spec))
    installed = install(api, folder)
    api.post("/api/plugins/dual/authorize", receipt(svc, installed))
    assert svc.plugins.status("dual")["state"] == "idle"
    widget, = library.resolve(["dual_main"])
    engine = svc.engine
    engine.set_pages([widget.stem])
    engine._on_foreground_change(widget, True)

    def choose(source):
        api.put("/api/plugins/sources", {"consumer": "dual_main", "capability": "clock.local@1", "source": source})

    def dependency():
        return api.get("/api/plugins/dual/dependencies")["dependencies"][0]

    dep = dependency()
    assert dep["state"] == "unbound" and dep["source"] is None
    assert dep["candidates"] == ["dual/alt", "dual/clock"]
    assert not engine.companions.readers
    choose("dual/clock")
    wait_for(lambda: svc.plugins.status("dual")["state"] == "running")
    assert [c.entry for c in svc.plugins.runs["dual"].children] == ["clock.py"]
    dep = dependency()
    assert dep["plugin"] == dep["provider"] == "dual"
    assert dep["source"] == "dual/clock" and dep["state"] == "ready"
    assert engine.companions.readers == {feeds.service_id(plugins.root() / "dual", "clock")}
    choose("")
    wait_for(lambda: svc.plugins.status("dual")["state"] == "idle")
    assert dependency()["state"] == "unbound"
    assert not engine.companions.readers


def test_cli_scaffold_and_cleanup(app, tmp_path, capsys, monkeypatch):
    folder = tmp_path / "myclock"
    for action in ("new", "check"):
        assert cli.main(["plugin", action, str(folder), "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["id"] == "myclock"
    flag = tmp_path / "cleaned"
    with (folder / "clock.py").open("a", encoding="utf-8") as f:
        f.write(f"\n    from pathlib import Path\n    ctx.on_stop(lambda: Path({str(flag)!r}).touch())\n")
    svc, api = app()
    monkeypatch.setattr(cli, "_client", lambda: api)
    assert cli.main(["plugin", "install", str(folder), "--json"]) == 0
    capsys.readouterr()
    assert cli.main(["plugin", "list", "--json"]) == 0
    assert not json.loads(capsys.readouterr().out)["plugins"][0]["host"]["authorized"]
    spec = api.post("/api/plugins/myclock/review")
    api.post("/api/plugins/myclock/authorize", receipt(svc, spec))
    assert not svc.plugins.runs
    svc.engine.set_pages(["myclock_main"])
    wait_for(lambda: svc.plugins.status("myclock")["state"] == "running")
    svc.engine.set_pages(["neos_clock"])
    wait_for(lambda: svc.plugins.status("myclock")["state"] == "idle")
    assert flag.exists() and not svc.plugins.runs
    assert cli.main(["plugin", "remove", "myclock", "--json"]) == 0
    assert flag.exists() and not svc.plugins.runs and not svc.plugins.grants


def test_standalone_providers_are_scoped_and_composable(app, tmp_path, capsys, monkeypatch):
    from neos75screen.live.runner import WidgetRunner

    svc, api = app()
    monkeypatch.setattr(cli, "_client", lambda: api)

    def command(*args):
        assert cli.main([*args, "--json"]) == 0
        return json.loads(capsys.readouterr().out)

    for uid in ("dial", "first", "second"):
        folder = tmp_path / uid
        template = "page" if uid == "dial" else "provider"
        spec = command("plugin", "new", str(folder), "--template", template)
        assert (folder / "plugin.json").is_file()
        if uid == "dial":
            spec["pages"][0]["requires"].append("lab.counter@1")
            spec["pages"][0]["optional"] = ["lab.other@2", "audio.spectrum@1"]
        else:
            assert spec["pages"] == []
            if uid == "second":
                spec["services"][0]["provides"].append("lab.counter@1")
            (folder / "clock.py").write_text(
                "def apply(ctx):\n"
                "    def tick():\n"
                "        assert ctx.page is None and not ctx.options\n"
                f"        ctx.publish({{'name': '{uid}'}}, capability='clock.local@1')\n"
                + ("        ctx.publish(42, capability='lab.counter@1')\n" if uid == "second" else "")
                + "    ctx.every(1, tick)\n")
        for key in ("digest", "folder"):
            spec.pop(key)
        (folder / "plugin.json").write_text(json.dumps(spec))
        installed = install(api, folder)
        if uid == "dial":
            assert command("plugin", "dependencies", uid)["dependencies"][0]["state"] == "missing"
        else:
            api.post(f"/api/plugins/{uid}/authorize", receipt(svc, installed))
            assert svc.plugins.status(uid)["state"] == "idle"

    assert len(command("capability", "providers", "clock.local")["providers"]) == 2
    assert "title" in command("capability", "describe", "media.now-playing@1")["providers"][0]["fields"]
    widget, = library.resolve(["dial_main?private=secret"])
    engine = svc.engine
    engine.set_pages(["dial_main?private=secret"])
    runner = WidgetRunner([widget], out_dir=tmp_path, feeds=engine.feeds, feed_policy=engine.feed_policy)
    engine._on_foreground_change(widget, True)
    assert not engine.companions.readers
    assert command("plugin", "dependencies", "dial")["dependencies"][0]["state"] == "unbound"

    def choose(cap, source):
        api.put("/api/plugins/sources", {"consumer": "dial_main", "capability": cap, "source": source})
        uid = source.split("/")[0]
        wait_for(lambda: svc.plugins.status(uid)["state"] == "running")
        assert command("plugin", "logs", uid)["events"][-1]["event"] == "running"
        runner._resolve_widget_feeds(widget, "")

    with pytest.raises(ApiFailure):
        choose("lab.other@2", "first/clock")
    choose("clock.local@1", "first/clock")
    choose("lab.counter@1", "second/clock")
    assert len(engine.companions.readers) == 2 and widget in runner._audio
    assert command("plugin", "dependencies", "first")["consumers"] == ["dial_main"]

    def snapshot():
        return runner._build_feed_delta(object(), widget)[0]

    wait_for(lambda: snapshot()["clock.local"]["value"] and snapshot()["lab.counter"]["value"] == 42)
    assert snapshot()["clock.local"]["value"] == {"name": "first"}
    assert snapshot()["lab.other"]["state"] == "empty"
    choose("clock.local@1", "second/clock")
    wait_for(lambda: svc.plugins.status("first")["state"] == "idle")
    assert snapshot()["clock.local"]["value"] == {"name": "second"}
    assert len(engine.companions.readers) == 1
    svc.shutdown()
    svc, api = app()
    wait_for(lambda: svc.plugins.status("second")["state"] == "running")
    assert command("plugin", "dependencies", "dial")["dependencies"][0]["source"] == "second/clock"
    api.post("/api/plugins/second/stop")
    assert command("plugin", "dependencies", "dial")["dependencies"][0]["state"] == "offline"
    api.delete("/api/plugins/second")
    assert not svc.engine.registry.choices
    assert command("plugin", "dependencies", "dial")["dependencies"][0]["state"] == "unbound"


def test_builtin_contracts_and_overrides(app, tmp_path):
    from neos75screen.live.runner import WidgetRunner

    svc, api = app()
    engine = svc.engine
    data = api.get("/api/plugins")
    contracts_by_id = {c["id"]: c for c in data["contracts"]}
    assert {c["topic"] for c in data["contracts"]} >= set(engine.capabilities.names())
    for path in library.widgets().values():
        if feeds.is_builtin_page(path):
            declared = contracts.declarations(path)
            keys = set(declared["requires"] + declared["optional"])
            assert keys <= contracts_by_id.keys()
            for name in feeds.parse_feed_specs(library.page_attributes(path).get("data-feeds")):
                assert contracts.TOPICS[name].id in keys
    assert len(contracts_by_id["media.now-playing@1"]["consumers"]) >= 5
    folder = tmp_path / "song"
    plugins.scaffold(folder, "provider")
    path = folder / "plugin.json"
    raw = path.read_text()
    path.write_text(raw.replace("clock.local@1", "screen.pip@1"))
    with pytest.raises(ValueError, match="内置"):
        plugins.bundle(folder)
    path.write_text(raw.replace("clock.local@1", "media.lyrics@1"))
    (folder / "clock.py").write_text("def apply(ctx): ctx.publish({'lines': [1]})")
    spec = install(api, folder)
    api.post("/api/plugins/song/authorize", receipt(svc, spec))
    engine.set_pages(["neos_lyrics"])
    assert svc.plugins.status("song")["state"] == "idle"
    page, = library.resolve(["neos_lyrics"])
    runner = WidgetRunner([page], out_dir=tmp_path, feeds=engine.feeds, feed_policy=engine.feed_policy)
    runner._resolve_widget_feeds(page, "lyrics")
    assert runner._feed_subs[page]["lyrics"] == ("lyrics", True)
    api.put("/api/plugins/sources", {"consumer": "builtin", "capability": "media.lyrics@1", "source": "song/clock"})
    wait_for(lambda: svc.plugins.status("song")["state"] == "running")
    runner._resolve_widget_feeds(page, "lyrics")
    assert runner._build_feed_delta(object(), page)[0]["lyrics"]["value"]["lines"] == [1]
    api.post("/api/plugins/song/stop")
    runner._resolve_widget_feeds(page, "lyrics")
    assert runner._feed_subs[page]["lyrics"] == ("lyrics", True)
    result = contracts.combine("calendar", {"state": "ready", "value": {"items": [{"start": 2, "title": "b"}]}},
                               {"value": {"items": [{"start": 1, "title": "a"}]}})
    assert [row["title"] for row in result["value"]["items"]] == ["a", "b"]


def test_new_and_legacy_manifests_and_named_frame_privacy(tmp_path):
    from neos75screen.service.preview import sanitize_preview_data

    folder = tmp_path / "dial"
    plugins.scaffold(folder, "page")
    current, legacy = folder / "plugin.json", folder / "neos75.json"
    assert (folder / "dial_main.html").read_text().find("window.screenUpdate") > 0
    legacy.write_bytes(current.read_bytes())
    with pytest.raises(ValueError, match="只保留一个"):
        plugins.bundle(folder)
    current.unlink()
    assert plugins.bundle(folder)[0]["id"] == "dial"
    payload = {}
    contracts.project_frame(payload, {"spec": [1, 2], "title": "private"},
                            {"audio.spectrum": contracts.BUILTINS["audio.spectrum@1"]}, {}, None)
    assert payload["feeds"]["audio.spectrum"]["value"]["spec"] == [1, 2]
    assert "title" not in payload["feeds"]["audio.spectrum"]["value"]
    assert not sanitize_preview_data({"feeds": {**payload["feeds"], "private.account": {"value": 12}}})


def test_binding_does_not_leak_private_fallback_and_exports_are_scoped(app, tmp_path):
    svc, api = app()
    folder = tmp_path / "desk"
    plugins.scaffold(folder)
    path = folder / "plugin.json"
    path.write_text(path.read_text().replace("clock.local@1", "media.lyrics@1"))
    spec = install(api, folder)
    widget, = library.resolve(["desk_main"])
    assert next(w for w in svc.engine.widgets() if w["name"] == widget.stem)["plugin"] == "desk"
    api.post("/api/plugins/desk/authorize", receipt(svc, spec))
    svc.engine.set_pages(["desk_main"])
    wait_for(lambda: svc.plugins.status("desk")["state"] == "running")
    assert "/media.lyrics" not in svc.engine.registry.resolve(widget).feeds
    api.post("/api/plugins/desk/stop")
    assert svc.engine.registry.resolve(widget).feeds["media.lyrics"] == ("lyrics", False)
    token = svc.engine.companions.attach("test", "only-test", ("lab.one@1",))
    with pytest.raises(ValueError, match="未声明"):
        svc.engine.companions.sync(token, {"outputs": {"lab.two@1": 1}})
    svc.engine.companions.detach("test")


def test_transient_sync_replays_ack_not_callbacks(monkeypatch):
    from neos75screen.service import plugin_worker

    payload = {"epoch": "a", "ack": 5, "data": {"temperature": 21}}
    calls = []
    delays = []

    def sync(config, sent):
        calls.append(sent)
        if len(calls) < 3:
            raise ConnectionResetError()
        return {"actions": []}

    stop = threading.Event()
    monkeypatch.setattr(stop, "wait", delays.append)
    monkeypatch.setattr(plugin_worker, "_sync", sync)
    assert plugin_worker._exchange({}, payload, stop) == {"actions": []}
    assert calls == [payload] * 3 and delays == [.25, .5]
    delays.clear()

    def reject(config, sent):
        raise RuntimeError("sync rejected")

    monkeypatch.setattr(plugin_worker, "_sync", reject)
    with pytest.raises(RuntimeError, match="rejected"):
        plugin_worker._exchange({}, payload, stop)
    assert not delays


def test_builtin_groups_keep_independent_controls_and_old_ids(app):
    svc, api = app()
    catalog = api.get("/api/plugins")
    bundled = {p["id"]: p for p in catalog["plugins"] if p["bundled"]}
    assert len(bundled) == 10
    assert len(catalog["contracts"]) == 21
    assert all(p["verified"] and p["services"] for p in bundled.values())
    assert len(bundled["screen-media"]["services"]) == 5
    assert "neos_pet" in bundled["screen-clock"]["consumers"]
    assert not api.post("/api/plugins/screen-lyrics/stop")["enabled"]
    assert api.get("/api/plugins/screen-lyrics/logs")["host"]["state"] == "stopped"
    assert {"neos_lyrics", "neos_hifi_lyrics"} <= set(api.get("/api/plugins/screen-lyrics/dependencies")["consumers"])
    for uid in ("screen-media", "screen-keyboard"):
        with pytest.raises(ApiFailure, match="分别设置"):
            api.post(f"/api/plugins/{uid}/start")
    states = api.get("/api/plugins/screen-media/logs")["host"]["capabilities"]
    assert not states["lyrics"] and states["media_history"] and states["media"]
    assert not svc.engine.capabilities.get("typing").enabled
    api.put("/api/capabilities/lyrics", {"enabled": True})
    assert api.get("/api/plugins/screen-lyrics/logs")["host"]["enabled"]


def test_distribution_includes_independent_library_and_sdk_state(app, tmp_path, monkeypatch):
    resources = tmp_path / "application"
    distribution.build(library.ROOT, resources)
    (resources / "sdk/tests").mkdir(parents=True)
    shutil.copyfile(Path(__file__).with_name("fake_device.py"), resources / "sdk/tests/fake_device.py")
    monkeypatch.setattr(library, "ROOT", resources)
    monkeypatch.setattr(library, "LIBRARY_DIRS", [])
    svc, api = app()
    standalone = list(distribution.library_pages(resources))
    assert len(standalone) == 9
    assert len(library.widgets()) == 39
    player, = library.resolve(["neos_hifi_lyrics"])
    assert svc.engine.registry.owner(player.path) == "screen-media"
    plan = svc.engine.registry.resolve(player)
    assert plan.feeds["lyrics"] == ("lyrics", True)
    assert "spectrum" in plan.frame_topics
    assert all(plugins.page_package(p) is None and feeds.is_builtin_page(p) for p in standalone)
    pet, = library.resolve(["neos_pet?namespace=someone_else"])
    assert svc.engine.registry.resolve(pet).feeds["state"] == ("state:neos_pet", True)
    deps = api.get("/api/plugins/screen-play/dependencies")["dependencies"]
    assert {d["page"] for d in deps} == {"neos_pet", "neos_arcade"}
    assert all(d["provider"] is None and d["source"] == "builtin" for d in deps if d["id"] == "page.state@1")
    assert not api.post("/api/plugins/screen-state/stop")["enabled"]
    assert api.post("/api/plugins/screen-state/start")["enabled"]


def test_all_distributions_reinstall_without_preloaded_packages(app, tmp_path, monkeypatch):
    from test_weather_calendar import _sample_forecast
    from neos75screen.live.runner import WidgetRunner

    catalog = distribution.index()
    source = distribution.bundled_root()
    resources = tmp_path / "application"
    resources.mkdir()
    (resources / "plugin-index.json").write_text(json.dumps(catalog))
    (resources / "sdk/tests").mkdir(parents=True)
    shutil.copyfile(Path(__file__).with_name("fake_device.py"), resources / "sdk/tests/fake_device.py")
    monkeypatch.setattr(library, "ROOT", resources)
    monkeypatch.setattr(library, "LIBRARY_DIRS", [])
    svc, api = app()
    engine = svc.engine
    assert engine.providers.owners == {"page.state@1": None}
    assert set(engine.capabilities.names()) == {"state"}
    engine.capabilities.sync_cycle_topics({"state:demo"})
    engine.widget_state_set("demo", {"score": 2})
    assert engine.widget_state_get("demo")["data"] == {"score": 2}
    assert not library.widgets()
    expected = set()
    for uid, checksum in catalog.items():
        folder = source / uid
        pkg = install(api, folder)
        assert pkg["digest"] == checksum
        for page in pkg["pages"]:
            expected.add(Path(page["file"]).stem)
            assert (plugins.root() / uid / page["file"]).read_bytes() == (folder / page["file"]).read_bytes()
    assert set(library.widgets()) == expected
    assert not engine.providers.errors
    assert engine.providers.owners.keys() == contracts.BUILTINS.keys()
    assert set(engine.capabilities.names()) == {c.topic for c in contracts.BUILTINS.values() if c.configurable}
    assert all(not pkg["bundled"] and pkg["verified"] for pkg in api.get("/api/plugins")["plugins"])
    for path in library.widgets().values():
        assert path.parent.parent == plugins.root().resolve()
        plan = engine.registry.resolve(library.Widget(path))
        for dep in plan.dependencies:
            assert dep["provider"] == engine.providers.owners[dep["id"]]
            assert dep["state"] in {"ready", "disabled"}

    weather = engine.capabilities.get("weather")
    weather._fetcher = lambda url: _sample_forecast(
        current_time="2026-12-13T16:00", temp=21.0, feels=20.0, code=61, high=23.0, low=17.0)
    page, = library.resolve(["neos_weather?city=22.3%2C114.2"])
    runner = WidgetRunner([page], out_dir=tmp_path, feeds=engine.feeds, feed_policy=engine.feed_policy)
    runner._resolve_widget_feeds(page, "")
    engine.capabilities.sync_cycle_topics({"weather:22.3,114.2"})
    weather.poll_due(force=True, topics={"weather:22.3,114.2"})
    assert runner._build_feed_delta(object(), page)[0]["weather"]["value"]["icon"] == "rain"
    svc.shutdown()
    svc, api = app()
    assert svc.engine.providers.owners.keys() == contracts.BUILTINS.keys()
    assert api.post("/api/plugins/screen-weather/stop")["state"] == "stopped"
    assert not svc.engine.capabilities.get("weather").enabled
    assert api.post("/api/plugins/screen-weather/start")["enabled"]
    assert svc.engine.capabilities.get("weather").enabled
    api.delete("/api/plugins/screen-weather")
    assert svc.engine.capabilities.get("weather") is None
    assert "neos_weather" not in library.widgets()
    assert "weather.forecast@1" not in svc.engine.providers.owners


def test_bundled_worker_follows_the_same_consent_and_routing(app, tmp_path, monkeypatch):
    resources = tmp_path / "application"
    package = resources / "bundled-plugins" / "dial"
    plugins.scaffold(package)
    (resources / "sdk/tests").mkdir(parents=True)
    shutil.copyfile(Path(__file__).with_name("fake_device.py"), resources / "sdk/tests/fake_device.py")
    monkeypatch.setattr(library, "ROOT", resources)
    monkeypatch.setattr(library, "LIBRARY_DIRS", [])
    svc, api = app()
    pkg, = api.get("/api/plugins")["plugins"]
    assert pkg["bundled"] and not pkg["verified"] and not pkg["host"]["authorized"]
    with pytest.raises(ApiFailure):
        api.post("/api/plugins/dial/start")
    spec = api.post("/api/plugins/dial/review")
    api.post("/api/plugins/dial/authorize", receipt(svc, spec))
    svc.engine.set_pages(["dial_main"])
    wait_for(lambda: svc.plugins.status("dial")["state"] == "running")
    widget, = library.resolve(["dial_main"])
    svc.engine._on_foreground_change(widget, True)
    assert svc.engine.companions.readers == {feeds.service_id(package, "clock")}
    with pytest.raises(ApiFailure):
        api.delete("/api/plugins/dial")
    api.post("/api/plugins/dial/revoke")
    assert not svc.plugins.runs


def test_package_identity_cannot_grant_host_execution(tmp_path, monkeypatch):
    monkeypatch.setenv("NEOS75_HOME", str(tmp_path))
    folder = plugins.root() / "screen-weather"
    shutil.copytree(distribution.bundled_root() / folder.name, folder)
    assert plugins.bundle(folder)[0]["id"] == folder.name
    page = folder / "neos_weather.html"
    assert feeds.is_builtin_page(page)
    (folder / "weather_provider.py").write_text("def apply(ctx): raise Exception()")
    assert not feeds.is_builtin_page(page)
    with pytest.raises(ValueError, match="审核"):
        plugins.bundle(folder)


def test_managed_rule_options_and_slow_io_keep_lease(app, tmp_path):
    svc, api = app()
    folder = tmp_path / "probe"
    shutil.copytree(EXAMPLE.parent / "ci_status", folder)
    (folder / "ci_status.py").write_text("""
import time

def apply(ctx):
    def poll():
        if ctx.cycle_options:
            ctx.run_io(time.sleep, 11)
        ctx.publish({"foreground": ctx.options, "background": ctx.cycle_options})
    ctx.every(60, poll)
""", encoding="utf-8")
    spec = install(api, folder)
    engine = svc.engine
    entry = "ci_status_lamp?repo=owner/project&branch=dev&extra=ignored"
    page, = library.resolve([entry])
    key = feeds.companion_id(page.path)
    engine.set_pages([entry])
    engine.companions.watch({key})
    api.post("/api/plugins/ci-status/authorize", receipt(svc, spec))
    topic = "companion:" + key

    def value():
        return engine.feeds.get(topic)["value"]

    wait_for(lambda: svc.plugins.status("ci-status")["state"] == "running")
    # A single request exceeds the ten-second lease. No network or real credentials needed.
    until = time.monotonic() + 16
    while not value() and time.monotonic() < until:
        time.sleep(.1)
    opts = {"repo": "owner/project", "branch": "dev"}
    assert value() == {"foreground": {}, "background": opts}
    engine._on_foreground_change(page, True)
    wait_for(lambda: value() == {"foreground": opts, "background": None})
    engine.set_pages([entry, "ci_status_lamp?repo=other/project"])
    engine._on_foreground_change(None, False)
    wait_for(lambda: value() == {"foreground": {}, "background": None})


def test_rule_is_an_independent_consumer_of_an_authorized_worker(app):
    from neos75screen.service.automation import Rules, validate
    svc, api = app()
    spec = install(api)
    cfg = validate({"enabled": True, "shortcuts": [
        dict(trigger=dict(contract="storage.disk@1", source="storage/disk", field="unit", value="GiB", enter=0),
             steps=[dict(action="page", target="storage_meter")]),
    ]})
    runtime = Rules(svc.engine)
    runtime.configure(cfg, True)
    assert not runtime.bindings[0][1]
    api.post("/api/plugins/storage/authorize", receipt(svc, spec))
    wait_for(lambda: svc.plugins.status("storage")["state"] == "running")
    runtime.configure(cfg, True)
    wait_for(lambda: runtime.sample(time.monotonic(), {}).get("display") == ("page", "storage_meter"))
    assert not svc.engine.companions.visible
    runtime.configure(cfg, False)
    assert not svc.engine.companions.watchers
    wait_for(lambda: svc.plugins.status("storage")["state"] == "idle")
    api.post("/api/plugins/storage/stop")
    runtime.configure(cfg, True)
    assert not runtime.sample(time.monotonic(), {})
