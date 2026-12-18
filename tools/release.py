"""Local release & pre-release workflow helper for AULA Neos75 Screen.

Manages SemVer version bumps (`X.Y.Z-beta.N` <-> `X.Y.Z`), keeps `app/package.json` and
`app/package-lock.json` in sync while preserving line endings, verifies local build artifacts,
and wraps `gh release` with hard safeguards so a pre-release can NEVER be published as GitHub's
Latest release (which would push beta builds to stable-channel users).

Usage:
    python tools/release.py status
    python tools/release.py bump beta [--minor | --major] [--dry-run]
    python tools/release.py bump promote [--dry-run]
    python tools/release.py bump <patch|minor|major|X.Y.Z|X.Y.Z-beta.N> [--dry-run]
    python tools/release.py check [--require-clean] [--check-dist]
    python tools/release.py publish [--upload-only] [--draft] [--notes-file FILE] [--execute]
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO_SLUG = "Tsukumi233/aula-neos75-screen"

SEMVER_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-((?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)"
    r"(?:\.(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*))*))?"
    r"(?:\+([0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*))?$"
)
SUPPORTED_PRERELEASE_CHANNELS = ("beta", "alpha")
PLATFORM_ARCHES: dict[str, tuple[str, ...]] = {
    "win32": ("x64", "arm64"),
    "darwin": ("arm64", "x64"),
}


def resolve_arches(arch: str | None, platform_name: str = sys.platform) -> tuple[str, ...]:
    supported = PLATFORM_ARCHES["darwin"] if platform_name == "darwin" else PLATFORM_ARCHES["win32"]
    if not arch or arch == "all":
        return supported
    norm = arch.strip().lower()
    if norm in ("amd64", "x86_64"):
        norm = "x64"
    elif norm == "aarch64":
        norm = "arm64"
    if norm not in supported:
        raise ValueError(f"平台 {platform_name} 不支持架构 {arch!r}（支持：{', '.join(supported)}）")
    return (norm,)


def parse_semver(version: str) -> tuple[int, int, int, tuple[str, ...]]:
    m = SEMVER_RE.match(version.strip())
    if not m:
        raise ValueError(f"无效的 SemVer 版本号：{version!r}")
    pre = tuple(m.group(4).split(".")) if m.group(4) else ()
    return int(m.group(1)), int(m.group(2)), int(m.group(3)), pre


def prerelease_identifier(version: str) -> str | None:
    _, _, _, pre = parse_semver(version)
    return pre[0] if pre else None


def is_prerelease(version: str) -> bool:
    return prerelease_identifier(version) is not None


def validate_release_version(version: str, *, allow_other_prerelease: bool = False) -> None:
    _, _, _, pre = parse_semver(version)
    if not pre:
        return
    if not allow_other_prerelease:
        if pre[0] not in SUPPORTED_PRERELEASE_CHANNELS:
            raise ValueError(
                f"不支持的预发布通道前缀 {pre[0]!r}（版本号 {version!r}）："
                "请使用 -beta.N（例如 1.8.0-beta.1），以确保 electron-updater 在正式版发布后能自动平滑升级"
            )
        if len(pre) != 2 or not re.fullmatch(r"[1-9]\d*", pre[1]):
            raise ValueError(
                f"预发布版本号 {version!r} 应采用 X.Y.Z-{pre[0]}.N 形式（N 为正整数，例如 1.8.0-beta.1）"
            )


def compute_next_version(
    current: str,
    target: str,
    *,
    minor: bool = False,
    major: bool = False,
    allow_other_prerelease: bool = False,
) -> str:
    cur_major, cur_minor, cur_patch, cur_pre = parse_semver(current)
    raw = target.strip()
    if minor and major:
        raise ValueError("--minor 与 --major 不能同时指定")

    if raw == "beta":
        if cur_pre:
            if minor or major:
                raise ValueError(
                    f"当前已是预发布版本 {current}，不能再叠加 --minor/--major；"
                    "请直接运行 `bump beta` 递增测试序号，或显式指定目标版本号"
                )
            if cur_pre[0] == "beta" and len(cur_pre) == 2 and cur_pre[1].isdigit():
                return f"{cur_major}.{cur_minor}.{cur_patch}-beta.{int(cur_pre[1]) + 1}"
            return f"{cur_major}.{cur_minor}.{cur_patch}-beta.1"
        if major:
            return f"{cur_major + 1}.0.0-beta.1"
        if minor:
            return f"{cur_major}.{cur_minor + 1}.0-beta.1"
        return f"{cur_major}.{cur_minor}.{cur_patch + 1}-beta.1"

    if raw in ("promote", "stable"):
        if not cur_pre:
            raise ValueError(f"当前版本 {current} 已是正式版，无需 promote；请使用 patch / minor / major 或显式版本号")
        return f"{cur_major}.{cur_minor}.{cur_patch}"

    if raw in ("patch", "minor", "major"):
        if cur_pre:
            raise ValueError(
                f"当前处于预发布版本 {current}，升级正式版请使用 `bump promote`（转为 {cur_major}.{cur_minor}.{cur_patch}）"
            )
        if raw == "patch":
            return f"{cur_major}.{cur_minor}.{cur_patch + 1}"
        if raw == "minor":
            return f"{cur_major}.{cur_minor + 1}.0"
        return f"{cur_major + 1}.0.0"

    cleaned = raw[1:] if raw.startswith(("v", "V")) else raw
    validate_release_version(cleaned, allow_other_prerelease=allow_other_prerelease)
    return cleaned


def read_app_versions(app_dir: Path) -> tuple[str, str | None, str | None]:
    pkg_path = app_dir / "package.json"
    pkg_data = json.loads(pkg_path.read_text(encoding="utf-8"))
    pkg_ver = str(pkg_data["version"])

    lock_path = app_dir / "package-lock.json"
    if not lock_path.is_file():
        return pkg_ver, None, None
    lock_data = json.loads(lock_path.read_text(encoding="utf-8"))
    lock_top = str(lock_data.get("version", ""))
    root_pkg = (lock_data.get("packages") or {}).get("") or {}
    lock_root = str(root_pkg.get("version", "")) if isinstance(root_pkg, dict) else ""
    return pkg_ver, lock_top, lock_root


def _replace_json_version_lines(raw_bytes: bytes, old_version: str, new_version: str, indents: tuple[str, ...]) -> bytes:
    """Replace only the package's own `"version": "<old>"` declarations while preserving exact CRLF/LF and layout."""
    text = raw_bytes.decode("utf-8")
    # Limit scanning to the header section before any third-party node_modules lockfile entry.
    cutoff = text.find('"node_modules/')
    head = text if cutoff < 0 else text[:cutoff]
    tail = "" if cutoff < 0 else text[cutoff:]

    pos = 0
    for indent in indents:
        pat = re.compile(rf'(?m)^({re.escape(indent)})("version":\s*"){re.escape(old_version)}(")(,?)(\r?)$')
        m = pat.search(head, pos)
        if not m:
            raise RuntimeError(f"未在预期缩进位置找到版本号 {old_version!r}，已中止写入以防误改")
        replacement = f"{m.group(1)}{m.group(2)}{new_version}{m.group(3)}{m.group(4)}{m.group(5)}"
        head = head[:m.start()] + replacement + head[m.end():]
        pos = m.start() + len(replacement)

    updated = head + tail
    json.loads(updated)
    return updated.encode("utf-8")


