"""Local CI check script for AULA Neos75 Screen.

Runs repository hygiene checks (no vendor binaries, no official artwork, no personal paths,
no broken Markdown links), syntax checks (Python, JSON, TOML, JS, TypeScript checkJs),
SDK unit tests (sharded across worker processes), and Node.js app tests in parallel
without consuming hosted GitHub Actions minutes.

Usage:
    sdk/.venv/Scripts/python tools/ci_check.py [--fast] [-j N]
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

FORBIDDEN_EXTS = {".bin", ".hex", ".dfu", ".dmg", ".zip"}
FORBIDDEN_PREFIXES = (
    "firmware/analysis/",
    "firmware/build/",
    "firmware/toolchain/",
    "design/official/",
    "design/vendor/",
    "app/dist/",
    "app/build/",
    "app/screenshots/",
    ".agents/",
)
FORBIDDEN_NAME_RE = re.compile(r"^hwtest/current_.*_run\.txt$")
PERSONAL_PATH_RE = re.compile(r"[A-Za-z]:[/\\]Users[/\\]", re.IGNORECASE)
LINK_RE = re.compile(r"(!?)\[([^\]]*)\]\(([^)]+)\)")
SUMMARY_COUNT_RE = re.compile(r"(\d+)\s+(passed|failed|skipped|errors?|xfailed|xpassed)\b")

# Approximate relative cost for balancing non-browser SDK test shards (higher = scheduled first).
_SHARD_WEIGHT_HINTS: dict[str, int] = {
    "test_knob.py": 260,
    "test_packaging.py": 220,
    "test_media.py": 170,
    "test_service.py": 160,
    "test_live_keyboard.py": 140,
    "test_screen.py": 120,
    "test_flasher_cross_platform.py": 70,
    "test_apps.py": 50,
}

# Single-process Node.js syntax check: compiles browser scripts via vm.Script and Node CJS scripts
# via Module.wrap without executing any module code (matches `node --check` while avoiding N spawns).
_NODE_SYNTAX_SCRIPT = r"""
const fs = require("fs");
const vm = require("vm");
const Module = require("module");
const root = process.argv[1];
const files = JSON.parse(process.argv[2]);
const errors = [];
for (const rel of files) {
  const full = root + "/" + rel;
  let src;
  try {
    src = fs.readFileSync(full, "utf8");
  } catch (e) {
    continue;
  }
  if (src.startsWith("#!")) {
    src = "//" + src.slice(2);
  }
  const code = rel.startsWith("app/renderer/") ? src : Module.wrap(src);
  try {
    new vm.Script(code, { filename: full });
  } catch (e) {
    const loc = String((e && e.stack) || "").split(/\r?\n/)[0];
    const msg = (e && e.message) ? `${e.name || "SyntaxError"}: ${e.message}` : String(e);
    errors.push(`JS syntax error in ${rel}: ${msg}${loc ? ` (${loc})` : ""}`);
  }
}
process.stdout.write(JSON.stringify(errors));
"""


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str
    elapsed: float
    summary: str = ""


def tracked_files() -> list[str]:
    out = subprocess.check_output(["git", "ls-files"], cwd=ROOT, text=True, encoding="utf-8", errors="replace")
    return [line.strip() for line in out.splitlines() if line.strip()]


def check_hygiene(files: list[str]) -> list[str]:
    errors: list[str] = []
    for rel in files:
        p = Path(rel)
        if p.suffix.lower() in FORBIDDEN_EXTS:
            errors.append(f"forbidden binary tracked: {rel}")
        if any(rel.startswith(prefix) for prefix in FORBIDDEN_PREFIXES):
            errors.append(f"forbidden directory tracked: {rel}")
        if FORBIDDEN_NAME_RE.match(rel):
            errors.append(f"local run pointer tracked: {rel}")
        if rel in ("LICENSE", "tools/ci_check.py", "app/package-lock.json"):
            continue
        full = ROOT / rel
        if not full.is_file():
            continue
        try:
            raw = full.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:4096]:
            continue
        text = raw.decode("utf-8", errors="ignore")
        for lineno, line in enumerate(text.splitlines(), 1):
            if PERSONAL_PATH_RE.search(line):
                errors.append(f"hardcoded user path in {rel}:{lineno}")
    return errors


def _check_python_and_manifests(files: list[str]) -> list[str]:
    errors: list[str] = []

    # JSON manifests
    for rel in ("app/package.json", "app/jsconfig.json", "app/renderer/jsconfig.json"):
        full = ROOT / rel
        try:
            json.loads(full.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"invalid JSON {rel}: {exc}")

    # TOML manifest (Python 3.11+)
    try:
        import tomllib
    except ImportError:
        tomllib = None
    if tomllib is not None:
        pyproject = ROOT / "sdk" / "pyproject.toml"
        try:
            tomllib.loads(pyproject.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"invalid TOML sdk/pyproject.toml: {exc}")

    # Python AST check
    for rel in files:
        if not rel.endswith(".py"):
            continue
        full = ROOT / rel
        if not full.is_file():
            continue
        try:
            ast.parse(full.read_text(encoding="utf-8"), filename=rel)
        except SyntaxError as exc:
            errors.append(f"Python syntax error in {rel}:{exc.lineno}: {exc.msg}")

    return errors


def _app_js_files() -> list[str]:
    candidates: list[Path] = [
        ROOT / "app" / "main.js",
        *sorted((ROOT / "app" / "shell").glob("*.js")),
        *sorted((ROOT / "app").glob("preload*.js")),
        *sorted((ROOT / "app" / "renderer").glob("*.js")),
        *sorted((ROOT / "app" / "main").rglob("*.js")),
    ]
    seen: set[str] = set()
    ordered: list[str] = []
    for path in candidates:
        if not path.is_file():
            continue
        rel = path.relative_to(ROOT).as_posix()
        if rel not in seen:
            seen.add(rel)
            ordered.append(rel)
    return ordered


def _check_js_syntax(node: str) -> list[str]:
    js_files = _app_js_files()
    if not js_files:
        return []
    proc = subprocess.run(
        [node, "-e", _NODE_SYNTAX_SCRIPT, ROOT.as_posix(), json.dumps(js_files)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        msg = (proc.stderr or proc.stdout).strip().splitlines()[0] if (proc.stderr or proc.stdout).strip() else "syntax error"
        return [f"JS syntax runner failed: {msg}"]
    try:
        return list(json.loads(proc.stdout))
    except ValueError:
        return [f"JS syntax runner returned invalid output: {proc.stdout[:200]}"]


def _check_tsc(tsc_bin: Path, cfg: str) -> list[str]:
    cfg_path = ROOT / cfg
    if not cfg_path.is_file():
        return []
    proc = subprocess.run(
        [str(tsc_bin), "-p", str(cfg_path), "--noEmit"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode == 0:
        return []
    out_lines = [ln for ln in (proc.stdout + "\n" + proc.stderr).splitlines() if ln.strip()]
    errors = [f"TypeScript ({cfg}): {ln}" for ln in out_lines[:15]]
    if len(out_lines) > 15:
        errors.append(f"TypeScript ({cfg}): ... and {len(out_lines) - 15} more error(s)")
    return errors


def check_syntax(files: list[str]) -> list[str]:
    node = shutil.which("node")
    tsc_bin = ROOT / "app" / "node_modules" / ".bin" / ("tsc.cmd" if sys.platform == "win32" else "tsc")

    tasks: list[tuple[object, tuple[object, ...]]] = [(_check_python_and_manifests, (files,))]
    if node:
        tasks.append((_check_js_syntax, (node,)))
    if tsc_bin.is_file():
        for cfg in ("app/jsconfig.json", "app/renderer/jsconfig.json"):
            tasks.append((_check_tsc, (tsc_bin, cfg)))

    errors: list[str] = []
    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        futures = [pool.submit(fn, *fn_args) for fn, fn_args in tasks]  # type: ignore[arg-type]
        for fut in futures:
            errors.extend(fut.result())
    return errors


def check_markdown_links(files: list[str]) -> list[str]:
    errors: list[str] = []
    tracked_set = set(files)
    untracked_to_check: list[tuple[str, str, str]] = []
    for rel in files:
        if not rel.endswith(".md"):
            continue
        md = ROOT / rel
        if not md.is_file():
            continue
        text = md.read_text(encoding="utf-8", errors="replace")
        # Strip fenced code blocks to avoid false positives on code examples
        cleaned = re.sub(r"```.*?```", "", text, flags=re.S)
        for m in LINK_RE.finditer(cleaned):
            _bang, _label, target = m.groups()
            target = target.strip()
            if target.startswith(("http://", "https://", "mailto:", "#")):
                continue
            path_part = target.split("#", 1)[0].strip()
            if not path_part:
                continue
            resolved = (md.parent / path_part).resolve()
            try:
                target_rel = resolved.relative_to(ROOT).as_posix()
            except ValueError:
                errors.append(f"link escapes repo in {rel}: {target}")
                continue
            is_tracked = target_rel in tracked_set or any(
                t.startswith(target_rel.rstrip("/") + "/") for t in tracked_set
            )
            if not resolved.exists():
                errors.append(f"broken link in {rel}: {target}")
            elif not is_tracked:
                untracked_to_check.append((rel, target, target_rel))

    if untracked_to_check:
        # Batch check gitignore status in one git invocation instead of one per link.
        unique_paths = sorted({t[2] for t in untracked_to_check})
        proc = subprocess.run(
            ["git", "check-ignore", "--stdin"],
            input="\n".join(unique_paths) + "\n",
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        ignored = {ln.strip() for ln in proc.stdout.splitlines() if ln.strip()}
        for rel, target, target_rel in untracked_to_check:
            if target_rel in ignored:
                errors.append(f"link points to gitignored file in {rel}: {target}")
    return errors


def _plan_pytest_shards(jobs: int) -> list[list[str]]:
    test_files = sorted((ROOT / "sdk" / "tests").glob("test_*.py"))
    if jobs <= 1 or len(test_files) <= 1:
        return [["sdk/tests"]]

    service_file = ROOT / "sdk" / "tests" / "test_service.py"
    shards: list[list[str]] = []
    if service_file.is_file():
        if jobs >= 4:
            # Complementary boolean split of @browser tests across 2 Chrome instances (covers every test).
            shards.append(["sdk/tests/test_service.py", "-m", "browser", "-k", "offline or fonts"])
            shards.append(["sdk/tests/test_service.py", "-m", "browser", "-k", "not (offline or fonts)"])
        else:
            shards.append(["sdk/tests/test_service.py", "-m", "browser"])

    remaining_jobs = max(1, jobs - len(shards))
    non_browser_shards: list[list[str]] = [[] for _ in range(remaining_jobs)]
    loads = [0] * remaining_jobs

    weighted: list[tuple[int, str]] = []
    for path in test_files:
        rel = path.relative_to(ROOT).as_posix()
        weight = _SHARD_WEIGHT_HINTS.get(path.name, max(10, path.stat().st_size // 512))
        weighted.append((weight, rel))
    weighted.sort(key=lambda item: (-item[0], item[1]))

    for weight, rel in weighted:
        idx = min(range(remaining_jobs), key=loads.__getitem__)
        non_browser_shards[idx].append(rel)
        loads[idx] += weight

    for bucket in non_browser_shards:
        if not bucket:
            continue
        if service_file.is_file() and "sdk/tests/test_service.py" in bucket:
            shards.append([*bucket, "-m", "not browser"])
        else:
            shards.append(bucket)
    return shards


def _run_pytest_shard(args: list[str]) -> CommandResult:
    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--tb=short", *args]
    t0 = time.perf_counter()
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
    # Exit code 5 = no tests collected; valid for a complementary `-k` browser sub-shard if empty.
    rc = 0 if (proc.returncode == 5 and "-k" in args) else proc.returncode
    return CommandResult(rc, proc.stdout, proc.stderr, time.perf_counter() - t0)


def _aggregate_pytest_summary(results: list[CommandResult]) -> str:
    totals: dict[str, int] = {}
    for res in results:
        lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
        summary_line = lines[-1] if lines else ""
        for count_s, label in SUMMARY_COUNT_RE.findall(summary_line):
            key = "error" if label.startswith("error") else label
            totals[key] = totals.get(key, 0) + int(count_s)
    order = ("failed", "error", "passed", "skipped", "xfailed", "xpassed")
    parts = [f"{totals[k]} {k}" for k in order if k in totals]
    return ", ".join(parts)


def run_sdk_tests(jobs: int = 1) -> CommandResult:
    t0 = time.perf_counter()
    shards = _plan_pytest_shards(jobs)
    if len(shards) == 1:
        res = _run_pytest_shard(shards[0])
        summary = _aggregate_pytest_summary([res])
        return CommandResult(res.returncode, res.stdout, res.stderr, time.perf_counter() - t0, summary)

    with ThreadPoolExecutor(max_workers=len(shards)) as pool:
        results = list(pool.map(_run_pytest_shard, shards))

    rc = 0
    stdout_parts: list[str] = []
    stderr_parts: list[str] = []
    for shard_args, res in zip(shards, results):
        if res.returncode != 0:
            rc = rc or res.returncode
            header = f"--- pytest shard failed: {' '.join(shard_args)} (exit {res.returncode}) ---"
            stdout_parts.append(header + "\n" + res.stdout.rstrip())
            if res.stderr.strip():
                stderr_parts.append(res.stderr.rstrip())

    summary = _aggregate_pytest_summary(results)
    label = f"{summary} ({len(shards)} shards)" if summary else f"{len(shards)} shards"
    return CommandResult(rc, "\n".join(stdout_parts), "\n".join(stderr_parts), time.perf_counter() - t0, label)


def run_node_tests() -> CommandResult:
    t0 = time.perf_counter()
    node = shutil.which("node")
    if not node:
        return CommandResult(0, "", "", time.perf_counter() - t0, "SKIP (node not found)")
    js_tests = sorted((ROOT / "tests").glob("*.test.js"))
    if not js_tests:
        return CommandResult(0, "", "", time.perf_counter() - t0, "0 tests")
    cmd = [node, "--test", *[p.relative_to(ROOT).as_posix() for p in js_tests]]
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
    passed = skipped = failed = 0
    for line in (proc.stdout or "").splitlines():
        m = re.match(r"^[ℹi#]\s+(pass|fail|skipped)\s+(\d+)\s*$", line.strip())
        if m:
            kind, n = m.group(1), int(m.group(2))
            if kind == "pass":
                passed = n
            elif kind == "fail":
                failed = n
            elif kind == "skipped":
                skipped = n
    parts = []
    if failed:
        parts.append(f"{failed} failed")
    if passed:
        parts.append(f"{passed} passed")
    if skipped:
        parts.append(f"{skipped} skipped")
    summary = ", ".join(parts)
    return CommandResult(proc.returncode, proc.stdout, proc.stderr, time.perf_counter() - t0, summary)


def _default_jobs() -> int:
    cpus = os.cpu_count() or 2
    return min(12, max(1, cpus))


def main() -> int:
    parser = argparse.ArgumentParser(description="Local CI verification for AULA Neos75 Screen")
    parser.add_argument("--fast", action="store_true", help="skip unit tests and run only static/hygiene checks")
    parser.add_argument("-j", "--jobs", type=int, default=_default_jobs(),
                        help="parallel pytest shards (default: auto up to 5; pass 1 for serial)")
    args = parser.parse_args()
    jobs = max(1, args.jobs)

    total_t0 = time.perf_counter()
    files = tracked_files()
    # Include newly added non-ignored files in the working tree so contributors can run before `git add`
    extra = subprocess.check_output(
        ["git", "ls-files", "--others", "--exclude-standard"], cwd=ROOT, text=True, encoding="utf-8", errors="replace"
    ).splitlines()
    all_files = sorted(set(files) | {e.strip() for e in extra if e.strip()})

    static_checks = (
        ("Repository hygiene", check_hygiene),
        ("Syntax & manifests", check_syntax),
        ("Markdown links", check_markdown_links),
    )

    def _timed_static(fn):  # noqa: ANN001, ANN202
        t0 = time.perf_counter()
        errs = fn(all_files)
        return errs, time.perf_counter() - t0

    with ThreadPoolExecutor(max_workers=len(static_checks) + (0 if args.fast else 2)) as pool:
        static_futures = [(name, pool.submit(_timed_static, fn)) for name, fn in static_checks]
        sdk_future = None if args.fast else pool.submit(run_sdk_tests, jobs)
        node_future = None if args.fast else pool.submit(run_node_tests)

        failed = False
        for name, fut in static_futures:
            errs, elapsed = fut.result()
            print(f"== {name}", flush=True)
            if errs:
                failed = True
                for e in errs:
                    print(f"   FAIL: {e}", flush=True)
            else:
                print(f"   OK ({len(all_files)} files checked, {elapsed:.2f}s)", flush=True)

        if sdk_future is not None:
            sdk_res = sdk_future.result()
            print("== SDK unit tests (pytest)", flush=True)
            if sdk_res.returncode != 0:
                failed = True
                if sdk_res.stdout.strip():
                    print(sdk_res.stdout, flush=True)
                if sdk_res.stderr.strip():
                    print(sdk_res.stderr, flush=True)
                print(f"   FAIL: pytest exited with {sdk_res.returncode} ({sdk_res.elapsed:.2f}s)", flush=True)
            else:
                detail = f"{sdk_res.summary}, " if sdk_res.summary else ""
                print(f"   OK ({detail}{sdk_res.elapsed:.2f}s)", flush=True)

        if node_future is not None:
            node_res = node_future.result()
            print("== App unit tests (node --test)", flush=True)
            if node_res.returncode != 0:
                failed = True
                if node_res.stdout.strip():
                    print(node_res.stdout, flush=True)
                if node_res.stderr.strip():
                    print(node_res.stderr, flush=True)
                print(f"   FAIL: node --test exited with {node_res.returncode} ({node_res.elapsed:.2f}s)", flush=True)
            else:
                detail = f"{node_res.summary}, " if node_res.summary else ""
                print(f"   OK ({detail}{node_res.elapsed:.2f}s)", flush=True)

    total_elapsed = time.perf_counter() - total_t0
    print(f"\nRESULT: {'FAIL' if failed else 'PASS'} ({total_elapsed:.2f}s)")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
