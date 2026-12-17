from __future__ import annotations

import hashlib
import json
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

PROJECT_MARKERS = (
    "pyproject.toml",
    "requirements.txt",
    "setup.py",
    "setup.cfg",
    "tox.ini",
    ".git",
)
IGNORED_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    ".venv",
    ".deflake",
    "__pycache__",
    "node_modules",
    "venv",
}
PYTEST_SPEC = "pytest>=8.0"
DEFAULT_MAX_WORKERS = 8


class DeflakeError(RuntimeError):
    """An error that should be shown to the user without a traceback."""


def resolve_project_root(source_path: Path) -> Path:
    source_path = source_path.resolve()
    start = source_path if source_path.is_dir() else source_path.parent

    for candidate in (start, *start.parents):
        if any((candidate / marker).exists() for marker in PROJECT_MARKERS):
            return candidate

    cwd = Path.cwd().resolve()
    try:
        source_path.relative_to(cwd)
    except ValueError:
        return start
    return cwd


def _relative_to_root(candidate: Path, root: Path) -> str | None:
    try:
        return candidate.resolve().relative_to(root.resolve()).as_posix()
    except (OSError, ValueError):
        return None


def _looks_like_path(value: str) -> bool:
    return value.endswith(".py") or "/" in value or "\\" in value


def _resolve_selector_file(
    selector: str,
    source_path: Path,
    project_root: Path,
    cwd: Path,
    *,
    require_file: bool,
) -> str | None:
    selector_path = Path(selector).expanduser()
    candidates: list[Path] = []

    if selector_path.is_absolute():
        candidates.append(selector_path.resolve())
    else:
        candidates.extend(
            [
                (project_root / selector_path).resolve(),
                (source_path.parent / selector_path).resolve(),
                (cwd / selector_path).resolve(),
            ]
        )
        if source_path.is_dir():
            candidates.insert(0, (source_path / selector_path).resolve())
        elif selector_path.name == source_path.name:
            candidates.insert(0, source_path)

    seen: set[Path] = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        if not candidate.exists():
            continue
        if require_file and not candidate.is_file():
            continue
        relative = _relative_to_root(candidate, project_root)
        if relative is not None:
            return relative
    return None


def _find_named_test_in_directory(source_path: Path, test_name: str) -> Path:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", test_name):
        raise DeflakeError(
            f"could not resolve test {test_name!r}; pass a pytest node ID "
            "such as path/to/test_file.py::test_name"
        )

    pattern = re.compile(
        rf"^\s*(?:async\s+)?def\s+{re.escape(test_name)}\s*\("
        rf"|^\s*class\s+{re.escape(test_name)}\b",
        re.MULTILINE,
    )
    matches: list[Path] = []
    for file_path in sorted(source_path.rglob("*.py")):
        relative_parts = file_path.relative_to(source_path).parts
        if any(part in IGNORED_DIRS or part.startswith(".") for part in relative_parts):
            continue
        try:
            contents = file_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if pattern.search(contents):
            matches.append(file_path)

    if not matches:
        raise DeflakeError(
            f"could not find test {test_name!r} under {source_path}; "
            "pass a pytest node ID such as path/to/test_file.py::test_name"
        )
    if len(matches) > 1:
        choices = ", ".join(str(path) for path in matches)
        raise DeflakeError(
            f"test {test_name!r} is ambiguous; it was found in: {choices}. "
            "Pass a pytest node ID instead."
        )
    return matches[0].resolve()


