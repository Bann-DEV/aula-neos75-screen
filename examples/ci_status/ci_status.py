"""GitHub Actions CI status provider (`ci.status@1`).

Polls the latest workflow run for a GitHub repository (`owner/repo`). Optional
authentication is read from `NEOS75_GITHUB_TOKEN` in the process environment
(never stored in page options). Emits a `finished` event object when a run
completes so Shortcuts can flash a temporary alert page.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
import urllib.parse

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_UA = "Neos75CIStatus/1.0"


def _github_get(path: str, token: str = "", timeout: float = 6.0) -> dict:
    headers = {
        "User-Agent": _UA,
        "Accept": "application/vnd.github+json",
    }
    req = urllib.request.Request(f"https://api.github.com/{path.lstrip('/')}", headers=headers)
    if token:
        req.add_unredirected_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read(256 * 1024).decode("utf-8", errors="replace"))


def fetch_latest_run(repo: str, *, branch: str = "", token: str = "") -> dict:
    """Fetch the newest GitHub Actions run (and failed job name if applicable)."""
    repo = repo.strip()
    if not _REPO_RE.match(repo):
        return {"repo": repo, "status": "error", "error": "仓库格式需为 owner/repo"}
    qs = "per_page=1"
    if branch.strip():
        qs += "&" + urllib.parse.urlencode({"branch": branch.strip()})
    data = _github_get(f"repos/{repo}/actions/runs?{qs}", token=token)
    runs = data.get("workflow_runs") or []
    if not runs:
        return {"repo": repo, "branch": branch or "main", "workflow": "无构建记录",
                "status": "idle", "conclusion": "", "failed_job": "", "updated_at": "", "error": None}
    run = runs[0]
    run_id = run.get("id")
    status = str(run.get("status") or "queued")
    conclusion = str(run.get("conclusion") or "")
    failed_job = ""
    if status == "completed" and conclusion == "failure" and run_id:
        try:
            jobs = _github_get(f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=20", token=token).get("jobs") or []
            for j in jobs:
                if j.get("conclusion") == "failure":
                    failed_job = str(j.get("name") or "")[:48]
                    break
        except Exception:  # noqa: BLE001
            failed_job = ""
    return {
        "run_id": str(run_id or ""),
        "repo": repo,
        "branch": str(run.get("head_branch") or branch or "main")[:36],
        "workflow": str(run.get("name") or "CI")[:48],
        "status": status,
        "conclusion": conclusion,
        "failed_job": failed_job,
        "updated_at": str(run.get("updated_at") or "")[:19].replace("T", " "),
        "error": None,
    }


def apply(ctx):
    target = last_run = None

    def poll():
        nonlocal target, last_run
        opts = ctx.options if ctx.page else ctx.cycle_options
        if opts is None:
            target = last_run = None
            ctx.publish({"status": "idle", "error": "请在轮播中保留一个构建状态页"})
            return
        repo = str(opts.get("repo") or "Tsukumi233/aula-neos75-screen").strip()
        branch = str(opts.get("branch") or "").strip()
        if target != (repo, branch):
            target, last_run = (repo, branch), None
        token = os.environ.get("NEOS75_GITHUB_TOKEN", "").strip()
        try:
            snap = ctx.run_io(fetch_latest_run, repo, branch=branch, token=token)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            snap = {
                "repo": repo,
                "branch": branch or "main",
                "workflow": "GitHub Actions",
                "status": "error",
                "conclusion": "",
                "failed_job": "",
                "updated_at": "",
                "error": f"拉取失败：{exc}"[:96],
            }
        run_id = snap.pop("run_id", "")
        finished = None
        if not snap.get("error"):
            current = (run_id, snap.get("status"))
            if run_id and current[1] == "completed" and last_run is not None and current != last_run:
                ok = snap.get("conclusion") == "success"
                label = "构建通过" if ok else f"构建失败：{snap.get('failed_job') or snap.get('conclusion')}"
                finished = {"id": f"ci-{run_id}", "text": f"{snap['repo']} {label}"}
            last_run = current
        if finished is not None:
            snap["finished"] = finished
        ctx.publish(snap)

    ctx.on_action("refresh", lambda _ev: poll())
    ctx.every(30, poll)
