import http.client
import json

import pytest

from neos75screen.live import feeds, library
from neos75screen.live.runner import WidgetRunner
from neos75screen.service import catalog
from neos75screen.service.client import Client
from neos75screen.service.companions import Companions, LEASE_SECONDS, PAIR_SECONDS
from neos75screen.service.engine import Engine
from neos75screen.service.paths import Settings
from neos75screen.service.preview import sanitize_preview_data
from neos75screen.service.server import Service

PAGE = """<meta name="neos75:actions" content='[{"id":"next","label":"下一条","triggers":["screen:primary"]}]'>
<meta name="neos75:options" content='[{"key":"unit","type":"text","default":"sec"}]'>
<body data-feeds="companion" data-control="companion">"""


def test_companion_pairing_lifecycle(tmp_path):
    clock = [0.]
    path = tmp_path / "a.html"
    path.write_text(PAGE, encoding="utf-8")
    hub = feeds.FeedHub()
    db = tmp_path / "links.json"
    links = Companions(hub, db, now=lambda: clock[0])
    key = feeds.companion_id(path)
    topic = "companion:" + key
    code = links.begin(path, 10)["code"].split("-")[1]
    clock[0] += PAIR_SECONDS
    with pytest.raises(PermissionError):
        links.connect(code)
    code = links.begin(path, 10)["code"].split("-")[1]
    token = links.connect(code)["token"]
    assert token not in db.read_text() and code not in db.read_text()
    with pytest.raises(PermissionError):
        links.connect(code)
    links = Companions(hub, db, now=lambda: clock[0])
    links.foreground(key, {"unit": "sec"})
    first = links.sync(token, {"data": {"progress": 10}})
    assert first["visible"] and first["options"] == {"unit": "sec"}
    links.dispatch(key, "next")
    assert links.sync(token, {})["actions"] == [{"seq": 1, "action": "next"}]
    assert links.sync(token, {"epoch": "obsolete", "ack": 1})["actions"]
    assert not links.sync(token, {"epoch": first["epoch"], "ack": 1})["actions"]
    links.foreground(None, {})
    with pytest.raises(ValueError):
        links.dispatch(key, "next")
    assert not links.sync(token, {})["visible"]
    clock[0] += LEASE_SECONDS
    links.expire()
    assert not links.status()["links"][0]["online"]
    assert hub.get(topic)["value"] is None
    links.revoke(key)
    with pytest.raises(PermissionError):
        Companions(hub, db).sync(token, {})


def test_pairing_over_loopback_and_action_routing(tmp_path, monkeypatch):
    monkeypatch.setenv("NEOS75_HOME", str(tmp_path))
    path = tmp_path / "demo.html"
    path.write_text(PAGE, encoding="utf-8")
    other = tmp_path / "copy.html"
    other.write_text(PAGE, encoding="utf-8")
    engine = Engine(Settings(run_on_start=False, extra_dirs=[str(tmp_path)]), fake=True,
                    config=tmp_path / "pages.json", log_stdout=False)
    service = Service(engine, port=0, poll_interval=.01)
    thread = service.start_background()
    client = Client(service.port, service.token)

    def post(endpoint, secret, body, **headers):
        c = http.client.HTTPConnection("127.0.0.1", service.port, timeout=3)
        try:
            c.request("POST", "/api/companion/v1/" + endpoint, json.dumps(body).encode(),
                      {"X-Neos75-Companion": secret, **headers})
            response = c.getresponse()
            return response.status, json.loads(response.read())
        finally:
            c.close()

    try:
        pairing = client.post("/api/companions/pair", {"page": "demo"})
        port, code = pairing["code"].split("-")
        assert int(port) == service.port
        assert post("connect", code, {}, Origin="null")[0] == 403
        status, auth = post("connect", code, {})
        assert status == 200 and auth["v"] == 1
        token = auth["token"]
        assert post("sync", service.token, {})[0] == 401
        assert post("sync", token, {"data": "a" * 17000})[0] == 413
        assert post("sync", token, {"channel": "radio"})[0] == 400
        assert post("sync", token, {"data": {"n": 1}})[0] == 200
        a, b = library.Widget(path, "unit=min&unrelated=secret"), library.Widget(other)
        assert catalog.describe(a.stem, path)["companion"] == pairing["id"]
        r = WidgetRunner([a, b], feeds=engine.feeds, out_dir=tmp_path)
        for w in (a, b):
            r._resolve_widget_feeds(w, "companion")
        delta, _ = r._build_feed_delta(object(), a)
        assert delta["companion"]["value"] == {"n": 1}
        assert r._build_feed_delta(object(), b)[0]["companion"]["value"] is None
        assert "feeds" not in sanitize_preview_data({"feeds": delta})
        engine._on_foreground_change(a, True)
        assert client.post("/api/screen/action", {"trigger": "screen:primary"})["result"]["queued"] == 1
        sync = post("sync", token, {})[1]
        assert sync["actions"][0]["action"] == "next" and sync["options"] == {"unit": "min"}
        engine._on_foreground_change(a, False)
        assert post("sync", token, {})[1]["options"] == {}
        assert not client.post("/api/screen/action", {"action": "next"})["dispatched"]
        client.delete("/api/companions/" + pairing["id"])
        assert post("sync", token, {})[0] == 401
        assert not client.get("/api/companions")["links"]
    finally:
        service.shutdown()
        thread.join(5)
        service.httpd.server_close()


