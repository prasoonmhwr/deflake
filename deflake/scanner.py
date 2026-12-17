from __future__ import annotations

import json
import re
import secrets
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

from deflake.runner import DeflakeError, _build_image, _docker_executable, _parse_failed_tests

DEFAULT_SCAN_WORKERS = 8
MAX_EXCERPT_CHARS = 500

PYTEST_RUNNER_CODE = (
    "import os, random, sys, pytest; "
    "random.seed(int(os.environ.get('DEFLAKE_SEED', '0'))); "
    "sys.exit(pytest.main(sys.argv[1:]))"
)
STRESS_SCRIPT = (
    'python -c "while True: pass" & stress_pid=$!; '
    '"$@"; status=$?; '
    'kill "$stress_pid" 2>/dev/null; wait "$stress_pid" 2>/dev/null; exit "$status"'
)


def resolve_scan_target(project_root: Path, source_path: Path) -> str | None:
    project_root = project_root.resolve()
    source_path = source_path.resolve()
    try:
        source_path.relative_to(project_root)
    except ValueError:
        return None
    if source_path.is_file():
        start = source_path.parent
    elif source_path.is_dir():
        start = source_path
    else:
        return None
    scope = start
    cursor = start
    while True:
        if cursor != project_root and cursor.name.lower() in ("test", "tests"):
            scope = cursor.parent
            break
        if cursor == project_root or cursor.parent == cursor:
            break
        cursor = cursor.parent
    if scope == project_root:
        return None
    return scope.relative_to(project_root).as_posix()


def _scan_docker_command(
    docker: str,
    image_tag: str,
    project_root: Path,
    *,
    target: str | None,
    seed: int,
    stress: bool,
) -> list[str]:
    pytest_command = [
        "python",
        "-c",
        PYTEST_RUNNER_CODE,
        "-p",
        "no:cacheprovider",
        "--color=no",
        "-q",
    ]
    if target:
        pytest_command.append(target)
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
        "--env",
        f"PYTHONHASHSEED={seed}",
        "--env",
        f"DEFLAKE_SEED={seed}",
        image_tag,
    ]
    if stress:
        command.extend(["sh", "-c", STRESS_SCRIPT, "scan"])
    command.extend(pytest_command)
    return command


def _assertion_excerpt_from_text(text: str) -> str:
    lines = text.splitlines()
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not (
            stripped.startswith("E ")
            or stripped.startswith("E\t")
            or "AssertionError" in stripped
        ):
            continue
        block: list[str] = []
        cursor = index
        while cursor < len(lines) and len(block) < 4:
            candidate = lines[cursor].strip()
            if not candidate:
                break
            if (
                candidate.startswith("E ")
                or candidate.startswith("E\t")
                or "AssertionError" in candidate
            ):
                block.append(candidate)
                cursor += 1
                continue
            break
        if block:
            return " ".join(block)
    for line in lines:
        if "assert " in line or "Error" in line:
            return line.strip()
    return ""


def _extract_test_failure_excerpt(output: str, test_id: str) -> str:
    test_name = test_id.rsplit("::", 1)[-1]
    lines = output.splitlines()
    header_pattern = re.compile(
        rf"^_+\s+.*\b{re.escape(test_name)}\b.*_+$"
    )
    for index, line in enumerate(lines):
        if not header_pattern.match(line.strip()):
            continue
        block: list[str] = []
        for cursor in range(index + 1, len(lines)):
            candidate = lines[cursor]
            if re.match(r"^_{5,}.*_{5,}$", candidate.strip()) or candidate.startswith(
                "=== short test summary info"
            ):
                break
            block.append(candidate)
        excerpt = _assertion_excerpt_from_text("\n".join(block))
        if excerpt:
            return excerpt[:MAX_EXCERPT_CHARS]

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("FAILED ") and test_id in stripped:
            message = stripped.split(" - ", 1)[1] if " - " in stripped else stripped
            return message[:MAX_EXCERPT_CHARS]
        if stripped.startswith("ERROR ") and test_id in stripped:
            return stripped[:MAX_EXCERPT_CHARS]

    fallback = _assertion_excerpt_from_text(output)
    return fallback[:MAX_EXCERPT_CHARS] if fallback else "test failed"


