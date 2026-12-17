import io
from pathlib import Path
from unittest.mock import Mock

import pytest
from PIL import Image

from neos75screen.live import library
from neos75screen.live.feeds import FeedHub
from neos75screen.live.pip_provider import FRAME_STALE_S, PipProvider
from neos75screen.live.runner import WidgetRunner


def jpeg(size=(480, 360)):
    buf = io.BytesIO()
    Image.new("RGB", size, "red").save(buf, format="JPEG")
    return buf.getvalue()


def test_visible_and_explicit_grant_required(tmp_path):
    clock = [100.]
    events = []
    hub = FeedHub()
    p = PipProvider(hub, cache_root=tmp_path, on_change=events.append, now=lambda: clock[0])
    p.sync_subscriptions({"pip"})
    assert not p.snapshot()["want_capture"]
    p.set_foreground(True)
    assert not p.snapshot()["want_capture"]
    cid = p.update_settings({"armed": True})["capture_id"]
    assert cid and events[-1]["want_capture"]
    with pytest.raises(ValueError):
        p.ingest_frame(jpeg((640, 360)), capture_id=cid)
    assert p.ingest_frame(jpeg(), capture_id=cid)["ok"]
    seq, img, fps = p.latest_image()
    runner = WidgetRunner(library.resolve(["neos_pip"]), out_dir=tmp_path, feeds=hub, pip_provider=p)
    assert (seq, fps) == (1, 20)
    assert runner._show(img, None).size == (480, 360)
    clock[0] += FRAME_STALE_S + 1
    p.expire()
    assert p.latest_image()[1] is None and not hub.get("pip")["value"]["streaming"]
    p.set_foreground(False)
    assert not events[-1]["want_capture"]
    assert not p.ingest_frame(jpeg(), capture_id=cid)["ok"]
    p.set_foreground(True)
    assert p.snapshot()["capture_id"] != cid
    assert not p.ingest_frame(jpeg(), capture_id=cid)["ok"]
    assert p.latest_jpeg()[1] is None
    assert not PipProvider(FeedHub(), cache_root=tmp_path).snapshot()["armed"]


def test_wrong_source_type_and_lost_target():
    hub = FeedHub()
    p = PipProvider(hub)
    p.set_foreground(True)
    with pytest.raises(ValueError):
        p.update_settings(dict(armed=True, mode="window", source_id="screen:1", source_name="desktop"))
    state = p.update_settings(dict(armed=True, mode="window", source_id="window:3", source_name="private"))
    assert "private" not in str(hub.get("pip"))
    p.report_status({"lost": True, "capture_id": state["capture_id"]})
    assert not p.snapshot()["armed"] and not p.snapshot()["source_id"]
    p.update_settings(dict(armed=True, mode="auto_pip"))
    assert not p.update_settings(dict(mode="screen"))["want_capture"]


def test_inplace_options_and_no_video_departure_cache(tmp_path: Path):
    old, new = library.resolve(["neos_pip", "neos_pip?fit=contain"])
    runner = WidgetRunner([old], out_dir=tmp_path)
    runner._native_pip.add(old)
    runner._live_options.add(old)
    runner._apply_inplace_option_updates([new], {old: Mock()})
    assert runner._native_pip == {new}
    assert runner._frame_visit(True) is None
