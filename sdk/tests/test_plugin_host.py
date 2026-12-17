import json
import secrets
import time
from pathlib import Path

import pytest

from neos75screen.live import feeds, library, plugins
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
    api.delete("/api/plugins/storage")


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
    api.post(route + "authorize", receipt(service, current))
    wait_for(lambda: service.plugins.status("storage")["state"] == "error")
    assert "初始化" in service.plugins.status("storage")["error"]
    assert api.get("/api/plugins")["plugins"][0]["host"]["diagnostic"] == {
        "entry": "disk.py", "file": "disk.py", "exception": "ValueError", "line": 1}
    assert not service.plugins.runs
    assert not service.plugins.status("storage")["enabled"]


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
    wait_for(lambda: svc.plugins.status("myclock")["state"] == "running")
    assert cli.main(["plugin", "remove", "myclock", "--json"]) == 0
    assert flag.exists() and not svc.plugins.runs and not svc.plugins.grants
