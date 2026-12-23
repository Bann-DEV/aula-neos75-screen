"""Live widget runner: renders HTML widgets in the desktop or standalone browser (live/render.py) and pushes frames to the screen.

Each widget is a 480x360 page that exposes `window.neos75Update(data)` (see design/widgets/data.js).
The runner feeds it fresh data, foreground time and any mapped gestures, captures the page and sends
the changes. All widgets stay loaded in their own browser tabs, so a switch is immediate.

With firmware that has host pages (`capabilities.host_pages`) every widget is its own page in the screen
knob's cycle, turned to like a stock page (the first is "Page 7"); otherwise the widgets share the slot and a
press switches. In `skip_stock_pages` mode the service takes over turns and calls `step_page` to cycle
the widgets in one slot. With `config` (see `library`) the selection is re-read while running: pages can be added,
removed or reordered at any time, and the runner re-registers the page count with the firmware; no flashing.
While the knob has moved the screen to a stock page (slot hidden) nothing is sent; when the slot is shown
again the current frame is sent. When the screen goes away (unplugged, the keyboard reconnected) `run` raises
DeviceLost within a render period; open the screen again for a new runner.

Rendering and sending overlap: the main thread renders (headless Chrome) at each page's own rate and hands the
newest frame to a sender thread, which brings the screen to it (changed tiles as region frames, a full frame
when needed). If the sender is still busy the waiting frame is replaced, so the screen always gets the newest
picture and never a backlog. On departure the last acknowledged canvas becomes that page's preview.
Track and artwork changes invalidate old previews even during continuous animation.

Live HTML pages automatically use spare capacity for smoother motion. The sender measures whole screen
updates including all region acknowledgements. The renderer follows its target until the page changes
or goes idle. Native media and offline captures keep their own timing.

After IDLE_AFTER_S without sustained motion the runner polls slowly, with occasional extra samples
to catch restarting animations. For pages without a rate hint, `interval` sets the idle polling interval.
While a stock page is shown, changed previews wait for the realtime slot to become visible again.
The audio spectrum runs only while a page that declares `<body data-audio>` is shown.

`out_dir` instead of a screen writes the frames to files (offline check, no device).
"""
from __future__ import annotations

import contextlib
import io
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from urllib.parse import parse_qsl

from PIL import Image, ImageChops

from .. import constants as c
from ..errors import DeviceLost, FrameRejected, Neos75Error
from ..imaging import encode_jpeg
from ..protocol import PageEvent
from . import cdp, contracts, feeds as feeds_mod, library, media_source, render
from ._provider_util import finite_float
from .apple_music import is_apple_music
from .pacing import DEFAULT_FPS, MIN_FPS, AdaptiveFPS, IdlePoll, page_rates, wait_for_frame
from .regions import (MAX_PIXELS as REGION_MAX_PIXELS, MAX_REGIONS as REGION_MAX_COUNT, TILE,
                      dirty_regions, live_regions, solid_fill_rects)
from .providers import ExternalMedia, MediaProvider, SpectrumProvider, SystemProvider

KEYBOARD_INTERVAL = 5.0
CONFIG_CHECK_S = 1.0
CACHE_REFRESH_S = 15.0     # page cache: re-upload a page's picture after this long
CACHE_SPACING_S = 1.0      # ordinary background refreshes (~10 KB, ~0.2 s of link time)
CACHE_QUIET_S = 0.5        # a full cache upload can't yield the link to the next animation frame
CACHE_SETTLE_S = 0.15      # coalesce a track change followed by its cover or another skip
CACHE_UPDATE_S = 0.45      # stagger changed previews across several live frames
ANIMATION_PRIORITY_S = 0.5  # bounded head start for visible animation over background previews
CACHE_QUALITY = 80         # shown only until the live frame arrives; fitted to the device's slot size
STATS_S = 30.0             # log frame/region/byte rates this often
MOTION_GAP_S = 0.5         # longer gaps between visual changes count as isolated updates
IDLE_AFTER_S = 2.0         # a page without sustained motion this long ...
IDLE_FPS = 4.0             # ... polls at this rate plus occasional probes (a paused tape at 12 fps cost
                           # ~0.28 of a core in Chrome + Python for frames that were never sent)
MOTION_QUALITY_DROP = 20        # lower JPEG quality during large motion/transitions for ~1.5x higher fps
MOTION_QUALITY_FLOOR = 58       # never drop below this quality even on low-quality pages
MOTION_QUALITY_MIN_PIXELS = 20_000  # small updates (clock digits, progress bars) stay at full quality
# V6's second scan-out buffer (ADDR_RGB_BASE on both stock variants). On the
# keyboard, updating a 192x192 JPEG takes ~44 ms here vs ~30 ms on FB0.
V6_FB1 = 0x800FE604
V6_FLIP_MIN_PIXELS = 25_000
REFINE_SETTLE_S = 0.25          # send one crisp full-quality refinement pass after large motion settles


def _capture(page: cdp.Page | render.ElectronBridgePage) -> tuple[bytes, Image.Image | None]:
    """Return a cache key and any decoded pixels. Identical CDP PNGs need no decoding."""
    if hasattr(page, "screenshot_image"):
        image = render.screenshot_image(page)
        return image.tobytes(), image
    return page.screenshot(), None


def _frame_error(exc: Exception) -> str:
    """Show which part failed first, even when a fallback write also failed."""
    stage = getattr(exc, "dual_hid_stage", None) or getattr(exc, "frame_stage", None)
    detail = f"{stage}: {exc}" if stage else str(exc)
    first = exc.__cause__
    original_stage = getattr(first, "dual_hid_stage", None)
    if original_stage:
        return f"{original_stage}: {first} → {detail}"
    return detail


@dataclass(frozen=True)
class _PreviewPolicy:
    """Inputs that invalidate a cached page early. Live delivery is independent."""
    fields: tuple[str, ...] = ("has_media", "app", "source", "title", "artist", "album", "artwork_id")
    feeds: frozenset[str] | None = None

    @classmethod
    def from_attrs(cls, attrs: dict[str, str]) -> _PreviewPolicy:
        def names(key: str) -> list[str]:
            return attrs[key].replace(",", " ").split()

        fields = tuple(names("data-preview-fields")) if "data-preview-fields" in attrs else cls.fields
        feeds = frozenset(names("data-preview-feeds")) if "data-preview-feeds" in attrs else None
        return cls(fields, feeds)

    def watches(self, alias: str, source: str) -> bool:
        return alias in self.feeds if self.feeds is not None else source not in feeds_mod.STREAMING_TOPICS


_DEFAULT_PREVIEW = _PreviewPolicy()


@dataclass
class _Visit:
    """Each visit owns its last complete frame, independent of the sender's pending frame."""
    page: int
    fields: tuple | None
    feeds: tuple = ()
    shown: Image.Image | None = None


@dataclass
class _CacheWrite:
    jpeg: bytes
    epoch: int | None = None
    gen: int | None = None
    deadline: float | None = None
    confirmed: bool | None = None   # None until the device has answered
    cancelled: bool = False
    retry: bool = False