def update_package_versions(app_dir: Path, new_version: str, *, dry_run: bool = False) -> list[Path]:
    pkg_ver, lock_top, lock_root = read_app_versions(app_dir)
    changed: list[Path] = []

    pkg_path = app_dir / "package.json"
    if pkg_ver != new_version:
        new_pkg_bytes = _replace_json_version_lines(pkg_path.read_bytes(), pkg_ver, new_version, indents=("  ",))
        parsed = json.loads(new_pkg_bytes.decode("utf-8"))
        if parsed["version"] != new_version:
            raise RuntimeError("校验 app/package.json 更新后版本号失败")
        if not dry_run:
            pkg_path.write_bytes(new_pkg_bytes)
        changed.append(pkg_path)

    lock_path = app_dir / "package-lock.json"
    if lock_path.is_file() and (lock_top != new_version or lock_root != new_version):
        raw_lock = lock_path.read_bytes()
        if lock_top == lock_root and lock_top is not None:
            new_lock_bytes = _replace_json_version_lines(raw_lock, lock_top, new_version, indents=("  ", "      "))
        else:
            # Handle out-of-sync top vs packages[""] versions cleanly
            text = raw_lock.decode("utf-8")
            eol = "\r\n" if "\r\n" in text else "\n"
            lock_data = json.loads(text)
            lock_data["version"] = new_version
            if isinstance(lock_data.get("packages"), dict) and isinstance(lock_data["packages"].get(""), dict):
                lock_data["packages"][""]["version"] = new_version
            new_lock_bytes = (json.dumps(lock_data, ensure_ascii=False, indent=2) + "\n").replace("\n", eol).encode("utf-8")
        parsed_lock = json.loads(new_lock_bytes.decode("utf-8"))
        if parsed_lock.get("version") != new_version or parsed_lock.get("packages", {}).get("", {}).get("version") != new_version:
            raise RuntimeError("校验 app/package-lock.json 更新后版本号失败")
        if not dry_run:
            lock_path.write_bytes(new_lock_bytes)
        changed.append(lock_path)

    return changed


