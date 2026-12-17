"""One managed service, shared by two pages. No credentials or networking code."""
import shutil
from pathlib import Path


def apply(ctx):
    binary = True

    def sample():
        usage = shutil.disk_usage(Path.home())
        scale = 1024**3 if binary else 1000**3
        ctx.publish({"total": usage.total / scale, "used": usage.used / scale, "free": usage.free / scale,
                     "unit": "GiB" if binary else "GB"})

    def toggle(event):
        nonlocal binary
        binary = not binary
        sample()

    ctx.on_action("units", toggle)
    ctx.every(2, sample)