class _Sender(threading.Thread):
    """Send the newest frame, allowing an overdue preview between complete live updates."""

    def __init__(self, runner: WidgetRunner) -> None:
        super().__init__(name="neos75-sender", daemon=True)
        self.runner = runner
        self.cv = threading.Condition()
        self.frame: Image.Image | None = None
        self.force = False
        self.motion = False
        self.refine = False
        self.page: int | None = None                         # the host page the waiting frame shows
        self.visit: _Visit | None = None
        self.pacing: AdaptiveFPS | None = None
        self.render_s = 0.0
        self.replaced = False
        self.jobs: OrderedDict[int, _CacheWrite] = OrderedDict()
        self.cache_after = 0.0
        self.stopping = False
        self._wake_on_pop = False
        self.shown: Image.Image | None = None
        self.failures = 0
        self.fatal: BaseException | None = None

    def has_pending(self) -> bool:
        with self.cv:
            return self.frame is not None

    def prioritize_animation(self, now: float) -> None:
        """Reserve one short window, then leave a gap for overdue previews."""
        with self.cv:
            if not self.cache_after or now >= self.cache_after + CACHE_UPDATE_S:
                self.cache_after = now + ANIMATION_PRIORITY_S

    def arm_slot_wake(self) -> bool:
        """Ask the sender to wake the render loop once the queued frame is picked up for USB send.
        Returns True if a frame is still queued (caller should wait), False if already popped."""
        with self.cv:
            if self.frame is None or self.stopping:
                return False
            self._wake_on_pop = True
            return True

    def post(self, frame: Image.Image, force: bool, page: int | None = None, *,
             pacing: AdaptiveFPS | None = None, render_s: float = 0.0, visit: _Visit | None = None,
             motion: bool = False, refine: bool = False) -> None:
        with self.cv:
            if self.frame is not None and not self.refine and not refine and self.pacing is pacing:
                self.replaced = True
            prev_refine = self.refine
            self.pacing, self.render_s = pacing, render_s
            self.frame = frame            # replaces a frame that was not sent yet: newest wins
            self.force = self.force or force
            if force:
                self.cache_after = 0.0  # a page turn ends the previous animation
            self.page = page
            self.visit = visit
            self.motion = motion and not self.force
            self.refine = refine and not self.force
            if (prev_refine or refine) and not self.refine:
                clear = getattr(self.runner, "_clear_refine_inflight", None)
                if clear is not None:
                    clear()
            self.cv.notify()

    def cache(self, page: int, jpeg: bytes, gen: int | None = None, epoch: int | None = None,
              *, urgent: bool = False) -> _CacheWrite:
        job = _CacheWrite(jpeg, epoch, gen, time.perf_counter() + CACHE_UPDATE_S if urgent else None)
        with self.cv:
            self.jobs.pop(page, None)
            self.jobs[page] = job
            if urgent:
                self.jobs.move_to_end(page, last=False)
            self.cv.notify()
        return job

    def clear_cache_jobs(self) -> None:
        with self.cv:
            self.jobs.clear()
            self.cache_after = 0.0

    def stop(self) -> None:
        with self.cv:
            self.stopping = True
            if self._wake_on_pop:
                self._wake_on_pop = False
                self.runner._wake.set()
            self.cv.notify()
        self.join(timeout=5)

    def run(self) -> None:
        r = self.runner
        while True:
            with self.cv:
                # A turn may arrive before the render thread has captured the new page.
                # The next frame post or stop wakes us, including when returning from a stock page.
                while not self.stopping and self.frame is None and (not self.jobs or r._cache_blocked):
                    self.cv.wait()
                if self.stopping:
                    return
                delay = self.cache_after - time.monotonic() if self.jobs and self.cache_after else 0.0
                if self.frame is None and delay > 0:
                    # No more live changes (e.g. reduced motion) must still release queued previews.
                    self.cv.wait(delay)
                    continue
                # Never delay a page's first frame. A continuously full queue must still
                # let a changed preview through, leaving the pending live frame replaceable.
                first = next(iter(self.jobs.values()), None)
                if self.frame is None or (first and first.deadline is not None and not self.force and delay <= 0
                                          and not r._cache_blocked and self.shown is not None
                                          and time.perf_counter() >= first.deadline):
                    frame = None
                    job = self.jobs.popitem(last=False)
                else:
                    frame, force, page, visit = self.frame, self.force, self.page, self.visit
                    pacing, render_s = self.pacing, self.render_s
                    motion, refine = self.motion, self.refine
                    self.replaced = False
                    self.frame, self.force, self.visit = None, False, None
                    self.motion, self.refine = False, False
                    if self._wake_on_pop:
                        self._wake_on_pop = False
                        r._wake.set()
            try:
                if frame is not None:
                    try:
                        if not r._still_on(page):
                            self.shown = None   # the knob moved on: this picture is of the page it left
                            continue
                        r._sending_page = page   # _show checks it between region frames (subclasses keep _show(frame, shown))
                        r._send_motion = motion
                        r._send_refine = refine
                        if getattr(r, "screen", None) is not None:
                            r.screen.frame_page = page   # page-tag firmware drops it if the knob has left the page
                        previous = None if force else self.shown
                        # Ignore the initial full frame, forced repaints and no-op comparisons.
                        if visit is not None or (pacing is not None and previous is not None):
                            before = r.frames + r.regions
                        if pacing is not None and previous is not None:
                            send_at = time.perf_counter()
                        shown = r._show(frame, previous)
                        if not r._still_on(page):
                            # Sent in the few ms between the knob step and its page event reaching us: the
                            # device may show this picture of the previous page until the next full frame.
                            r.late_frames += 1
                            r.log(f"a frame of {library.page_label(page)} reached the screen after the knob moved")
                            shown = None
                        elif pacing is not None and not r._hidden:
                            if shown is None:
                                pacing.back_off()
                            elif previous is not None and r.frames + r.regions > before:
                                # Charge replacements to the transfer blocking the queue, never to
                                # the next frame after a cache upload or full page switch.
                                with self.cv:
                                    replaced = self.replaced and self.pacing is pacing
                                pacing.observe(render_s, time.perf_counter() - send_at, replaced)
                        if visit is not None and shown is not None and not r._hidden and r.frames + r.regions > before:
                            # Never use a speculative render or a partially acknowledged set of regions.
                            # A late completion can only write into the visit that submitted this frame.
                            visit.shown = shown
                        self.shown = shown
                    finally:
                        r._send_motion = False
                        r._send_refine = False
                        if refine:
                            clear = getattr(r, "_clear_refine_inflight", None)
                            if clear is not None:
                                clear()
                else:
                    cache_page, write = job
                    cache_epoch, cache_gen = write.epoch, write.gen
                    lock = getattr(r, "_cache_op_lock", None)
                    with (lock if lock is not None else contextlib.nullcontext()):
                        if write.cancelled or (cache_epoch is not None and r._cache_epoch != cache_epoch):
                            continue
                        try:
                            write.confirmed = r._upload_cache(cache_page, write.jpeg)
                        except DeviceLost:
                            raise
                        except (Neos75Error, ValueError, OSError) as exc:
                            # A failed background cache upload leaves the shown canvas intact and keeps
                            # the page in cooldown so a persistently failing page cannot starve others.
                            epoch_ok = cache_epoch is None or getattr(r, "_cache_epoch", cache_epoch) == cache_epoch
                            gens = getattr(r, "_cache_gen", None)
                            gen_ok = cache_gen is None or gens is None or gens.get(cache_page) == cache_gen
                            if not write.cancelled and epoch_ok and gen_ok and hasattr(r, "_cache_jpeg"):
                                r._cache_jpeg.pop(cache_page, None)
                            write.confirmed = False
                            r.log(f"page cache {library.page_label(cache_page)}: {_frame_error(exc)}")
                            continue
                self.failures = 0
            except DeviceLost as exc:
                if getattr(exc, "frame_stage", None) or getattr(exc, "dual_hid_stage", None):
                    r.log(f"screen transfer interrupted: {_frame_error(exc)}")
                r._wake.set()   # the render loop sees `screen.lost` and ends the run
                return
            except (Neos75Error, ValueError, OSError) as exc:
                # A rejected, oversized, or timed-out frame: show the next one in full. Keep going; back off if it repeats.
                if frame is not None and pacing is not None:
                    pacing.back_off()
                self.failures += 1
                self.shown = None
                r.log(f"send failed ({self.failures}): {_frame_error(exc)}")
                time.sleep(min(2.0, 0.1 * self.failures))
            except Exception as exc:  # noqa: BLE001 - unexpected crash must wake and surface to runner
                self.fatal = exc
                r.log(f"sender crashed: {exc!r}")
                r._wake.set()
                return


