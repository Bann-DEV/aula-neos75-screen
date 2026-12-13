"""Page previews: render a selection entry (`neos_photo?src=...`) to a 480x360 PNG in the shared widget renderer.

Pages show their built-in sample values (design/widgets/data.js) with the current time and the page label
they would get in the knob cycle. Renders are cached on disk by entry, label, data and the modification time
of the page and the shared files it uses. A cached render is always served at once; one older than
`REFRESH_S` (the clock on it is stale) is rendered again in the background for the next request
(stale-while-revalidate: the cache used to expire every minute, so every app start re-rendered every
thumbnail at 1.3-2.2 s each, one after another). `warm()` renders what the app will ask for ahead of time.
One worker thread owns the browser (live/render.py) and
serves a priority queue (requests waited on first, then background refreshes, then warm-up).
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import itertools
import queue
import threading
import time
from collections import OrderedDict
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import Future
from pathlib import Path
import struct

from urllib.parse import parse_qsl

from PIL import Image

from ..live import library, media_source, render

SHARED = [library.ROOT / "design" / name for name in
          ("widgets/data.js", "widgets/coastlines.jpg", "neos/status.js", "neos/neos.css", "neos/music.js")]
SETTLE_S = {"hifi_player": 2.5, "neos_hifi_player": 0.35, "neos_cover": 0.35, "neos_media": 0.25}
REFRESH_S = 120            # a cached render older than this is served, then rendered again in the background
IDLE_S = 60                # the preview browser (about 0.4 GB) closes after this long without work
KEEP_S = 3 * 24 * 3600     # cached renders not touched for this long are deleted at start
WAIT, REFRESH, WARM = 0, 1, 2  # queue priorities
_THUMB_CACHE: OrderedDict[tuple[bytes, int], bytes] = OrderedDict()
_THUMB_CACHE_MAX = 96
_THUMB_LOCK = threading.Lock()
PRIVACY_SENSITIVE_TOPICS = frozenset({"keymap", "calendar", "audio", "lyrics", "typing", "agent"})


def sanitize_preview_data(data: dict | None, sensitive_topics: Iterable[str] = PRIVACY_SENSITIVE_TOPICS) -> dict | None:
    """Strip privacy-sensitive live feeds so private data never leaks into disk-cached previews."""
    if data is None or "feeds" not in data:
        return data
    raw_feeds = data.get("feeds")
    if not isinstance(raw_feeds, Mapping):
        cleaned = dict(data)
        cleaned.pop("feeds", None)
        return cleaned
    sensitive = {str(t).strip().lower() for t in sensitive_topics if str(t).strip()}
    kept: dict = {}
    for key, value in raw_feeds.items():
        if not isinstance(key, str):
            continue
        low = key.strip().lower()
        base = low.split(":", 1)[0]
        if low in sensitive or base in sensitive:
            continue
        kept[key] = value
    cleaned = dict(data)
    if kept:
        cleaned["feeds"] = kept
    else:
        cleaned.pop("feeds", None)
    return cleaned


class Previewer:
    def __init__(self, cache: Path | None = None, dirs: Sequence[Path] = (), log=print,  # noqa: ANN001
                 sensitive_topics: Iterable[str] | None = None) -> None:
        self.cache, self.dirs, self.log = cache, list(dirs), log
        self._sensitive_topics: frozenset[str] = frozenset(
            PRIVACY_SENSITIVE_TOPICS if sensitive_topics is None else sensitive_topics
        ) | PRIVACY_SENSITIVE_TOPICS
        self._queue: queue.PriorityQueue = queue.PriorityQueue()
        self._seq = itertools.count()
        self._thread: threading.Thread | None = None
        self._lock = threading.RLock()
        self._inflight: dict[str, Future] = {}
        self._prune()

    def set_sensitive_topics(self, topics: Iterable[str]) -> None:
        with self._lock:
            self._sensitive_topics = PRIVACY_SENSITIVE_TOPICS | {str(t).strip().lower() for t in topics if str(t).strip()}

    def _safe_data(self, data: dict | None) -> dict | None:
        with self._lock:
            sensitive = self._sensitive_topics
        return sanitize_preview_data(data, sensitive)

    # --- public -------------------------------------------------------------------------------------

    def render(self, entry: str, label: str | None = "Page 7", data: dict | None = None,
               timeout: float = 60.0, fresh: bool = False) -> bytes:
        """PNG bytes of `entry`; raises ValueError for an unknown widget, RuntimeError if rendering failed."""
        widget = library.resolve([entry], self.dirs)[0]
        safe_data = self._safe_data(data)
        key = self._key(widget, label, safe_data)
        path = self.cache / f"{key}.png" if self.cache else None
        if path is not None and not fresh:
            try:
                png, age = path.read_bytes(), time.time() - path.stat().st_mtime
            except OSError:
                png = None
            if png:
                if age > REFRESH_S:
                    self._submit(widget, label, safe_data, key, REFRESH)   # the next request gets a current one
                return png
        # Native fast-path for local raster `neos_media` files: instant first-frame preview without Chrome.
        if (src_path := media_source.resolve_local_src(widget)) is not None:
            try:
                png = media_source.MediaSource(widget, src_path).preview_png(label)
            except Exception as exc:  # noqa: BLE001 - fall back to HTML page error placeholder
                self.log(f"preview media fast-path {widget.name}: {exc}")
            else:
                if path is not None:
                    try:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        tmp = path.with_name(f"{path.stem}.{threading.get_ident()}.tmp")
                        tmp.write_bytes(png)
                        tmp.replace(path)
                    except OSError as exc:
                        self.log(f"preview cache: {exc}")
                return png
        return self._submit(widget, label, safe_data, key, WAIT).result(timeout)

    def warm(self, items: Iterable[tuple[str, str | None]], data: dict | None = None) -> int:
        """Render (entry, label) pairs that have no cached render yet, after anything waited on.
        Returns how many were queued."""
        safe_data = self._safe_data(data)
        queued = 0
        for entry, label in items:
            try:
                widget = library.resolve([entry], self.dirs)[0]
            except ValueError:
                continue
            key = self._key(widget, label, safe_data)
            if self.cache is None or not (self.cache / f"{key}.png").is_file():
                self._submit(widget, label, safe_data, key, WARM)
                queued += 1
        return queued

    def invalidate(self) -> None:
        """Drop on-disk cached previews (e.g. after feed authorization or shared assets change)."""
        if self.cache is None or not self.cache.is_dir():
            return
        for f in self.cache.glob("*.png"):
            with contextlib.suppress(OSError):
                f.unlink()

    def close(self) -> None:
        if self._thread is not None:
            self._queue.put((-1, next(self._seq), None))
            self._thread.join(10)
            self._thread = None

    # --- internals ----------------------------------------------------------------------------------

    def _submit(self, widget: library.Widget, label: str | None, data: dict | None, key: str,
                priority: int) -> Future:
        """The render of `key`, queued once however many ask; the result is written to the cache."""
        with self._lock:
            future = self._inflight.get(key)
            # result() may return before store() removes the completed request.
            if future is not None and not future.done():
                return future
            future = self._inflight[key] = Future()
        path = self.cache / f"{key}.png" if self.cache else None

        def store(done: Future) -> None:
            with self._lock:
                if self._inflight.get(key) is not done:
                    return  # a newer request already owns this key
                del self._inflight[key]
            if path is None or done.cancelled() or done.exception() is not None:
                return
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_name(f"{path.stem}.{threading.get_ident()}.tmp")
                tmp.write_bytes(done.result())
                tmp.replace(path)             # readers never see a half-written PNG
            except OSError as exc:
                self.log(f"preview cache: {exc}")

        future.add_done_callback(store)
        # queue first, then make sure a worker runs: an idle worker only exits while the queue is empty
        self._queue.put((priority, next(self._seq), (widget, label, data, future)))
        self._ensure_thread()
        return future

    def _prune(self) -> None:
        if self.cache is None or not self.cache.is_dir():
            return
        old = time.time() - KEEP_S
        for f in self.cache.glob("*.png"):
            try:
                if f.stat().st_mtime < old:
                    f.unlink()
            except OSError:
                pass

    def _key(self, widget: library.Widget, label: str | None, data: dict | None) -> str:
        safe_data = self._safe_data(data)
        stamps = [f"{p}:{p.stat().st_mtime_ns}" for p in [widget.path, *SHARED] if p.exists()]
        if widget.query:
            src = dict(parse_qsl(widget.query, keep_blank_values=True)).get("src", "").strip()
            if src and not src.startswith(("http://", "https://", "data:")):
                try:
                    st = Path(src).expanduser().stat()
                    stamps.append(f"src:{st.st_mtime_ns}:{st.st_size}")
                except OSError:
                    pass
        raw = "|".join([widget.name, str(widget.path), label or "", repr(sorted((safe_data or {}).items())), *stamps])
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]

    def _ensure_thread(self) -> None:
        with self._lock:  # RLock: also taken by render()
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._work, name="neos75-preview", daemon=True)
                self._thread.start()

    def _work(self) -> None:
        try:
            args = ["--allow-file-access-from-files", "--autoplay-policy=no-user-gesture-required", "--process-per-site"]
            with contextlib.ExitStack() as stack:
                generation = render.generation()
                browser = stack.enter_context(contextlib.closing(render.launch(args)))
                while True:
                    try:
                        entry = self._queue.get(timeout=IDLE_S)
                    except queue.Empty:
                        with self._lock:      # _ensure_thread starts a new worker for work queued after this
                            if self._queue.empty():
                                self._thread = None
                                break
                        continue
                    item = entry[2]
                    if item is None:
                        break
                    widget, label, data, future = item
                    if future.set_running_or_notify_cancel():
                        for attempt in (1, 2):    # a page that times out once usually loads the second time
                            try:
                                if (current_generation := render.generation()) != generation:
                                    stack.close()
                                    browser = stack.enter_context(contextlib.closing(render.launch(args)))
                                    generation = current_generation
                                future.set_result(self._shot(browser, widget, label, data))
                                break
                            except Exception as exc:  # noqa: BLE001 - reported to the caller
                                self.log(f"preview {widget.name} (attempt {attempt}): {exc}")
                                if attempt == 2:
                                    future.set_exception(RuntimeError(f"render {widget.name}: {exc}"))
        except Exception as exc:  # noqa: BLE001 - e.g. Chrome missing
            self.log(f"preview browser: {exc}")
            self._fail_all(RuntimeError(f"preview browser: {exc}"))

    def _fail_all(self, exc: Exception) -> None:
        while True:
            try:
                item = self._queue.get_nowait()[2]
            except queue.Empty:
                return
            if item is not None and item[3].set_running_or_notify_cancel():
                item[3].set_exception(exc)

    @staticmethod
    def _shot(browser: render.Browser, widget: library.Widget, label: str | None, data: dict | None) -> bytes:
        page = browser.new_page()
        try:
            webamp = widget.stem == "hifi_player"
            page.goto(widget.url, timeout=20 if webamp else 5, allow_pending=not webamp)
            safe_data = sanitize_preview_data(data)
            update = {"now": time.time() * 1000, **(safe_data or {})}
            if label:
                update["page_label"] = label
            render.update_widget(page, update)
            with contextlib.suppress(Exception):
                page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
            time.sleep(SETTLE_S.get(widget.stem, 0.12))
            png = page.screenshot()
        finally:
            page.close()
        if len(png) < 24 or png[:8] != b"\x89PNG\r\n\x1a\n":
            Image.open(io.BytesIO(png)).verify()
        return png


def _png_width(png: bytes) -> int | None:
    if len(png) >= 24 and png[:8] == b"\x89PNG\r\n\x1a\n" and png[12:16] == b"IHDR":
        return struct.unpack_from(">I", png, 16)[0]
    return None


def thumbnail(png: bytes, width: int) -> bytes:
    """A smaller PNG (the library grid shows 240x180)."""
    orig_w = _png_width(png)
    if orig_w is not None and width >= orig_w:
        return png
    digest = hashlib.sha1(png).digest()
    cache_key = (digest, width)
    with _THUMB_LOCK:
        cached = _THUMB_CACHE.get(cache_key)
        if cached is not None:
            _THUMB_CACHE.move_to_end(cache_key)
            return cached
    img = Image.open(io.BytesIO(png)).convert("RGB")
    if width >= img.width:
        return png
    img = img.resize((width, round(img.height * width / img.width)), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    img.save(out, "PNG", compress_level=6)
    result = out.getvalue()
    with _THUMB_LOCK:
        _THUMB_CACHE[cache_key] = result
        while len(_THUMB_CACHE) > _THUMB_CACHE_MAX:
            _THUMB_CACHE.popitem(last=False)
    return result