def extract_changelog_section(changelog_path: Path, version: str) -> str | None:
    if not changelog_path.is_file():
        return None
    text = changelog_path.read_text(encoding="utf-8")
    header_re = re.compile(rf"(?m)^## \[{re.escape(version)}\](?:\s*-\s*.*)?\s*$")
    m = header_re.search(text)
    if not m:
        return None
    rest = text[m.end():]
    next_header = re.search(r"(?m)^## \[", rest)
    body = rest[:next_header.start()] if next_header else rest
    body = body.strip()
    return body or None


def expected_release_assets(
    dist_dir: Path,
    version: str,
    platform_name: str = sys.platform,
    arches: tuple[str, ...] | list[str] | None = None,
) -> list[Path]:
    selected = tuple(arches) if arches is not None else resolve_arches("all", platform_name)
    if platform_name == "darwin":
        assets: list[Path] = []
        for arch in selected:
            assets.extend([
                dist_dir / f"Neos75Screen-{version}-{arch}.dmg",
                dist_dir / f"Neos75Screen-{version}-{arch}.zip",
            ])
        return assets
    assets = []
    for arch in selected:
        exe_name = f"Neos75Screen-Setup-{version}-{arch}.exe"
        assets.extend([
            dist_dir / exe_name,
            dist_dir / f"{exe_name}.blockmap",
        ])
    assets.append(dist_dir / "latest.yml")
    pre_id = prerelease_identifier(version)
    if pre_id is not None:
        assets.append(dist_dir / f"{pre_id}.yml")
    return assets


def module_assets(root: Path, version: str, platform: str, arches) -> list[Path]:
    """A full-install-only release is valid. Never publish a partial or mismatched update."""
    dist = root / "app/dist"
    files = []
    for arch in arches:
        stem = f"Neos75Screen-{version}-{platform}-{arch}"
        manifest = dist / f"{stem}-modules.txt"
        if not manifest.exists():
            continue
        subprocess.run(["node", root / "tools/update_key.cjs", "verify", manifest], check=True)
        data = json.loads(json.loads(manifest.read_text(encoding="utf-8"))["payload"])
        if (data["schema"], data["version"], data["platform"], data["arch"]) != (1, version, platform, arch):
            raise ValueError(f"更新清单与发布目标不匹配 {manifest}")
        names = {"art", "desktop", "service", "runtime", "pages", "firmware"}
        if platform == "darwin":
            names.add("native")
        if set(data["modules"]) != names:
            raise ValueError(f"更新清单模块不完整 {manifest}")
        for name, spec in data["modules"].items():
            file = dist / f"{stem}-{name}.n75"
            if file.stat().st_size != spec["size"] or hashlib.sha256(file.read_bytes()).hexdigest() != spec["sha256"]:
                raise ValueError(f"更新模块校验失败 {file}")
            files.append(file)
        if "files" in data:
            delta = data["files"]
            file = dist / f"{stem}-files.n75"
            if delta["schema"] != 1 or set(delta["indexes"]) != names or file.stat().st_size != delta["size"]:
                raise ValueError(f"文件索引与发布目标不匹配 {file}")
            raw = file.read_bytes()
            if hashlib.sha256(raw).hexdigest() != delta["sha256"]:
                raise ValueError(f"文件索引校验失败 {file}")
            for spec in delta["indexes"].values():
                offset, size = spec["offset"], spec["size"]
                if (offset < 0 or size <= 0 or offset + size > len(raw)
                        or hashlib.sha256(raw[offset:offset + size]).hexdigest() != spec["sha256"]):
                    raise ValueError(f"模块文件索引校验失败 {file}")
            files.append(file)
        files.append(manifest)
    return files


