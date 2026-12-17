"""Unit tests for PipProvider demand-driven capture and RAM fast-path."""
from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from neos75screen import constants as c
from neos75screen.live.feeds import FeedHub
from neos75screen.live.pip_provider import FRAME_STALE_S, PipProvider


def _make_jpeg(w: int = 320, h: int = 180, color: tuple[int, int, int] = (20, 120, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


class TestPipProvider(unittest.TestCase):
    def test_demand_driven_capture_and_ingest(self) -> None:
        clock = [100.0]
        events: list[dict] = []
        hub = FeedHub()
        prov = PipProvider(hub, on_change=events.append, now=lambda: clock[0])

        self.assertFalse(prov.snapshot()["want_capture"])
        prov.sync_subscriptions({"pip"})
        self.assertTrue(prov.snapshot()["want_capture"])
        self.assertTrue(any(e.get("want_capture") is True for e in events))

        # Reject non-JPEG payload
        with self.assertRaises(ValueError):
            prov.ingest_frame(b"not-a-jpeg")

        jpeg = _make_jpeg(640, 360)
        res = prov.ingest_frame(jpeg, source_id="window:42", source_name="Picture-in-Picture")
        self.assertTrue(res["ok"])
        self.assertEqual(res["frame_seq"], 1)

        seq, img, fps = prov.latest_image()
        self.assertEqual(seq, 1)
        self.assertIsNotNone(img)
        assert img is not None
        self.assertEqual(img.size, c.PANEL_SIZE)
        self.assertEqual(fps, 20)

        # Frame becomes stale after FRAME_STALE_S
        clock[0] += FRAME_STALE_S + 0.5
        seq2, img2, _ = prov.latest_image()
        self.assertEqual(seq2, 0)
        self.assertIsNone(img2)

        # Leaving page stops capture demand
        prov.sync_subscriptions(set())
        self.assertFalse(prov.snapshot()["want_capture"])

    def test_actions_sources_and_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hub = FeedHub()
            prov = PipProvider(hub, cache_root=root)

            prov.set_available_sources([
                {"id": "window:1", "name": "Bilibili - 画中画", "kind": "window", "is_pip": True},
                {"id": "window:2", "name": "YouTube", "kind": "window", "is_pip": False},
                {"id": "screen:0", "name": "Entire Screen", "kind": "screen", "is_pip": False},
            ])
            snap = prov.invoke("toggle_fit")
            self.assertEqual(snap["fit"], "contain")

            snap2 = prov.invoke("next_window")
            self.assertEqual(snap2["mode"], "window")
            self.assertEqual(snap2["source_id"], "window:1")

            # Reload from disk preserves mode/fit/source
            prov2 = PipProvider(FeedHub(), cache_root=root)
            snap3 = prov2.snapshot()
            self.assertEqual(snap3["fit"], "contain")
            self.assertEqual(snap3["mode"], "window")
            self.assertEqual(snap3["source_id"], "window:1")


if __name__ == "__main__":
    unittest.main()
