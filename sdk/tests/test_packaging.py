"""What the installed desktop app (tools/build_app.py) relies on: page folders from the environment, a
browser fallback, and a service port no second service can share."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler

import pytest

from neos75screen.live import library
from neos75screen.service.server import _HTTPServer


def test_page_folders_come_from_the_environment(tmp_path):
    root, custom = tmp_path / "res", tmp_path / "repo_custom"
    code = ("import json; from neos75screen.live import library as l; "
            "print(json.dumps([str(l.ROOT), str(l.CUSTOM_DIR), [str(d) for d in l.LIBRARY_DIRS]]))")
    env = {**os.environ, "NEOS75_ROOT": str(root), "NEOS75_CUSTOM": str(custom)}
    out = subprocess.run([sys.executable, "-c", code], env=env, check=True, capture_output=True, text=True)
    got_root, got_custom, dirs = json.loads(out.stdout)
    assert got_root == str(root) and got_custom == str(custom)
    assert dirs == [str(root / "design" / "neos"), str(root / "design" / "widgets"), str(custom)]


def test_macos_settings_and_cache_locations(tmp_path, monkeypatch):
    from pathlib import Path
    from neos75screen.service.paths import cache_dir, data_dir

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.delenv("NEOS75_HOME", raising=False)
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    assert data_dir() == tmp_path / "Library/Application Support/neos75screen"
    assert library.default_config() == data_dir() / "pages.json"
    assert cache_dir() == tmp_path / "Library/Caches/neos75screen/previews"
    monkeypatch.setenv("NEOS75_HOME", str(tmp_path))
    assert data_dir() == tmp_path
    assert cache_dir() == tmp_path / "previews"


class _Chromium:
    def __init__(self, installed):
        self.installed, self.tried = installed, []

    def launch(self, channel=None, headless=True, args=()):
        self.tried.append(channel)
        if channel not in self.installed:
            raise RuntimeError(f"{channel} is not installed")
        return f"browser:{channel}"


class _PW:
    def __init__(self, installed):
        self.chromium = _Chromium(installed)


def test_pages_render_in_edge_without_chrome():
    pw = _PW({"msedge"})
    assert library.launch_browser(pw, ["--x"]) == "browser:msedge"
    assert pw.chromium.tried == ["chrome", "msedge"]


def test_no_browser_at_all_says_so():
    with pytest.raises(RuntimeError, match="no browser"):
        library.launch_browser(_PW(set()), [])


def test_a_second_service_cannot_take_the_same_port():
    first = _HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    try:
        with pytest.raises(OSError):
            _HTTPServer(("127.0.0.1", first.server_address[1]), BaseHTTPRequestHandler)
    finally:
        first.server_close()


def test_the_preview_browser_closes_when_idle_and_comes_back(tmp_path, monkeypatch):
    """The preview browser (about 0.4 GB) is not kept open between renders; the next request starts it."""
    import io
    import time

    from PIL import Image

    from neos75screen.live import cdp
    from neos75screen.service import preview as pv

    png = io.BytesIO()
    Image.new("RGB", (480, 360)).save(png, "PNG")
    events: list[str] = []

    class Page:
        def goto(self, *a, **k): pass
        def wait_for_function(self, *a, **k): pass
        def evaluate(self, *a, **k): pass
        def screenshot(self, **k): return png.getvalue()
        def close(self): pass

    class Browser:
        def __init__(self): events.append("open")
        def new_page(self, **k): return Page()
        def close(self): events.append("close")

    monkeypatch.setattr(cdp, "launch", lambda args: Browser())
    monkeypatch.setattr(pv, "IDLE_S", 0.05)
    p = pv.Previewer(None)
    try:
        assert p.render("neos_clock", fresh=True) == png.getvalue()
        deadline = time.monotonic() + 5
        while events != ["open", "close"] and time.monotonic() < deadline:
            time.sleep(0.01)
        assert events == ["open", "close"]          # idle: closed
        assert p.render("neos_clock", fresh=True) == png.getvalue()
        assert events[:3] == ["open", "close", "open"]   # started again for the next request
    finally:
        p.close()


def test_pages_render_over_devtools_without_playwright():
    """live/cdp.py: load a page, run a function with an argument, take a 480x360 screenshot, report errors."""
    import io

    from PIL import Image

    from neos75screen.live import cdp

    try:
        cdp.find_browser()
    except cdp.CDPError:
        pytest.skip("no Chrome or Edge")
    browser = cdp.launch(["--allow-file-access-from-files", "--process-per-site"])
    try:
        page = browser.new_page()
        page.goto(library.resolve(["neos_clock"])[0].url)
        page.wait_for_function("document.readyState === 'complete'", timeout=5)
        assert page.evaluate("d => d.a + d.b", {"a": 2, "b": 3}) == 5
        assert page.evaluate("() => [innerWidth, innerHeight]") == [480, 360]
        with pytest.raises(cdp.CDPError, match="boom"):
            page.evaluate("() => { throw new Error('boom') }")
        other = browser.new_page()            # a tab that is not in front can still be captured
        other.goto(library.resolve(["neos_system"])[0].url)
        for tab in (page, other):
            assert Image.open(io.BytesIO(tab.screenshot())).size == (480, 360)
        other.close()
    finally:
        browser.close()
    assert browser.process.poll() is not None


def test_the_browser_ends_with_a_killed_service():
    """No Chrome left running when the service is killed (Windows job or POSIX pipe)."""
    import subprocess
    import sys
    from neos75screen.live import cdp

    try:
        cdp.find_browser()
    except cdp.CDPError:
        pytest.skip("no Chrome or Edge")
    child = subprocess.Popen([sys.executable, "-c", "import time; from neos75screen.live import cdp; "
                              "b = cdp.launch([]); print(b.process.pid, flush=True); time.sleep(60)"],
                             stdout=subprocess.PIPE, text=True)
    try:
        pid = int(child.stdout.readline())
    finally:
        child.kill()
        child.wait()
    import psutil
    try:
        browser = psutil.Process(pid)
        browser.wait(timeout=10)
    except psutil.NoSuchProcess:
        pass
    except psutil.TimeoutExpired:
        browser.kill()
        pytest.fail("the browser outlived the killed service")


@pytest.mark.parametrize("arch,other", [("arm64", "x64"), ("x64", "arm64")])
def test_mac_installer_cleans_only_verified_arch(tmp_path, monkeypatch, arch, other):
    monkeypatch.syspath_prepend(str(library.ROOT / "tools"))
    import build_app as mod

    monkeypatch.setattr(mod, "MAC", True)
    monkeypatch.setattr(mod, "APP", tmp_path)
    monkeypatch.setattr(mod, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(mod, "_electron_builder_bin", lambda: "electron-builder")
    for name in ("verify_slim_bundle", "verify_bundle_arch", "smoke", "build_modules"):
        monkeypatch.setattr(mod, name, lambda *args, **kwargs: None)
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    dist = tmp_path / "dist"
    legacy = mod.unpacked_dir_for(dist, arch, mac=True)
    untouched = mod.unpacked_dir_for(dist, other, mac=True)
    for bundle in (legacy, untouched):
        bundle.mkdir(parents=True)
        (bundle / "old").touch()
    sibling = legacy.parent / "keep.txt"
    sibling.touch()
    work = tmp_path / f"dist-{arch}"
    fail_zip = True

    def fake_run(cmd, **kwargs):
        if cmd[0] == "electron-builder":
            target = cmd[2]
            if target == "dir":
                mod.unpacked_dir_for(work, arch, mac=True).mkdir(parents=True)
            else:
                out = tmp_path / f"dist-{arch}-{target}"
                out.mkdir()
                (out / f"Neos75Screen-1.0.0-{arch}.{target}").touch()
        elif cmd[0] == "unzip" and fail_zip:
            raise RuntimeError("bad zip")

    monkeypatch.setattr(mod, "run", fake_run)
    with pytest.raises(RuntimeError, match="bad zip"):
        mod.installer("1.0.0", arch)
    assert (legacy / "old").is_file() and not work.exists()
    fail_zip = False
    dmg = mod.installer("1.0.0", arch)
    assert dmg.is_file() and dmg.with_suffix(".zip").is_file()
    assert not work.exists() and not legacy.exists()
    assert sibling.is_file() and (untouched / "old").is_file()


def test_build_app_verifies_electron_updater_manifests(tmp_path):
    """tools/build_app.py rejects unsigned publisherName, bad SHA-512/size, or corrupt .blockmap."""
    import base64
    import gzip
    import hashlib
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location("build_app_mod", library.ROOT / "tools" / "build_app.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    dist = tmp_path / "dist"
    res = dist / "win-unpacked" / "resources"
    res.mkdir(parents=True)
    version = "1.7.0"
    exe = dist / f"Neos75Screen-Setup-{version}.exe"
    payload = b"MZ-fake-installer-payload" * 100
    exe.write_bytes(payload)
    sha512 = base64.b64encode(hashlib.sha512(payload).digest()).decode("ascii")

    valid_cfg = (
        "owner: Tsukumi233\n"
        "repo: aula-neos75-screen\n"
        "releaseType: release\n"
        "provider: github\n"
        "updaterCacheDirName: neos75-screen-app-updater\n"
    )
    valid_latest = (
        f"version: {version}\n"
        "files:\n"
        f"  - url: {exe.name}\n"
        f"    sha512: {sha512}\n"
        f"    size: {len(payload)}\n"
        f"path: {exe.name}\n"
        f"sha512: {sha512}\n"
        "releaseDate: '2026-12-10T00:00:00.000Z'\n"
    )
    bm = dist / f"{exe.name}.blockmap"
    bm.write_bytes(gzip.compress(json.dumps({"version": "2", "files": [{"name": "file", "offset": 0, "sizes": [10]}]}).encode("utf-8")))
    (res / "app-update.yml").write_text(valid_cfg, encoding="utf-8")
    (dist / "latest.yml").write_text(valid_latest, encoding="utf-8")

    # Happy path passes
    mod.verify_updater_artifacts(dist, res, version)

    # Reject publisherName on unsigned Windows build
    (res / "app-update.yml").write_text(valid_cfg + "publisherName:\n  - Someone\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="publisherName"):
        mod.verify_updater_artifacts(dist, res, version)
    (res / "app-update.yml").write_text(valid_cfg, encoding="utf-8")

    # Reject SHA-512 mismatch
    (dist / "latest.yml").write_text(valid_latest.replace(sha512, "AAAA"), encoding="utf-8")
    with pytest.raises(RuntimeError, match="sha512 mismatch"):
        mod.verify_updater_artifacts(dist, res, version)
    (dist / "latest.yml").write_text(valid_latest, encoding="utf-8")

    # Reject corrupt blockmap
    bm.write_bytes(b"not-gzip")
    with pytest.raises(RuntimeError, match="blockmap"):
        mod.verify_updater_artifacts(dist, res, version)
    bm.write_bytes(gzip.compress(json.dumps({"version": "2", "files": [{"name": "file", "offset": 0, "sizes": [10]}]}).encode("utf-8")))

    # Reject hardcoded channel in app-update.yml (breaks runtime stable/beta channel switching)
    (res / "app-update.yml").write_text(valid_cfg + "channel: beta\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="channel"):
        mod.verify_updater_artifacts(dist, res, version)
    (res / "app-update.yml").write_text(valid_cfg, encoding="utf-8")

    # Prerelease (-beta.1) requires matching beta.yml alongside latest.yml
    beta_ver = "1.8.0-beta.1"
    beta_exe = dist / f"Neos75Screen-Setup-{beta_ver}.exe"
    beta_exe.write_bytes(payload)
    (dist / f"{beta_exe.name}.blockmap").write_bytes(bm.read_bytes())
    beta_latest = valid_latest.replace(version, beta_ver)
    (dist / "latest.yml").write_text(beta_latest, encoding="utf-8")
    with pytest.raises(RuntimeError, match="beta.yml"):
        mod.verify_updater_artifacts(dist, res, beta_ver)
    (dist / "beta.yml").write_text(beta_latest + "# tampered\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="differs"):
        mod.verify_updater_artifacts(dist, res, beta_ver)
    (dist / "beta.yml").write_text(beta_latest, encoding="utf-8")
    mod.verify_updater_artifacts(dist, res, beta_ver)

    # Multi-arch Windows (x64 + arm64) unified manifest generation & verification
    multi_ver = "1.8.0-beta.2"
    x64_exe = dist / f"Neos75Screen-Setup-{multi_ver}-x64.exe"
    arm_exe = dist / f"Neos75Screen-Setup-{multi_ver}-arm64.exe"
    x64_exe.write_bytes(payload + b"x64")
    arm_exe.write_bytes(payload + b"arm64")
    (dist / f"{x64_exe.name}.blockmap").write_bytes(bm.read_bytes())
    (dist / f"{arm_exe.name}.blockmap").write_bytes(bm.read_bytes())
    mod.write_windows_update_manifests(dist, multi_ver, ("arm64", "x64"))
    multi_manifest = (dist / "latest.yml").read_text(encoding="utf-8")
    assert f"path: {x64_exe.name}" in multi_manifest, "x64 must stay primary path for legacy updater compatibility"
    assert multi_manifest.index(x64_exe.name) < multi_manifest.index(arm_exe.name)
    mod.verify_updater_artifacts(dist, res, multi_ver, arches=("x64", "arm64"))

    # Tampering arm64 installer fails multi-arch SHA-512 check
    arm_exe.write_bytes(payload + b"corrupted")
    with pytest.raises(RuntimeError, match="sha512 mismatch"):
        mod.verify_updater_artifacts(dist, res, multi_ver, arches=("x64", "arm64"))

    # Reject unsupported prerelease prefix (-rc.1) incompatible with electron-updater GitHubProvider
    with pytest.raises(RuntimeError, match="unsupported prerelease channel"):
        mod.verify_updater_artifacts(dist, res, "1.8.0-rc.1")


def test_build_app_verify_slim_bundle_rejects_heavy_deps(tmp_path):
    """tools/build_app.py rejects leaked numpy/soundcard/cffi/keystone or untrimmed locales."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("build_app_mod", library.ROOT / "tools" / "build_app.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    unpacked = tmp_path / "win-unpacked"
    (unpacked / "locales").mkdir(parents=True)
    for name in ("zh-CN.pak", "en-US.pak"):
        (unpacked / "locales" / name).write_bytes(b"pak")
    misans = unpacked / "resources" / "design" / "vendor" / "misans" / "Normal"
    misans.mkdir(parents=True)
    (misans / "MiSansVF.0.woff2").write_bytes(b"woff2")
    sp = unpacked / "resources" / "python" / "Lib" / "site-packages"
    sp.mkdir(parents=True)

    mod.verify_slim_bundle(unpacked)

    (sp / "numpy").mkdir()
    with pytest.raises(RuntimeError, match="numpy"):
        mod.verify_slim_bundle(unpacked)
    (sp / "numpy").rmdir()

    (sp / "soundcard").mkdir()
    with pytest.raises(RuntimeError, match="soundcard"):
        mod.verify_slim_bundle(unpacked)


