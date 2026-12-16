"""Exercise the shipped skill with synthetic account data, never a user's CLI or login."""
from __future__ import annotations

import asyncio
import json
import re
import runpy
import subprocess
import sys

import pytest

from neos75screen.live import library

SKILL = library.ROOT / ".claude" / "skills" / "neos75-screen"
SCRIPT = SKILL / "scripts" / "agent_usage.py"


def test_installed_skill_links_and_helper(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(library.ROOT / "tools"))
    import build_app

    target = tmp_path / "模拟安装 目录" / "skill"
    build_app.copy_skill(target)
    entry = (target / "SKILL.md").read_text(encoding="utf-8")
    links = re.findall(r"\]\(([\w./-]+\.md)\)", entry)
    assert {"API.md", "references/agent-usage.md", "reference.md"} <= set(links)
    for link in links:
        assert (target / link).resolve().is_relative_to(target.resolve()) and (target / link).is_file()
    cmd = [sys.executable, "-B", target / "scripts" / SCRIPT.name, "claude"]
    for data in ({}, {"rate_limits": {"five_hour": {"used_percentage": False}}}):
        result = subprocess.run(cmd, input=json.dumps({**data, "session_id": "private"}).encode(),
                                capture_output=True, timeout=10)
        assert result.returncode == 1 and json.loads(result.stdout)["error"]
        assert b"private" not in result.stdout + result.stderr
    result = subprocess.run(cmd, input=b'{"rate_limits":{"five_hour":{"used_percentage":33}}}',
                            capture_output=True, check=True, timeout=10)
    assert json.loads(result.stdout) == {"source": "Claude Code", "windows": [{"label": "5 小时", "used": 33}]}


def test_codex_app_server_handshake_and_quota_mapping():
    script = runpy.run_path(str(SCRIPT))
    server = """
import json, sys
first = json.loads(input())
assert first['method'] == 'initialize'
print(json.dumps({'id': first['id'], 'result': {}}), flush=True)
assert json.loads(input())['method'] == 'initialized'
req = json.loads(input())
assert req['method'] == 'account/rateLimits/read'
print(json.dumps({'method': 'notification', 'params': {}}), flush=True)
print(json.dumps({'id': req['id'], 'result': {
    'rateLimits': {'primary': {'usedPercent': 99}},
    'rateLimitsByLimitId': {'codex': {
        'primary': {'usedPercent': 0, 'windowDurationMins': 300},
        'secondary': {'usedPercent': 65, 'windowDurationMins': 10080, 'resetsAt': 1893456000},
        'account': 'private',
    }},
}}), flush=True)
"""
    data = asyncio.run(asyncio.wait_for(script["read_codex"]([sys.executable, "-c", server]), 10))
    payload = script["usage_payload"]("codex", data)
    assert payload["source"] == "Codex" and "private" not in str(payload)
    first, second = payload["windows"]
    assert first == {"label": "5 小时", "used": 0}
    assert second["label"] == "7 天" and second["used"] == 65 and second["reset"].endswith("重置")
    del data["rateLimitsByLimitId"]
    assert script["usage_payload"]("codex", data)["windows"][0]["used"] == 99
    with pytest.raises(ValueError):
        script["usage_payload"]("codex", {"rateLimits": {"primary": None, "secondary": None}})
