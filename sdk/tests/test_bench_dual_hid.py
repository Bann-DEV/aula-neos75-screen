"""No device I/O. Verify the benchmark keeps the evidence for an interrupted frame."""
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from hwtest import bench_dual_hid as bench


@dataclass
class _Counters:
    frames_ok: int = 101


def test_failed_benchmark_preserves_device_counters_stage_and_last_ack(monkeypatch, tmp_path):
    events = []

    @contextmanager
    def paused():
        events.append("pause")
        try:
            yield
        finally:
            events.append("resume")

    def show(jpeg):
        if screen.dual_hid_frames == 2:
            original = OSError("first error")
            original.winerror = 31
            original.dual_hid_stage = "EP0 Feature 2/3"
            original.dual_hid_failed_at_ns = 1_800_000_000_123_000_000
            raise OSError("BA failed") from original
        screen.dual_hid_frames += 1
        return SimpleNamespace(shown=True, seq=101 + screen.dual_hid_frames, decode_ms=5)

    screen = SimpleNamespace(capabilities=SimpleNamespace(patch_version=6, flags2=0x43f),
                             enter=lambda: None, diag=_Counters, status=_Counters, show_jpeg=show,
                             dual_hid_active=True, dual_hid_frames=0, dual_hid_error=None)
    path = tmp_path / "failure.json"
    monkeypatch.setattr(bench, "paused_screen", paused)
    monkeypatch.setattr(bench, "Screen", SimpleNamespace(open=lambda: nullcontext(screen)))
    monkeypatch.setattr(bench.transport, "enumerate_screens", lambda: [object()])
    monkeypatch.setattr(bench, "_full", lambda index, detail: b"jpeg")
    monkeypatch.setattr(bench, "_make_spectrum_jpegs", lambda *args: [])
    monkeypatch.setattr(bench.time, "sleep", events.append)
    monkeypatch.setattr(sys, "argv", ["bench", "--dual-only", "--frames", "3", "--out", str(path)])

    assert bench.main() == 1
    report = json.loads(path.read_text(encoding="utf-8"))
    assert events == ["pause", 20, "resume"]
    assert not report["ok"] and report["error"] == "BA failed"
    assert [f["message"] for f in report["failures"]] == ["first error", "BA failed"]
    assert report["failures"][0]["stage"] == "EP0 Feature 2/3"
    assert ".123" in report["failures"][0]["failed_at"]
    assert report["failures"][0]["winerror"] == 31
    progress = report["progress"]
    assert progress["case"] == "480x360-light" and progress["mode"] == "dual"
    assert progress["patch_version"] == 6 and progress["flags2"] == 0x43f
    assert progress["frame"] == 2 and progress["last_seq"] == 103
    assert progress["status_before"]["frames_ok"] == 101
    assert progress["failed_at"]


def test_failure_history_stops_on_cause_cycle():
    error = OSError("error")
    error.__cause__ = error
    assert len(bench._failures(error)) == 1


def test_detects_gap_across_groups_and_accepts_wrap():
    screen = SimpleNamespace(dual_hid_frames=0, dual_hid_error=None)
    progress = {"last_seq": 65535}

    def send(frame):
        return SimpleNamespace(shown=True, seq=frame[0], decode_ms=1)

    bench._measure(screen, "test", [b"\x00"], send, False, progress=progress)
    with pytest.raises(RuntimeError, match="帧序号不连续"):
        bench._measure(screen, "next", [b"\x02"], send, False, progress=progress)
    assert progress["last_seq"] == 0 and progress["case"] == "next"
