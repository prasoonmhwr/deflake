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
        raise DeflakeError(
            f"fix branch {branch!r} does not exist locally; run `deflake fix` first"
        )

    remote_probe = subprocess.run(
        [git, "remote", "get-url", remote],
        cwd=root,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if remote_probe.returncode != 0:
        raise DeflakeError(
            f"git remote {remote!r} does not exist. Add a remote with "
            f"`git remote add {remote} <url>` or pass `--remote <name>`."
        )

    heads_probe = subprocess.run(
        [git, "ls-remote", "--heads", remote],
        cwd=root,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if heads_probe.returncode != 0:
        detail = heads_probe.stderr.strip() or heads_probe.stdout.strip()
        raise DeflakeError(
            f"could not read branches from remote {remote!r}. Check the remote URL "
            f"with `git remote -v` and your network access. Details: {detail}"
        )
    remote_heads: dict[str, str] = {}
    for line in heads_probe.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].startswith("refs/heads/"):
            remote_heads[parts[1][len("refs/heads/") :]] = parts[0]

    resolved_base = base
    if resolved_base:
        if resolved_base.startswith("refs/heads/"):
            resolved_base = resolved_base[len("refs/heads/") :]
        if resolved_base not in remote_heads:
            available = ", ".join(sorted(remote_heads)) or "none"
            raise DeflakeError(
                f"base branch {resolved_base!r} does not exist on remote {remote!r} "
                f"(available: {available}). Push it first or pass `--base <branch>`."
            )
    else:
        symbolic = subprocess.run(
            [git, "symbolic-ref", "--quiet", "--short", f"refs/remotes/{remote}/HEAD"],
            cwd=root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if symbolic.returncode == 0:
            candidate = symbolic.stdout.strip()
            if candidate.startswith(f"{remote}/"):
                candidate = candidate[len(remote) + 1 :]
            if candidate in remote_heads:
                resolved_base = candidate
        if resolved_base is None:
            symref = subprocess.run(
                [git, "ls-remote", "--symref", remote, "HEAD"],
                cwd=root,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for line in symref.stdout.splitlines():
                if line.startswith("ref: refs/heads/") and line.endswith("HEAD"):
                    candidate = line[len("ref: refs/heads/") : -len("HEAD")].strip()
                    if candidate in remote_heads:
                        resolved_base = candidate
                        break
        if resolved_base is None:
            for fallback in ("main", "master"):
                if fallback in remote_heads:
                    resolved_base = fallback
                    break
        if resolved_base is None and len(remote_heads) == 1:
            resolved_base = next(iter(remote_heads))
        if resolved_base is None:
            available = ", ".join(sorted(remote_heads)) or "none"
            raise DeflakeError(
                f"could not determine the base branch on remote {remote!r} "
                f"(available: {available}). Pass `--base <branch>` explicitly."
            )

    base_sha = remote_heads[resolved_base]
    base_ref = base_sha
    object_probe = subprocess.run(
        [git, "cat-file", "-e", f"{base_sha}^{{commit}}"],
        cwd=root,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if object_probe.returncode != 0:
        fetch = subprocess.run(
            [git, "fetch", "--quiet", remote, resolved_base],
            cwd=root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if fetch.returncode != 0:
            raise DeflakeError(
                f"could not fetch base branch {resolved_base!r} from remote {remote!r}. "
                "Check your network access and remote permissions. Details: "
                + (fetch.stderr.strip() or fetch.stdout.strip())
            )
        base_ref = "FETCH_HEAD"

    compare_base = base_ref
    summary_base_commit = summary.get("base_commit")
    if isinstance(summary_base_commit, str) and summary_base_commit:
        base_probe = subprocess.run(
            [git, "cat-file", "-e", f"{summary_base_commit}^{{commit}}"],
            cwd=root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if base_probe.returncode == 0:
            compare_base = summary_base_commit

    ahead = subprocess.run(
        [git, "rev-list", "--count", f"{compare_base}..{branch}"],
        cwd=root,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if ahead.returncode != 0:
        raise DeflakeError(
            f"could not compare {branch!r} with base {resolved_base!r}: "
            + (ahead.stderr.strip() or ahead.stdout.strip())
        )
    try:
        ahead_count = int(ahead.stdout.strip())
    except ValueError:
        ahead_count = 0
    if ahead_count < 1:
        raise DeflakeError(
            f"fix branch {branch!r} has no commits ahead of base "
            f"{resolved_base!r} on remote {remote!r}. Commit the fix before "
            "running `deflake pr`."
        )

    push = subprocess.run(
        [git, "push", "--set-upstream", remote, branch],
        cwd=root,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if push.returncode != 0:
        raise DeflakeError(
            f"could not push branch {branch!r} to remote {remote!r}. Check that "
            "you have push access, then try "
            f"`git push --set-upstream {remote} {branch}`. Details: "
            + (push.stderr.strip() or push.stdout.strip())
        )
    pushed_probe = subprocess.run(
        [git, "ls-remote", "--heads", remote, branch],
        cwd=root,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if pushed_probe.returncode != 0 or not pushed_probe.stdout.strip():
        raise DeflakeError(
            f"branch {branch!r} was not found on remote {remote!r} after pushing. "
            "Check your remote permissions and try again."
        )

    gh = shutil.which("gh")
    if gh is None:
        raise DeflakeError(
            "gh CLI was not found on PATH. Install GitHub CLI "
            "(https://cli.github.com/) and authenticate with `gh auth login`."
        )

    title = _pr_title(summary, branch)
    command = [
        gh,
        "pr",
        "create",
        "--head",
        branch,
        "--base",
        resolved_base,
        "--title",
        title,
        "--body-file",
        str(report_path),
    ]
    create = subprocess.run(
        command,
        cwd=root,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if create.returncode != 0:
        raise DeflakeError(
            "gh pr create failed. Check `gh auth status`, that the branch is "
            "pushed, and that no PR already exists for it. Details: "
            + (create.stderr.strip() or create.stdout.strip())
        )

    output_lines = [line.strip() for line in create.stdout.splitlines() if line.strip()]
    pr_url = next(
        (line for line in reversed(output_lines) if line.startswith("http")),
        output_lines[-1] if output_lines else "",
    )
    return {
        "branch": branch,
        "base": resolved_base,
        "base_commit": summary.get("base_commit"),
        "report_file": _display_path(report_path, root),
        "title": title,
        "pushed": True,
        "pr_url": pr_url,
    }