def publish_assets(root: Path, version: str, platform: str, arches) -> list[Path]:
    return (expected_release_assets(root / "app/dist", version, platform, arches)
            + module_assets(root, version, platform, arches))


def _load_build_app_module(root: Path):
    spec = importlib.util.spec_from_file_location("build_app_mod", root / "tools" / "build_app.py")
    if not spec or not spec.loader:
        raise RuntimeError("无法加载 tools/build_app.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _git_output(root: Path, *args: str) -> str | None:
    try:
        out = subprocess.check_output(["git", *args], cwd=root, text=True, stderr=subprocess.DEVNULL)
        return out.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def check_release_readiness(
    root: Path,
    *,
    platform_name: str = sys.platform,
    arches: tuple[str, ...] | list[str] | None = None,
    require_clean: bool = False,
    check_dist: bool = False,
    allow_other_prerelease: bool = False,
) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []

    app_dir = root / "app"
    pkg_ver, lock_top, lock_root = read_app_versions(app_dir)
    try:
        validate_release_version(pkg_ver, allow_other_prerelease=allow_other_prerelease)
    except ValueError as exc:
        errors.append(str(exc))
        return errors, warnings

    pre = is_prerelease(pkg_ver)
    if lock_top is not None and (lock_top != pkg_ver or lock_root != pkg_ver):
        errors.append(
            f"app/package-lock.json 版本号（top={lock_top!r}, root={lock_root!r}）"
            f"与 app/package.json（{pkg_ver!r}）不一致，请运行 `python tools/release.py bump {pkg_ver}` 同步"
        )

    changelog = extract_changelog_section(root / "CHANGELOG.md", pkg_ver)
    if not changelog:
        if pre:
            warnings.append(f"CHANGELOG.md 中未找到 ## [{pkg_ver}] 章节（测试版允许先省略，发布时将使用默认预发布说明或 --notes-file）")
        else:
            errors.append(f"正式版发布前请在 CHANGELOG.md 补充 ## [{pkg_ver}] 更新日志章节")

    if require_clean:
        dirty = _git_output(root, "status", "--porcelain")
        if dirty:
            errors.append("Git 工作区存在未提交改动，请先提交或清理后再发布")

    if check_dist:
        dist_dir = app_dir / "dist"
        selected_arches = tuple(arches) if arches is not None else resolve_arches("all", platform_name)
        assets = expected_release_assets(dist_dir, pkg_ver, platform_name, selected_arches)
        try:
            optional = module_assets(root, pkg_ver, platform_name, selected_arches)
            if sum(p.suffix == ".txt" for p in optional) != len(selected_arches):
                warnings.append("部分架构缺少已签名的模块更新包，将仅发布完整安装包")
        except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
            errors.append(f"模块更新校验失败：{exc}")
        missing = [p for p in assets if not p.is_file()]
        if missing:
            errors.append("缺少发布产物：\n" + "\n".join(f"    - {p}" for p in missing))
        elif platform_name != "darwin":
            unpacked_candidates = [
                dist_dir / ("win-arm64-unpacked" if a == "arm64" else "win-unpacked") / "resources"
                for a in selected_arches
            ]
            unpacked_res = next((p for p in unpacked_candidates if p.is_dir()), None)
            if unpacked_res is not None:
                try:
                    mod = _load_build_app_module(root)
                    mod.verify_updater_artifacts(dist_dir, unpacked_res, pkg_ver, arches=selected_arches)
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"更新清单校验失败：{exc}")
            else:
                warnings.append(f"未找到 {unpacked_candidates[0]}，跳过 app-update.yml 校验（请确认产物来自 tools/build_app.py）")

    return errors, warnings


def build_default_prerelease_notes(root: Path, version: str) -> str:
    tag_prev = _git_output(root, "describe", "--tags", "--abbrev=0")
    recent = _git_output(root, "log", f"{tag_prev}..HEAD", "--oneline", "-n", "20") if tag_prev else None
    lines = [
        f"> **测试版（Pre-release `v{version}`）**：用于新功能预演与问题修复验证。",
        "> 桌面端可在 **「应用设置 → 更新通道」** 选择 **「测试版」** 自动接收本版本及后续修复，正式版发布后将自动无缝升级回正式版。",
    ]
    if recent:
        lines.extend(["", f"### 自 `{tag_prev}` 以来的提交", ""])
        for row in recent.splitlines():
            lines.append(f"- {row}")
    return "\n".join(lines) + "\n"


