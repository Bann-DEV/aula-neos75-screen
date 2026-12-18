"""Build, stage and audit versioned resources. Runs with the *installed* isolated Python."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import unicodedata
import zipfile
from concurrent.futures import ThreadPoolExecutor

GROUPS = {
    "desktop": ("app.asar", "build-info.json"),
    "pages": ("bundled-plugins", "plugin-index.json", "skill", "sdk", "examples"),
    "art": ("design",),
    "firmware": ("flasher",),
    "native": ("helpers",),
    "runtime": ("python",),
}


def paths(root, *, installed=False):
    """Walk the entire version, including unexpected files that might shadow Python modules."""
    groups = {}
    if not installed and (root.is_symlink() or not root.is_dir() or
                          getattr(root.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("invalid version root")
    names = [name for group in GROUPS.values() for name in group] if installed else os.listdir(root)
    for name in names:
        group = next((key for key, entries in GROUPS.items() if name in entries), None)
        if group is None:
            raise ValueError(f"unexpected resource: {name}")
        base = root / name
        if installed and not base.exists():
            continue
        pending = [base]
        while pending:
            item = pending.pop()
            attrs = item.lstat()
            link = stat.S_ISLNK(attrs.st_mode)
            if link or getattr(attrs, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                if (os.name == "nt" or os.path.isabs(os.readlink(item))
                        or not item.resolve(strict=True).is_relative_to(base.resolve()) or item == base):
                    raise ValueError(f"unsafe resource: {item}")
            if stat.S_ISDIR(attrs.st_mode):
                pending.extend(item.iterdir())
                continue
            if not link and not stat.S_ISREG(attrs.st_mode):
                raise ValueError(f"invalid resource: {item}")
            rel = unicodedata.normalize("NFC", item.relative_to(root).as_posix())
            key = group
            if group == "runtime" and "/site-packages/neos75screen" in rel:
                key = "service"
            entries = groups.setdefault(key, {})
            if rel in entries:
                raise ValueError(f"duplicate resource: {rel}")
            entries[rel] = item
    return groups


def executable(item):
    return os.name != "nt" and bool(item.stat().st_mode & 0o111)


def digest(entries):
    def fingerprint(pair):
        rel, item = pair
        link = os.name != "nt" and item.is_symlink()
        header = rel.encode("utf8") + bytes([0, 2 if link else executable(item)])
        content = os.readlink(item).encode("utf8") if link else item.read_bytes()
        return header + hashlib.sha256(content).digest()

    tree = hashlib.sha256()
    # Keep deterministic ordering while overlapping reads and antivirus scans.
    with ThreadPoolExecutor(max_workers=min(12, os.cpu_count() or 1)) as pool:
        for block in pool.map(fingerprint, sorted(entries.items())):
            tree.update(block)
    return tree.hexdigest()


def pack(root, prefix):
    groups = paths(root, installed=True)
    if not {"desktop", "pages", "art", "firmware", "runtime", "service"} <= groups.keys():
        raise ValueError("incomplete application")
    result = {}
    for name, entries in groups.items():
        archive = Path(f"{prefix}-{name}.n75")
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=5) as z:
            for rel, item in sorted(entries.items()):
                if item.is_symlink():
                    info = zipfile.ZipInfo(rel)
                    info.external_attr = (stat.S_IFLNK | 0o777) << 16
                    z.writestr(info, os.readlink(item))
                else:
                    z.write(item, rel)
        result[name] = dict(tree=digest(entries), sha256=hashlib.sha256(archive.read_bytes()).hexdigest(),
                            size=archive.stat().st_size)
    return result


def verify(root, expected):
    actual = {key: digest(files) for key, files in paths(root).items()}
    if actual != {key: spec["tree"] for key, spec in expected.items()}:
        raise ValueError("resource integrity check failed")


def stage(source, installed, target, downloads, expected):
    current = paths(source, installed=installed)
    target.mkdir()
    links = []
    for name, spec in expected.items():
        archive = downloads / (name + ".n75")
        if not archive.exists():
            for rel, item in current[name].items():
                dest = target / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                if item.is_symlink():
                    links.append((dest, os.readlink(item)))
                    continue
                shutil.copyfile(item, dest)
                if executable(item):
                    dest.chmod(0o755)
            continue
        with archive.open("rb") as stream:
            if hashlib.sha256(stream.read()).hexdigest() != spec["sha256"]:
                raise ValueError("invalid module digest")
            stream.seek(0)
            with zipfile.ZipFile(stream) as z:
                for entry in z.infolist():
                    parts = entry.filename.split("/")
                    if any(p in ("", ".", "..") or "\\" in p or ":" in p for p in parts):
                        raise ValueError("invalid archive path")
                    dest = target.joinpath(*parts)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    if stat.S_ISLNK(entry.external_attr >> 16):
                        links.append((dest, z.read(entry).decode("utf8")))
                        continue
                    with dest.open("xb") as out, z.open(entry) as data:
                        shutil.copyfileobj(data, out)
                    if entry.external_attr >> 16 & stat.S_IXUSR:
                        dest.chmod(0o755)
    # No extraction may write through a symlink. Preserve the macOS framework structure.
    for dest, link in links:
        if os.name == "nt" or os.path.isabs(link) or not (dest.parent / link).resolve().is_relative_to(target.resolve()):
            raise ValueError("invalid link")
        dest.symlink_to(link)
    verify(target, expected)


if __name__ == "__main__":
    action, source, *args = sys.argv[1:]
    root = Path(source)
    if action == "pack":
        print(json.dumps(pack(root, args[0])))
    elif action == "inspect":
        print(json.dumps({k: digest(v) for k, v in paths(root, installed=args[0] == "base").items()}))
    elif action == "stage":
        stage(root, args[0] == "base", Path(args[1]), Path(args[2]), json.loads(args[3]))
    elif action == "verify":
        expected = json.loads(args[0])
        verify(root, expected)
        if "native" in expected:
            base = Path(args[1])
            helpers = {p.relative_to(base).as_posix(): p for p in (base / "helpers").rglob("*")
                       if p.is_symlink() or p.is_file()}
            def helper_source(directory):
                try:
                    return json.loads((directory / "build-info.json").read_text(encoding="utf8")).get("helperSource")
                except (OSError, ValueError):
                    return None

            source_hash = helper_source(base)
            if ((source_hash and source_hash == helper_source(root))
                    or digest(helpers) == expected["native"]["tree"]):
                print("bundled")
    else:
        raise ValueError("unknown operation")
