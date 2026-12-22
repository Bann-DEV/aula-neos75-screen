"""Home Assistant local LAN bridge (`home.devices@1`).

Reads configured entities (light, climate, switch, sensor) from a local Home
Assistant instance using `NEOS75_HA_TOKEN` from the process environment (never
stored in page options). Supports knob/screen actions to cycle devices, toggle
power, and adjust light brightness or climate target temperature.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request

SUPPORTED_DOMAINS = frozenset({"light", "climate", "switch", "sensor"})


def _valid_base_url(raw: str) -> str:
    url = raw.strip().rstrip("/")
    parts = urllib.parse.urlsplit(url)
    if (parts.scheme.lower() not in ("http", "https") or not parts.hostname or parts.username is not None
            or parts.query or parts.fragment):
        raise ValueError("Home Assistant 地址无效")
    trusted = os.environ.get("NEOS75_HA_URL", "http://homeassistant.local:8123").strip().rstrip("/")
    if url != trusted:
        raise ValueError("请将 NEOS75_HA_URL 设为面板地址")
    return url


def _ha_request(base_url: str, path: str, token: str, *, payload: dict | None = None, timeout: float = 5.0):
    headers = {"Content-Type": "application/json"}
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        f"{base_url}{path}",
        data=data,
        headers=headers,
        method="POST" if payload is not None else "GET",
    )
    req.add_unredirected_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read(256 * 1024).decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {}


def summarize_entity(raw: dict) -> dict:
    """Normalize a Home Assistant `/api/states/<entity_id>` object for the 480x360 panel."""
    eid = str(raw.get("entity_id") or "")
    domain = eid.split(".", 1)[0] if "." in eid else "sensor"
    attrs = raw.get("attributes") if isinstance(raw.get("attributes"), dict) else {}
    state = str(raw.get("state") or "unknown")
    name = str(attrs.get("friendly_name") or eid)[:24]
    item = {"id": eid, "domain": domain, "name": name, "state": state, "on": state not in ("off", "unavailable", "unknown")}
    if domain == "light":
        bri = attrs.get("brightness")
        item["value"] = round((int(bri) / 255) * 100) if isinstance(bri, (int, float)) else (100 if item["on"] else 0)
        item["unit"] = "%"
    elif domain == "climate":
        temp = attrs.get("temperature")
        cur = attrs.get("current_temperature")
        item["value"] = round(float(temp), 1) if isinstance(temp, (int, float)) else 24.0
        item["current"] = round(float(cur), 1) if isinstance(cur, (int, float)) else None
        item["unit"] = "°C"
    elif domain == "sensor":
        item["value"] = state[:12]
        item["unit"] = str(attrs.get("unit_of_measurement") or "")[:8]
    else:
        item["value"] = "开启" if item["on"] else "关闭"
        item["unit"] = ""
    return item


def apply(ctx):
    selected = 0
    devices: list[dict] = []
    loaded = None

    def config():
        opts = ctx.options if ctx.page else ctx.cycle_options
        if opts is None:
            return "", [], ""
        url = str(opts.get("url") or "http://homeassistant.local:8123").strip()
        raw_entities = str(opts.get("entities") or "light.desk,climate.living_room,switch.monitor,sensor.room_temp")
        eids = [e.strip() for e in raw_entities.split(",") if "." in e.strip()][:6]
        token = os.environ.get("NEOS75_HA_TOKEN", "").strip()
        return url, eids, token

    def publish(connected: bool, error: str | None = None):
        nonlocal selected
        if devices:
            selected = selected % len(devices)
        else:
            selected = 0
        ctx.publish({
            "connected": connected,
            "selected": selected,
            "devices": devices,
            "error": error,
        })

    def poll():
        nonlocal devices, selected, loaded
        url, eids, token = config()
        if loaded != (url, eids):
            selected = 0
        devices, loaded = [], None
        if not token:
            publish(False, "请在环境变量设置 NEOS75_HA_TOKEN（长期访问令牌）")
            return
        try:
            base = _valid_base_url(url)
            out = []
            for eid in eids:
                if eid.split(".", 1)[0] not in SUPPORTED_DOMAINS:
                    continue
                raw = ctx.run_io(_ha_request, base, f"/api/states/{urllib.parse.quote(eid, safe='.')}", token)
                if isinstance(raw, dict) and raw.get("entity_id"):
                    out.append(summarize_entity(raw))
            loaded = (url, eids)
            devices = out
            publish(True, None if devices else "未找到配置的实体 ID")
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            publish(False, f"连接失败：{exc}"[:96])

    def step(delta: int):
        nonlocal selected
        if devices:
            selected = (selected + delta) % len(devices)
            publish(True, None)

    def toggle_selected(_ev):
        url, _eids, token = config()
        if not ctx.page or not devices or loaded != (url, _eids) or not token:
            return
        dev = devices[selected % len(devices)]
        if dev["domain"] not in ("light", "switch", "climate"):
            return
        try:
            base = _valid_base_url(url)
            svc = "turn_off" if dev["on"] else "turn_on"
            ctx.run_io(_ha_request, base, f"/api/services/{dev['domain']}/{svc}", token, payload={"entity_id": dev["id"]})
            poll()
        except Exception as exc:  # noqa: BLE001
            publish(False, f"控制失败：{exc}"[:96])

    def adjust_selected(delta: int):
        url, _eids, token = config()
        if not ctx.page or not devices or loaded != (url, _eids) or not token:
            return
        dev = devices[selected % len(devices)]
        try:
            base = _valid_base_url(url)
            if dev["domain"] == "light":
                nxt = max(5, min(100, int(dev.get("value") or 50) + delta * 15))
                ctx.run_io(_ha_request, base, "/api/services/light/turn_on", token,
                            payload={"entity_id": dev["id"], "brightness_pct": nxt})
                poll()
            elif dev["domain"] == "climate":
                nxt = max(16.0, min(30.0, float(dev.get("value") or 24.0) + delta))
                ctx.run_io(_ha_request, base, "/api/services/climate/set_temperature", token,
                            payload={"entity_id": dev["id"], "temperature": nxt})
                poll()
        except Exception as exc:  # noqa: BLE001
            publish(False, f"调节失败：{exc}"[:96])

    ctx.on_action("prev", lambda _ev: step(-1))
    ctx.on_action("next", lambda _ev: step(1))
    ctx.on_action("toggle", toggle_selected)
    ctx.on_action("inc", lambda _ev: adjust_selected(1))
    ctx.on_action("dec", lambda _ev: adjust_selected(-1))
    ctx.every(10, poll)