def build_gh_publish_command(
    version: str,
    assets: list[Path],
    *,
    upload_only: bool = False,
    draft: bool = False,
    title: str | None = None,
    notes_file: Path | None = None,
    repo: str = REPO_SLUG,
) -> list[str]:
    tag = f"v{version}"
    pre = is_prerelease(version)
    if upload_only:
        return ["gh", "release", "upload", tag, *(str(p) for p in assets), "--repo", repo, "--clobber"]

    release_title = title or (f"{tag}（测试版）" if pre else tag)
    cmd = ["gh", "release", "create", tag, *(str(p) for p in assets), "--repo", repo, "--title", release_title]
    if pre:
        cmd.append("--prerelease")
    else:
        cmd.append("--latest")
    if draft:
        cmd.append("--draft")
    if notes_file is not None:
        cmd.extend(["--notes-file", str(notes_file)])
    return cmd


def cmd_status(args: argparse.Namespace) -> int:
    app_dir = ROOT / "app"
    pkg_ver, lock_top, lock_root = read_app_versions(app_dir)
    pre = is_prerelease(pkg_ver)
    tag = f"v{pkg_ver}"
    branch = _git_output(ROOT, "rev-parse", "--abbrev-ref", "HEAD") or "?"
    dirty = bool(_git_output(ROOT, "status", "--porcelain"))
    tag_exists = bool(_git_output(ROOT, "tag", "-l", tag))
    has_changelog = extract_changelog_section(ROOT / "CHANGELOG.md", pkg_ver) is not None
    arches = resolve_arches(args.arch, args.platform)
    assets = publish_assets(ROOT, pkg_ver, args.platform, arches)

    print(f"当前版本:   {pkg_ver} ({'测试版 Pre-release' if pre else '正式版 Stable'})")
    print(f"目标 Tag:   {tag} ({'本地已存在' if tag_exists else '尚未打 tag'})")
    print(f"Git 状态:   分支 {branch} | {'有未提交改动' if dirty else '工作区干净'}")
    lock_ok = lock_top == pkg_ver and lock_root == pkg_ver
    print(f"锁文件同步: {'OK' if lock_ok else f'不一致 (top={lock_top}, root={lock_root})'}")
    print(f"更新日志:   {'CHANGELOG.md 已包含 ## [' + pkg_ver + ']' if has_changelog else 'CHANGELOG.md 暂无 ## [' + pkg_ver + ']'}")
    print(f"构建产物 ({args.platform} / {', '.join(arches)}):")
    for p in assets:
        if p.is_file():
            print(f"  [OK]   {p.relative_to(ROOT)} ({p.stat().st_size / 1e6:.2f} MB)")
        else:
            print(f"  [MISS] {p.relative_to(ROOT)}")
    return 0


def cmd_bump(args: argparse.Namespace) -> int:
    app_dir = ROOT / "app"
    cur_ver, _, _ = read_app_versions(app_dir)
    try:
        next_ver = compute_next_version(
            cur_ver,
            args.target,
            minor=args.minor,
            major=args.major,
            allow_other_prerelease=args.allow_other_prerelease,
        )
    except ValueError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1

    kind = "测试版 Pre-release" if is_prerelease(next_ver) else "正式版 Stable"
    print(f"版本变更: {cur_ver} -> {next_ver} ({kind})")
    changed = update_package_versions(app_dir, next_ver, dry_run=args.dry_run)
    if not changed:
        print("app/package.json 与 app/package-lock.json 已是目标版本，无需修改。")
        return 0
    prefix = "[dry-run] 将更新" if args.dry_run else "已更新"
    for p in changed:
        print(f"  {prefix}: {p.relative_to(ROOT)}")
    if not args.dry_run:
        print("\n下一步建议：")
        print("  1. 运行本地校验：python tools/ci_check.py")
        if is_prerelease(next_ver):
            print(f"  2. 提交并打标签：git commit -am \"chore(release): prepare v{next_ver}\" && git tag v{next_ver}")
        else:
            print(f"  2. 补齐 CHANGELOG.md 的 ## [{next_ver}] 章节，提交并打标签：git tag v{next_ver}")
        print("  3. 构建安装包：python tools/build_app.py")
        print("  4. 校验并发布：python tools/release.py publish --execute")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    pkg_ver, _, _ = read_app_versions(ROOT / "app")
    pre = is_prerelease(pkg_ver)
    arches = resolve_arches(args.arch, args.platform)
    errors, warnings = check_release_readiness(
        ROOT,
        platform_name=args.platform,
        arches=arches,
        require_clean=args.require_clean,
        check_dist=args.check_dist,
        allow_other_prerelease=args.allow_other_prerelease,
    )
    print(f"发布自检: v{pkg_ver} ({'测试版 Pre-release -> --prerelease' if pre else '正式版 Stable -> --latest'})")
    for w in warnings:
        print(f"  WARN: {w}")
    for e in errors:
        print(f"  FAIL: {e}")
    if errors:
        print("\nCHECK: FAIL")
        return 1
    print("\nCHECK: PASS")
    return 0


