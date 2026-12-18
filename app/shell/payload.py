"""Build, stage and audit versioned resources. Runs with the *installed* isolated Python."""
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import unicodedata
import zipfile
import zlib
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


def segments(name, data):
    """ASAR header followed by packed files. Only offsets are used, never embedded paths."""
    if name == "app.asar" and len(data) >= 16 and data[:4] == b"\x04\0\0\0":
        start = 8 + int.from_bytes(data[4:8], "little")
        length = int.from_bytes(data[12:16], "little")
        if 0 < length <= 16 * 1024 * 1024 and 16 + length <= start <= len(data):
            try:
                pending = [json.loads(data[16:16 + length])]
                offsets = {0, start, len(data)}
                while pending:
                    node = pending.pop()
                    if "files" in node:
                        pending.extend(node["files"].values())
                    elif "offset" in node:
                        offset = start + int(node["offset"])
                        if start <= offset < len(data):
                            offsets.add(offset)
                ordered = sorted(offsets)
                for a, b in zip(ordered, ordered[1:]):
                    yield data[a:b]
                return
            except (ValueError, TypeError, AttributeError, RecursionError):
                pass
    yield data


def content(item):
    return os.readlink(item).encode("utf8") if item.is_symlink() else item.read_bytes()


def index_module(name, archive, entries, output):
    # Reuse compressed members of the regular ZIP. The desktop's single ASAR
    # deflate stream cannot be sliced, so store its files independently too.
    rows = []
    with zipfile.ZipFile(archive) as z:
        for info in z.infolist():
            rel = info.filename
            item = entries[rel]
            mode = 2 if item.is_symlink() else executable(item)
            chunks = []
            for raw in segments(rel, content(item)):
                if name == "desktop":
                    pos = output.tell()
                    compressed = zlib.compress(raw, 5)
                    output.write(compressed)
                    size = len(compressed)
                else:
                    # zipfile writes seekable local headers with no extra fields here.
                    if info.extra or info.compress_type != (zipfile.ZIP_STORED if mode == 2 else zipfile.ZIP_DEFLATED):
                        raise ValueError("unexpected ZIP member")
                    pos = info.header_offset + 30 + len(rel.encode("utf8"))
                    size = info.compress_size
                chunks.append([hashlib.sha256(raw).hexdigest(), len(raw), pos, size])
            rows.append([rel, mode, chunks])
    index = zlib.compress(json.dumps(rows, separators=(",", ":")).encode(), 9)
    pos = output.tell()
    output.write(index)
    return dict(offset=pos, size=len(index), sha256=hashlib.sha256(index).hexdigest())


def indexed_pack(root, prefix):
    modules = pack(root, prefix)
    archive = Path(f"{prefix}-files.n75")
    indexes = {}
    with archive.open("wb") as output:
        for name, entries in paths(root, installed=True).items():
            indexes[name] = index_module(name, f"{prefix}-{name}.n75", entries, output)
    files = dict(schema=1, size=archive.stat().st_size, sha256=hashlib.sha256(archive.read_bytes()).hexdigest(),
                 indexes=indexes)
    return dict(modules=modules, files=files)


def local_chunks(entries):
    chunks = {}
    for rel, item in entries.items():
        offset = 0
        for raw in segments(rel, content(item)):
            chunks[hashlib.sha256(raw).hexdigest()] = (item, offset)
            offset += len(raw)
    return chunks


def read_index(downloads, name, spec):
    data = (downloads / (name + ".index")).read_bytes()
    if len(data) != spec["size"] or hashlib.sha256(data).hexdigest() != spec["sha256"]:
        raise ValueError("invalid file index")
    return json.loads(zlib.decompress(data))


def plan_files(current, downloads, indexes):
    result = {}
    for name, spec in indexes.items():
        if not (downloads / (name + ".index")).exists():
            continue
        local = local_chunks(current.get(name, {}))
        ranges = []
        for rel, _, chunks in read_index(downloads, name, spec):
            for key, _, pos, size in chunks:
                if key in local:
                    continue
                # Combine consecutive changed ZIP members, including only their headers.
                header = 0 if name == "desktop" else 30 + len(rel.encode("utf8"))
                if ranges and ranges[-1][1] + header == pos:
                    ranges[-1][1] = pos + size
                else:
                    ranges.append([pos, pos + size])
        result[name] = ranges
    return result


def stage_files(name, entries, target, downloads, spec, links):
    local = local_chunks(entries)
    with (downloads / (name + ".delta")).open("rb") as delta:
        for rel, mode, chunks in read_index(downloads, name, spec):
            dest = destination(target, rel)
            dest.parent.mkdir(parents=True, exist_ok=True)
            with (io.BytesIO() if mode == 2 else dest.open("xb")) as out:
                for key, length, pos, size in chunks:
                    if key in local:
                        item, offset = local[key]
                        if item.is_symlink():
                            raw = content(item)
                        else:
                            with item.open("rb") as src:
                                src.seek(offset)
                                raw = src.read(length)
                    else:
                        delta.seek(pos)
                        raw = delta.read(size)
                        if name == "desktop" or mode != 2:
                            stream = zlib.decompressobj(15 if name == "desktop" else -15)
                            raw = stream.decompress(raw, length + 1)
                            if not stream.eof or stream.unused_data:
                                raise ValueError(f"invalid compressed file: {rel}")
                    if len(raw) != length or hashlib.sha256(raw).hexdigest() != key:
                        raise ValueError("invalid file content")
                    out.write(raw)
                if mode == 2:
                    links.append((dest, out.getvalue().decode("utf8")))
            if mode == 1:
                dest.chmod(0o755)


def destination(target, rel):
    parts = rel.split("/")
    if any(p in ("", ".", "..") or "\\" in p or ":" in p for p in parts):
        raise ValueError("invalid archive path")
    return target.joinpath(*parts)


def verify(root, expected):
    actual = {key: digest(files) for key, files in paths(root).items()}
    if actual != {key: spec["tree"] for key, spec in expected.items()}:
        raise ValueError("resource integrity check failed")


def stage(source, installed, target, downloads, expected, indexes=None):
    current = paths(source, installed=installed)
    target.mkdir()
    links = []
    for name, spec in expected.items():
        archive = downloads / (name + ".n75")
        if indexes and name in indexes and (downloads / (name + ".delta")).exists():
            stage_files(name, current.get(name, {}), target, downloads, indexes[name], links)
            continue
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
                    dest = destination(target, entry.filename)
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
    elif action == "indexed-pack":
        print(json.dumps(indexed_pack(root, args[0])))
    elif action == "plan":
        print(json.dumps(plan_files(paths(root, installed=args[0] == "base"), Path(args[1]), json.loads(args[2]))))
    elif action == "inspect":
        print(json.dumps({k: digest(v) for k, v in paths(root, installed=args[0] == "base").items()}))
    elif action == "stage":
        stage(root, args[0] == "base", Path(args[1]), Path(args[2]), json.loads(args[3]),
              json.loads(args[4]) if len(args) > 4 else None)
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
