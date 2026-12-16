"""Read subscription windows from Codex or Claude Code, optionally push to neos75d."""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path


def window(label: str, used: object, reset: object) -> dict | None:
    if type(used) not in (int, float) or not 0 <= used <= 100:
        return None
    row = {"label": label, "used": used}
    if type(reset) in (int, float) and reset > 0:
        try:
            row["reset"] = datetime.fromtimestamp(reset).strftime("%m/%d %H:%M 重置")
        except (ValueError, OverflowError, OSError):
            pass
    return row


def period(minutes: object, fallback: str) -> str:
    if type(minutes) is not int or minutes <= 0:
        return fallback
    for factor, unit in ((1440, "天"), (60, "小时")):
        if minutes % factor == 0:
            return f"{minutes // factor} {unit}"
    return f"{minutes} 分钟"


def usage_payload(source: str, data: dict) -> dict:
    rows = []
    if source == "codex":
        limits = (data.get("rateLimitsByLimitId") or {}).get("codex") or data.get("rateLimits") or {}
        for name, fallback in (("primary", "主额度"), ("secondary", "次额度")):
            item = limits.get(name) or {}
            label = period(item.get("windowDurationMins"), fallback)
            rows.append(window(label, item.get("usedPercent"), item.get("resetsAt")))
    else:
        limits = data.get("rate_limits") or {}
        for name, label in (("five_hour", "5 小时"), ("seven_day", "7 天"), ("spend_limit", "支出限额")):
            item = limits.get(name) or {}
            rows.append(window(label, item.get("used_percentage"), item.get("resets_at")))
    windows = [r for r in rows if r is not None]
    if not windows:
        raise ValueError("没有可用的套餐用量")
    return {"source": "Codex" if source == "codex" else "Claude Code", "windows": windows}


async def read_codex(command: list[str]) -> dict:
    """Only initialize and read rate limits. No thread, conversation or model request."""
    proc = await asyncio.create_subprocess_exec(
        *command, cwd=Path.home(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    async def send(message: dict) -> None:
        proc.stdin.write(json.dumps(message).encode() + b"\n")
        await proc.stdin.drain()

    async def response(request_id: int) -> dict:
        while line := await proc.stdout.readline():
            message = json.loads(line)
            if message.get("id") == request_id:
                if "error" in message:
                    raise ValueError("Codex 无法返回用量")
                return message["result"]
        raise ValueError("Codex 已退出")

    try:
        await send({"method": "initialize", "id": 1, "params": {
            "clientInfo": {"name": "neos75_screen", "title": "Neos75", "version": "1.0"},
        }})
        await response(1)
        await send({"method": "initialized", "params": {}})
        await send({"method": "account/rateLimits/read", "id": 2})
        return await response(2)
    finally:
        proc.stdin.close()
        if proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
        await proc.wait()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", choices=("codex", "claude"))
    parser.add_argument("--channel", help="agent or agent:<name>. Omit to print the normalized JSON only.")
    args = parser.parse_args()
    if args.channel is not None and not re.fullmatch(r"agent(?::[a-z0-9][a-z0-9_-]{0,31})?", args.channel):
        parser.error("需要 agent 或 agent:<名称> 频道")
    try:
        if args.source == "codex":
            exe = shutil.which("codex")
            if not exe:
                print('{"error":"找不到 Codex CLI，请检查 PATH"}')
                return 2
            data = asyncio.run(asyncio.wait_for(read_codex([exe, "app-server"]), timeout=15))
        else:
            if sys.stdin.isatty():
                parser.error("请通过标准输入传入 Claude Code 的状态栏 JSON")
            data = json.load(sys.stdin.buffer)
        result = usage_payload(args.source, data)
    except (ValueError, TypeError, KeyError, AttributeError, OSError, asyncio.TimeoutError):
        # Never echo raw status-line input or account replies, including in errors.
        hint = "请检查 Codex 登录状态和套餐" if args.source == "codex" else "请检查状态栏输入中的 rate_limits"
        print(json.dumps({"error": f"未取得套餐额度，{hint}"}, ensure_ascii=False))
        return 1
    if args.channel:
        from neos75screen.service.client import ApiFailure, Client, ServiceUnavailable
        try:
            result = Client.discover(timeout=2).put(f"/api/widget/feeds/{args.channel}", result)
        except ServiceUnavailable:
            print('{"error":"请先打开 Neos75 屏幕"}')
            return 3
        except ApiFailure as exc:
            print(json.dumps({"error": str(exc), "status": exc.status}, ensure_ascii=False))
            return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