def cmd_publish(args: argparse.Namespace) -> int:
    app_dir = ROOT / "app"
    pkg_ver, _, _ = read_app_versions(app_dir)
    pre = is_prerelease(pkg_ver)
    tag = f"v{pkg_ver}"

    arches = resolve_arches(args.arch, args.platform)
    errors, warnings = check_release_readiness(
        ROOT,
        platform_name=args.platform,
        arches=arches,
        require_clean=args.require_clean,
        check_dist=True,
        allow_other_prerelease=args.allow_other_prerelease,
    )
    # Allow explicit --notes-file to satisfy changelog requirement on stable releases
    if args.notes_file and not pre:
        errors = [e for e in errors if "CHANGELOG.md" not in e]

    for w in warnings:
        print(f"  WARN: {w}")
    if errors:
        for e in errors:
            print(f"  FAIL: {e}", file=sys.stderr)
        return 1

    assets = publish_assets(ROOT, pkg_ver, args.platform, arches)
    notes_file: Path | None = None
    tmp_notes: Path | None = None

    try:
        if not args.upload_only:
            if args.notes_file:
                notes_file = Path(args.notes_file).expanduser().resolve()
                if not notes_file.is_file():
                    print(f"错误：找不到发布说明文件 {notes_file}", file=sys.stderr)
                    return 1
            else:
                notes_text = extract_changelog_section(ROOT / "CHANGELOG.md", pkg_ver)
                if not notes_text:
                    if pre:
                        notes_text = build_default_prerelease_notes(ROOT, pkg_ver)
                    else:
                        print(f"错误：CHANGELOG.md 缺少 ## [{pkg_ver}]，请补齐或传 --notes-file", file=sys.stderr)
                        return 1
                elif pre and "Pre-release" not in notes_text and "测试版" not in notes_text[:120]:
                    notes_text = (
                        f"> **测试版（Pre-release `{tag}`）**：在桌面端「应用设置 → 更新通道」切换为「测试版」即可自动更新；正式版发布后将自动平滑过渡。\n\n"
                        + notes_text
                    )
                if args.execute:
                    fd, tmp_name = tempfile.mkstemp(prefix=f"neos75_notes_{pkg_ver}_", suffix=".md")
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fh.write(notes_text + "\n")
                    tmp_notes = Path(tmp_name)
                    notes_file = tmp_notes

        cmd = build_gh_publish_command(
            pkg_ver,
            assets,
            upload_only=args.upload_only,
            draft=args.draft,
            title=args.title,
            notes_file=notes_file,
        )

        print(f"目标发布:   {tag} ({'测试版 Pre-release' if pre else '正式版 Stable'})")
        print(f"发布模式:   {'向已有 Release 补传产物 (--upload-only)' if args.upload_only else ('创建 Pre-release (--prerelease)' if pre else '创建正式 Release (--latest)')}")
        print("待上传产物:")
        for p in assets:
            print(f"  - {p.relative_to(ROOT)} ({p.stat().st_size / 1e6:.2f} MB)")

        display_cmd = [str(c) for c in cmd]
        if not args.upload_only and notes_file is None:
            display_cmd.extend(["--notes-file", "<auto-extracted-from-CHANGELOG.md>"])
        print("\n将执行的命令：")
        print("  " + " ".join(shlex.quote(c) for c in display_cmd))

        if not args.execute:
            print("\n（当前为预览模式，未访问 GitHub；确认无误后附加 `--execute` 真正执行）")
            return 0

        gh = shutil.which("gh")
        if not gh:
            print("错误：未找到 GitHub CLI (`gh`)，请先安装并执行 `gh auth login`", file=sys.stderr)
            return 1

        if args.upload_only:
            # Hard safeguard: verify remote release prerelease flag matches local version before attaching 2nd-OS assets
            view = subprocess.run(
                [gh, "release", "view", tag, "--repo", REPO_SLUG, "--json", "isPrerelease,isDraft"],
                capture_output=True,
                text=True,
            )
            if view.returncode != 0:
                print(f"错误：远端尚未创建 Release {tag}，无法 --upload-only：\n{view.stderr.strip()}", file=sys.stderr)
                return 1
            remote = json.loads(view.stdout)
            remote_pre = bool(remote.get("isPrerelease"))
            if remote_pre != pre:
                print(
                    f"安全拦截：本地版本 {pkg_ver} 为{'测试版' if pre else '正式版'}，"
                    f"但 GitHub Release {tag} 的 isPrerelease={remote_pre}！已拒绝上传以防通道污染。",
                    file=sys.stderr,
                )
                return 1

        proc = subprocess.run(cmd, cwd=ROOT)
        return proc.returncode
    finally:
        if tmp_notes is not None:
            tmp_notes.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_status = sub.add_parser("status", help="查看当前版本、通道、标签、日志与本地构建产物状态")
    p_status.add_argument("--platform", default=sys.platform, choices=("win32", "darwin"), help="检查指定平台产物")
    p_status.add_argument("--arch", default="all", choices=("all", "x64", "arm64"), help="检查指定 CPU 架构产物（默认全部）")
    p_status.set_defaults(func=cmd_status)

    p_bump = sub.add_parser("bump", help="切换版本号并同步 app/package.json 与 app/package-lock.json")
    p_bump.add_argument("target", help="beta | promote | patch | minor | major | 具体版本号（如 1.8.0-beta.1）")
    p_bump.add_argument("--minor", action="store_true", help="与 `bump beta` 搭配：从正式版开启下一个次版本的 beta.1")
    p_bump.add_argument("--major", action="store_true", help="与 `bump beta` 搭配：从正式版开启下一个大版本的 beta.1")
    p_bump.add_argument("--allow-other-prerelease", action="store_true", help="允许除 beta/alpha 外的自定义预发布后缀")
    p_bump.add_argument("--dry-run", action="store_true", help="仅预览变更，不写入文件")
    p_bump.set_defaults(func=cmd_bump)

    p_check = sub.add_parser("check", help="发布前门禁检查（版本规范、锁文件、CHANGELOG、产物清单）")
    p_check.add_argument("--platform", default=sys.platform, choices=("win32", "darwin"))
    p_check.add_argument("--arch", default="all", choices=("all", "x64", "arm64"))
    p_check.add_argument("--require-clean", action="store_true", help="要求 Git 工作区干净")
    p_check.add_argument("--check-dist", action="store_true", help="校验 app/dist 下的安装包与更新清单")
    p_check.add_argument("--allow-other-prerelease", action="store_true")
    p_check.set_defaults(func=cmd_check)

    p_pub = sub.add_parser("publish", help="防呆生成或执行 gh release 命令（默认仅预览，加 --execute 才发布）")
    p_pub.add_argument("--platform", default=sys.platform, choices=("win32", "darwin"))
    p_pub.add_argument("--arch", default="all", choices=("all", "x64", "arm64"))
    p_pub.add_argument("--upload-only", action="store_true", help="向已有同 Tag Release 补传第二平台产物（先核对 isPrerelease）")
    p_pub.add_argument("--draft", action="store_true", help="以草稿形式创建 Release")
    p_pub.add_argument("--title", help="自定义 Release 标题")
    p_pub.add_argument("--notes-file", help="指定发布说明 Markdown 文件（默认从 CHANGELOG.md 提取）")
    p_pub.add_argument("--require-clean", action="store_true", help="要求 Git 工作区干净")
    p_pub.add_argument("--allow-other-prerelease", action="store_true")
    p_pub.add_argument("--execute", action="store_true", help="真正执行 gh release 命令（不加此参数仅预览）")
    p_pub.set_defaults(func=cmd_publish)

    args = ap.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
