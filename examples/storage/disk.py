"""Run with Python 3.10+. This example deliberately keeps its credential in memory."""
import getpass
import http.client
import json
import shutil
import time
from pathlib import Path


def post(port, route, secret, body):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
    try:
        conn.request("POST", "/api/companion/v1/" + route, json.dumps(body),
                     {"X-Neos75-Companion": secret, "Content-Type": "application/json"})
        reply = conn.getresponse()
        out = json.loads(reply.read())
        if reply.status != 200:
            raise RuntimeError(out.get("error", "无法连接"))
        return out
    finally:
        conn.close()


def sample(binary):
    usage = shutil.disk_usage(Path.home())
    scale = 1024**3 if binary else 1000**3
    return {"total": usage.total / scale, "used": usage.used / scale, "free": usage.free / scale,
            "unit": "GiB" if binary else "GB"}


def run(pair):
    port, code = pair.strip().split("-", 1)
    port = int(port)
    if not 0 < port <= 65535 or len(code) != 16 or not all(c in "0123456789abcdef" for c in code):
        raise ValueError("请粘贴完整配对码")
    token = post(port, "connect", code, {})["token"]
    print("已配对，按 Ctrl+C 退出。再次运行时请解除旧配对，生成新码。")
    epoch, ack, binary, visible = "", 0, True, False
    while True:
        request = {"epoch": epoch, "ack": ack}
        if visible:
            request["data"] = sample(binary)
        reply = post(port, "sync", token, request)
        if epoch != reply["epoch"]:
            epoch, ack = reply["epoch"], 0
        for event in reply["actions"]:
            if event["seq"] <= ack:
                continue
            if event["action"] == "units":
                binary = not binary
            ack = event["seq"]
        visible = reply["visible"]
        time.sleep(.5 if visible else 2)


if __name__ == "__main__":
    try:
        run(getpass.getpass("输入配对码："))
    except KeyboardInterrupt:
        pass
    except (ValueError, OSError, RuntimeError, http.client.HTTPException) as exc:
        raise SystemExit(str(exc)) from None