class WidgetRunner:
    def __init__(self, pages: Sequence[library.Widget | Path] = (), screen=None, out_dir: Path | None = None,  # noqa: ANN001
                 interval: float = 1.0, quality: int = 88, log=print,  # noqa: ANN001
                 config: Path | None = None, external_media: ExternalMedia | None = None,
                 feeds: feeds_mod.FeedHub | None = None,
                 feed_policy: feeds_mod.FeedPolicy | None = None,
                 on_subscriptions_changed: Callable[[set[str]], None] | None = None,
                 on_media_change: Callable[[dict | None], None] | None = None,
                 on_foreground_change: Callable[[library.Widget | None, bool], None] | None = None,
                 skip_stock_pages: bool = False, on_local_page: Callable[[PageEvent], None] | None = None,
                 pip_provider=None, on_state_patch: Callable[[str, dict], None] | None = None) -> None:  # noqa: ANN001
        if (screen is None) == (out_dir is None):
            raise ValueError("give either a screen or an out_dir")
        self.external_media = external_media
        self.standby = None  # optional service-owned temporary display, outside the knob cycle
        self.temporary = None
        self._banner = None
        self.feeds = feeds
        self.feed_policy = feed_policy or feeds_mod.FeedPolicy()
        self.on_subscriptions_changed = on_subscriptions_changed
        self.on_media_change = on_media_change
        self.on_foreground_change = on_foreground_change
        self.on_state_patch = on_state_patch
        # A taken turn doesn't move the device. Share a single realtime slot so wrapping
        # never touches stock pages, and never tag a frame with a virtual page number.
        self.skip_stock_pages = bool(skip_stock_pages and screen is not None and screen.capabilities.knob_takeover)
        self.on_local_page = on_local_page
        self.pip_provider = pip_provider
        self._last_reported_subs: set[str] | None = None
        self.subscription_context = (None, frozenset())
        self._last_reported_track: tuple | None = None
        self._last_reported_fg: tuple[library.Widget | None, bool] | None = None
        self._fg_lock = threading.Lock()
        self.media: MediaProvider | None = None
        self.spectrum: SpectrumProvider | None = None
        self.config = config
        if config is not None and not pages:
            pages = library.resolve(library.load(config))
        if not pages:
            raise ValueError("no pages")
        self.pages = [p if isinstance(p, library.Widget) else library.Widget(Path(p).resolve()) for p in pages]
        self.screen, self.out_dir = screen, out_dir
        if screen is not None:
            # hardware benchmarks: v4 region frames 23 -> 38 fps (w=2);
            # v5 64-slot RX ring + direct_fb pushes 480x360 full frames 4.37 -> 7.32 fps (w=3, 0 overflows).
            caps = getattr(screen, "capabilities", None)
            screen.ack_window = 3 if getattr(caps, "direct_fb", False) else 2
        self.interval, self.quality, self.log = interval, quality, log
        self.index = 0
        self._wake = threading.Event()          # a knob/page/visibility event: do not wait out the interval
        self._force = threading.Event()
        self._retry_audio = threading.Event()   # restart spectrum capture after permission_denied
        self._hidden = False                          # the screen shows a stock page, not our slot
        self._input_lock = threading.Lock()
        self._inputs: list[dict[str, str]] = []
        self._actions: list[dict] = []
        self._input_pages: set[library.Widget] = set()
        self._state_pages: set[library.Widget] = set()
        self._foreground: library.Widget | None = None
        self._tick_at = 0.0
        self._motion_at = 0.0
        self._wake_for_input = True
        self._audio: set[library.Widget] = set()      # pages that read the spectrum (`<body data-audio>`)
        self._native_pip: set[library.Widget] = set() # pages opting into RAM PiP frame fast-path (`<body data-native-pip>`)
        self._last_frame: Image.Image | None = None   # the last render of the shown page and when it changed
        self._last_capture: bytes | None = None        # PNG or RGB equality skips the pixel diff
        self._changed_at = 0.0
        self._change_count = 0                       # visible changes in the current run of motion
        self._step = 0                          # steps queued for the shared realtime slot
        self._target: int | None = None         # page mode: the page the knob moved to
        self.frames = 0
        self.keyboard_interval = KEYBOARD_INTERVAL
        self._keyboard: dict = {}
        self._keyboard_at = float("-inf")
        self._fps: dict[library.Widget, float] = {}   # a page's own rate (`<body data-fps>`)
        self._max_fps: dict[library.Widget, float] = {}  # adaptive ceiling for live HTML pages
        self._quality: dict[library.Widget, int] = {} # a page's own JPEG quality (`<body data-quality>`)
        self._live_options: set[library.Widget] = set()  # pages declaring `<body data-live-options>`
        self._tab_artwork_id: dict[object, str] = {}     # last artwork_id delivered to each live browser tab
        self._frame_contracts = {}
        self._feed_specs: dict[library.Widget, str] = {} # raw `<body data-feeds="...">` per loaded widget
        self._feed_subs: dict[library.Widget, dict[str, tuple[str | None, bool]]] = {}
        self._tab_feed_revs: dict[object, dict[str, tuple[str, int]]] = {}
        self._tab_feeds_reset: set[object] = set()
        self._feeds_dirty = threading.Event()
        self.regions = 0                               # region frames sent
        self.bytes = 0                                 # JPEG bytes sent
        self.late_frames = 0                           # frames that crossed a knob step (see _Sender)
        self._sending_page: int | None = None          # the host page of the frame being sent
        self._send_motion = False                      # set by _Sender around _show() for motion-adaptive quality
        self._send_refine = False                      # set by _Sender around _show() for crisp still-frame polish
        self._check_region_fb = False                  # one read-only probe after a full JPEG
        self._large_region: tuple[int | None, float] | None = None
        self._soft_lock = threading.Lock()
        self._soft_full = False                        # True if the whole shown canvas was encoded at motion quality
        self._soft_box: tuple[int, int, int, int] | None = None  # x0, y0, x1, y1 union of motion-quality regions
        self._soft_at = 0.0                            # monotonic time of the last soft-quality frame sent
        self._soft_page: int | None = None             # page index owning the soft state
        self._refine_inflight = False
        self._sender: _Sender | None = None
        self._cached: dict[int, float] = {}            # page cache: page index -> last attempt/upload time
        self._cache_jpeg: dict[int, tuple[bytes, bytes]] = {}  # page index -> (capture_key, encoded_jpeg)
        self._cache_writes: dict[int, _CacheWrite] = {}  # last upload per device slot, separate from JPEG reuse
        self._cache_due: dict[int, float] = {}          # changed or unconfirmed slots, earliest retry time
        self._preview_policy: dict[library.Widget, _PreviewPolicy] = {}
        self._cache_fields: dict[int, tuple] = {}
        self._cache_feeds: dict[int, tuple] = {}       # page index -> non-streaming feed signature for cache invalidation
        self._visit: _Visit | None = None
        self._exit_frames: dict[int, Image.Image | bytes] = {}  # acknowledged canvas, then just its slot JPEG
        self._cache_gen: dict[int, int] = {}           # page index -> monotonic upload generation within epoch
        self._cache_epoch = 0                          # monotonic across _register(); never reset
        self._cache_op_lock = threading.Lock()         # serializes _register() with in-flight UC uploads
        self._cache_at = float("-inf")
        self._warm = True                              # upload every page's picture on the next pass
        self._config_stamp = self._stamp()
        self._config_at = time.monotonic()
        self._file_stamps: dict[library.Widget, tuple | None] = {}
        self._file_check_at = time.monotonic()
        self._media_encode_cache: OrderedDict[tuple, tuple[list[tuple[int, int, int, int]] | None, list[bytes]]] = OrderedDict()
        self._media_encode_bytes = 0
        self._media_encode_lock = threading.Lock()

    def _keyboard_status(self) -> dict:
        """kb_battery (None until the keyboard reports), kb_charging, kb_link; {} without support (the
        widgets then keep their preview values) and the last good values when a read fails."""
        if self.screen is None or not self.screen.capabilities.telemetry:
            return {}
        now = time.monotonic()
        if now - self._keyboard_at >= self.keyboard_interval:
            self._keyboard_at = now
            try:
                k = self.screen.keyboard()
            except Exception as exc:  # noqa: BLE001 - a missed poll only delays the status bar
                self.log(f"keyboard status: {exc}")
            else:
                self._keyboard = {"kb_battery": k.battery if k.reported else None,
                                  "kb_charging": k.charging, "kb_link": k.link}
        return self._keyboard

    @property
    def paged(self) -> bool:
        """Each widget is a page of the screen knob's cycle (firmware with host pages)."""
        return not self.skip_stock_pages and self.screen is not None and bool(self.screen.capabilities.host_pages)

    def page_label(self, index: int) -> str:
        return library.page_label(index, skip_stock_pages=self.skip_stock_pages)

    def step_page(self, direction: int) -> None:
        """Queue relative steps so several turns during a slow frame wrap together."""
        with self._input_lock:
            self._step += direction
        self._wake.set()

    @property
    def switch_on_press(self) -> bool:
        """Legacy firmware shares one slot and has no host page navigation."""
        return not self.paged and not self.skip_stock_pages

    def _on_knob(self, event) -> None:  # noqa: ANN001
        if event.direction == 0 and event.knob == "screen" and self.switch_on_press:
            self.step_page(1)

    def _on_page(self, event) -> None:  # noqa: ANN001
        if event.page != self.index:
            self._leave_page()
        self._target = event.page
        self._wake.set()

    def _on_visibility(self, event) -> None:  # noqa: ANN001
        self._hidden = not event.visible
        if event.visible:
            self._force.set()
        else:
            self._leave_page()
            w = self.pages[self.index] if 0 <= self.index < len(self.pages) else None
            self._notify_foreground_change(w, False)
        self._wake.set()

    def request_repaint(self) -> None:
        """Send the next visible frame even for a static page. Keep page selection and HID ownership."""
        self._force.set()
        self._wake.set()

    def _leave_page(self) -> None:
        with self._input_lock:
            self._foreground = None
            self._inputs.clear()
            self._actions.clear()
        self._clear_soft()

    def _picture_changed(self, now: float, *, fresh: bool) -> None:
        """Use the same visual cadence for idle detection and preview scheduling.

        Only call on changed pixels. A slow animation may repeat a picture
        across samples, and an isolated clock tick must not reserve the link.
        """
        continuous = now - self._changed_at < MOTION_GAP_S
        self._changed_at = now
        if fresh or continuous:
            self._motion_at = now
        if fresh or self._sender is None or self._sender.shown is None:
            self._change_count = 0
            return
        self._change_count = self._change_count + 1 if continuous else 1
        if self._change_count == 2:  # once at onset, never renewed by a loop
            self._sender.prioritize_animation(now)

    def _clear_soft(self) -> None:
        with self._soft_lock:
            self._soft_full = False
            self._soft_box = None
            self._soft_at = 0.0
            self._soft_page = None

    def _mark_soft(self, page: int | None, full: bool, rects: Sequence[tuple[int, int, int, int]] | None) -> None:
        with self._soft_lock:
            if (not self._soft_full and self._soft_box is None) or self._soft_page != page:
                self._soft_full = False
                self._soft_box = None
                self._soft_page = page
            self._soft_at = time.monotonic()
            if full:
                self._soft_full = True
                self._soft_box = None
            elif not self._soft_full and rects:
                if self._soft_box is None:
                    x0 = min(x for x, _, _, _ in rects)
                    y0 = min(y for _, y, _, _ in rects)
                    x1 = max(x + w for x, _, w, _ in rects)
                    y1 = max(y + h for _, y, _, h in rects)
                else:
                    x0, y0, x1, y1 = self._soft_box
                    for x, y, w, h in rects:
                        x0 = min(x0, x)
                        y0 = min(y0, y)
                        x1 = max(x1, x + w)
                        y1 = max(y1, y + h)
                self._soft_box = (x0, y0, x1, y1)
        if self._wake_for_input:
            self._wake.set()

    def _peek_soft(self, page: int | None) -> tuple[bool, tuple[int, int, int, int] | None]:
        with self._soft_lock:
            if (not self._soft_full and self._soft_box is None) or self._soft_page != page:
                return False, None
            return self._soft_full, self._soft_box

    def _soft_due(self, page: int | None, now: float) -> tuple[bool, float | None]:
        with self._soft_lock:
            if (self._refine_inflight or (not self._soft_full and self._soft_box is None)
                    or self._soft_page != page):
                return False, None
            remaining = self._soft_at + REFINE_SETTLE_S - now
            if remaining <= 0.0:
                return True, None
            return False, max(0.01, remaining)

    def _mark_refine_inflight(self) -> None:
        with self._soft_lock:
            self._refine_inflight = True

    def _clear_refine_inflight(self) -> None:
        with self._soft_lock:
            self._refine_inflight = False

    def page_input(self, knob: str, gesture: str) -> bool:
        """Called by the knob worker only for a gesture explicitly mapped to the foreground page."""
        with self._input_lock:
            pages, index = self.pages, self.index
            if (self._hidden or self._target is not None or self._step or self._force.is_set()
                    or self._foreground not in self._input_pages or not 0 <= index < len(pages)
                    or self._foreground != (self.temporary or pages[index]) or not self._still_on(index)):
                return False
            self._inputs.append({"knob": knob, "gesture": gesture})
            if self._wake_for_input:
                self._wake.set()
            return True

    def push_action(self, action_event: dict) -> bool:
        """Queue a resolved page action event for delivery in `DATA.frame.actions` on the next frame."""
        if not isinstance(action_event, dict):
            return False
        with self._input_lock:
            pages, index = self.pages, self.index
            if (
                self._hidden
                or self._target is not None
                or self._step
                or not 0 <= index < len(pages)
                or not self._still_on(index)
            ):
                return False
            self._actions.append(dict(action_event))
            self._wake.set()
            return True

    def _active_frame(self, widget: library.Widget, now: float) -> dict:
        """Only a live update advances page time or consumes input. Never catch up time off screen."""
        with self._input_lock:
            same_widget = self._foreground == widget
            fresh = not same_widget or self._force.is_set()
            dt = 0.0 if fresh else max(0.0, now - self._tick_at)
            events = [] if fresh else self._inputs
            self._inputs = []
            actions = self._actions if same_widget else []
            self._actions = []
            self._foreground, self._tick_at = widget, now
        frame: dict = {"active": True, "dt_ms": dt * 1000, "inputs": events}
        if actions:
            frame["actions"] = actions
        return frame

    def retry_audio(self) -> bool:
        """Schedule a restart when the spectrum provider stopped on permission_denied."""
        spectrum = self.spectrum
        if spectrum is None or spectrum.status.get("state") != "permission_denied":
            return False
        self._retry_audio.set()
        self._wake.set()
        return True

    def invalidate_feeds(self) -> None:
        """Re-evaluate feed authorizations and force subscribed tabs and caches to refresh."""
        self._feeds_dirty.set()
        self._wake.set()

    def wake_for_feed(self, topic: str) -> None:
        """Wake the render loop when a subscribed feed topic changes or expires."""
        foreground = (self.temporary or self.pages[self.index]) if not self._hidden and self.index < len(self.pages) else None
        for widget, subs in list(self._feed_subs.items()):
            policy = self._preview_policy.get(widget, _DEFAULT_PREVIEW)
            if any(auth and src == topic and (widget == foreground or policy.watches(alias, src))
                   for alias, (src, auth) in subs.items()):
                self._wake.set()
                return

    def _resolve_widget_feeds(self, widget: library.Widget, raw_spec: str) -> None:
        spec = raw_spec.strip()
        registry = self.feed_policy.registry
        if registry or spec:
            self._feed_specs[widget] = spec
        else:
            self._feed_specs.pop(widget, None)
        if registry:
            plan = registry.resolve(widget, spec)
            self._frame_contracts[widget] = plan.frames
            if "spectrum" in plan.frame_topics:
                self._audio.add(widget)
            subscriptions = plan.feeds
        else:
            opts = dict(parse_qsl(widget.query, keep_blank_values=True))
            subscriptions = self.feed_policy.subscriptions(widget, spec, opts)
        if (subscriptions.get("state") == ("state:" + widget.stem, True)
                and contracts.uses(widget.path, "page.state@1")):
            self._state_pages.add(widget)
        else:
            self._state_pages.discard(widget)
        if subscriptions:
            self._feed_subs[widget] = subscriptions
        else:
            self._feed_subs.pop(widget, None)

    def _render_pages(self):
        if self.temporary and self.temporary not in self.pages:
            return [*self.pages, self.temporary]
        return self.pages

    def _compose(self, frame, changed):
        banner = self.standby.banner if self.standby else None
        if self._banner != banner:
            changed = True
            self._banner = banner
            self._visit = None
        if self.standby and (changed or self._sender.shown is None or self.temporary or banner):
            frame = self.standby.compose(frame)
        return frame, changed

    def _authorized_source_keys(self) -> set[str]:
        keys: set[str] = set()
        if self.standby:
            keys.update(self.standby.rules.topics)
        for widget in self._render_pages():
            subs = self._feed_subs.get(widget)
            if not subs:
                continue
            for source_key, authorized in subs.values():
                if authorized and source_key:
                    keys.add(source_key)
        return keys

    def _notify_subscriptions_changed(self, *, force_empty: bool = False) -> None:
        cb = self.on_subscriptions_changed
        if cb is None:
            return
        current = set() if force_empty else self._authorized_source_keys()
        # The same topic can move between a slot, a temporary page and a rule.
        # Report that transfer even when the combined set has not changed.
        context = (None, frozenset()) if force_empty else (
            self.temporary, frozenset(self.standby.rules.topics) if self.standby else frozenset()
        )
        if current == self._last_reported_subs and context == self.subscription_context:
            return
        self.subscription_context = context
        self._last_reported_subs = set(current)
        try:
            cb(set(current))
        except Exception as exc:  # noqa: BLE001 - provider errors must not crash the runner
            self.log(f"subscriptions callback: {exc}")

    def _notify_media_change(self, data: dict | None) -> None:
        cb = self.on_media_change
        if cb is None:
            return
        if data is None or not data.get("has_media"):
            key: tuple = (False,)
            payload: dict | None = None
        else:
            title = str(data.get("title") or "")
            artist = str(data.get("artist") or "")
            album = str(data.get("album") or "")
            app = str(data.get("app") or "")
            artwork_id = str(data.get("artwork_id") or "")
            artwork = str(data.get("artwork") or "")
            artwork_color = str(data.get("artwork_color") or "")
            source = str(data.get("source") or "")
            # Apple Music sometimes publishes duration after the track. Position and cover
            # updates must not repeatedly start a lyrics lookup.
            duration = finite_float(data.get("dur")) or 0
            duration_key = round(duration) if is_apple_music(app, source) else 0
            key = (True, title, artist, album, app, artwork_id, source, duration_key)
            payload = {
                "has_media": True,
                "title": title,
                "artist": artist,
                "album": album,
                "app": app,
                "source": source,
                "dur": duration,
                "artwork_id": artwork_id,
                "artwork": artwork,
                "artwork_color": artwork_color,
            }
        if key == self._last_reported_track:
            return
        self._last_reported_track = key
        try:
            cb(payload)
        except Exception as exc:  # noqa: BLE001 - provider errors must not crash the runner
            self.log(f"media callback: {exc}")

    def _notify_foreground_change(self, widget: library.Widget | None, active: bool) -> None:
        cb = self.on_foreground_change
        if cb is None:
            return
        state = (widget, bool(active))
        with self._fg_lock:
            if state == self._last_reported_fg:
                return
            self._last_reported_fg = state
        try:
            cb(widget, bool(active))
        except Exception as exc:  # noqa: BLE001 - action router errors must not crash the runner
            self.log(f"foreground callback: {exc}")

    def _page_feed_key(self, widget: library.Widget, *, urgent_only: bool = False) -> tuple:
        subs = self._feed_subs.get(widget)
        if not subs or self.feeds is None:
            return ()
        parts: list[tuple] = []
        policy = self._preview_policy.get(widget, _DEFAULT_PREVIEW)
        for alias, (source_key, authorized) in sorted(subs.items()):
            if urgent_only and authorized and not policy.watches(alias, source_key):
                continue
            if not authorized or not source_key:
                parts.append((alias, source_key or "", authorized, 0))
            else:
                env = self.feeds.get(source_key)
                parts.append((alias, source_key, True, env["rev"]))
        return tuple(parts)

    def _feed_wait_cap(self, wait_s: float) -> float:
        if self.standby and self.standby.rules.bindings:
            wait_s = min(wait_s, .2)
        if self.feeds is None:
            return wait_s
        exp = self.feeds.next_expiry()
        if exp is None:
            return wait_s
        return min(wait_s, max(0.05, exp - time.monotonic()))

    def _still_on(self, page: int | None) -> bool:
        """The screen still shows host page `page` (always true without host pages). Screen.page follows the
        device's page events as they arrive, independent of the render loop."""
        return page is None or not self.paged or self.screen.page == page

    def _next_index(self) -> int | None:
        """The widget to show after a knob event, or None if it stays."""
        target, self._target = self._target, None
        with self._input_lock:
            step, self._step = self._step, 0
        if target is not None and target < len(self.pages):
            # A quick A -> B -> A can collapse to one event here. The device has
            # still restored A's cached JPEG, so the last live canvas is no longer valid.
            self._force.set()
            self._save_departure()
            return target if target != self.index else None
        if self._hidden:
            self._save_departure()
            if step and self.skip_stock_pages:
                # Both mapped turns and desktop steps use this slot. Enter once
                # per batch, even when a full rotation lands on the same page.
                self.screen.enter()
                self._hidden = not self.screen.visible
                self._force.set()
        if step:
            index = (self.index + step) % len(self.pages)
            if not self.skip_stock_pages:
                return index
            if index == self.index:
                return None
            self._leave_page()
            return index
        return None

    # --- selection ---------------------------------------------------------------------------------

    def _stamp(self) -> tuple[int, int] | None:
        if self.config is None:
            return None
        try:
            st = self.config.stat()
        except OSError:
            return None
        return st.st_mtime_ns, st.st_size

    def _config_changed(self) -> list[library.Widget] | None:
        """The new page files if the selection file changed (checked once a second); None otherwise. A bad
        file is reported and ignored, so a typo never takes the screen down."""
        if self.config is None or time.monotonic() - self._config_at < CONFIG_CHECK_S:
            return None
        self._config_at = time.monotonic()
        stamp = self._stamp()
        if stamp == self._config_stamp:
            return None
        self._config_stamp = stamp
        try:
            pages = library.resolve(library.load(self.config))
        except (ValueError, OSError) as exc:
            self.log(f"pages not changed: {exc}")
            return None
        return pages if pages != self.pages else None

    @contextlib.contextmanager
    def _reset_cache(self):
        """Serialize cache replacement with uploads, including lock-screen blanking."""
        # Bump epoch and flush queued stale UC jobs before waiting on an in-flight upload so the
        # sender thread cannot dequeue another stale job ahead of set_pages().
        self._cache_epoch += 1
        self._clear_soft()
        if self._sender is not None:
            self._sender.clear_cache_jobs()
        with self._cache_op_lock:
            self._cached.clear()   # a new count forgets the device's cache; a new order makes it wrong
            self._cache_jpeg.clear()
            self._cache_writes.clear()
            self._cache_due.clear()
            self._cache_fields.clear()
            self._cache_feeds.clear()
            self._visit = None
            self._exit_frames.clear()
            self._cache_gen.clear()
            self._warm = True
            yield

    def _register(self) -> None:
        """Tell the firmware how many pages there are; it answers with the page it shows."""
        with self._reset_cache():
            if self.skip_stock_pages and self.screen.capabilities.host_pages:
                self.screen.set_pages(1)
            elif self.paged:
                self.index = min(self.screen.set_pages(len(self.pages)), len(self.pages) - 1)
                self.log(f"{len(self.pages)} page(s) in the knob cycle: "
                         + ", ".join(f"{self.page_label(i)} {p.name}" for i, p in enumerate(self.pages)))

    # --- main loop ---------------------------------------------------------------------------------

    def run(self, seconds: float | None = None) -> None:
        # lvl_l/lvl_r come from the spectrum's loopback capture: no COM peak meter (pycaw/comtypes) polled
        # every 30 ms in the service any more
        providers = contracts.FrameProviders(MediaProvider, SystemProvider, SpectrumProvider, self.external_media, self.feeds)
        self.media = media = providers.media
        system = providers.system
        spectrum: SpectrumProvider | None = None      # started only while a page that uses it is shown
        if self.screen is not None:
            self.screen.on_knob(self._on_knob)
            self.screen.on_visibility(self._on_visibility)
            if self.paged:
                self.screen.on_page(self._on_page)
        end = None if seconds is None else time.monotonic() + seconds
        self._sender = _Sender(self)
        self._sender.start()
        stats_at, stats = time.monotonic(), (0, 0, 0)
        browser: render.Browser | None = None
        tabs: dict[library.Widget, object] = {}
        sources: dict[library.Widget, media_source.MediaSource] = {}
        pacing: AdaptiveFPS | None = None
        idle: IdlePoll | None = None
        try:
            # --process-per-site: the pages (all file://) share one renderer process. Measured with five Néos
            # pages: 1.2 GB with a renderer per tab, 0.55 GB shared; capturing the shown page stays at 17-25 ms.
            # These launch switches apply to the standalone CDP backend.
            # Native PC-RAM media pages (local GIF/WebP/APNG/images) skip Chrome entirely.
            browser_args = ["--allow-file-access-from-files", "--autoplay-policy=no-user-gesture-required",
                            "--process-per-site"]
            generation = render.generation()
            browser = self._sync_tabs(browser, tabs, sources, browser_args)
            self._register()
            while end is None or time.monotonic() < end:
                cycle_at = time.perf_counter()
                started = time.monotonic()
                self._wake.clear()
                if self.screen is not None and (lost := self.screen.lost) is not None:
                    raise DeviceLost(lost)   # unplugged or the keyboard reconnected: the caller opens it again
                if self._sender is not None and not self._sender.is_alive():
                    if self.screen is not None and (lost := self.screen.lost) is not None:
                        raise DeviceLost(lost)
                    fatal = self._sender.fatal
                    raise RuntimeError(f"screen sender stopped: {fatal!r}" if fatal else "screen sender stopped") from fatal
                if (current_generation := render.generation()) != generation:
                    generation = current_generation
                    if browser is not None:
                        browser.close()
                        tabs.clear()
                        self._tab_artwork_id.clear()
                        self._tab_feed_revs.clear()
                        self._tab_feeds_reset.clear()
                        browser = self._sync_tabs(None, tabs, sources, browser_args)
                        self._last_capture = None
                        self._force.set()
                if self.feeds is not None:
                    self.feeds.expire_due()
                if self._feeds_dirty.is_set():
                    self._feeds_dirty.clear()
                    if self.standby:
                        self.standby.invalidate()
                    with self._fg_lock:
                        self._last_reported_fg = None
                    for i, w in enumerate(self._render_pages()):
                        had_subs = w in self._feed_subs
                        if w in self._feed_specs:
                            self._resolve_widget_feeds(w, self._feed_specs[w])
                        if had_subs or w in self._feed_subs:
                            if (tab := tabs.get(w)) is not None:
                                self._tab_feed_revs.pop(tab, None)
                                self._tab_feeds_reset.add(tab)
                            if i < len(self.pages):
                                self._reset_preview(i)
                    self._notify_subscriptions_changed()
                    self._last_capture = None
                    self._last_frame = None
                    self._force.set()
                changed = self._config_changed()
                if changed is not None:
                    if self.temporary is None and self._can_update_options_inplace(self.pages, changed, tabs, sources):
                        self._apply_inplace_option_updates(changed, tabs)
                    else:
                        current = self.pages[self.index]
                        if current not in changed:
                            self._leave_page()
                            self._notify_foreground_change(None, False)
                            self._last_capture = None
                            self._last_frame = None
                        self.pages = changed
                        browser = self._sync_tabs(browser, tabs, sources, browser_args)
                        self._register()
                        if not self.paged:
                            self.index = changed.index(current) if current in changed else 0
                        self._target = None
                        self._force.set()
                elif self._reload_edited_tabs(tabs, sources):
                    if any(w not in tabs and w not in sources for w in self._render_pages()):
                        browser = self._sync_tabs(browser, tabs, sources, browser_args)
                    with self._fg_lock:
                        self._last_reported_fg = None
                    self._last_capture = None
                    self._last_frame = None
                    self._force.set()
                index = self._next_index()
                if index is not None:
                    self.index = index
                    if self.skip_stock_pages and self.on_local_page:
                        self.on_local_page(PageEvent(index, len(self.pages)))
                    self._last_capture = None
                    self._last_frame = None
                    self._force.set()
                    if (src := sources.get(self.pages[self.index])) is not None:
                        src.reset_clock()
                    self.log(f"widget -> {self.pages[self.index].name}")
                widget = self.pages[self.index]
                hidden = self._hidden and self.screen is not None
                media_data = media.snapshot()
                system_data = system.snapshot()
                standby = self.standby and self.standby.prepare(hidden, {"media": media_data, "system": system_data})
                if self.standby:
                    if self.temporary != self.standby.temporary:
                        self.temporary = self.standby.temporary
                        browser = self._sync_tabs(browser, tabs, sources, browser_args)
                        pacing = idle = None
                    elif self.standby.subscriptions_changed():
                        self._notify_subscriptions_changed()
                    widget = self.temporary or widget
                self._notify_foreground_change(widget, not hidden and not standby)
                audio = widget in self._audio and not hidden and not standby
                retry = self._retry_audio.is_set()
                if retry:
                    self._retry_audio.clear()
                self.spectrum = spectrum = providers.demand_spectrum(audio, retry)
                if standby:
                    pacing = idle = None
                    self._leave_page()
                    self.standby.draw(browser)
                    continue
                data = {"now": time.time() * 1000, **system_data, **media_data,
                        **(spectrum.snapshot() if spectrum is not None else {"spec": [], "lvl_l": 0, "lvl_r": 0}),
                        **self._keyboard_status(), "page_label": self.page_label(self.index)}
                self._notify_media_change(data)
                if hidden:
                    pacing = None
                    self._clear_soft()
                    # Track changes while hidden, but the device cannot accept cache writes yet.
                    self._refresh_cache(tabs, data, 1.0, sources=sources)
                    self._wake.wait(self._feed_wait_cap(max(0.0, 1.0 - (time.monotonic() - started))))
                    continue
                if widget in sources:
                    pacing = None
                    self._leave_page()
                    source = sources[widget]
                    frame, _, wait_s = source.current(started, data["page_label"])
                    force = self._force.is_set()
                    if force:
                        self._force.clear()
                    frame_changed = force or self._last_frame is not frame
                    if frame_changed:
                        self._changed_at = time.monotonic()
                        self._last_capture = None
                        self._last_frame = frame
                    if self._target is not None:
                        continue
                    frame, frame_changed = self._compose(frame, frame_changed)
                    if frame_changed or self._sender.shown is None:
                        self._sender.post(frame, force, self.index if self.paged else None,
                                          visit=self._frame_visit(force))
                    if time.monotonic() - stats_at >= STATS_S:
                        now = time.monotonic(); dt = now - stats_at
                        f, g, b = self.frames - stats[0], self.regions - stats[1], self.bytes - stats[2]
                        self.log(f"{widget.name}: {f / dt:.1f} full + {g / dt:.1f} region frames/s, "
                                 f"{b / dt / 1000:.1f} KB/s")
                        stats_at, stats = now, (self.frames, self.regions, self.bytes)
                    self._refresh_cache(tabs, data, wait_s, sources=sources)
                    self._wake.wait(self._feed_wait_cap(max(0.0, wait_s - (time.monotonic() - started))))
                    continue
                # Backpressure: keep 1 frame pre-rendered ahead of USB send, but do not advance
                # page animations and discard intermediate frames while a heavy frame is still on the wire.
                if (self._sender is not None and not self._force.is_set()
                        and self._target is None and self._step == 0 and self._sender.arm_slot_wake()):
                    self._wake.wait(0.35)
                    self._wake.clear()
                    if self._target is not None or self._step or self._hidden or not self._still_on(self.index):
                        continue
                page = tabs[widget]
                render_at = time.perf_counter()
                tick = self._active_frame(widget, render_at)
                # Use the actual render clock after waiting for the USB queue.
                data["now"] = time.time() * 1000
                pip_fast = None
                if widget in self._native_pip and self.pip_provider is not None:
                    pip_seq, pip_img, _pip_fps = self.pip_provider.latest_image()
                    if pip_img is not None:
                        pip_fast = (f"pip:{pip_seq}".encode(), pip_img)
                if pip_fast is not None:
                    capture_key, captured = pip_fast
                else:
                    self._update_tab(page, {**data, "frame": tick}, widget=widget)
                    capture_key, captured = _capture(page)
                force = self._force.is_set()
                if force:
                    self._force.clear()
                if not force and capture_key == self._last_capture and self._last_frame is not None:
                    frame = self._last_frame
                    frame_changed = False
                else:
                    frame = captured if captured is not None else Image.open(io.BytesIO(capture_key)).convert("RGB")
                    frame_changed = (
                        force
                        or self._last_frame is None
                        or self._last_frame.size != frame.size
                        # An Electron key is already the decoded RGB pixel buffer.
                        # A different PNG from standalone CDP can still look identical.
                        or (captured is not None and self._last_capture is not None)
                        or ImageChops.difference(self._last_frame, frame).getbbox() is not None
                    )
                    self._last_capture = capture_key
                    self._last_frame = frame
                if self._target is not None:
                    continue   # the knob moved while this was rendered: it shows the page it left
                if frame_changed:
                    self._picture_changed(time.monotonic(), fresh=force or not tick["dt_ms"])
                rate = self._fps.get(widget, DEFAULT_FPS if self.screen is not None else 1.0 / self.interval)
                if pip_fast is not None:
                    rate = _pip_fps
                if tick["inputs"] or tick.get("actions"):
                    self._motion_at = started
                # A slow transfer may reduce sustained animation to one change per second.
                # Only enter idle after a repeat, never while each capture still changes.
                if (idle is not None or not frame_changed) and started - self._motion_at >= IDLE_AFTER_S:
                    idle = idle or IdlePoll()
                    interval = max(1.0 / rate, 1.0 / IDLE_FPS)
                    if widget not in self._fps:
                        interval = max(interval, self.interval)
                    period = idle.delay(started, interval, 1.0 / rate, frame_changed)
                    pacing = None
                else:
                    idle = None
                    if widget in self._max_fps and pip_fast is None:
                        pipelined = bool(getattr(self.screen, "dual_hid_active", False))
                        if pacing is None or force or pacing.pipelined != pipelined:
                            # A late completion for a previous page can only adjust its own controller.
                            pacing = AdaptiveFPS(rate, self._max_fps[widget], pipelined=pipelined)
                        rate = pacing.fps
                    else:
                        pacing = None
                    period = 1.0 / rate
                self._wake_for_input = idle is not None or rate < DEFAULT_FPS
                cur_page = self.index if self.paged else None
                frame, frame_changed = self._compose(frame, frame_changed)
                if frame_changed or self._sender.shown is None:
                    refine_due = (
                        not force
                        and self._sender.shown is not None
                        and self._soft_due(cur_page, time.monotonic())[0]
                    )
                    if refine_due:
                        self._mark_refine_inflight()
                    self._sender.post(
                        frame, force, cur_page,
                        visit=self._frame_visit(force, data),
                        pacing=None if refine_due else pacing,
                        render_s=time.perf_counter() - render_at,
                        motion=idle is None and not force and self._sender.shown is not None,
                        refine=refine_due,
                    )
                else:
                    due, _ = self._soft_due(cur_page, time.monotonic())
                    if due and not self._sender.has_pending():
                        self._mark_refine_inflight()
                        self._sender.post(
                            frame, False, cur_page,
                            visit=self._frame_visit(False, data),
                            pacing=None,
                            refine=True,
                        )
                if time.monotonic() - stats_at >= STATS_S:
                    now = time.monotonic(); dt = now - stats_at
                    f, g, b = self.frames - stats[0], self.regions - stats[1], self.bytes - stats[2]
                    self.log(f"{widget.name}: {f / dt:.1f} full + {g / dt:.1f} region frames/s, "
                             f"{b / dt / 1000:.1f} KB/s")
                    stats_at, stats = now, (self.frames, self.regions, self.bytes)
                self._refresh_cache(tabs, data, period, sources=sources, animating=pacing is not None)
                wait_s = self._feed_wait_cap(max(0.0, period - (time.perf_counter() - cycle_at)))
                _, refine_wait = self._soft_due(cur_page, time.monotonic())
                if refine_wait is not None:
                    wait_s = min(wait_s, refine_wait)
                if pacing is not None:
                    wait_for_frame(self._wake, wait_s)
                else:
                    self._wake.wait(wait_s)
        finally:
            self._leave_page()
            self._notify_foreground_change(None, False)
            self._notify_subscriptions_changed(force_empty=True)
            self._notify_media_change(None)
            if browser is not None:
                with contextlib.suppress(Exception):
                    browser.close()
            if self._sender is not None:
                self._sender.stop()
                self._sender = None
            if self.standby is not None:
                self.standby.close()
            providers.close()
            self.media = self.spectrum = None
            if self.paged and self.screen.lost is None:
                try:
                    self.screen.set_pages(1)  # leave the slot as other apps expect it
                except Exception as exc:  # noqa: BLE001
                    self.log(f"reset pages: {exc}")

    def _frame_visit(self, force: bool, data: dict | None = None) -> _Visit | None:
        if self.temporary or self._banner or self.pages[self.index] in self._native_pip:
            self._visit = None
            return None
        if not self.paged or not self.screen.capabilities.page_cache or not self.screen.cache_slot_bytes:
            return None
        fields = self._preview_fields(self.pages[self.index], data) if data is not None else None
        feed_key = self._page_feed_key(self.pages[self.index], urgent_only=True) if data is not None else ()
        if (force or self._visit is None or self._visit.page != self.index
                or self._visit.fields != fields or self._visit.feeds != feed_key):
            self._visit = _Visit(self.index, fields, feed_key)
        return self._visit

    def _save_departure(self) -> None:
        """Keep the last confirmed pixels. Encoding and upload wait for the new page's first frame."""
        visit, self._visit = self._visit, None
        if visit is None or visit.page != self.index:
            return
        image = visit.shown
        if image is None or (visit.fields is not None and visit.fields != self._cache_fields.get(visit.page)):
            return
        if visit.feeds != self._page_feed_key(self.pages[visit.page], urgent_only=True):
            return
        self._invalidate_preview(visit.page, time.monotonic())
        self._cache_jpeg.pop(visit.page, None)
        self._exit_frames[visit.page] = image

    def _upload_cache(self, page: int, jpeg: bytes) -> bool:
        result = self.screen.cache_page(page, jpeg)
        confirmed = getattr(result, "shown", not getattr(result, "hidden", False))
        if confirmed:
            self.bytes += len(jpeg)
        return confirmed

    @property
    def _cache_blocked(self) -> bool:
        return self._hidden or self._target is not None or self._force.is_set() or bool(self.standby and self.standby.stage)

    def _invalidate_preview(self, i: int, when: float) -> None:
        """An old queued write must not make the replacement look confirmed."""
        self._exit_frames.pop(i, None)
        self._cache_due[i] = when
        write = self._cache_writes.get(i)
        if write is not None and not write.confirmed:
            write.cancelled = True
            del self._cache_writes[i]

    def _reset_preview(self, i: int) -> None:
        """An edited page must not resurrect an old visit when it next leaves the screen."""
        if self._visit is not None and self._visit.page == i:
            self._visit = None
        self._invalidate_preview(i, time.monotonic())
        self._cached.pop(i, None)
        self._cache_jpeg.pop(i, None)

    def _preview_fields(self, widget: library.Widget, data: dict) -> tuple:
        return tuple(data.get(key) for key in self._preview_policy.get(widget, _DEFAULT_PREVIEW).fields)

    def _changed_previews(self, data: dict, sources: dict, now: float) -> None:
        for i, widget in enumerate(self.pages):
            if widget in sources:
                continue
            fields = self._preview_fields(widget, data)
            if self._cache_fields.get(i) != fields:
                self._cache_fields[i] = fields
                if not self._warm:
                    self._invalidate_preview(i, now + CACHE_SETTLE_S)
            feed_key = self._page_feed_key(widget, urgent_only=True)
            prev_key = self._cache_feeds.get(i)
            if prev_key != feed_key:
                self._cache_feeds[i] = feed_key
                if not self._warm and prev_key is not None:
                    self._invalidate_preview(i, now + CACHE_SETTLE_S)
        for i, write in self._cache_writes.items():
            if write.confirmed is False:
                # Retry an interrupted upload promptly once. A persistently failing
                # slot must not consume a significant share of the animation bandwidth.
                delay = CACHE_REFRESH_S if write.retry else CACHE_SPACING_S
                self._cache_due.setdefault(i, now + delay)

    def _preview_slots(self, now: float, busy: bool) -> list[int]:
        n = len(self.pages)

        def distance(i: int) -> int:
            return min((i - self.index) % n, (self.index - i) % n)

        if self._warm:
            return sorted(range(n), key=distance)
        if self._cache_due:
            # Queue the most recent departure behind the new live frame, even on a slow page.
            if any(w.deadline is not None and w.confirmed is None for w in self._cache_writes.values()):
                return []
            ready = [i for i, at in self._cache_due.items() if now >= at]
            exits = [i for i in ready if i in self._exit_frames]
            if exits:
                return [max(exits, key=self._cache_due.__getitem__)]
            if now - self._cache_at < CACHE_UPDATE_S:
                return []
            if ready:
                # For track changes prefer the next knob steps, then the current page.
                return [min(ready, key=lambda i: (self._cache_due[i], abs(i - self.index) != 1,
                                                  abs(i - self.index), -i))]
        if now - self._cache_at < (CACHE_REFRESH_S if busy else CACHE_SPACING_S):
            return []
        due = [i for i in range(n) if i not in self._cache_due
               and now - self._cached.get(i, float("-inf")) >= CACHE_REFRESH_S]
        if busy and now - self._changed_at < CACHE_QUIET_S:
            due = [i for i in due if i not in self._cache_jpeg and i not in self._exit_frames]
        # Stock pages can reuse device RAM. During idle maintenance re-send the same
        # departure JPEG so a lost slot recovers without redrawing the inactive page.
        # Rotate ordinary maintenance through the stalest slots, even on fast pages.
        return sorted(due, key=lambda i: (self._cached.get(i, float("-inf")), distance(i)))[:1]

    def _preview_jpeg(self, i: int, tabs: dict, data: dict, sources: dict) -> bytes:
        limit = self.screen.cache_slot_bytes
        # An inactive tab or a clip's poster may show different pixels. Keep only the
        # compressed snapshot once encoded, including through interrupted uploads.
        snapshot = self._exit_frames.get(i)
        if snapshot is not None:
            if not isinstance(snapshot, bytes):
                snapshot = encode_jpeg(snapshot, CACHE_QUALITY, optimize=True, max_bytes=limit)
                self._exit_frames[i] = snapshot
            return snapshot
        widget = self.pages[i]
        if widget in sources:
            img, fkey = sources[widget].preview_frame(self.page_label(i))
            capture_key = f"media:{fkey[0]}:{fkey[1]}".encode()
        elif widget not in self._native_pip and i == self.index and self._last_capture is not None and self._last_frame is not None:
            capture_key, img = self._last_capture, self._last_frame
        else:
            tab = tabs[widget]
            self._update_tab(tab, {**data, "page_label": self.page_label(i),
                                   "frame": {"active": False, "dt_ms": 0, "inputs": []}}, widget=widget)
            capture_key, img = _capture(tab)
        prev = self._cache_jpeg.get(i)
        if prev is not None and prev[0] == capture_key:
            return prev[1]
        if img is None:
            img = Image.open(io.BytesIO(capture_key)).convert("RGB")
        jpeg = encode_jpeg(img, CACHE_QUALITY, optimize=True, max_bytes=limit)
        self._cache_jpeg[i] = (capture_key, jpeg)
        return jpeg

    def _refresh_cache(self, tabs: dict, data: dict, period: float,
                       upload: Callable[[int, bytes], bool | None] | None = None,
                       sources: dict[library.Widget, media_source.MediaSource] | None = None,
                       *, animating: bool = False) -> None:
        """Fill the device slots, refresh changed content promptly and maintain the rest in quiet gaps."""
        screen = self.screen
        if self.temporary or self._banner or not (self.paged and screen.capabilities.page_cache and screen.cache_slot_bytes):
            return
        now = time.monotonic()
        sources = sources or {}
        self._changed_previews(data, sources, now)
        if self._hidden or self._target is not None:
            return
        if not self._warm and self._sender is not None and now < self._sender.cache_after:
            return
        for i in self._preview_slots(now, animating or period < CACHE_QUIET_S):
            urgent = i in self._cache_due
            self._cache_due.pop(i, None)
            try:
                jpeg = self._preview_jpeg(i, tabs, data, sources)
                self._cached[i] = now
                last = self._cache_writes.get(i)
                if urgent and last and last.confirmed and last.jpeg == jpeg:
                    continue  # e.g. a static custom page unaffected by the new track
                self._cache_at = now
                if self._sender is not None and upload is None:
                    gen = self._cache_gen.get(i, 0) + 1
                    self._cache_gen[i] = gen
                    write = self._sender.cache(i, jpeg, gen, self._cache_epoch, urgent=urgent)
                else:
                    confirmed = self._upload_cache(i, jpeg) if upload is None else upload(i, jpeg) is not False
                    write = _CacheWrite(jpeg, confirmed=confirmed)
                write.retry = last is not None and last.confirmed is False
                self._cache_writes[i] = write
            except (ValueError, FrameRejected) as exc:
                self._cached[i] = now
                self._cache_at = now
                self._exit_frames.pop(i, None)
                self._cache_jpeg.pop(i, None)
                self._cache_writes.pop(i, None)
                self.log(f"page cache {self.page_label(i)}: {exc}")
        self._warm = False

    _file_stamp = staticmethod(library.page_stamp)

    def _build_feed_delta(self, page, widget: library.Widget) -> tuple[dict | None, bool]:  # noqa: ANN001
        """Compute per-tab incremental feed updates; returns `(delta_or_None, reset_flag)`."""
        subs = self._feed_subs.get(widget)
        prev = self._tab_feed_revs.get(page)
        reset = page in self._tab_feeds_reset
        if not subs:
            self._tab_feeds_reset.discard(page)
            if prev:
                self._tab_feed_revs.pop(page, None)
                return {alias: None for alias in prev}, True
            return None, False
        if self.feeds is None:
            return None, False
        prev_map = {} if reset or prev is None else prev
        delta: dict[str, dict | None] = {}
        next_revs: dict[str, tuple[str, int]] = {}
        for alias in prev_map:
            if alias not in subs:
                delta[alias] = None
        for alias, (source_key, authorized) in subs.items():
            if alias.startswith("/"):
                continue
            if not source_key:
                env = {"v": feeds_mod.FEED_VERSION, "rev": 0, "state": "empty", "value": None}
                token = ("!empty", 0)
            elif not authorized:
                env = {"v": feeds_mod.FEED_VERSION, "rev": 0, "state": "unauthorized", "value": None}
                token = (f"!unauth:{source_key}", 0)
            else:
                env = self.feeds.get(source_key)
                token = (source_key, int(env["rev"]))
                if source_key == "status" and self.standby and self.standby.presence and env["state"] == "empty":
                    mode = self.standby.presence
                    token = ("status/" + mode, int(env["rev"]))
                    env = {**env, "state": "ready", "value": {"mode": mode, "sub": ""}}
                fallback = subs.get("/" + alias)
                if fallback and fallback[0] and fallback[1]:
                    base = self.feeds.get(fallback[0])
                    token = (source_key + "/" + str(base["rev"]), int(env["rev"]))
                    env = contracts.combine(alias, env, base)
            if prev_map.get(alias) != token:
                delta[alias] = env
            next_revs[alias] = token
        self._tab_feed_revs[page] = next_revs
        self._tab_feeds_reset.discard(page)
        return (delta if (delta or reset) else None), reset

    def _update_tab(self, page, data: dict, *, widget: library.Widget | None = None) -> None:  # noqa: ANN001
        """Deliver live data to `page`, omitting unchanged artwork bytes and unchanged feed topics."""
        art_id = str(data.get("artwork_id") or "")
        if self._tab_artwork_id.get(page) == art_id:
            payload = {k: v for k, v in data.items() if k != "artwork"}
        else:
            payload = dict(data)
        if widget is not None and "feeds" not in payload:
            delta, reset = self._build_feed_delta(page, widget)
            if delta is not None:
                payload["feeds"] = delta
                if reset:
                    payload["feeds_reset"] = True
            contracts.project_frame(payload, data, self._frame_contracts.get(widget, {}),
                                    self._feed_subs.get(widget, {}), self.feeds)
        # Only a verified page declaring page.state@1 can return changes to its own
        # namespace. No extra renderer round trip, including on unchanged frames.
        write = self.on_state_patch and widget in self._state_pages and (payload.get("frame") or {}).get("active")
        if write:
            payload["frame"] = {**payload["frame"], "write_state": True}
        patch = render.update_widget(page, payload)
        if write and isinstance(patch, dict) and patch:
            try:
                self.on_state_patch(widget.stem, patch)
            except (ValueError, OSError, RuntimeError) as exc:
                self.log(f"state patch {widget.stem}: {exc}")
        self._tab_artwork_id[page] = payload.get("artwork_id", art_id)

    @staticmethod
    def _can_update_options_inplace(old_pages: Sequence[library.Widget], new_pages: Sequence[library.Widget],
                                    tabs: dict, sources: dict) -> bool:
        if len(old_pages) != len(new_pages):
            return False
        # Identical entries share a tab. Rekeying one slot would also change the other.
        if len(set(old_pages)) != len(old_pages) or len(set(new_pages)) != len(new_pages):
            return False
        any_diff = False
        for old, new in zip(old_pages, new_pages):
            if old == new:
                continue
            any_diff = True
            if old.path != new.path or old in sources or old not in tabs or new in tabs:
                return False
            if media_source.resolve_local_src(new) is not None:
                return False
        return any_diff

    def _apply_inplace_option_updates(self, new_pages: list[library.Widget], tabs: dict) -> None:
        """Update per-page query options in place without calling set_pages() or clearing unrelated caches."""
        old_pages = self.pages
        for i, (old, new) in enumerate(zip(old_pages, new_pages)):
            if old == new:
                continue
            page = tabs.pop(old)
            tabs[new] = page
            if old in self._file_stamps:
                self._file_stamps.pop(old)
                self._file_stamps[new] = self._file_stamp(new.path, new.query)
            if old in self._preview_policy:
                self._preview_policy[new] = self._preview_policy.pop(old)
            if old in self._fps:
                self._fps[new] = self._fps.pop(old)
            if old in self._max_fps:
                self._max_fps[new] = self._max_fps.pop(old)
            if old in self._native_pip:
                self._native_pip.discard(old)
                self._native_pip.add(new)
            if old in self._input_pages:
                self._input_pages.discard(old)
                self._input_pages.add(new)
            if old in self._quality:
                self._quality[new] = self._quality.pop(old)
            old_spec = self._feed_specs.pop(old, None)
            self._state_pages.discard(old)
            self._frame_contracts.pop(old, None)
            old_subs = self._feed_subs.pop(old, None)
            if old_spec is not None:
                self._resolve_widget_feeds(new, old_spec)
            if self._feed_subs.get(new) != old_subs:
                self._tab_feed_revs.pop(page, None)
                self._tab_feeds_reset.add(page)
            self._audio.discard(old)
            live = old in self._live_options
            if live:
                self._live_options.discard(old)
                self._live_options.add(new)
            try:
                if live:
                    opts = dict(parse_qsl(new.query, keep_blank_values=True))
                    # A style change can add or remove the page's spectrum without reloading it.
                    if page.evaluate("""async opts => {
                        await window.neos75SetOptions?.(opts);
                        return 'audio' in document.body.dataset;
                    }""", opts):
                        self._audio.add(new)
                else:
                    self._open(page, new)
                    self._read_page_attrs(page, new)
                    self._tab_artwork_id.pop(page, None)
                    self._tab_feed_revs.pop(page, None)
                    self._tab_feeds_reset.add(page)
            except Exception as exc:  # noqa: BLE001
                self.log(f"option update {new.name}: {exc}")
                self._open(page, new)
                self._read_page_attrs(page, new)
                self._tab_artwork_id.pop(page, None)
                self._tab_feed_revs.pop(page, None)
                self._tab_feeds_reset.add(page)
            self._reset_preview(i)
            if i == self.index:
                with self._fg_lock:
                    self._last_reported_fg = None
                self._last_capture = None
                self._last_frame = None
                self._force.set()
            self.log(f"page options -> {self.page_label(i)} {new.name}")
        self.pages = new_pages
        self._notify_subscriptions_changed()

    def _read_page_attrs(self, page, widget: library.Widget) -> None:  # noqa: ANN001
        self._preview_policy[widget] = _PreviewPolicy.from_attrs(library.page_attributes(widget.path))
        fps = page.evaluate("() => Number(document.body.dataset.fps || '0')") or 0
        maximum = page.evaluate("() => Number(document.body.dataset.maxFps || '0')") or 0
        start, ceiling = page_rates(fps, maximum)
        if fps >= MIN_FPS or maximum >= MIN_FPS:
            self._fps[widget] = start
        else:
            self._fps.pop(widget, None)
        if start < ceiling and self.screen is not None:
            self._max_fps[widget] = ceiling
        else:
            self._max_fps.pop(widget, None)
        if page.evaluate("() => 'knobInput' in document.body.dataset && (typeof window.screenUpdate === 'function' || typeof window.neos75Update === 'function')"):
            self._input_pages.add(widget)
        else:
            self._input_pages.discard(widget)
        if page.evaluate("() => 'audio' in document.body.dataset"):
            self._audio.add(widget)
        else:
            self._audio.discard(widget)
        if (contracts.uses(widget.path, "screen.pip@1")
                and page.evaluate("() => 'nativePip' in document.body.dataset")):
            self._native_pip.add(widget)
        else:
            self._native_pip.discard(widget)
        if page.evaluate("() => 'liveOptions' in document.body.dataset"):
            self._live_options.add(widget)
        else:
            self._live_options.discard(widget)
        quality = page.evaluate("() => parseInt(document.body.dataset.quality || '0')")
        if 30 <= quality <= 95:
            self._quality[widget] = quality
        else:
            self._quality.pop(widget, None)
        raw_feeds = page.evaluate("() => document.body.dataset.feeds || ''")
        self._resolve_widget_feeds(widget, raw_feeds if isinstance(raw_feeds, str) else "")

    def _clear_media_encode_cache(self) -> None:
        with self._media_encode_lock:
            self._media_encode_cache.clear()
            self._media_encode_bytes = 0

    def _close_tab(self, tabs: dict, widget: library.Widget) -> None:
        page = tabs.pop(widget)
        self._tab_artwork_id.pop(page, None)
        self._tab_feed_revs.pop(page, None)
        self._tab_feeds_reset.discard(page)
        page.close()
        self._file_stamps.pop(widget, None)
        self._fps.pop(widget, None)
        self._max_fps.pop(widget, None)
        self._audio.discard(widget)
        self._native_pip.discard(widget)
        self._quality.pop(widget, None)
        self._input_pages.discard(widget)
        self._state_pages.discard(widget)
        self._live_options.discard(widget)
        self._frame_contracts.pop(widget, None)
        self._feed_specs.pop(widget, None)
        self._feed_subs.pop(widget, None)
        self._preview_policy.pop(widget, None)

    def _reload_edited_tabs(self, tabs: dict,
                            sources: dict[library.Widget, media_source.MediaSource] | None = None) -> bool:
        """Refresh changed local assets. A change of renderer is completed by _sync_tabs."""
        now = time.monotonic()
        if now - self._file_check_at < CONFIG_CHECK_S:
            return False
        self._file_check_at = now
        sources = {} if sources is None else sources
        edited = set()
        for widget in dict.fromkeys(self._render_pages()):
            stamp = self._file_stamp(widget.path, widget.query)
            if stamp is None:
                continue
            source = sources.get(widget)
            if stamp == self._file_stamps.get(widget):
                continue
            try:
                if source is not None:
                    if media_source.resolve_local_src(widget) is None:
                        del sources[widget]
                    else:
                        source.reload()
                    self._clear_media_encode_cache()
                elif widget in tabs:
                    if media_source.resolve_local_src(widget) is not None:
                        self._close_tab(tabs, widget)
                    else:
                        page = tabs[widget]
                        self._open(page, widget)
                        self._read_page_attrs(page, widget)
                        self._tab_artwork_id.pop(page, None)
                        self._tab_feed_revs.pop(page, None)
                        self._tab_feeds_reset.add(page)
                else:
                    continue
            except Exception as exc:  # noqa: BLE001 - retry a partially written file on the next check
                self.log(f"reload {widget.name}: {exc}")
                continue
            self._file_stamps[widget] = stamp
            edited.add(widget)
            self.log(f"reloaded edited page: {widget.name}")
        if edited:
            for i, widget in enumerate(self.pages):
                if widget in edited:
                    self._reset_preview(i)
            self._notify_subscriptions_changed()
        return bool(edited)

    def _sync_tabs(self, browser: render.Browser | None, tabs: dict,
                   sources: dict[library.Widget, media_source.MediaSource] | None = None,
                   browser_args: Sequence[str] = ()) -> render.Browser | None:
        """Open declared raster templates in RAM and browser tabs for the rest."""
        if sources is None:
            sources = {}
        wanted = set(self._render_pages())
        sources_changed = False
        for path in [p for p in sources if p not in wanted]:
            sources.pop(path, None)
            self._file_stamps.pop(path, None)
            sources_changed = True
        for path in [p for p in tabs if p not in wanted]:
            self._close_tab(tabs, path)
        need_browser: list[library.Widget] = []
        for path in self._render_pages():
            if path in sources:
                continue
            src_path = media_source.resolve_local_src(path)
            if src_path is not None:
                try:
                    sources[path] = media_source.MediaSource(path, src_path)
                    sources_changed = True
                    if path in tabs:
                        self._close_tab(tabs, path)
                    self._file_stamps[path] = self._file_stamp(path.path, path.query)
                    self.log(f"RAM media cache: {path.name} ({len(sources[path]._base_frames)} frame(s))")
                    continue
                except Exception as exc:  # noqa: BLE001 - fall back to HTML page error view
                    self.log(f"RAM media load failed for {path.name}, falling back to browser: {exc}")
            if path not in tabs and path not in need_browser:
                need_browser.append(path)
        if need_browser:
            # A newly launched browser only transfers to run() after all its tabs are ready.
            with contextlib.ExitStack() as pending:
                if browser is None:
                    browser = render.launch(browser_args)
                    pending.callback(browser.close)
                for path in need_browser:
                    tabs[path] = browser.new_page()
                    self._open(tabs[path], path)
                    self._read_page_attrs(tabs[path], path)
                    self._file_stamps[path] = self._file_stamp(path.path, path.query)
                pending.pop_all()
        elif not tabs and browser is not None:
            with contextlib.suppress(Exception):
                browser.close()
            browser = None
        if sources_changed:
            self._clear_media_encode_cache()
        self._notify_subscriptions_changed()
        return browser

    def _open(self, page, widget: library.Widget) -> None:  # noqa: ANN001
        render.open_widget(page, widget.url)

    def _cache_media_encode(self, key: tuple, rects: list[tuple[int, int, int, int]] | None,
                            jpegs: list[bytes]) -> None:
        size = sum(len(b) for b in jpegs)
        with self._media_encode_lock:
            old = self._media_encode_cache.pop(key, None)
            if old is not None:
                self._media_encode_bytes -= sum(len(b) for b in old[1])
            self._media_encode_cache[key] = (rects, jpegs)
            self._media_encode_bytes += size
            while len(self._media_encode_cache) > 512 or self._media_encode_bytes > 16 * 1024 * 1024:
                _, (_, dropped) = self._media_encode_cache.popitem(last=False)
                self._media_encode_bytes -= sum(len(b) for b in dropped)

    def _prefer_flip(self, previous: tuple[int | None, float] | None) -> bool:
        """Check the live buffer once for sustained large-area animation.

        A full JPEG swaps buffers. Region writes keep targeting the same buffer,
        so a single ordinary full update can move the rest of the animation to FB0.
        The reported address is only a hint, never a write destination.
        """
        # A soft full frame already indicates motion. On a crisp canvas wait for
        # a second large region before spending bandwidth on a possible flip.
        if not self._peek_soft(self._sending_page)[0] and (
            previous is None or previous[0] != self._sending_page
            or time.monotonic() - previous[1] >= MOTION_GAP_S
        ):
            return False
        self._check_region_fb = False
        caps = self.screen.capabilities
        if (getattr(caps, "patch_version", None) != 6 or not getattr(caps, "hw_diag", False)
                or not getattr(caps, "direct_fb", False)):
            return False
        try:
            diag = self.screen.diag()
        except DeviceLost:
            raise
        except (Neos75Error, OSError):
            return False
        return diag.direct_fb and diag.front_addr == diag.lcd_l0_addr == V6_FB1

    def _show(self, frame: Image.Image, shown: Image.Image | None) -> Image.Image | None:
        """Return the acknowledged canvas for the next comparison, or None to force a full retry."""
        motion = bool(getattr(self, "_send_motion", False))
        refine = bool(getattr(self, "_send_refine", False))
        previous, self._large_region = self._large_region, None
        if shown is frame and not refine:
            return frame
        caps = getattr(self.screen, "capabilities", None) if self.screen is not None else None
        region_ok = bool(caps is not None and getattr(caps, "region", False))
        batch_ok = bool(region_ok and getattr(caps, "batch_region", False) and hasattr(self.screen, "show_regions"))
        fill_ok = bool(region_ok and getattr(caps, "solid_fill", False) and hasattr(self.screen, "fill_rects"))
        max_pixels = int(getattr(caps, "max_region_pixels", REGION_MAX_PIXELS) or REGION_MAX_PIXELS) if region_ok else REGION_MAX_PIXELS
        max_regions = c.MAX_BATCH_REGIONS if batch_ok else REGION_MAX_COUNT
        quality = self._quality.get(self.temporary or self.pages[self.index], self.quality)
        curr_key = frame.info.get("neos_media_key")
        prev_key = shown.info.get("neos_media_key") if shown is not None else None
        cache_key = (
            (prev_key, curr_key, quality, region_ok, max_pixels, max_regions)
            if curr_key is not None and (shown is None or prev_key is not None) else None
        )
        cap_bytes = getattr(caps, "max_frame_bytes", None) if caps is not None else None
        full_max = (cap_bytes - 13) if (cap_bytes and cap_bytes > 13) else None
        region_max = (cap_bytes - 14) if (cap_bytes and cap_bytes > 14) else None
        motion_q = (
            min(quality, max(MOTION_QUALITY_FLOOR, quality - MOTION_QUALITY_DROP))
            if curr_key is None and self.out_dir is None else quality
        )
        if cache_key is not None:
            with self._media_encode_lock:
                cached = self._media_encode_cache.get(cache_key)
                if cached is not None:
                    self._media_encode_cache.move_to_end(cache_key)
            if cached is not None:
                cached_rects, cached_jpegs = cached
                if cached_rects is not None:
                    try:
                        if batch_ok and len(cached_rects) > 1:
                            if not self._still_on(self._sending_page):
                                return None
                            result = self.screen.show_regions(
                                [(jpeg, x, y) for (x, y, _, _), jpeg in zip(cached_rects, cached_jpegs)]
                            )
                            if not result.shown:
                                return None
                            self.regions += len(cached_rects)
                            self.bytes += sum(len(j) for j in cached_jpegs)
                            return frame
                        for (x, y, _, _), jpeg in zip(cached_rects, cached_jpegs):
                            if not self._still_on(self._sending_page):
                                return None
                            result = self.screen.show_region(jpeg, x, y)
                            if not result.shown:
                                return None
                            self.regions += 1
                            self.bytes += len(jpeg)
                        return frame
                    except FrameRejected as exc:
                        if exc.status != c.FRAME_NO_CANVAS:
                            raise
                        # Fall through to send a full frame when canvas is absent.
                else:
                    return frame if self._send(cached_jpegs[0]) else None
        rects: list[tuple[int, int, int, int]] | None = None
        canvas = frame
        computed_regions = False
        if refine and curr_key is None and self.out_dir is None and shown is not None:
            soft_full, soft_box = self._peek_soft(self._sending_page)
            if not soft_full and soft_box is None:
                if shown is frame:
                    return frame
            else:
                if shown is frame:
                    rects, canvas = [], frame
                elif region_ok:
                    rects, canvas = live_regions(shown, frame, max_pixels=max_pixels, max_regions=max_regions)
                else:
                    rects, canvas = None, frame
                computed_regions = True
                new_large = rects is None or sum(w * h for _, _, w, h in rects) >= MOTION_QUALITY_MIN_PIXELS
                if not new_large:
                    if not soft_full and soft_box is not None and region_ok:
                        x0, y0, x1, y1 = soft_box
                        for rx, ry, rw, rh in rects:
                            x0 = min(x0, rx)
                            y0 = min(y0, ry)
                            x1 = max(x1, rx + rw)
                            y1 = max(y1, ry + rh)
                        # Regions can start half a tile apart. Their union still needs JPEG tile sizes.
                        rw = (x1 - x0 + TILE - 1) // TILE * TILE
                        rh = (y1 - y0 + TILE - 1) // TILE * TILE
                        if 0 < rw <= frame.width and 0 < rh <= frame.height and rw * rh <= max_pixels:
                            x0, y0 = min(x0, frame.width - rw), min(y0, frame.height - rh)
                            try:
                                if not self._still_on(self._sending_page):
                                    return None
                                jpeg = encode_jpeg(
                                    frame.crop((x0, y0, x0 + rw, y0 + rh)), quality, optimize=True, max_bytes=region_max
                                )
                                if not self._still_on(self._sending_page):
                                    return None
                                result = self.screen.show_region(jpeg, x0, y0)
                                if not result.shown:
                                    return None
                                self.regions += 1
                                self.bytes += len(jpeg)
                                self._clear_soft()
                                return canvas
                            except FrameRejected as exc:
                                if exc.status != c.FRAME_NO_CANVAS:
                                    raise
                    if not self._still_on(self._sending_page):
                        return None
                    full_jpeg = encode_jpeg(frame, quality, optimize=True, max_bytes=full_max)
                    if not self._send(full_jpeg):
                        return None
                    self._clear_soft()
                    return frame
        if not computed_regions:
            if region_ok:
                if curr_key is None and prev_key is None:
                    rects, canvas = live_regions(shown, frame, max_pixels=max_pixels, max_regions=max_regions)
                else:
                    # Cached media transitions are keyed by exact source frames.
                    rects, canvas = dirty_regions(shown, frame, max_pixels=max_pixels, max_regions=max_regions), frame
                if rects == []:
                    return canvas
            else:
                if shown is not None and shown.size == frame.size and ImageChops.difference(shown, frame).getbbox() is None:
                    return frame
                rects = None
        had_small_rects = False
        if rects:
            area = sum(w * h for _, _, w, h in rects)
            had_small_rects = area < MOTION_QUALITY_MIN_PIXELS
            soft_region = bool(shown is not None and motion_q < quality and not had_small_rects)
            q = motion_q if soft_region else quality
            try:
                if fill_ok and curr_key is None:
                    fills = solid_fill_rects(frame, rects, previous=shown)
                    if fills is not None:
                        if not self._still_on(self._sending_page):
                            return None
                        result = self.screen.fill_rects(fills)
                        if not result.shown:
                            return None
                        self.regions += len(fills)
                        self.bytes += 4 + 10 * len(fills)
                        return canvas
                large_motion = (
                    self._check_region_fb and motion and not refine and curr_key is None
                    and len(rects) == 1 and area >= V6_FLIP_MIN_PIXELS
                    and getattr(self.screen, "dual_hid_active", False)
                )
                if large_motion and self._prefer_flip(previous):
                    # Keep crisp labels/backgrounds crisp. Only reuse motion
                    # quality if the entire canvas already needs refinement.
                    soft_full, _ = self._peek_soft(self._sending_page)
                    jpeg = encode_jpeg(frame, motion_q if soft_full else quality,
                                       optimize=True, max_bytes=full_max)
                    if not self._still_on(self._sending_page) or not self._send(jpeg):
                        return None
                    self._check_region_fb = False
                    if soft_full:
                        self._mark_soft(self._sending_page, True, None)
                    else:
                        self._clear_soft()
                    return frame
                if batch_ok and len(rects) > 1:
                    if not self._still_on(self._sending_page):
                        return None
                    encoded_regions = [
                        encode_jpeg(frame.crop((x, y, x + w, y + h)), q, optimize=True, max_bytes=region_max)
                        for x, y, w, h in rects
                    ]
                    if not self._still_on(self._sending_page):
                        return None
                    result = self.screen.show_regions(
                        [(jpeg, x, y) for (x, y, _, _), jpeg in zip(rects, encoded_regions)]
                    )
                    if not result.shown:
                        return None
                    self.regions += len(rects)
                    self.bytes += sum(len(j) for j in encoded_regions)
                    if cache_key is not None:
                        self._cache_media_encode(cache_key, rects, encoded_regions)
                    if soft_region:
                        self._mark_soft(self._sending_page, False, rects)
                    return canvas
                encoded_regions = []
                for x, y, w, h in rects:
                    if not self._still_on(self._sending_page):
                        return None
                    jpeg = encode_jpeg(frame.crop((x, y, x + w, y + h)), q, optimize=True, max_bytes=region_max)
                    encoded_regions.append(jpeg)
                    result = self.screen.show_region(jpeg, x, y)
                    if not result.shown:
                        return None
                    if large_motion and self._check_region_fb:
                        self._large_region = (self._sending_page, time.monotonic())
                    self.regions += 1
                    self.bytes += len(jpeg)
                if cache_key is not None:
                    self._cache_media_encode(cache_key, rects, encoded_regions)
                if soft_region:
                    self._mark_soft(self._sending_page, False, rects)
                return canvas
            except FrameRejected as exc:
                if exc.status != c.FRAME_NO_CANVAS:
                    raise
        soft_full = bool(shown is not None and motion_q < quality and not had_small_rects and (region_ok or motion))
        q = motion_q if soft_full else quality
        full_jpeg = encode_jpeg(frame, q, optimize=True, max_bytes=full_max)
        if cache_key is not None:
            self._cache_media_encode(cache_key, None, [full_jpeg])
        if not self._send(full_jpeg):
            return None
        if soft_full:
            self._mark_soft(self._sending_page, True, None)
        else:
            self._clear_soft()
        return frame

    def _send(self, jpeg: bytes) -> bool:
        if self.out_dir is not None:
            self.out_dir.mkdir(parents=True, exist_ok=True)
            (self.out_dir / f"{self.frames + 1:04d}_{self.pages[self.index].stem}.jpg").write_bytes(jpeg)
        elif not self.screen.show_jpeg(jpeg).shown:
            return False
        # Like regions, count a full frame only after confirmation. The mirror uses this as a ready signal.
        self.frames += 1
        self._check_region_fb = True
        self.bytes += len(jpeg)
        return True
