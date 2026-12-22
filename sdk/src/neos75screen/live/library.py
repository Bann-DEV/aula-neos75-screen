"""Widget library and the page selection.

Every HTML file in a library folder is a widget, named by its file stem (`neos_clock`). A selection entry
may add options as a query string, which the widget reads from its URL (`neos_photo?src=D:/a.jpg&full=1`), so
one widget can be several pages. The selection is a
small JSON file, `{"pages": ["neos_clock", "neos_system", ...]}`: which widgets are pages of the screen
knob's cycle and in what order (at most 8, the firmware's host page limit). The widget runner reloads it
while it runs, so the pages can be changed at any time without touching the firmware; the desktop app, the
CLI (`neos75 pages`) and agents all edit the same file.
"""
from __future__ import annotations

import json
import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qsl, quote, unquote, urlsplit

from .. import constants as c

# The folder holding `design/` (and `sdk/tests/fake_device.py`): the repository for an editable install; the
# installed desktop app sets NEOS75_ROOT to its resources folder, which carries a copy of the pages.
ROOT = Path(os.environ.get("NEOS75_ROOT") or Path(__file__).resolve().parents[4])
# Your own pages (new pages written by you or an agent). They sit next to `design/neos` so `../neos/neos.css`,
# `../widgets/data.js` and the artwork resolve the same way; the installed app sets NEOS75_CUSTOM to
# `<dataDir>/design/custom` (with sibling links to `resources/design/{neos,widgets,official,vendor}`) so
# upgrades and reinstalls never wipe user pages.
CUSTOM_DIR = Path(os.environ.get("NEOS75_CUSTOM") or ROOT / "design" / "custom")
# Néos pages, the classic set, then your own pages
LIBRARY_DIRS = [ROOT / "design" / "neos", ROOT / "design" / "widgets", CUSTOM_DIR]
DEFAULT_PAGES = ["neos_cassette", "neos_hifi_player", "neos_player", "neos_cover", "neos_hifi_meters"]
STOCK_PAGES = 6                                      # before the host pages in the default cycle


class _PageMarkup(HTMLParser):
    """Static declarations used before a browser is available. Ignore comments and inline scripts."""

    def __init__(self) -> None:
        super().__init__()
        self.body: dict[str, str] | None = None
        self.assets: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {k: v or "" for k, v in reversed(attrs)}
        if tag == "body" and self.body is None:
            self.body = values
            self.assets.extend(values.get("data-watch", "").split(","))
        elif tag in ("script", "img", "video", "source", "audio"):
            self.assets.append(values.get("src", ""))
            if tag == "video":
                self.assets.append(values.get("poster", ""))
        elif tag == "link" and "stylesheet" in values.get("rel", "").lower().split():
            self.assets.append(values.get("href", ""))