def test_release_tool_version_bumps_lockfile_sync_and_gh_safeguards(tmp_path):
    """tools/release.py handles beta/promote bumps, preserves CRLF without touching deps, and enforces --prerelease."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("release_mod", library.ROOT / "tools" / "release.py")
    assert spec and spec.loader
    rel = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rel)

    # Version transitions
    assert rel.compute_next_version("1.7.5", "beta") == "1.7.6-beta.1"
    assert rel.compute_next_version("1.7.5", "beta", minor=True) == "1.8.0-beta.1"
    assert rel.compute_next_version("1.7.5", "beta", major=True) == "2.0.0-beta.1"
    assert rel.compute_next_version("1.8.0-beta.1", "beta") == "1.8.0-beta.2"
    assert rel.compute_next_version("1.8.0-beta.2", "promote") == "1.8.0"
    assert rel.compute_next_version("1.7.5", "patch") == "1.7.6"
    assert rel.compute_next_version("1.7.5", "minor") == "1.8.0"
    assert rel.compute_next_version("1.7.5", "v1.8.0-beta.1") == "1.8.0-beta.1"

    with pytest.raises(ValueError, match="已是正式版"):
        rel.compute_next_version("1.7.5", "promote")
    with pytest.raises(ValueError, match="promote"):
        rel.compute_next_version("1.8.0-beta.1", "patch")
    with pytest.raises(ValueError, match="不支持的预发布通道前缀"):
        rel.compute_next_version("1.7.5", "1.8.0-rc.1")

    # Lockfile sync preserves CRLF and never mutates third-party package sharing the same version string
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    pkg_crlf = '{\r\n  "name": "neos75-screen-app",\r\n  "version": "1.7.5"\r\n}\r\n'
    lock_crlf = (
        '{\r\n'
        '  "name": "neos75-screen-app",\r\n'
        '  "version": "1.7.5",\r\n'
        '  "lockfileVersion": 3,\r\n'
        '  "packages": {\r\n'
        '    "": {\r\n'
        '      "name": "neos75-screen-app",\r\n'
        '      "version": "1.7.5"\r\n'
        '    },\r\n'
        '    "node_modules/some-dep": {\r\n'
        '      "version": "1.7.5"\r\n'
        '    }\r\n'
        '  }\r\n'
        '}\r\n'
    )
    (app_dir / "package.json").write_bytes(pkg_crlf.encode("utf-8"))
    (app_dir / "package-lock.json").write_bytes(lock_crlf.encode("utf-8"))

    changed = rel.update_package_versions(app_dir, "1.8.0-beta.1")
    assert len(changed) == 2
    new_pkg_raw = (app_dir / "package.json").read_bytes()
    new_lock_raw = (app_dir / "package-lock.json").read_bytes()
    assert b"\r\n" in new_pkg_raw and new_pkg_raw.count(b"\r\n") == new_pkg_raw.count(b"\n")
    assert b"\r\n" in new_lock_raw and new_lock_raw.count(b"\r\n") == new_lock_raw.count(b"\n")
    parsed_lock = json.loads(new_lock_raw.decode("utf-8"))
    assert parsed_lock["version"] == "1.8.0-beta.1"
    assert parsed_lock["packages"][""]["version"] == "1.8.0-beta.1"
    assert parsed_lock["packages"]["node_modules/some-dep"]["version"] == "1.7.5"

    # gh publish command hard safeguards: prerelease NEVER gets --latest; stable NEVER gets --prerelease
    beta_assets = rel.expected_release_assets(app_dir / "dist", "1.8.0-beta.1", "win32")
    assert [p.name for p in beta_assets] == [
        "Neos75Screen-Setup-1.8.0-beta.1-x64.exe",
        "Neos75Screen-Setup-1.8.0-beta.1-x64.exe.blockmap",
        "Neos75Screen-Setup-1.8.0-beta.1-arm64.exe",
        "Neos75Screen-Setup-1.8.0-beta.1-arm64.exe.blockmap",
        "latest.yml",
        "beta.yml",
    ]
    beta_x64_only = rel.expected_release_assets(app_dir / "dist", "1.8.0-beta.1", "win32", arches=("x64",))
    assert [p.name for p in beta_x64_only] == [
        "Neos75Screen-Setup-1.8.0-beta.1-x64.exe",
        "Neos75Screen-Setup-1.8.0-beta.1-x64.exe.blockmap",
        "latest.yml",
        "beta.yml",
    ]
    mac_assets = rel.expected_release_assets(app_dir / "dist", "1.8.0", "darwin")
    assert [p.name for p in mac_assets] == [
        "Neos75Screen-1.8.0-arm64.dmg",
        "Neos75Screen-1.8.0-arm64.zip",
        "Neos75Screen-1.8.0-x64.dmg",
        "Neos75Screen-1.8.0-x64.zip",
    ]
    cmd_beta = rel.build_gh_publish_command("1.8.0-beta.1", beta_assets)
    assert "--prerelease" in cmd_beta and "--latest" not in cmd_beta

    stable_assets = rel.expected_release_assets(app_dir / "dist", "1.8.0", "win32")
    assert [p.name for p in stable_assets] == [
        "Neos75Screen-Setup-1.8.0-x64.exe",
        "Neos75Screen-Setup-1.8.0-x64.exe.blockmap",
        "Neos75Screen-Setup-1.8.0-arm64.exe",
        "Neos75Screen-Setup-1.8.0-arm64.exe.blockmap",
        "latest.yml",
    ]
    cmd_stable = rel.build_gh_publish_command("1.8.0", stable_assets)
    assert "--latest" in cmd_stable and "--prerelease" not in cmd_stable

    cmd_upload = rel.build_gh_publish_command("1.8.0-beta.1", beta_assets, upload_only=True)
    assert cmd_upload[:4] == ["gh", "release", "upload", "v1.8.0-beta.1"]
    assert "--clobber" in cmd_upload

    # Readiness checks: beta without CHANGELOG warns; stable without CHANGELOG fails
    (tmp_path / "CHANGELOG.md").write_text("# 更新日志\n\n## [1.7.5] - 2026-12-10\n\n- old\n", encoding="utf-8")
    errs_beta, warns_beta = rel.check_release_readiness(tmp_path, platform_name="darwin", check_dist=False)
    assert errs_beta == [] and any("CHANGELOG.md" in w for w in warns_beta)

    rel.update_package_versions(app_dir, "1.8.0")
    errs_stable, _ = rel.check_release_readiness(tmp_path, platform_name="darwin", check_dist=False)
    assert any("CHANGELOG.md" in e for e in errs_stable)

    (tmp_path / "CHANGELOG.md").write_text("# 更新日志\n\n## [1.8.0] - 2026-12-12\n\n- 正式版更新\n", encoding="utf-8")
    assert rel.extract_changelog_section(tmp_path / "CHANGELOG.md", "1.8.0") == "- 正式版更新"
    errs_ok, _ = rel.check_release_readiness(tmp_path, platform_name="darwin", check_dist=False)
    assert errs_ok == []


def test_upload_pan_version_folders_and_root_organization(tmp_path, monkeypatch):
    """tools/upload_pan.py groups multi-arch installers into per-version folders cleanly."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("upload_pan_mod", library.ROOT / "tools" / "upload_pan.py")
    assert spec and spec.loader
    pan = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pan)

    assert pan.extract_installer_version("Neos75Screen-1.7.5-arm64.dmg") == "1.7.5"
    assert pan.extract_installer_version("Neos75Screen-Setup-1.7.5.exe") == "1.7.5"
    assert pan.extract_installer_version("Neos75Screen-Setup-1.8.0-x64.exe") == "1.8.0"
    assert pan.extract_installer_version("Neos75Screen-Setup-1.8.0-arm64.exe") == "1.8.0"
    assert pan.extract_installer_version("Neos75Screen-1.8.0-x64.dmg") == "1.8.0"
    assert pan.extract_installer_version("Neos75Screen-1.8.0-beta.3-arm64.dmg") == "1.8.0-beta.3"
    assert pan.extract_installer_version("README.txt") is None

    assert pan.resolve_target_dir("/baidu/GitHub/键盘驱动", tag="v1.8.0") == "/baidu/GitHub/键盘驱动/v1.8.0"
    assert pan.resolve_target_dir("/baidu/GitHub/键盘驱动", tag="1.8.0") == "/baidu/GitHub/键盘驱动/v1.8.0"
    assert pan.resolve_target_dir("/baidu/GitHub/键盘驱动", tag="v1.8.0", flat=True) == "/baidu/GitHub/键盘驱动"
    assert pan.resolve_target_dir("/baidu/GitHub/键盘驱动", subdir="custom") == "/baidu/GitHub/键盘驱动/custom"
    assert pan.resolve_target_dir(
        "/baidu/GitHub/键盘驱动",
        filenames=["Neos75Screen-Setup-1.8.0-x64.exe", "Neos75Screen-1.8.0-arm64.dmg"],
    ) == "/baidu/GitHub/键盘驱动/v1.8.0"

    groups = pan.plan_root_organization([
        {"name": "Neos75Screen-1.7.5-arm64.dmg", "size": 100, "is_dir": False},
        {"name": "Neos75Screen-Setup-1.7.5.exe", "size": 200, "is_dir": False},
        {"name": "v1.7.0", "size": 0, "is_dir": True},
        {"name": "notes.txt", "size": 10, "is_dir": False},
    ])
    assert groups == {
        "v1.7.5": ["Neos75Screen-1.7.5-arm64.dmg", "Neos75Screen-Setup-1.7.5.exe"],
    }

    # Exact SemVer matching: syncing stable 1.8.0 must NEVER pick up 1.8.0-beta.* files from app/dist
    fake_dist = tmp_path / "app" / "dist"
    fake_dist.mkdir(parents=True)
    for name in (
        "Neos75Screen-1.8.0-arm64.dmg",
        "Neos75Screen-1.8.0-x64.dmg",
        "Neos75Screen-1.8.0-beta.1-arm64.dmg",
        "Neos75Screen-1.8.0-beta.3-x64.dmg",
        "Neos75Screen-1.8.0-arm64.zip",
    ):
        (fake_dist / name).write_bytes(b"pkg")
    monkeypatch.setattr(pan, "ROOT", tmp_path)
    assert sorted(pan.local_dist_candidates("1.8.0").keys()) == [
        "Neos75Screen-1.8.0-arm64.dmg",
        "Neos75Screen-1.8.0-x64.dmg",
    ]
    assert sorted(pan.local_dist_candidates("1.8.0-beta.3").keys()) == [
        "Neos75Screen-1.8.0-beta.3-x64.dmg",
    ]