def _write_scan_json(path: Path, summary: dict[str, object]) -> None:
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def scan_suite(
    *,
    project_root: Path,
    source_path: Path,
    path_arg: str,
    runs: int = 30,
    stress: bool = False,
    output_dir: Path | None = None,
    quiet: bool = False,
    max_workers: int = DEFAULT_SCAN_WORKERS,
) -> dict[str, object]:
    if runs < 1:
        raise DeflakeError("runs must be at least 1")
    project_root = project_root.resolve()
    source_path = source_path.resolve()
    if output_dir is None:
        output_dir = Path.cwd() / ".deflake" / "scans"
    output_dir = output_dir.expanduser().resolve()

    docker = _docker_executable()
    image_tag = _build_image(docker, project_root, quiet=quiet)

    scan_id = (
        datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        + "-"
        + uuid.uuid4().hex[:8]
    )
    scan_dir = output_dir / scan_id
    try:
        scan_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise DeflakeError(f"cannot create scan directory {scan_dir}: {exc}") from exc
    scan_file = scan_dir / "scan.json"

    target = resolve_scan_target(project_root, source_path)
    workers = max(1, min(max_workers, runs))
    seed_base = secrets.randbelow(2**31 - 1 - runs) + 1
    seeds = [seed_base + run_number for run_number in range(1, runs + 1)]
    log_width = max(3, len(str(runs)))

    def execute(run_number: int, seed: int) -> tuple[int, int, int, str, float]:
        command = _scan_docker_command(
            docker,
            image_tag,
            project_root,
            target=target,
            seed=seed,
            stress=stress,
        )
        started = time.monotonic()
        completed = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        duration = round(time.monotonic() - started, 4)
        return run_number, seed, completed.returncode, completed.stdout or "", duration

    started_at = time.monotonic()
    run_records: list[dict[str, object]] = []
    excerpt_by_run: dict[int, dict[str, str]] = {}
    test_stats: dict[str, dict[str, object]] = {}
    executor = ThreadPoolExecutor(max_workers=workers)
    futures = {
        executor.submit(execute, run_number, seeds[run_number - 1]): run_number
        for run_number in range(1, runs + 1)
    }
    try:
        for future in as_completed(futures):
            run_number, seed, returncode, output, duration = future.result()
            log_file = scan_dir / f"run-{run_number:0{log_width}d}.log"
            log_file.write_text(output, encoding="utf-8")
            if returncode in (125, 126, 127):
                raise DeflakeError(
                    f"Docker failed on scan run {run_number} (exit {returncode}). "
                    f"See {log_file}:\n{output.strip()}"
                )
            if returncode in (4, 5):
                raise DeflakeError(
                    f"pytest could not run the suite on scan run {run_number} "
                    f"(exit {returncode}). See {log_file}:\n{output.strip()}"
                )
            failed_tests = _parse_failed_tests(output)
            excerpts = {
                test_id: _extract_test_failure_excerpt(output, test_id)
                for test_id in failed_tests
            }
            passed = returncode == 0
            excerpt_by_run[run_number] = excerpts
            run_records.append(
                {
                    "run": run_number,
                    "seed": seed,
                    "passed": passed,
                    "exit_code": returncode,
                    "duration_seconds": duration,
                    "failed_tests": failed_tests,
                    "log_file": str(log_file),
                }
            )
            if not quiet:
                status = "passed" if passed else f"failed ({len(failed_tests)} test(s))"
                print(
                    f"[scan {run_number}/{runs}] seed={seed} {status} ({duration:.2f}s)",
                    file=sys.stderr,
                    flush=True,
                )
    finally:
        executor.shutdown(wait=True)

    run_records.sort(key=lambda item: int(item["run"]))
    for record in run_records:
        run_number = int(record["run"])
        failed_tests = record.get("failed_tests")
        if not isinstance(failed_tests, list):
            continue
        for test_id in failed_tests:
            test_id = str(test_id)
            stats = test_stats.setdefault(
                test_id,
                {
                    "test": test_id,
                    "failures": 0,
                    "runs": runs,
                    "first_failure_excerpt": "",
                    "failed_in_runs": [],
                },
            )
            stats["failures"] = int(stats["failures"]) + 1
            failed_in_runs = stats["failed_in_runs"]
            assert isinstance(failed_in_runs, list)
            failed_in_runs.append(run_number)
            if not stats["first_failure_excerpt"]:
                stats["first_failure_excerpt"] = excerpt_by_run.get(
                    run_number, {}
                ).get(test_id, "test failed")

    ranked: list[dict[str, object]] = []
    for stats in test_stats.values():
        failures = int(stats["failures"])
        status = "consistently broken" if failures == runs else "flaky"
        ranked.append(
            {
                "test": stats["test"],
                "test_id": stats["test"],
                "failures": failures,
                "runs": runs,
                "failure_rate": round(failures / runs, 6),
                "failure_percentage": round((failures / runs) * 100, 2),
                "status": status,
                "flaky": failures < runs,
                "first_failure_excerpt": stats["first_failure_excerpt"],
                "failed_in_runs": sorted(stats["failed_in_runs"]),  # type: ignore[arg-type]
            }
        )
    ranked.sort(
        key=lambda item: (
            -float(item["failure_rate"]),
            -int(item["failures"]),
            str(item["test"]),
        )
    )

    summary: dict[str, object] = {
        "path": path_arg,
        "project_root": str(project_root),
        "target": target or ".",
        "runs": runs,
        "stress": stress,
        "workers": workers,
        "seeds": seeds,
        "wall_seconds": round(time.monotonic() - started_at, 4),
        "output_dir": str(scan_dir),
        "scan_file": str(scan_file),
        "tests": ranked,
        "run_records": run_records,
    }
    _write_scan_json(scan_file, summary)
    if not quiet:
        print(f"Saved scan results to {scan_file}", file=sys.stderr)
    return summary


def render_scan_table(summary: dict[str, object]) -> str:
    tests = summary.get("tests")
    runs = summary.get("runs", 0)
    if not isinstance(tests, list) or not tests:
        return f"No test failures observed across {runs} run(s)."
    rows: list[list[str]] = []
    for test in tests:
        if not isinstance(test, dict):
            continue
        excerpt = " ".join(str(test.get("first_failure_excerpt", "")).split())
        if len(excerpt) > 120:
            excerpt = excerpt[:117].rstrip() + "..."
        excerpt = excerpt.replace("|", "\\|")
        rows.append(
            [
                str(test.get("test", "")),
                f"{test.get('failures', 0)}/{test.get('runs', runs)}",
                str(test.get("status", "flaky")),
                excerpt,
            ]
        )
    headers = ["Test ID", "Failures/Runs", "Status", "First failure excerpt"]
    widths = [
        max(len(headers[column]), *(len(row[column]) for row in rows))
        for column in range(len(headers))
    ]
    lines = [
        " | ".join(headers[column].ljust(widths[column]) for column in range(len(headers))),
        "-+-".join("-" * width for width in widths),
    ]
    for row in rows:
        cells = []
        for column, value in enumerate(row):
            if column == len(row) - 1:
                cells.append(value.ljust(widths[column]))
            else:
                cells.append(value.ljust(widths[column]))
        lines.append(" | ".join(cells))
    return "\n".join(lines)
