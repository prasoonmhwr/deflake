from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from deflake.runner import DeflakeError


def branch_name_for_target(target: str, run_id: str | None = None) -> str:
    if "::" in target:
        node_name = target.rsplit("::", 1)[-1]
    else:
        node_name = Path(target).stem
    sanitized = re.sub(r"[^A-Za-z0-9._-]+", "-", node_name).strip("-._")
    suffix_source = run_id or (
        datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        + "-"
        + uuid.uuid4().hex[:8]
    )
    suffix = re.sub(r"[^A-Za-z0-9._-]+", "-", suffix_source).strip("-._")
    return f"deflake/{sanitized or 'fix'}-{suffix}"


def _run_git(git: str, cwd: Path, args: Iterable[str], *, input_bytes: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [git, "-C", str(cwd), *args],
        input=input_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def _git_repo_root(git: str, project_root: Path) -> Path | None:
    proc = _run_git(git, project_root, ["rev-parse", "--show-toplevel"])
    if proc.returncode != 0:
        return None
    try:
        repo_root = Path(proc.stdout.decode("utf-8").strip()).resolve()
    except OSError:
        return None
    head = _run_git(git, repo_root, ["rev-parse", "--verify", "HEAD"])
    if head.returncode != 0:
        return None
    return repo_root


def _unique_branch_name(git: str, repo_root: Path, base: str) -> str:
    candidate = base
    while _run_git(git, repo_root, ["show-ref", "--verify", "--quiet", f"refs/heads/{candidate}"]).returncode == 0:
        candidate = f"{base}-{uuid.uuid4().hex[:8]}"
    return candidate


def _is_working_tree_dirty(git: str, repo_root: Path) -> bool:
    status = _run_git(git, repo_root, ["status", "--porcelain"])
    if status.returncode != 0:
        return False
    for line in status.stdout.decode("utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        path_text = line[3:].strip() if len(line) > 3 else line.strip()
        paths = [part.strip() for part in path_text.split(" -> ")]
        if all(
            path == ".deflake" or path.startswith(".deflake/")
            for path in paths
        ):
            continue
        return True
    return False


def _sync_user_changes(git: str, repo_root: Path, worktree_path: Path) -> bool:
    diff = _run_git(git, repo_root, ["diff", "--binary", "HEAD"])
    if diff.returncode != 0:
        return False
    if diff.stdout:
        applied = _run_git(
            git,
            worktree_path,
            ["apply", "--binary", "--whitespace=nowarn", "-"],
            input_bytes=diff.stdout,
        )
        if applied.returncode != 0:
            return False

    untracked = _run_git(
        git,
        repo_root,
        ["ls-files", "--others", "--exclude-standard", "-z"],
    )
    if untracked.returncode != 0:
        return False
    for raw_path in untracked.stdout.split(b"\0"):
        if not raw_path:
            continue
        relative = raw_path.decode("utf-8", errors="replace")
        source = repo_root / relative
        target = worktree_path / relative
        if not source.is_file():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    return True


@dataclass
class IsolatedWorkspace:
    root: Path
    branch: str
    mode: str
    repo_root: Path | None = None
    worktree_path: Path | None = None
    temp_parent: Path | None = None
    git: str | None = None
    base_commit: str | None = None
    cleanup_copy: bool = False
    working_tree_dirty: bool = False
    snapshot_commit: str | None = None

    def diff(self, base_commit: str | None = None, head_commit: str | None = None) -> str:
        if (
            self.git is None
            or self.repo_root is None
            or not base_commit
            or not head_commit
        ):
            return ""
        proc = _run_git(
            self.git,
            self.repo_root,
            ["diff", "--no-color", base_commit, head_commit],
        )
        if proc.returncode != 0:
            return ""
        return proc.stdout.decode("utf-8", errors="replace")

    def commit(self, message: str) -> str | None:
        if (
            self.mode != "git-worktree"
            or self.git is None
            or self.worktree_path is None
        ):
            return None
        add = _run_git(self.git, self.worktree_path, ["add", "-A"])
        if add.returncode != 0:
            raise DeflakeError(
                f"git add failed in isolated worktree: "
                f"{add.stderr.decode('utf-8', errors='replace').strip()}"
            )
        status = _run_git(self.git, self.worktree_path, ["status", "--porcelain"])
        if status.returncode != 0:
            raise DeflakeError(
                f"git status failed in isolated worktree: "
                f"{status.stderr.decode('utf-8', errors='replace').strip()}"
            )
        if not status.stdout.strip():
            return None
        commit = _run_git(
            self.git,
            self.worktree_path,
            [
                "-c",
                "user.name=Deflake",
                "-c",
                "user.email=deflake@localhost",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-m",
                message,
            ],
        )
        if commit.returncode != 0:
            detail = (commit.stderr or commit.stdout).decode("utf-8", errors="replace").strip()
            raise DeflakeError(f"git commit failed in isolated worktree: {detail}")
        head = _run_git(self.git, self.worktree_path, ["rev-parse", "HEAD"])
        return head.stdout.decode("utf-8").strip() if head.returncode == 0 else None

    def cleanup(self) -> None:
        if (
            self.mode in ("git-worktree", "git-worktree-detached")
            and self.git is not None
            and self.repo_root is not None
            and self.worktree_path is not None
        ):
            _run_git(
                self.git,
                self.repo_root,
                ["worktree", "remove", "--force", str(self.worktree_path)],
            )
        if self.temp_parent is not None:
            shutil.rmtree(self.temp_parent, ignore_errors=True)
        if self.mode == "copy" and self.cleanup_copy:
            shutil.rmtree(self.root, ignore_errors=True)


def _copy_ignore(_directory: str, names: list[str]) -> set[str]:
    ignored = {
        ".git",
        ".deflake",
        ".pytest_cache",
        "__pycache__",
        ".mypy_cache",
        ".ruff_cache",
        ".venv",
        "venv",
    }
    return {
        name
        for name in names
        if name in ignored or name.endswith(".egg-info") or name.endswith(".pyc")
    }


def create_isolated_workspace(
    project_root: Path,
    target: str,
    *,
    copy_parent: Path,
    run_id: str | None = None,
) -> IsolatedWorkspace:
    project_root = project_root.resolve()
    branch_base = branch_name_for_target(target, run_id=run_id)
    git = shutil.which("git")
    repo_root = _git_repo_root(git, project_root) if git else None

    if git is not None and repo_root is not None:
        head = _run_git(git, repo_root, ["rev-parse", "HEAD"])
        base_commit = (
            head.stdout.decode("utf-8").strip() if head.returncode == 0 else None
        )
        branch = _unique_branch_name(git, repo_root, branch_base)
        temp_parent = Path(tempfile.mkdtemp(prefix="deflake-worktree-"))
        worktree_path = temp_parent / "repo"
        create = _run_git(
            git,
            repo_root,
            ["worktree", "add", "-b", branch, str(worktree_path)],
        )
        if create.returncode == 0:
            working_tree_dirty = _is_working_tree_dirty(git, repo_root)
            synced = _sync_user_changes(git, repo_root, worktree_path)
            try:
                relative_project = project_root.relative_to(repo_root)
            except ValueError:
                relative_project = Path(".")
            work_root = (
                worktree_path / relative_project
                if relative_project != Path(".")
                else worktree_path
            )
            if synced and work_root.exists():
                workspace = IsolatedWorkspace(
                    root=work_root,
                    branch=branch,
                    mode="git-worktree",
                    repo_root=repo_root,
                    worktree_path=worktree_path,
                    temp_parent=temp_parent,
                    git=git,
                    base_commit=base_commit,
                    working_tree_dirty=working_tree_dirty,
                )
                if working_tree_dirty:
                    snapshot = workspace.commit("deflake: working-tree snapshot")
                    if snapshot:
                        workspace.base_commit = snapshot
                        workspace.snapshot_commit = snapshot
                return workspace
            _run_git(
                git,
                repo_root,
                ["worktree", "remove", "--force", str(worktree_path)],
            )
        shutil.rmtree(temp_parent, ignore_errors=True)

    copy_root = copy_parent / "isolated-project"
    shutil.copytree(project_root, copy_root, ignore=_copy_ignore)
    return IsolatedWorkspace(root=copy_root, branch=branch_base, mode="copy")


def create_original_code_workspace(
    project_root: Path,
    *,
    copy_parent: Path,
) -> IsolatedWorkspace:
    """Create a temporary workspace containing the original unfixed project."""
    project_root = project_root.resolve()
    git = shutil.which("git")
    repo_root = _git_repo_root(git, project_root) if git else None

    if git is not None and repo_root is not None:
        head = _run_git(git, repo_root, ["rev-parse", "HEAD"])
        base_commit = (
            head.stdout.decode("utf-8").strip() if head.returncode == 0 else None
        )
        temp_parent = Path(tempfile.mkdtemp(prefix="deflake-original-"))
        worktree_path = temp_parent / "repo"
        create = _run_git(
            git,
            repo_root,
            ["worktree", "add", "--detach", str(worktree_path), "HEAD"],
        )
        if create.returncode == 0:
            synced = _sync_user_changes(git, repo_root, worktree_path)
            try:
                relative_project = project_root.relative_to(repo_root)
            except ValueError:
                relative_project = Path(".")
            work_root = (
                worktree_path / relative_project
                if relative_project != Path(".")
                else worktree_path
            )
            if synced and work_root.exists():
                return IsolatedWorkspace(
                    root=work_root,
                    branch="",
                    mode="git-worktree-detached",
                    repo_root=repo_root,
                    worktree_path=worktree_path,
                    temp_parent=temp_parent,
                    git=git,
                    base_commit=base_commit,
                )
            _run_git(
                git,
                repo_root,
                ["worktree", "remove", "--force", str(worktree_path)],
            )
        shutil.rmtree(temp_parent, ignore_errors=True)

    copy_root = copy_parent / f"original-code-{uuid.uuid4().hex[:8]}"
    shutil.copytree(project_root, copy_root, ignore=_copy_ignore)
    return IsolatedWorkspace(
        root=copy_root,
        branch="",
        mode="copy",
        cleanup_copy=True,
    )