def resolve_target(source_path: Path, test: str, project_root: Path) -> str:
    source_path = source_path.resolve()
    project_root = project_root.resolve()
    cwd = Path.cwd().resolve()
    test = test.strip()
    if not test:
        raise DeflakeError("test selector must not be empty")

    source_relative = _relative_to_root(source_path, project_root)
    if source_relative is None:
        raise DeflakeError(
            f"path {source_path} is not inside the Docker mount root {project_root}"
        )

    if source_path.is_file():
        if "::" in test:
            file_part, node_part = test.split("::", 1)
            if not file_part:
                return f"{source_relative}::{node_part}"
            resolved = _resolve_selector_file(
                file_part, source_path, project_root, cwd, require_file=True
            )
            if resolved is None:
                raise DeflakeError(
                    f"could not resolve test file {file_part!r} from path {source_path}"
                )
            return f"{resolved}::{node_part}"
        if _looks_like_path(test):
            resolved = _resolve_selector_file(
                test, source_path, project_root, cwd, require_file=True
            )
            if resolved is None:
                raise DeflakeError(
                    f"could not resolve test file {test!r} from path {source_path}"
                )
            return resolved
        return f"{source_relative}::{test}"

    if "::" in test:
        file_part, node_part = test.split("::", 1)
        if not file_part:
            raise DeflakeError(
                f"test selector {test!r} is missing a file path before '::'"
            )
        resolved = _resolve_selector_file(
            file_part, source_path, project_root, cwd, require_file=True
        )
        if resolved is None:
            raise DeflakeError(
                f"could not resolve test file {file_part!r} from path {source_path}"
            )
        return f"{resolved}::{node_part}"

    if _looks_like_path(test):
        resolved = _resolve_selector_file(
            test, source_path, project_root, cwd, require_file=False
        )
        if resolved is None:
            raise DeflakeError(
                f"could not resolve test path {test!r} from path {source_path}"
            )
        return resolved

    matched_file = _find_named_test_in_directory(source_path, test)
    relative = _relative_to_root(matched_file, project_root)
    if relative is None:
        raise DeflakeError(f"test {test!r} resolved outside {project_root}")
    return f"{relative}::{test}"


