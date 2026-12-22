"""Unit tests for the Tier-1 built-in pages and Tier-2 example plugins."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import unittest
from pathlib import Path
from unittest import mock

from neos75screen.live.actions import normalize_page_actions
from neos75screen.live.plugins import bundle
from neos75screen.service.plugin_host import _worker_environment
from neos75screen.service.plugin_worker import Context

REPO = Path(__file__).resolve().parents[2]


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeCtx:
    def __init__(self, options: dict | None = None) -> None:
        self.options = options or {}
        self.visible = True
        self.page = "test"
        self.published: list[dict] = []
        self.actions: dict[str, object] = {}
        self.callbacks: list[object] = []

    def publish(self, value: dict, *, capability: str | None = None) -> None:
        self.published.append({"capability": capability, "value": value})

    def run_io(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    def on_action(self, name: str, fn) -> None:
        self.actions[name] = fn

    def every(self, _seconds: float, fn) -> None:
        self.callbacks.append(fn)


class TestCommunityPagesAndPlugins(unittest.TestCase):
    def test_tier1_pages_registered_and_actions_valid(self) -> None:
        plugins = json.loads((REPO / "design" / "plugins.json").read_text(encoding="utf-8"))
        listed = {p for item in plugins for p in item.get("pages", [])}
        expected = [
            "neos/neos_arcade.html",
            "neos/neos_pet.html",
            "neos/neos_qrcode.html",
            "neos/neos_prompter.html",
            "neos/neos_metronome.html",
        ]
        for rel in expected:
            self.assertIn(rel, listed)
            html = (REPO / "design" / rel).read_text(encoding="utf-8")
            m = re.search(r"neos75:actions[\"']\s+content='([^']+)'", html)
            self.assertIsNotNone(m, rel)
            acts = normalize_page_actions(json.loads(m.group(1)))
            self.assertGreaterEqual(len(acts), 2)

    def test_tier2_plugin_manifests_valid(self) -> None:
        for folder, expected_id in (
            ("ci_status", "ci-status"),
            ("home_assistant", "home-assistant"),
            ("market_ticker", "market-ticker"),
        ):
            manifest, _files, digest = bundle(REPO / "examples" / folder)
            self.assertEqual(manifest["id"], expected_id)
            self.assertEqual(len(manifest["pages"]), 1)
            self.assertEqual(len(manifest["services"]), 1)
            self.assertTrue(len(digest) == 64)

    def test_ci_status_provider(self) -> None:
        mod = _load_module(REPO / "examples" / "ci_status" / "ci_status.py", "test_ci_status_mod")
        bad = mod.fetch_latest_run("invalid repo")
        self.assertEqual(bad["status"], "error")

        ctx = _FakeCtx({"repo": "owner/repo"})
        mod.apply(ctx)
        poll = ctx.callbacks[0]
        with mock.patch.object(
            mod,
            "fetch_latest_run",
            side_effect=[
                {"run_id": "101", "repo": "owner/repo", "branch": "main", "workflow": "CI",
                 "status": "completed", "conclusion": "success", "failed_job": "", "updated_at": "", "error": None},
                {"run_id": "102", "repo": "owner/repo", "branch": "main", "workflow": "CI",
                 "status": "completed", "conclusion": "failure", "failed_job": "lint", "updated_at": "", "error": None},
            ],
        ):
            poll()
            poll()
        self.assertEqual(len(ctx.published), 2)
        self.assertNotIn("finished", ctx.published[0]["value"])
        self.assertEqual(ctx.published[1]["value"]["finished"]["id"], "ci-102")
        self.assertIn("lint", ctx.published[1]["value"]["finished"]["text"])

    def test_credentials_are_scoped_to_shipped_files(self):
        ha = bundle(REPO / "examples/home_assistant")[1]
        ci = bundle(REPO / "examples/ci_status")[1]
        with mock.patch.dict(os.environ, NEOS75_HA_TOKEN="ha", NEOS75_GITHUB_TOKEN="gh"):
            env = _worker_environment("home-assistant", ha)
            self.assertEqual(env["NEOS75_HA_TOKEN"], "ha")
            self.assertNotIn("NEOS75_GITHUB_TOKEN", env)
            self.assertNotIn("NEOS75_HA_TOKEN", _worker_environment("ci-status", ci))
            self.assertEqual(_worker_environment("ci-status", ci)["NEOS75_GITHUB_TOKEN"], "gh")
            changed = {**ha, "ha_bridge.py": ha["ha_bridge.py"] + b"\n"}
            self.assertNotIn("NEOS75_HA_TOKEN", _worker_environment("home-assistant", changed))

    def test_ci_first_running_build_finishes_in_background(self):
        mod = _load_module(REPO / "examples/ci_status/ci_status.py", "ci")
        ctx = Context()
        mod.apply(ctx)
        opts = {"repo": "owner/private", "branch": "dev"}
        run = dict(repo=opts["repo"], run_id="42")
        with mock.patch.object(mod, "fetch_latest_run", side_effect=[
            dict(run, status="in_progress"), dict(run, status="completed", conclusion="success"),
            dict(run, status="completed", conclusion="success"),
        ]) as fetch:
            ctx._tick(dict(visible=True, actions=[], options=opts, page="ci_status_lamp"))
            ctx._tick(dict(visible=True, actions=[], options={}, page=None, cycle_options=opts))
            self.assertEqual(ctx._data["data"]["finished"]["id"], "ci-42")
            self.assertEqual(fetch.call_args.args, ("owner/private",))
            self.assertEqual(fetch.call_args.kwargs["branch"], "dev")
            ctx._tick(dict(visible=True, actions=[], options=opts, page="ci_status_lamp"))
            self.assertNotIn("finished", ctx._data["data"])
            ctx._tick(dict(visible=True, actions=[], options={}, page=None))
            self.assertEqual(fetch.call_count, 3)

    def test_home_assistant_provider(self) -> None:
        mod = _load_module(REPO / "examples" / "home_assistant" / "ha_bridge.py", "test_ha_bridge_mod")
        light = mod.summarize_entity({
            "entity_id": "light.desk",
            "state": "on",
            "attributes": {"friendly_name": "桌面灯", "brightness": 128},
        })
        self.assertTrue(light["on"])
        self.assertEqual(light["value"], 50)
        self.assertEqual(light["unit"], "%")

        climate = mod.summarize_entity({
            "entity_id": "climate.room",
            "state": "cool",
            "attributes": {"friendly_name": "空调", "temperature": 24.5, "current_temperature": 26.0},
        })
        self.assertEqual(climate["value"], 24.5)

        ctx = _FakeCtx({"url": "http://homeassistant.local:8123", "entities": "light.desk"})
        mod.apply(ctx)
        with mock.patch.dict(os.environ, {"NEOS75_HA_TOKEN": ""}):
            ctx.callbacks[0]()
        self.assertFalse(ctx.published[-1]["value"]["connected"])
        self.assertIn("NEOS75_HA_TOKEN", ctx.published[-1]["value"]["error"])

    def test_ha_rejects_untrusted_url_and_stale_selection(self):
        mod = _load_module(REPO / "examples/home_assistant/ha_bridge.py", "ha")
        ctx = _FakeCtx({"url": "https://other.invalid", "entities": "light.desk"})
        mod.apply(ctx)
        with mock.patch.dict(os.environ, NEOS75_HA_TOKEN="test", NEOS75_HA_URL="http://ha.local"), \
                mock.patch.object(mod, "_ha_request", return_value={"entity_id": "light.desk"}) as request:
            ctx.callbacks[0]()
            request.assert_not_called()
            ctx.options["url"] = "http://ha.local"
            ctx.callbacks[0]()
            ctx.options["entities"] = "light.bed"
            ctx.actions["toggle"]({})
            self.assertEqual(request.call_count, 1)

    def test_market_alert_rearms_only_after_recovery(self):
        mod = _load_module(REPO / "examples/market_ticker/market.py", "market")
        ctx = _FakeCtx({"symbols": "BTC", "threshold": "3"})
        mod.apply(ctx)
        quotes = [dict(symbol="BTC", name="Bitcoin", price=100, change_pct=change)
                  for change in (4, 5, 2, -4)]
        with mock.patch.object(mod, "fetch_quote", side_effect=quotes):
            for _ in range(4):
                ctx.callbacks[0]()
        alerts = [row["value"].get("alert") for row in ctx.published]
        self.assertEqual(list(map(bool, alerts)), [True, False, False, True])
        self.assertNotEqual(alerts[0]["id"], alerts[3]["id"])

    def test_market_ticker_provider(self) -> None:
        mod = _load_module(REPO / "examples" / "market_ticker" / "market.py", "test_market_mod")
        ctx = _FakeCtx({"symbols": "BTC,NVDA", "threshold": "3"})
        mod.apply(ctx)
        with mock.patch.object(
            mod,
            "fetch_quote",
            side_effect=[
                {"symbol": "BTC", "name": "Bitcoin", "price": 96000.0, "change_pct": 4.5, "sparkline": []},
                {"symbol": "NVDA", "name": "NVIDIA", "price": 145.0, "change_pct": -0.8, "sparkline": [144.0, 145.0]},
            ],
        ):
            ctx.callbacks[0]()
        last = ctx.published[-1]["value"]
        self.assertEqual(last["symbol"], "BTC")
        self.assertEqual(len(last["items"]), 2)
        self.assertIn("alert", last)
        self.assertIn("BTC", last["alert"]["text"])

        ctx.actions["next"]({})
        self.assertEqual(ctx.published[-1]["value"]["symbol"], "NVDA")


if __name__ == "__main__":
    unittest.main()
