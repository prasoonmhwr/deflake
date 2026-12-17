from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

from deflake.runner import DeflakeError


def _git_executable() -> str:
    git = shutil.which("git")
    if git is None:
        raise DeflakeError("git CLI was not found on PATH")
    return git


def _git_repo_root(git: str) -> Path:
    try:
        proc = subprocess.run(
            [git, "rev-parse", "--show-toplevel"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except OSError as exc:
        raise DeflakeError(f"could not run git: {exc}") from exc
    if proc.returncode != 0:
        raise DeflakeError(
            "current directory is not inside a git repository: "
            + (proc.stderr.strip() or proc.stdout.strip())
        )
    return Path(proc.stdout.strip()).resolve()


def _find_fix_report(repo_root: Path, branch: str) -> tuple[Path, dict[str, Any]]:
    fixes_dir = repo_root / ".deflake" / "fixes"
    candidates: list[tuple[float, Path]] = []
    if fixes_dir.is_dir():
        for summary_path in fixes_dir.rglob("summary.json"):
            try:
                candidates.append((summary_path.stat().st_mtime, summary_path))
            except OSError:
                continue
    candidates.sort(reverse=True)
    for _modified, summary_path in candidates:
        try:
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(summary, dict) or summary.get("branch") != branch:
            continue
        report_value = summary.get("report_file")
        report_path = (
            Path(report_value)
            if isinstance(report_value, str) and report_value
            else summary_path.parent / "report.md"
        )
        if not report_path.is_absolute():
            report_path = repo_root / report_path
        if report_path.is_file():
            return report_path.resolve(), summary
        fallback = summary_path.parent / "report.md"
        if fallback.is_file():
            return fallback.resolve(), summary
    raise DeflakeError(
        f"no fix report found for branch {branch!r} under {fixes_dir}; "
        "run `deflake fix` for this branch first"
    )


def _pr_title(summary: dict[str, Any], branch: str) -> str:
    target = summary.get("target")
    if isinstance(target, str) and target:
        test_name = target.rsplit("::", 1)[-1]
        return f"deflake: fix {test_name}"
    return f"deflake: {branch.rsplit('/', 1)[-1]}"


def _display_path(path: Path, repo_root: Path) -> str:
    try:
        return path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return str(path)


def open_pull_request(
    branch: str,
    *,
    base: str | None = None,
    remote: str = "origin",
    repo_root: Path | None = None,
) -> dict[str, object]:
    git = _git_executable()
    root = repo_root.resolve() if repo_root is not None else _git_repo_root(git)
    branch = branch.strip()
    if not branch:
        raise DeflakeError("branch name must not be empty")

    report_path, summary = _find_fix_report(root, branch)

    ref = subprocess.run(
        [git, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
        cwd=root,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if ref.returncode != 0:
        raise DeflakeError(f"branch {branch!r} does not exist locally")

    gh = shutil.which("gh")
    if gh is None:
        raise DeflakeError("gh CLI was not found on PATH; install GitHub CLI to open a PR")

    push = subprocess.run(
        [git, "push", "--set-upstream", remote, branch],
        cwd=root,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if push.returncode != 0:
        raise DeflakeError(
            f"git push failed for {branch!r}: "
            + (push.stderr.strip() or push.stdout.strip())
        )

    title = _pr_title(summary, branch)
    command = [
        gh,
        "pr",
        "create",
        "--head",
        branch,
        "--title",
        title,
        "--body-file",
        str(report_path),
    ]
    if base:
        command.extend(["--base", base])
    create = subprocess.run(
        command,
        cwd=root,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if create.returncode != 0:
        raise DeflakeError(
            "gh pr create failed: " + (create.stderr.strip() or create.stdout.strip())
        )

    output_lines = [line.strip() for line in create.stdout.splitlines() if line.strip()]
    pr_url = next(
        (line for line in reversed(output_lines) if line.startswith("http")),
        output_lines[-1] if output_lines else "",
    )
    return {
        "branch": branch,
        "report_file": _display_path(report_path, root),
        "title": title,
        "pushed": True,
        "pr_url": pr_url,
    }