def _docker_executable() -> str:
    docker = shutil.which("docker")
    if docker is None:
        raise DeflakeError(
            "Docker CLI was not found on PATH; install Docker and start the daemon"
        )
    probe = subprocess.run(
        [docker, "info"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if probe.returncode != 0:
        detail = (probe.stderr or probe.stdout).strip()
        raise DeflakeError(
            "Docker daemon is not available" + (f": {detail}" if detail else "")
        )
    return docker


def _container_requirements(contents: bytes) -> bytes:
    """Remove editable installs of the mounted project from requirements."""
    try:
        text = contents.decode("utf-8")
    except UnicodeDecodeError:
        return contents

    kept: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        target = ""
        if line.startswith(("-e ", "--editable ")):
            target = line.split(None, 1)[1].strip()
        elif line.startswith("--editable="):
            target = line.split("=", 1)[1].strip()
        target_path = target.split("[", 1)[0].strip()
        if target_path in (".", "./", "file:.", "file:./") or target_path.startswith("./"):
            continue
        kept.append(raw_line)

    if not kept:
        return b""
    return ("\n".join(kept) + "\n").encode("utf-8")


def _build_context_ignore(_directory: str, names: list[str]) -> set[str]:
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


def _default_project_setup(project_root: Path) -> tuple[str | None, list[str]]:
    dependency_files: list[str] = []
    if (project_root / "pyproject.toml").is_file():
        dependency_files.append("pyproject.toml")
    if (project_root / "setup.py").is_file():
        dependency_files.append("setup.py")
    requirement_files = sorted(project_root.glob("requirements*.txt"))
    dependency_files.extend(path.name for path in requirement_files)
    if not dependency_files:
        return None, []

    commands: list[str] = []
    if "pyproject.toml" in dependency_files or "setup.py" in dependency_files:
        commands.append(
            "python -m pip install --no-cache-dir -e ."
        )
    for requirement_file in requirement_files:
        commands.append(
            "python -m pip install --no-cache-dir -r "
            + shlex.quote(requirement_file.name)
        )
    return " && ".join(commands), dependency_files


def _dependency_metadata_bytes(project_root: Path) -> bytes:
    chunks: list[bytes] = []
    patterns = ("pyproject.toml", "setup.py", "setup.cfg", "requirements*.txt")
    seen: set[Path] = set()
    for pattern in patterns:
        for path in sorted(project_root.glob(pattern)):
            if path in seen or not path.is_file():
                continue
            seen.add(path)
            try:
                chunks.append(path.name.encode("utf-8") + b"\0" + path.read_bytes())
            except OSError:
                continue
    return b"\0".join(chunks)


def _build_image(
    docker: str,
    project_root: Path,
    *,
    quiet: bool,
    setup_command: str | None = None,
) -> str:
    project_root = project_root.resolve()
    base_image = f"python:{sys.version_info.major}.{sys.version_info.minor}-slim"

    dependency_files: list[str] = []
    selected_setup = (setup_command or "").strip() or None
    if selected_setup is None:
        selected_setup, dependency_files = _default_project_setup(project_root)
        if dependency_files:
            print(
                "Notice: detected "
                + ", ".join(dependency_files)
                + "; installing project dependencies into the Docker image by "
                "default (use --setup to customize).",
                file=sys.stderr,
                flush=True,
            )
    if selected_setup is None:
        dependency_files = []

    dockerfile_lines = [
        f"FROM {base_image}",
        "RUN apt-get update && apt-get install -y --no-install-recommends git "
        "&& rm -rf /var/lib/apt/lists/*",
        "ENV PYTHONDONTWRITEBYTECODE=1",
        "ENV PIP_DISABLE_PIP_VERSION_CHECK=1",
        "WORKDIR /workspace",
    ]
    if selected_setup:
        dockerfile_lines.extend(
            [
                "COPY . /workspace",
                f"RUN {selected_setup}",
            ]
        )
    dockerfile_lines.append(
        f'RUN python -m pip install --no-cache-dir "{PYTEST_SPEC}"'
    )
    dockerfile = "\n".join(dockerfile_lines) + "\n"

    hash_material = (
        dockerfile.encode("utf-8")
        + b"\0"
        + (selected_setup or "").encode("utf-8")
        + b"\0"
        + _dependency_metadata_bytes(project_root)
    )
    digest = hashlib.sha256(hash_material).hexdigest()[:16]
    image_tag = f"deflake-pytest:{digest}"

    inspect = subprocess.run(
        [docker, "image", "inspect", image_tag],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if inspect.returncode == 0:
        return image_tag

    if not quiet:
        print(f"Building Docker image {image_tag} ...", file=sys.stderr, flush=True)

    with tempfile.TemporaryDirectory(prefix="deflake-build-") as context:
        context_path = Path(context)
        if selected_setup:
            shutil.copytree(
                project_root,
                context_path,
                dirs_exist_ok=True,
                ignore=_build_context_ignore,
            )
        (context_path / "Dockerfile").write_text(dockerfile, encoding="utf-8")

        build = subprocess.run(
            [docker, "build", "--tag", image_tag, str(context_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    if build.returncode != 0:
        detail = build.stdout.strip()
        if len(detail) > 4000:
            detail = detail[-4000:]
        raise DeflakeError(f"failed to build Docker image {image_tag}:\n{detail}")
    return image_tag


def _docker_run_command(
    docker: str,
    image_tag: str,
    project_root: Path,
    target: str | None,
) -> list[str]:
    command = [
        docker,
        "run",
        "--rm",
        "--mount",
        f"type=bind,source={project_root},target=/workspace,readonly",
        "--workdir",
        "/workspace",
        "--env",
        "PYTHONDONTWRITEBYTECODE=1",
        "--env",
        "PYTHONUNBUFFERED=1",
        image_tag,
        "python",
        "-m",
        "pytest",
        "-p",
        "no:cacheprovider",
        "--color=no",
        "-q",
    ]
    if target:
        command.append(target)
    return command


def _write_summary(path: Path, summary: dict[str, object]) -> None:
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def collect_runs(
    *,
    project_root: Path,
    target: str,
    path: str,
    test: str,
    runs: int,
    output_dir: Path,
    quiet: bool = False,
    progress: Callable[[dict[str, object]], None] | None = None,
    max_workers: int = DEFAULT_MAX_WORKERS,
    stop_on_failure: bool = False,
    setup_command: str | None = None,
) -> dict[str, object]:
    if runs < 1:
        raise DeflakeError("runs must be at least 1")

    project_root = project_root.resolve()
    docker = _docker_executable()
    image_tag = _build_image(
        docker, project_root, quiet=quiet, setup_command=setup_command
    )

    run_id = (
        datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        + "-"
        + uuid.uuid4().hex[:8]
    )
    artifact_dir = output_dir / run_id
    try:
        artifact_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise DeflakeError(f"cannot create output directory {artifact_dir}: {exc}") from exc
    summary_path = artifact_dir / "summary.json"

    workers = max(1, min(max_workers, runs))
    results: list[dict[str, object]] = []
    passed = 0
    failed = 0
    summary: dict[str, object] = {
        "path": path,
        "test": test,
        "target": target,
        "project_root": str(project_root),
        "runs": runs,
        "passed": 0,
        "failed": 0,
        "failure_rate": 0.0,
        "failure_percentage": 0.0,
        "workers": workers,
        "completed_runs": 0,
        "stopped_early": False,
        "wall_seconds": 0.0,
        "sum_run_seconds": 0.0,
        "speedup": 1.0,
        "image": image_tag,
        "output_dir": str(artifact_dir),
        "summary_file": str(summary_path),
        "results": results,
    }

    log_width = max(3, len(str(runs)))
    command = _docker_run_command(docker, image_tag, project_root, target)
    results_by_run: dict[int, dict[str, object]] = {}
    total_run_seconds = 0.0
    next_progress_run = 1
    stop_requested = False
    stopped_early = False
    next_submit = 1

    def execute_run(run_number: int) -> tuple[int, int, str, float]:
        started = time.monotonic()
        completed = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        duration_seconds = round(time.monotonic() - started, 4)
        return run_number, completed.returncode, completed.stdout or "", duration_seconds

    run_started = time.monotonic()
    executor = ThreadPoolExecutor(max_workers=workers)
    futures: dict[object, int] = {}

    def fill_workers() -> None:
        nonlocal next_submit
        while (
            next_submit <= runs
            and len(futures) < workers
            and not stop_requested
        ):
            future = executor.submit(execute_run, next_submit)
            futures[future] = next_submit
            next_submit += 1

    try:
        fill_workers()
        while futures:
            done, _ = wait(list(futures), return_when=FIRST_COMPLETED)
            for future in sorted(done, key=lambda item: futures[item]):
                run_number = futures.pop(future)
                try:
                    run_number, returncode, log_output, duration_seconds = future.result()
                except Exception as exc:
                    stop_requested = True
                    for pending in futures:
                        pending.cancel()
                    raise DeflakeError(f"run {run_number} failed: {exc}") from exc

                log_file = artifact_dir / f"run-{run_number:0{log_width}d}.log"
                log_file.write_text(log_output, encoding="utf-8")

                if returncode in (125, 126, 127):
                    stop_requested = True
                    for pending in futures:
                        pending.cancel()
                    raise DeflakeError(
                        f"Docker failed on run {run_number} (exit {returncode}). "
                        f"See {log_file}:\n{log_output.strip()}"
                    )
                if returncode in (4, 5):
                    stop_requested = True
                    for pending in futures:
                        pending.cancel()
                    raise DeflakeError(
                        f"pytest could not run {target!r} on run {run_number} "
                        f"(exit {returncode}). See {log_file}:\n{log_output.strip()}"
                    )

                is_passed = returncode == 0
                if is_passed:
                    passed += 1
                else:
                    failed += 1
                total_run_seconds += duration_seconds

                record: dict[str, object] = {
                    "run": run_number,
                    "status": "passed" if is_passed else "failed",
                    "passed": is_passed,
                    "exit_code": returncode,
                    "duration_seconds": duration_seconds,
                    "log_file": str(log_file),
                }
                results_by_run[run_number] = record
                if stop_on_failure and not is_passed and not stopped_early:
                    stopped_early = True
                    stop_requested = True
                    for pending in futures:
                        pending.cancel()

                completed_count = len(results_by_run)
                denominator = (
                    completed_count if stopped_early and completed_count else runs
                )
                summary["results"] = [
                    results_by_run[key] for key in sorted(results_by_run)
                ]
                summary["passed"] = passed
                summary["failed"] = failed
                summary["failure_rate"] = (
                    round(failed / denominator, 6) if denominator else 0.0
                )
                summary["failure_percentage"] = (
                    round((failed / denominator) * 100, 2) if denominator else 0.0
                )
                summary["completed_runs"] = completed_count
                summary["stopped_early"] = stopped_early
                _write_summary(summary_path, summary)

                while next_progress_run in results_by_run:
                    if progress is not None:
                        progress(results_by_run[next_progress_run])
                    next_progress_run += 1
                if stop_requested:
                    break
            if stop_requested:
                break
            fill_workers()
    finally:
        executor.shutdown(wait=True, cancel_futures=True)

    for key in sorted(results_by_run):
        if key >= next_progress_run:
            if progress is not None:
                progress(results_by_run[key])
            next_progress_run = key + 1

    completed_count = len(results_by_run)
    summary["completed_runs"] = completed_count
    summary["stopped_early"] = stopped_early
    if stopped_early and completed_count:
        summary["failure_rate"] = round(failed / completed_count, 6)
        summary["failure_percentage"] = round((failed / completed_count) * 100, 2)
    wall_seconds = round(time.monotonic() - run_started, 4)
    summary["wall_seconds"] = wall_seconds
    summary["sum_run_seconds"] = round(total_run_seconds, 4)
    speedup = (
        round(total_run_seconds / wall_seconds, 2) if wall_seconds > 0 else 1.0
    )
    summary["speedup"] = speedup
    _write_summary(summary_path, summary)
    if not quiet:
        print(
            f"Completed {runs} run(s) in {wall_seconds:.2f}s with {workers} "
            f"parallel container(s) (sum of run times {total_run_seconds:.2f}s, "
            f"speedup {speedup:.2f}x)",
            file=sys.stderr,
            flush=True,
        )
    return summary


def _parse_failed_tests(output: str) -> list[str]:
    failed: list[str] = []
    seen: set[str] = set()
    for line in output.splitlines():
        match = re.match(r"^(?:FAILED|ERROR)\s+(\S+)", line)
        if match is None:
            match = re.search(r"^(\S+::\S+)\s+(?:FAILED|ERROR)\b", line)
        if match is None:
            continue
        name = match.group(1).rstrip(":")
        if name not in seen:
            seen.add(name)
            failed.append(name)
    return failed


def run_full_suite(
    *,
    project_root: Path,
    output_dir: Path,
    target: str | None = None,
    label: str = "full suite",
    quiet: bool = False,
    setup_command: str | None = None,
) -> dict[str, object]:
    project_root = project_root.resolve()
    docker = _docker_executable()
    image_tag = _build_image(
        docker, project_root, quiet=quiet, setup_command=setup_command
    )

    suite_id = (
        datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        + "-"
        + uuid.uuid4().hex[:8]
    )
    artifact_dir = output_dir / suite_id
    try:
        artifact_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise DeflakeError(f"cannot create output directory {artifact_dir}: {exc}") from exc

    log_file = artifact_dir / "full-suite.log"
    command = _docker_run_command(docker, image_tag, project_root, target)
    started = time.monotonic()
    completed = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    duration_seconds = round(time.monotonic() - started, 4)
    output = completed.stdout or ""
    log_file.write_text(output, encoding="utf-8")

    if completed.returncode in (125, 126, 127):
        raise DeflakeError(
            f"Docker failed on full test suite (exit {completed.returncode}). "
            f"See {log_file}:\n{output.strip()}"
        )

    failed_tests = _parse_failed_tests(output)
    passed = completed.returncode == 0
    scope = target or "."
    result: dict[str, object] = {
        "passed": passed,
        "exit_code": completed.returncode,
        "failed_tests": failed_tests,
        "log_file": str(log_file),
        "output_dir": str(artifact_dir),
        "duration_seconds": duration_seconds,
        "scope": scope,
        "label": label,
    }
    result_file = artifact_dir / "full-suite.json"
    result_file.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    result["result_file"] = str(result_file)

    if not quiet:
        failed_summary = ", ".join(failed_tests) if failed_tests else f"exit {completed.returncode}"
        status = "passed" if passed else f"failed ({failed_summary})"
        print(
            f"[{label}] full suite ({scope}) {status} in {duration_seconds:.2f}s",
            file=sys.stderr,
            flush=True,
        )
    return result