def test_build_app_windows_ebusy_preload_and_io_retry(tmp_path, monkeypatch):
    """Windows electron-builder preloads tools/win_fs_retry.cjs and Python I/O retries transient Win locks."""
    monkeypatch.syspath_prepend(str(library.ROOT / "tools"))
    import build_app as mod

    monkeypatch.setattr(mod, "MAC", False)
    monkeypatch.setattr(mod.sys, "platform", "win32")
    monkeypatch.setattr(mod, "ROOT", library.ROOT)
    monkeypatch.setattr(mod, "APP", tmp_path)
    cli_js = tmp_path / "node_modules" / "electron-builder" / "cli.js"
    cli_js.parent.mkdir(parents=True)
    cli_js.write_text("// stub\n", encoding="utf-8")
    monkeypatch.setattr(mod.shutil, "which", lambda name: "C:/node/node.exe" if name == "node" else None)

    cmd = mod._electron_builder_cmd()
    assert cmd == ["C:/node/node.exe", "-r", library.ROOT / "tools" / "win_fs_retry.cjs", cli_js]

    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    calls = {"n": 0}

    def flaky_move():
        calls["n"] += 1
        if calls["n"] < 3:
            raise PermissionError(13, "sharing violation")
        return "moved"

    assert mod._retry_win_io(flaky_move, attempts=5, base_delay=0.01) == "moved"
    assert calls["n"] == 3

    # Non-lock OSError must fail immediately without retry
    enoent_calls = {"n": 0}

    def missing():
        enoent_calls["n"] += 1
        raise FileNotFoundError("no such file")

    with pytest.raises(FileNotFoundError):
        mod._retry_win_io(missing, attempts=5, base_delay=0.01)
    assert enoent_calls["n"] == 1


def test_state_import_is_one_way_and_retains_legacy_files(tmp_path, monkeypatch):
    from neos75screen.service.paths import cache_dir, state_dir
    from neos75screen.live import plugins

    monkeypatch.setenv("NEOS75_HOME", str(tmp_path))
    cache_dir().mkdir()
    old = cache_dir() / "widget_state.json"
    old.write_text('{"tea":42}')
    state = tmp_path / "state"
    state.mkdir()
    (state / "timer_state.json").write_text("{}")
    (cache_dir() / "timer_state.json").write_text('{"stale":true}')
    assert plugins.root() == tmp_path / "plugins"
    assert state_dir(tmp_path) == state
    assert json.loads((state / old.name).read_text()) == {"tea": 42}
    assert (state / "timer_state.json").read_text() == "{}"
    (state / old.name).unlink()
    assert not (state_dir(tmp_path) / old.name).exists() and old.exists()