def _stamp(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return st.st_mtime_ns, st.st_size
    except (OSError, ValueError):
        return None


@lru_cache(maxsize=256)
def _markup(path: Path, stamp: tuple[int, int] | None) -> tuple[dict[str, str], tuple[Path, ...]]:
    parser = _PageMarkup()
    if stamp is not None:
        try:
            with path.open(encoding="utf-8", errors="replace") as src:
                parser.feed(src.read(1024 * 1024))
        except (OSError, ValueError, AssertionError):
            pass  # An incomplete page during an edit should still open in the browser.
    files: dict[Path, None] = {}
    for ref in parser.assets:
        try:
            url = urlsplit(ref.strip())
            if url.scheme or url.netloc or not url.path:
                continue
            local = Path(unquote(url.path))
            if not local.anchor:
                files[path.parent / local] = None
        except ValueError:
            continue
    return parser.body or {}, tuple(files)


def page_attributes(path: Path) -> dict[str, str]:
    """Read literal body attributes without evaluating the page or inferring behavior from its name."""
    return _markup(path, _stamp(path))[0].copy()


def page_stamp(path: Path, query: str = "") -> tuple | None:
    """The same local inputs invalidate a live tab and its disk preview."""
    stamp = _stamp(path)
    if stamp is None:
        return None
    _, files = _markup(path, stamp)
    if query:
        src = dict(parse_qsl(query, keep_blank_values=True)).get("src", "").strip()
        if src and "://" not in src and not src.lower().startswith("data:"):
            try:
                files += (Path(src).expanduser(),)
            except (ValueError, RuntimeError):
                pass
    return stamp, tuple((str(asset), _stamp(asset)) for asset in files)


@dataclass(frozen=True)
class Widget:
    """A selected page: the widget file and its options (query string, may be empty)."""

    path: Path
    query: str = ""

    @property
    def name(self) -> str:
        return self.path.stem + (f"?{self.query}" if self.query else "")

    @property
    def stem(self) -> str:
        return self.path.stem

    @property
    def url(self) -> str:
        return self.path.as_uri() + (f"?{quote(self.query, safe='=&:/,.-_~%')}" if self.query else "")


def launch_browser(pw, args: Sequence[str]):  # noqa: ANN001, ANN201
    """Headless Chromium for rendering pages: the system Chrome, else Edge (always on Windows 10/11), else
    Playwright's own Chromium (`playwright install chromium`)."""
    error: Exception | None = None
    for channel in ("chrome", "msedge", None):
        try:
            return pw.chromium.launch(channel=channel, headless=True, args=list(args))
        except Exception as exc:  # noqa: BLE001 - this browser is not installed: try the next
            error = exc
    raise RuntimeError(f"no browser to render pages (Chrome, Edge or Playwright's Chromium): {error}")


def default_config() -> Path:
    if override := os.environ.get("NEOS75_HOME"):
        return Path(override) / "pages.json"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "neos75screen" / "pages.json"
    base = os.environ.get("APPDATA") or str(Path.home() / ".config")
    return Path(base) / "neos75screen" / "pages.json"


_WIDGETS_CACHE: dict[tuple[str, ...], tuple[tuple[int | None, ...], dict[str, Path]]] = {}


def _dir_mtime(folder: Path) -> int | None:
    try:
        return folder.stat().st_mtime_ns
    except OSError:
        return None


def widgets(dirs: Sequence[Path] = ()) -> dict[str, Path]:
    """name -> HTML file for every widget in the library folders (later folders win on a name clash)."""
    from . import distribution, plugins
    sources = {ROOT / "design" / group for group in ("neos", "widgets")}
    folders = [folder for folder in LIBRARY_DIRS if folder not in sources] + list(dirs)
    roots = [*folders, plugins.root(), distribution.bundled_root()]
    key = tuple(os.path.normcase(os.path.abspath(f)) for f in roots)
    stamps = tuple(_dir_mtime(f) for f in roots)
    cached = _WIDGETS_CACHE.get(key)
    if cached is not None and cached[0] == stamps:
        return dict(cached[1])
    found: dict[str, Path] = {}
    for folder in folders:
        if folder.is_dir():
            for path in sorted(folder.glob("*.html")):
                found[path.stem] = path.resolve()
    for path in distribution.library_pages(ROOT):
        found.setdefault(path.stem, path.resolve())
    for path in plugins.pages():
        found.setdefault(path.stem, path.resolve())
    _WIDGETS_CACHE[key] = (stamps, found)
    return dict(found)


def resolve(names: Sequence[str], dirs: Sequence[Path] = ()) -> list[Widget]:
    """Widget names (or paths to HTML files), each with optional `?options`, to widgets; raises ValueError
    for unknown names or too many."""
    if not names:
        raise ValueError("select at least one page")
    if len(names) > c.MAX_HOST_PAGES:
        raise ValueError(f"at most {c.MAX_HOST_PAGES} pages (the screen knob cycle has room for {c.MAX_HOST_PAGES})")
    library = widgets(dirs)
    selected = []
    for entry in names:
        name, _, query = entry.partition("?")
        if name in library:
            selected.append(Widget(library[name], query))
        elif name.endswith(".html") and Path(name).is_file():
            selected.append(Widget(Path(name).resolve(), query))
        else:
            raise ValueError(f"unknown widget {name!r}; available: {', '.join(sorted(library))}")
    return selected


def load(config: Path) -> list[str]:
    """The selected page names; the default selection if the file does not exist yet."""
    if not config.is_file():
        return list(DEFAULT_PAGES)
    data = json.loads(config.read_text(encoding="utf-8"))
    pages = data.get("pages")
    if not isinstance(pages, list) or not all(isinstance(p, str) for p in pages):
        raise ValueError(f"{config}: 'pages' must be a list of widget names")
    return pages


def save(config: Path, names: Sequence[str], dirs: Sequence[Path] = ()) -> None:
    resolve(names, dirs)  # validate before writing
    config.parent.mkdir(parents=True, exist_ok=True)
    tmp = config.with_suffix(".tmp")
    tmp.write_text(json.dumps({"pages": list(names)}, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(config)  # atomic: a running runner never reads a half-written file


def page_number(index: int, *, skip_stock_pages: bool = False) -> int:
    """Display position in the current cycle. Device and selection indices stay zero-based."""
    return index + 1 + (0 if skip_stock_pages else STOCK_PAGES)


def page_label(index: int, *, skip_stock_pages: bool = False) -> str:
    return f"Page {page_number(index, skip_stock_pages=skip_stock_pages)}"