def test_plugin_install_shared_service_and_removal(tmp_path, monkeypatch):
    from pathlib import Path
    import shutil
    from neos75screen.live import plugins

    monkeypatch.setenv("NEOS75_HOME", str(tmp_path))
    monkeypatch.setattr(library, "CUSTOM_DIR", tmp_path / "custom")
    folder = tmp_path / "source"
    shutil.copytree(Path(__file__).resolve().parents[2] / "examples" / "storage", folder)
    manifest = (folder / "plugin.json").rename(folder / "neos75.json")
    spec = json.loads(manifest.read_text(encoding="utf-8"))
    for page in spec["pages"]:
        page.pop("requires")
    spec["services"][0].pop("runtime")
    spec["services"][0].pop("provides")
    spec["services"][0].pop("fields")
    manifest.write_text(json.dumps(spec), encoding="utf-8")

    def post(port, route, token, body):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        try:
            c.request("POST", "/api/companion/v1/" + route, json.dumps(body), {"X-Neos75-Companion": token})
            reply = c.getresponse()
            data = json.loads(reply.read())
            if reply.status != 200:
                raise RuntimeError(data)
            return data
        finally:
            c.close()
    engine = Engine(Settings(run_on_start=False), fake=True, config=tmp_path / "pages.json", log_stdout=False)
    service = Service(engine, port=0, poll_interval=.01)
    thread = service.start_background()
    client = Client(service.port, service.token)
    try:
        body = {"folder": str(folder)}
        preview = client.post("/api/plugins/inspect", body)
        assert not plugins.installed()
        with pytest.raises(ValueError, match="改变"):
            plugins.inspect(folder, expected="stale")
        client.post("/api/plugins/install", {**body, "digest": preview["digest"]})
        assert client.get("/api/plugins")["plugins"][0]["name"] == "磁盘空间"
        a, b = library.resolve(["storage_meter", "storage_free"])
        assert feeds.companion_id(a.path) == feeds.companion_id(b.path)
        pairing = client.post("/api/companions/pair", {"page": a.stem})
        token = post(service.port, "connect", pairing["code"].split("-")[1], {})["token"]
        engine.set_pages([a.stem + "?x=1", b.stem])
        engine._on_foreground_change(a, True)
        result = post(service.port, "sync", token, {"data": {"unit": "GiB"}})
        assert result["page"] == a.stem
        client.post("/api/screen/action", {"trigger": "screen:primary"})
        engine._on_foreground_change(b, True)
        result = post(service.port, "sync", token, {})
        assert result["page"] == b.stem
        assert result["actions"] == [{"page": a.stem, "seq": 1, "action": "units"}]
        with pytest.raises(ValueError, match="旋钮循环"):
            plugins.remove("storage", engine)
        engine.set_pages(["neos_clock"])
        client.delete("/api/plugins/storage")
        assert a.stem not in library.widgets() and (folder / "disk.py").is_file()
        with pytest.raises(RuntimeError):
            post(service.port, "sync", token, {})
    finally:
        service.shutdown()
        thread.join(5)
        service.httpd.server_close()


@pytest.mark.parametrize("bad", ["../x", "/tmp/foo", "a\\b", "C:fork", "NUL.txt", "neos75.json", "STORAGE_METER.html"])
def test_plugin_rejects_invalid_files(tmp_path, bad):
    from neos75screen.live import plugins

    spec = {"schema": 1, "id": "storage", "name": "TEST", "version": "1",
            "pages": [{"file": "storage_meter.html"}], "files": [bad]}
    (tmp_path / "neos75.json").write_text(json.dumps(spec))
    with pytest.raises(ValueError):
        plugins.inspect(tmp_path)
