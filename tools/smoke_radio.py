"""Play each built-in source in isolation via the real loopback proxy and muted Electron.

Opt-in network check. Requires the SDK venv and app dependencies. No HID or user state.
"""
import argparse
import json
import secrets
import subprocess
import sys
import tempfile
import threading
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from neos75screen.live.feeds import FeedHub
from neos75screen.live.radio_provider import BUILTIN_STATIONS, RadioProvider
from neos75screen.service.radio_stream import RadioStreams
from neos75screen.service.server import Service, _handler

ROOT = Path(__file__).resolve().parents[1]


class RadioOnly:
    def __init__(self, station, url, label):
        self.token = secrets.token_hex(24)
        self.streams = RadioStreams()
        self.stopping = threading.Event()
        self.radio = RadioProvider(FeedHub(), log=lambda msg: print(label, msg, flush=True))
        self.engine = SimpleNamespace(radio_provider=lambda: self.radio)
        self.radio.set_stations([dict(station, url=url, fallback_urls=[], format="")])
        self.radio.invoke("toggle_mute")
        self.state = self.radio.invoke("play")

    def route(self, method, path, query, body):
        assert path in ("/api/radio/playback", "/api/radio/action")
        return Service._radio(self, method, path[len("/api/radio"):], body, query)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=3, help="minimum playback time per source (1–60)")
    parser.add_argument("stations", nargs="*", help="station IDs (default: all)")
    args = parser.parse_args()
    if not 1 <= args.seconds <= 60:
        parser.error("--seconds must be between 1 and 60")
    unknown = set(args.stations) - {s["id"] for s in BUILTIN_STATIONS}
    if unknown:
        parser.error(f"Unknown station IDs: {sorted(unknown)}")
    jobs = []
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        for station in BUILTIN_STATIONS:
            if args.stations and station["id"] not in args.stations:
                continue
            for i, url in enumerate([station["url"], *station["fallback_urls"]]):
                label = f"{station['id']}[{i}]"
                svc = RadioOnly(station, url, label)
                server = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), _handler(svc)))
                threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
                stack.callback(server.shutdown)
                stack.callback(svc.stopping.set)
                jobs.append(dict(label=label, base=f"http://127.0.0.1:{server.server_port}",
                                 token=svc.token, state=svc.state))
        electron = subprocess.check_output(["node", "-p", "require('electron')"], cwd=ROOT / "app", text=True).strip()
        config = Path(tmp) / "sources.json"
        config.write_text(json.dumps(jobs), encoding="utf8")
        result = subprocess.run([electron, ROOT / "tools/smoke_radio.cjs", config, str(args.seconds)],
                                timeout=30 + (20 + args.seconds) * ((len(jobs) + 3) // 4))
        print(Path(str(config) + ".log").read_text(encoding="utf8"))
        return result.returncode


if __name__ == "__main__":
    sys.exit(main())
