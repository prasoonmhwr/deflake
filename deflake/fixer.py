from __future__ import annotations

import ast
import difflib
import hashlib
import json
import re
import shutil
import sys
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from deflake.isolation import create_isolated_workspace, create_original_code_workspace
from deflake.llm import LLMConfig, LLMError, generate_patch, parse_patch_result
from deflake.patch import (
    PatchError,
    apply_edits,
    patch_adds_masking,
    patch_modifies_assertion,
    patch_paths,
    patch_work_removal,
)
from deflake.report import write_fix_report
from deflake.runner import (
    IGNORED_DIRS,
    DeflakeError,
    collect_runs,
    run_full_suite,
)

MAX_LOG_FILES = 5
MAX_LOG_CHARS = 12_000
MAX_SOURCE_FILES = 30
MAX_SOURCE_FILE_CHARS = 30_000
MAX_SOURCE_CHARS = 120_000
MAX_PREVIOUS_PATCH_CHARS = 8_000
APP_FIX = "app fix"
TEST_CHANGE = "test change"
APP_AND_TEST_CHANGE = "app fix + test change"
WORK_REMOVAL_FEEDBACK = (
    "Do not remove or shorten simulated work. Restructure locking or concurrency "
    "so the requirement holds while the work still happens."
)


def _is_test_change_type(fix_type: str | None) -> bool:
    return isinstance(fix_type, str) and fix_type.strip().lower() in (
        TEST_CHANGE,
        APP_AND_TEST_CHANGE,
    )

SYSTEM_PROMPT = """\
You are an expert software engineer diagnosing and fixing flaky tests.
Return ONLY a JSON object with exactly these keys:
  "diagnosis": a concise explanation of the root cause only,
  "fix_type": either "app fix" or "test change",
  "scenario_before": the scenario the test covered before the fix,
  "scenario_after": the scenario the test covers after the fix,
  "intended_changes": a list of observable behavior changes that are the intended fix itself,
  "side_effects": a list of observable behavior changes for other callers or tests (empty if none),
  "confidence": a one-line confidence note about the fix,
  "edits": a list of search/replace edit objects.
Each edit object must have exactly these keys:
  "file": a path relative to the project root,
  "search": an exact, unique snippet copied from the current file,
  "replace": the replacement text.
Apply by exact match, falling back to whitespace-normalized matching; snippets
must be found and uniquely identify the text to change. Do not return a unified
diff. Keep diff hunks, file diffs, and patch-application mechanics out of the
"diagnosis" field; put all changes in "edits". You may modify existing files,
but do not rename or delete files and never modify files outside the project
root. If the flaky behavior is caused by the test itself (for example a timing
assumption or test-side race), fix the test and set "fix_type" to "test change".
Otherwise fix the application code and set "fix_type" to "app fix". Do not skip,
xfail, delete, or otherwise hide the test without fixing the root cause. Return
an empty edits list only if no code change is needed.

Guardrails:
- Prefer fixing the application code. Only change a test when the test itself is wrong, and explain why.
- You must not weaken assertions, shrink inputs or randomness to fit a threshold, add retries or sleeps to hide failures, or skip or delete tests.
- Preserve observable behavior. Do not remove work, discard results, or change return values to meet a threshold. Update docstrings and comments that your fix makes false.
- Before choosing test change, state the requirement the test checks and whether the application violates it. If the application violates a legitimate requirement, you must change the application. Stubbing, mocking, seeding or monkeypatching away the code path that fails is not a fix.
- When your fix changes a class or function docstring that describes the bug, you must update that docstring to accurately describe the fixed behavior.
"""


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [truncated {len(text) - limit} characters] ...\n"


def normalize_fix_type(value: str | None) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    normalized = re.sub(r"[_\-\s]+", " ", value.strip().lower())
    if normalized in {
        "test change",
        "test changes",
        "test fix",
        "test edits",
        "test edit",
        "test only",
        "test only change",
    }:
        return TEST_CHANGE
    if normalized in {
        "app fix test change",
        "app fix + test change",
        "app and test change",
        "both",
        "mixed",
    }:
        return APP_AND_TEST_CHANGE
    if normalized in {
        "app fix",
        "application fix",
        "code fix",
        "source fix",
        "app",
        "fix",
    }:
        return APP_FIX
    if "test" in normalized:
        return TEST_CHANGE
    if "app" in normalized or "source" in normalized or "code" in normalized:
        return APP_FIX
    return value.strip()


def assess_patch_masking(
    edits: object,
    fix_type: str | None,
) -> dict[str, object]:
    if not _is_test_change_type(fix_type):
        return {"masks_failure_path": False, "mask_terms": []}
    mask_terms = patch_adds_masking(edits)
    return {
        "masks_failure_path": bool(mask_terms),
        "mask_terms": mask_terms,
    }


def assess_patch_work(edits: object, fix_type: str | None) -> dict[str, object]:
    if not isinstance(fix_type, str) or fix_type.strip().lower() not in (
        APP_FIX,
        APP_AND_TEST_CHANGE,
    ):
        return {
            "removes_work": False,
            "removed_work_lines": 0,
            "added_work_lines": 0,
            "net_deleted_work_lines": 0,
            "work_terms": [],
        }
    return patch_work_removal(edits)


def is_test_file(relative_path: str) -> bool:
    path = Path(relative_path)
    parts = [part.lower() for part in path.parts]
    name = parts[-1] if parts else ""
    directories = set(parts[:-1])
    if directories & {"test", "tests", "testing", "__tests__"}:
        return True
    return (
        name.startswith("test_")
        or name.endswith("_test.py")
        or name == "conftest.py"
    )


def extract_assertion_excerpt(logs: list[tuple[str, str]]) -> str | None:
    for _, content in logs:
        lines = content.splitlines()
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
            while cursor < len(lines) and len(block) < 5:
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
                return _truncate("\n".join(block), 800)
        for line in lines:
            if "assert " in line:
                return _truncate(line.strip(), 800)
    return None


def _match_inside_root(candidate: Path, project_root: Path) -> Path | None:
    try:
        resolved = candidate.resolve()
        resolved.relative_to(project_root.resolve())
    except (OSError, ValueError):
        return None
    return resolved


def _is_ignored(project_root: Path, path: Path) -> bool:
    try:
        relative = path.resolve().relative_to(project_root.resolve())
    except ValueError:
        return True
    return any(part in IGNORED_DIRS or part.startswith(".") for part in relative.parts)


def _module_files(base_dir: Path, module_name: str) -> list[Path]:
    if not module_name:
        return []
    target = base_dir.joinpath(*module_name.split("."))
    return [target.with_suffix(".py"), target / "__init__.py"]


def _imported_project_files(
    file_path: Path,
    project_root: Path,
    contents: str,
) -> list[Path]:
    try:
        tree = ast.parse(contents)
    except SyntaxError:
        return []

    found: list[Path] = []

    def add_candidates(candidates: list[Path]) -> None:
        for candidate in candidates:
            if candidate.is_file() and not _is_ignored(project_root, candidate):
                found.append(candidate.resolve())

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            bases = [project_root]
            if (project_root / "src").is_dir():
                bases.append(project_root / "src")
            for alias in node.names:
                for import_base in bases:
                    add_candidates(_module_files(import_base, alias.name))
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base_dir = file_path.parent
                for _ in range(node.level - 1):
                    base_dir = base_dir.parent
            else:
                base_dir = project_root

            if node.module:
                bases = [base_dir]
                if node.level == 0 and (project_root / "src").is_dir():
                    bases.append(project_root / "src")
                for import_base in bases:
                    add_candidates(_module_files(import_base, node.module))
                    for alias in node.names:
                        if alias.name != "*":
                            add_candidates(
                                _module_files(
                                    import_base, f"{node.module}.{alias.name}"
                                )
                            )
            else:
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    add_candidates(
                        [
                            base_dir / f"{alias.name}.py",
                            base_dir / alias.name / "__init__.py",
                        ]
                    )
    return found


def _target_source_files(project_root: Path, target: str) -> list[Path]:
    target_part = target.split("::", 1)[0]
    target_path = (project_root / target_part).resolve()
    if target_path.is_file():
        return [target_path]
    if target_path.is_dir():
        return [
            path.resolve()
            for path in sorted(target_path.rglob("*.py"))
            if not _is_ignored(project_root, path)
        ]
    return []


def _log_source_files(project_root: Path, logs: list[tuple[str, str]]) -> list[Path]:
    found: list[Path] = []
    pattern = re.compile(
        r"(?:/workspace/)?([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\.py)"
    )
    for _, content in logs:
        for match in pattern.finditer(content):
            relative = match.group(1).replace("\\", "/")
            candidate = (project_root / relative).resolve()
            if candidate.is_file() and not _is_ignored(project_root, candidate):
                found.append(candidate)
    return found


def collect_source_files(
    project_root: Path,
    target: str,
    logs: list[tuple[str, str]],
    extra_files: list[str] | None = None,
) -> dict[str, str]:
    project_root = project_root.resolve()
    queued: list[Path] = []
    queued.extend(_target_source_files(project_root, target))
    queued.extend(_log_source_files(project_root, logs))
    for relative in extra_files or []:
        if isinstance(relative, str) and relative.strip():
            queued.append(project_root / relative)

    seen: set[Path] = set()
    ordered: list[Path] = []
    queue: deque[Path] = deque()

    def enqueue(path: Path) -> None:
        resolved = _match_inside_root(path, project_root)
        if resolved is None or resolved in seen:
            return
        if not resolved.is_file() or _is_ignored(project_root, resolved):
            return
        seen.add(resolved)
        ordered.append(resolved)
        queue.append(resolved)

    for path in queued:
        enqueue(path)
        if len(ordered) >= MAX_SOURCE_FILES:
            break

    while queue and len(ordered) < MAX_SOURCE_FILES:
        file_path = queue.popleft()
        try:
            contents = file_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for imported in _imported_project_files(file_path, project_root, contents):
            enqueue(imported)
            if len(ordered) >= MAX_SOURCE_FILES:
                break

    if not ordered:
        raise DeflakeError(
            f"could not find source files for {target!r} under {project_root}"
        )

    sources: dict[str, str] = {}
    total_chars = 0
    for file_path in ordered:
        relative = file_path.relative_to(project_root).as_posix()
        try:
            contents = file_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        contents = _truncate(contents, MAX_SOURCE_FILE_CHARS)
        remaining = MAX_SOURCE_CHARS - total_chars
        if remaining <= 0:
            break
        if len(contents) > remaining:
            contents = _truncate(contents, remaining)
        sources[relative] = contents
        total_chars += len(contents)
    return sources


def _add_log(
    path: Path,
    logs: list[tuple[str, str]],
    seen_digests: set[str],
) -> None:
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    content = _truncate(content, MAX_LOG_CHARS)
    digest = hashlib.sha256(content.strip().encode("utf-8")).hexdigest()
    if digest in seen_digests:
        return
    seen_digests.add(digest)
    logs.append((str(path), content))


def load_failing_logs_from_summary(summary: dict[str, object]) -> list[tuple[str, str]]:
    logs: list[tuple[str, str]] = []
    seen: set[str] = set()
    results = summary.get("results")
    if not isinstance(results, list):
        return logs
    for result in results:
        if not isinstance(result, dict) or result.get("passed"):
            continue
        log_file = result.get("log_file")
        if not isinstance(log_file, str):
            continue
        path = Path(log_file)
        if path.is_file():
            _add_log(path, logs, seen)
        if len(logs) >= MAX_LOG_FILES:
            break
    return logs


def load_initial_stats_from_logs_path(logs_path: Path) -> dict[str, object]:
    if not logs_path.is_dir():
        return {}
    summary_file = logs_path / "summary.json"
    if not summary_file.is_file():
        return {}
    try:
        data = json.loads(summary_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        return {}
    stats: dict[str, object] = {}
    for key in ("runs", "passed", "failed", "failure_rate", "failure_percentage"):
        if key in data:
            stats[key] = data[key]
    return stats


def load_logs_from_path(logs_path: Path) -> list[tuple[str, str]]:
    logs: list[tuple[str, str]] = []
    seen: set[str] = set()

    if logs_path.is_file():
        _add_log(logs_path, logs, seen)
        return logs

    if not logs_path.is_dir():
        raise DeflakeError(f"logs path does not exist: {logs_path}")

    summary_file = logs_path / "summary.json"
    if summary_file.is_file():
        try:
            summary = json.loads(summary_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise DeflakeError(f"could not read {summary_file}: {exc}") from exc
        logs = load_failing_logs_from_summary(summary)
        if logs:
            return logs

    candidates = sorted(logs_path.rglob("*.log"))
    if not candidates:
        raise DeflakeError(f"no failing logs found in {logs_path}")
    for path in candidates:
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if "FAILED" in content or "failed" in content or "AssertionError" in content:
            _add_log(path, logs, seen)
        if len(logs) >= MAX_LOG_FILES:
            break
    if not logs:
        for path in candidates:
            _add_log(path, logs, seen)
            if len(logs) >= MAX_LOG_FILES:
                break
    if not logs:
        raise DeflakeError(f"no readable failing logs found in {logs_path}")
    return logs


def build_user_prompt(
    *,
    path_arg: str,
    test_arg: str,
    target: str,
    attempt_number: int,
    max_attempts: int,
    logs: list[tuple[str, str]],
    sources: dict[str, str],
    previous_attempts: list[dict[str, object]],
) -> str:
    lines = [
        f"Diagnose and fix the flaky test target `{target}`.",
        f"CLI path argument: {path_arg}",
        f"CLI test argument: {test_arg}",
        f"This is repair attempt {attempt_number} of {max_attempts}.",
        "",
        "Return a JSON object with `diagnosis` and `edits` keys. `edits` must be a",
        "list of {file, search, replace} objects where `search` is an exact snippet",
        "from the current file. Do not return a unified diff and do not rename or",
        "delete files.",
    ]

    if previous_attempts:
        lines.extend(["", "# Previous attempts"])
        for attempt in previous_attempts:
            lines.append(f"## Attempt {attempt.get('attempt')}")
            diagnosis = attempt.get("diagnosis")
            if diagnosis:
                lines.append(f"Diagnosis: {diagnosis}")
            error = attempt.get("error")
            if error:
                lines.append(f"Edit/application error: {error}")
            if attempt.get("removes_work_rejected"):
                lines.append(f"removes_work feedback: {WORK_REMOVAL_FEEDBACK}")
            if attempt.get("masks_failure_path"):
                mask_terms = attempt.get("mask_terms")
                terms_text = (
                    ", ".join(str(item) for item in mask_terms)
                    if isinstance(mask_terms, list) and mask_terms
                    else "monkeypatch/mock/patch/seed/freeze"
                )
                lines.append(
                    "masks_failure_path: true — the test-change edit added "
                    f"{terms_text} to mask the failing code path. Retry without "
                    "stubbing, mocking, seeding, freezing, or monkeypatching away "
                    "the code path that fails."
                )
            edits = attempt.get("edits")
            if isinstance(edits, list) and edits:
                lines.append("Edits proposed:")
                for index, edit in enumerate(edits, start=1):
                    if not isinstance(edit, dict):
                        continue
                    lines.append(f"### Edit {index}: {edit.get('file')}")
                    lines.append("Search:")
                    lines.append("```text")
                    lines.append(
                        _truncate(str(edit.get("search", "")), MAX_PREVIOUS_PATCH_CHARS).rstrip()
                    )
                    lines.append("```")
                    lines.append("Replace:")
                    lines.append("```text")
                    lines.append(
                        _truncate(str(edit.get("replace", "")), MAX_PREVIOUS_PATCH_CHARS).rstrip()
                    )
                    lines.append("```")
            verification = attempt.get("verification")
            if isinstance(verification, dict):
                lines.append(
                    "Verification: "
                    f"{verification.get('passed')}/{verification.get('runs')} passed, "
                    f"{verification.get('failed')} failed "
                    f"(failure rate {verification.get('failure_rate')})."
                )
            full_suite = attempt.get("full_suite")
            if isinstance(full_suite, dict):
                suite_status = "passed" if full_suite.get("passed") else "failed"
                lines.append(f"Full test suite: {suite_status}.")
                regressions = full_suite.get("regressions")
                if isinstance(regressions, list) and regressions:
                    lines.append(
                        "Regressions: " + ", ".join(str(item) for item in regressions)
                    )
        lines.append(
            "The previous attempts did not result in an accepted fix. "
            "Use the feedback and current source to propose a better patch."
        )

    lines.extend(["", f"# Failing logs ({len(logs)})"])
    for index, (log_path, content) in enumerate(logs, start=1):
        lines.append(f"## Log {index}: {log_path}")
        lines.append("```text")
        lines.append(content.rstrip())
        lines.append("```")

    lines.extend(["", f"# Source files ({len(sources)})"])
    for relative_path, content in sources.items():
        lines.append(f"## {relative_path}")
        lines.append("```python")
        lines.append(content.rstrip())
        lines.append("```")

    return "\n".join(lines) + "\n"


def _write_json(path: Path, payload: dict[str, object]) -> None:
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _logs_from_file(path_value: object) -> list[tuple[str, str]]:
    if not isinstance(path_value, str) or not path_value:
        return []
    path = Path(path_value)
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return [(str(path), _truncate(content, MAX_LOG_CHARS))]


def resolve_full_suite_scope(project_root: Path, target: str) -> tuple[str | None, str]:
    project_root = project_root.resolve()
    target_part = target.split("::", 1)[0]
    target_path = (project_root / target_part).resolve()
    try:
        target_path.relative_to(project_root)
    except ValueError:
        target_path = project_root

    if target_path.is_file():
        start = target_path.parent
    elif target_path.is_dir():
        start = target_path
    else:
        start = project_root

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
        return None, "."
    relative = scope.relative_to(project_root).as_posix()
    return relative, relative.rstrip("/") + "/"


def _setup_kwargs(setup_command: str | None) -> dict[str, object]:
    return {"setup_command": setup_command} if setup_command is not None else {}


def classify_failed_tests(
    project_root: Path,
    failed_tests: list[object],
    *,
    output_dir: Path,
    label: str,
    repeats: int = 5,
    quiet: bool = False,
    setup_command: str | None = None,
) -> dict[str, dict[str, object]]:
    classifications: dict[str, dict[str, object]] = {}
    for index, raw_target in enumerate(failed_tests, start=1):
        test_target = str(raw_target)
        slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", test_target).strip("-")[:80]
        result = collect_runs(
            project_root=project_root,
            target=test_target,
            path=test_target,
            test=test_target,
            runs=repeats,
            output_dir=output_dir / f"{index:02d}-{slug or 'test'}",
            quiet=quiet,
            **_setup_kwargs(setup_command),
        )
        passed_count = int(result.get("passed", 0))
        failed_count = int(result.get("failed", 0))
        if failed_count == 0:
            classification = "pass"
        elif passed_count == 0:
            classification = "consistent-fail"
        else:
            classification = "flaky"
        classifications[test_target] = {
            "classification": classification,
            "runs": repeats,
            "passed": passed_count,
            "failed": failed_count,
            "summary_file": result.get("summary_file"),
            "output_dir": result.get("output_dir"),
        }
        if not quiet:
            print(
                f"[{label}] classify {test_target}: {classification} "
                f"({passed_count}/{repeats} passed)",
                file=sys.stderr,
                flush=True,
            )
    return classifications


def _baseline_reliable(
    test_name: str,
    baseline: dict[str, object] | None,
) -> bool:
    if not isinstance(baseline, dict):
        return True
    baseline_failed = {
        str(item) for item in baseline.get("failed_tests", [])  # type: ignore[union-attr]
    }
    if test_name not in baseline_failed:
        return True
    classifications = baseline.get("classifications")
    if not isinstance(classifications, dict):
        return False
    info = classifications.get(test_name)
    return isinstance(info, dict) and info.get("classification") == "pass"


def _full_suite_with_regressions(
    *,
    work_root: Path,
    baseline_project_root: Path,
    attempt_dir: Path,
    suite_target: str | None,
    baseline: dict[str, object] | None,
    quiet: bool,
    setup_command: str | None = None,
) -> dict[str, object]:
    full_suite = run_full_suite(
        project_root=work_root,
        output_dir=attempt_dir / "full-suite",
        target=suite_target,
        label="after fix",
        quiet=quiet,
        **_setup_kwargs(setup_command),
    )
    regressions: list[str] = []
    baseline_failed = {
        str(item)
        for item in (baseline.get("failed_tests", []) if baseline else [])  # type: ignore[union-attr]
    }
    post_failed = [
        str(item) for item in full_suite.get("failed_tests", [])  # type: ignore[union-attr]
    ]
    if post_failed:
        classifications = classify_failed_tests(
            work_root,
            post_failed,
            output_dir=attempt_dir / "full-suite-classification",
            label="after fix",
            quiet=quiet,
            **_setup_kwargs(setup_command),
        )
        full_suite["classifications"] = classifications
        for test_name in post_failed:
            info = classifications.get(test_name, {})
            if info.get("classification") == "flaky":
                baseline_flaky = classify_failed_tests(
                    baseline_project_root,
                    [test_name],
                    output_dir=attempt_dir / "baseline-flaky-classification",
                    label="baseline",
                    quiet=quiet,
                    **_setup_kwargs(setup_command),
                )
                baseline_info = baseline_flaky.get(test_name)
                if isinstance(baseline_info, dict):
                    info["baseline"] = baseline_info
                    info["baseline_classification"] = baseline_info.get(
                        "classification"
                    )
                    info["baseline_passed"] = baseline_info.get("passed")
                    info["baseline_runs"] = baseline_info.get("runs")
                continue
            if info.get("classification") != "consistent-fail":
                continue
            if _baseline_reliable(test_name, baseline):
                regressions.append(test_name)
        regressions = sorted(set(regressions))
    elif not full_suite.get("passed"):
        full_suite["classifications"] = {}
        regressions = ["<full suite failed to run>"]
    else:
        full_suite["classifications"] = {}

    full_suite["baseline_passed"] = baseline.get("passed") if baseline else None
    full_suite["baseline_exit_code"] = baseline.get("exit_code") if baseline else None
    full_suite["baseline_failed_tests"] = sorted(baseline_failed)
    full_suite["baseline_log_file"] = baseline.get("log_file") if baseline else None
    full_suite["baseline_scope"] = baseline.get("scope") if baseline else None
    full_suite["regressions"] = regressions
    return full_suite


def _copy_unified_diff(
    original_root: Path,
    work_root: Path,
    relative_files: list[str],
) -> str:
    chunks: list[str] = []
    for relative in sorted(relative_files):
        old_path = original_root / relative
        new_path = work_root / relative
        try:
            old_text = old_path.read_text(encoding="utf-8", errors="replace") if old_path.is_file() else ""
            new_text = new_path.read_text(encoding="utf-8", errors="replace") if new_path.is_file() else ""
        except OSError:
            continue
        if old_text == new_text:
            continue
        chunks.append(
            "".join(
                difflib.unified_diff(
                    old_text.splitlines(True),
                    new_text.splitlines(True),
                    fromfile=f"a/{relative}",
                    tofile=f"b/{relative}",
                )
            )
        )
    return "".join(chunks)


def _run_original_code_check(
    *,
    original_project_root: Path,
    work_root: Path,
    attempt_dir: Path,
    changed_files: list[str],
    target: str,
    path_arg: str,
    test_arg: str,
    quiet: bool,
    setup_command: str | None = None,
) -> dict[str, object] | None:
    test_files = [path for path in changed_files if is_test_file(path)]
    if not test_files:
        return None
    original_workspace = create_original_code_workspace(
        original_project_root,
        copy_parent=attempt_dir,
    )
    try:
        for relative in test_files:
            source = work_root / relative
            destination = original_workspace.root / relative
            if source.is_file():
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)
        result = collect_runs(
            project_root=original_workspace.root,
            target=target,
            path=path_arg,
            test=test_arg,
            runs=5,
            output_dir=attempt_dir / "original-code-check",
            quiet=quiet,
            **_setup_kwargs(setup_command),
        )
        runs = int(result.get("runs", 5))
        failed = int(result.get("failed", 0))
        passed = int(result.get("passed", 0))
        fix_suspect = failed < runs
        check: dict[str, object] = {
            "runs": runs,
            "failed": failed,
            "passed": passed,
            "fails_on_original": f"{failed}/{runs}",
            "fix_suspect": fix_suspect,
        }
        if not quiet:
            suffix = " (fix suspect: modified test passed on original code)" if fix_suspect else ""
            print(
                f"fails on original code: {failed}/{runs}{suffix}",
                file=sys.stderr,
                flush=True,
            )
        return check
    finally:
        original_workspace.cleanup()


def _verification_record(summary: dict[str, object]) -> dict[str, object]:
    failing_logs = [
        result["log_file"]
        for result in summary.get("results", [])  # type: ignore[union-attr]
        if isinstance(result, dict) and not result.get("passed") and result.get("log_file")
    ]
    return {
        "runs": summary.get("runs"),
        "passed": summary.get("passed"),
        "failed": summary.get("failed"),
        "failure_rate": summary.get("failure_rate"),
        "failure_percentage": summary.get("failure_percentage"),
        "workers": summary.get("workers"),
        "completed_runs": summary.get("completed_runs"),
        "stopped_early": summary.get("stopped_early"),
        "wall_seconds": summary.get("wall_seconds"),
        "sum_run_seconds": summary.get("sum_run_seconds"),
        "speedup": summary.get("speedup"),
        "image": summary.get("image"),
        "output_dir": summary.get("output_dir"),
        "summary_file": summary.get("summary_file"),
        "failing_logs": failing_logs[:MAX_LOG_FILES],
    }


def fix_test(
    *,
    project_root: Path,
    target: str,
    path_arg: str,
    test_arg: str,
    runs: int,
    max_attempts: int,
    initial_runs: int,
    logs_path: Path | None,
    output_dir: Path,
    llm_config: LLMConfig,
    quiet: bool = False,
    setup_command: str | None = None,
) -> dict[str, object]:
    project_root = project_root.resolve()
    fix_started = time.monotonic()
    fix_id = (
        datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        + "-"
        + uuid.uuid4().hex[:8]
    )
    fix_dir = output_dir.resolve() / fix_id
    try:
        fix_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise DeflakeError(f"cannot create output directory {fix_dir}: {exc}") from exc
    summary_path = fix_dir / "summary.json"
    report_path = fix_dir / "report.md"

    attempts: list[dict[str, object]] = []
    summary: dict[str, object] = {
        "path": path_arg,
        "test": test_arg,
        "target": target,
        "project_root": str(project_root),
        "runs_per_attempt": runs,
        "max_attempts": max_attempts,
        "initial_runs": initial_runs,
        "success": False,
        "fixed": False,
        "already_passing": False,
        "failure_rate": None,
        "failure_percentage": None,
        "initial_failure_rate": None,
        "initial_failure_percentage": None,
        "failure_excerpt": None,
        "fix_type": None,
        "branch": None,
        "isolation": None,
        "suite_scope": None,
        "baseline_full_suite": None,
        "full_suite": None,
        "regressions": [],
        "masks_failure_path": False,
        "removes_work": False,
        "intended_changes": [],
        "side_effects": [],
        "behavior_changes": [],
        "base_commit": None,
        "fix_commit": None,
        "diff": None,
        "fix_suspect": False,
        "original_code_check": None,
        "working_tree_dirty": False,
        "snapshot_commit": None,
        "total_llm_seconds": 0.0,
        "verification_wall_seconds": 0.0,
        "total_elapsed_seconds": 0.0,
        "logs_source": str(logs_path) if logs_path is not None else "initial_run",
        "output_dir": str(fix_dir),
        "summary_file": str(summary_path),
        "report_file": str(report_path),
        "attempts": attempts,
    }

    def persist_summary() -> None:
        total_llm = 0.0
        verification_wall = 0.0
        for attempt in attempts:
            if not isinstance(attempt, dict):
                continue
            llm_latency = attempt.get("llm_latency_seconds")
            if isinstance(llm_latency, (int, float)):
                total_llm += float(llm_latency)
            verification = attempt.get("verification")
            if isinstance(verification, dict):
                wall_seconds = verification.get("wall_seconds")
                if isinstance(wall_seconds, (int, float)):
                    verification_wall += float(wall_seconds)
        summary["total_llm_seconds"] = round(total_llm, 4)
        summary["verification_wall_seconds"] = round(verification_wall, 4)
        summary["total_elapsed_seconds"] = round(time.monotonic() - fix_started, 4)
        summary["timing"] = {
            "total_llm_seconds": summary["total_llm_seconds"],
            "verification_wall_seconds": summary["verification_wall_seconds"],
            "total_elapsed_seconds": summary["total_elapsed_seconds"],
        }
        _write_json(summary_path, summary)
        try:
            write_fix_report(summary, report_path)
        except OSError as exc:
            raise DeflakeError(f"could not write report {report_path}: {exc}") from exc

    current_logs: list[tuple[str, str]]
    last_failure_rate: float | None = None

    if logs_path is not None:
        current_logs = load_logs_from_path(logs_path)
        if not current_logs:
            raise DeflakeError(f"no failing logs found in {logs_path}")
        summary["failure_excerpt"] = extract_assertion_excerpt(current_logs)
        stats = load_initial_stats_from_logs_path(logs_path)
        if stats:
            summary["initial_failure_rate"] = stats.get("failure_rate")
            summary["initial_failure_percentage"] = stats.get("failure_percentage")
            if "passed" in stats:
                summary["initial_passed"] = stats["passed"]
            if "failed" in stats:
                summary["initial_failed"] = stats["failed"]
            if "runs" in stats:
                summary["initial_runs"] = stats["runs"]
            rate = stats.get("failure_rate")
            if isinstance(rate, (int, float)):
                last_failure_rate = float(rate)
        if not quiet:
            print(f"Using {len(current_logs)} failing log(s) from {logs_path}", file=sys.stderr)
    else:
        if not quiet:
            print(
                f"Collecting initial failing logs with {initial_runs} run(s) ...",
                file=sys.stderr,
                flush=True,
            )

        def initial_progress(record: dict[str, object]) -> None:
            if quiet:
                return
            run_number = int(record["run"])
            interval = max(1, initial_runs // 5)
            if run_number == 1 or run_number == initial_runs or run_number % interval == 0:
                print(
                    f"  initial run {run_number}/{initial_runs}: {record['status']}",
                    file=sys.stderr,
                    flush=True,
                )

        initial_summary = collect_runs(
            project_root=project_root,
            target=target,
            path=path_arg,
            test=test_arg,
            runs=initial_runs,
            output_dir=fix_dir / "initial",
            quiet=quiet,
            progress=initial_progress,
            **_setup_kwargs(setup_command),
        )
        initial_rate = initial_summary["failure_rate"]
        summary["initial_failure_rate"] = initial_rate
        summary["initial_failure_percentage"] = initial_summary["failure_percentage"]
        summary["initial_passed"] = initial_summary["passed"]
        summary["initial_failed"] = initial_summary["failed"]
        summary["initial_runs"] = initial_summary["runs"]
        summary["initial_summary_file"] = initial_summary["summary_file"]
        if isinstance(initial_rate, (int, float)):
            last_failure_rate = float(initial_rate)

        if initial_summary["failed"] == 0:
            summary["success"] = True
            summary["fixed"] = True
            summary["already_passing"] = True
            summary["failure_rate"] = 0.0
            summary["failure_percentage"] = 0.0
            persist_summary()
            if not quiet:
                print(
                    "The test passed all initial runs; no patch is needed.",
                    file=sys.stderr,
                )
            return summary

        current_logs = load_failing_logs_from_summary(initial_summary)
        if not current_logs:
            raise DeflakeError("initial runs failed but no failing logs were found")
        summary["failure_excerpt"] = extract_assertion_excerpt(current_logs)
        if not quiet:
            print(
                f"Initial failure rate: {initial_summary['failure_percentage']}% "
                f"({initial_summary['failed']}/{initial_summary['runs']})",
                file=sys.stderr,
            )

    workspace = create_isolated_workspace(
        project_root,
        target,
        copy_parent=fix_dir,
        run_id=fix_id,
    )
    work_root = workspace.root
    summary["branch"] = workspace.branch
    summary["isolation"] = workspace.mode
    summary["base_commit"] = workspace.base_commit
    summary["working_tree_dirty"] = workspace.working_tree_dirty
    summary["snapshot_commit"] = workspace.snapshot_commit
    if workspace.working_tree_dirty:
        if workspace.snapshot_commit:
            print(
                "Warning: working tree is dirty; created snapshot commit "
                f"{workspace.snapshot_commit[:12]} (deflake: working-tree snapshot) "
                "and using it as base_commit.",
                file=sys.stderr,
                flush=True,
            )
        else:
            print(
                "Warning: working tree is dirty; synced uncommitted changes into "
                "the isolated workspace.",
                file=sys.stderr,
                flush=True,
            )
    suite_target, suite_scope = resolve_full_suite_scope(project_root, target)
    summary["suite_scope"] = suite_scope
    baseline_full_suite = run_full_suite(
        project_root=project_root,
        output_dir=fix_dir / "baseline-full-suite",
        target=suite_target,
        label="baseline",
        quiet=quiet,
        **_setup_kwargs(setup_command),
    )
    baseline_failed = baseline_full_suite.get("failed_tests")
    if isinstance(baseline_failed, list) and baseline_failed:
        baseline_full_suite["classifications"] = classify_failed_tests(
            project_root,
            baseline_failed,
            output_dir=fix_dir / "baseline-full-suite-classification",
            label="baseline",
            quiet=quiet,
            **_setup_kwargs(setup_command),
        )
    else:
        baseline_full_suite["classifications"] = {}
    summary["baseline_full_suite"] = baseline_full_suite
    persist_summary()

    if not quiet:
        print(
            f"Using isolated {workspace.mode} for branch {workspace.branch} "
            f"(user working tree untouched)",
            file=sys.stderr,
            flush=True,
        )

    try:
        attempt_limit = max_attempts
        mask_retry_granted = False
        removal_retry_granted = False
        attempt_number = 0
        all_changed_files: set[str] = set()
        while attempt_number < attempt_limit:
            attempt_number += 1
            attempt_started = time.monotonic()
            attempt_dir = fix_dir / f"attempt-{attempt_number:02d}"
            try:
                attempt_dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise DeflakeError(f"cannot create attempt directory {attempt_dir}: {exc}") from exc

            attempt_record: dict[str, object] = {
                "attempt": attempt_number,
                "diagnosis": None,
                "fix_type": None,
                "model_fix_type": None,
                "fix_type_source": None,
                "confidence": None,
                "scenario_before": None,
                "scenario_after": None,
                "intended_changes": [],
                "side_effects": [],
                "behavior_changes": [],
                "assertion_modified": False,
                "masks_failure_path": False,
                "mask_terms": [],
                "removes_work": False,
                "removes_work_rejected": False,
                "removes_work_accepted": False,
                "removed_work_lines": 0,
                "added_work_lines": 0,
                "work_terms": [],
                "edits": [],
                "changed_files": [],
                "error": None,
                "edit_failed": False,
                "original_code_check": None,
                "fix_suspect": False,
                "verification": None,
                "full_suite": None,
                "success": False,
                "commit": None,
                "prompt_file": None,
                "response_file": None,
                "edits_file": None,
                "model": None,
                "served_model": None,
                "llm_latency_seconds": None,
                "prompt_tokens": None,
                "completion_tokens": None,
                "total_tokens": None,
                "total_elapsed_seconds": None,
            }

            retry_files: list[str] = []
            for previous in attempts:
                previous_edits = previous.get("edits")
                if isinstance(previous_edits, list):
                    for edit in previous_edits:
                        if isinstance(edit, dict) and isinstance(edit.get("file"), str):
                            retry_files.append(edit["file"])
                previous_changed = previous.get("changed_files")
                if isinstance(previous_changed, list):
                    retry_files.extend(str(item) for item in previous_changed)
            sources = collect_source_files(
                work_root,
                target,
                current_logs,
                extra_files=retry_files,
            )
            prompt = build_user_prompt(
                path_arg=path_arg,
                test_arg=test_arg,
                target=target,
                attempt_number=attempt_number,
                max_attempts=max_attempts,
                logs=current_logs,
                sources=sources,
                previous_attempts=attempts,
            )
            prompt_file = attempt_dir / "prompt.txt"
            prompt_file.write_text(prompt, encoding="utf-8")
            attempt_record["prompt_file"] = str(prompt_file)

            if not quiet:
                print(
                    f"Attempt {attempt_number}/{max_attempts}: asking LLM for diagnosis and patch ...",
                    file=sys.stderr,
                    flush=True,
                )

            llm_started = time.monotonic()
            try:
                raw_response = generate_patch(SYSTEM_PROMPT, prompt, llm_config)
            except LLMError as exc:
                error_message = str(exc)
                attempt_record["error"] = error_message
                attempt_record["llm_latency_seconds"] = round(
                    time.monotonic() - llm_started, 4
                )
                attempt_record["total_elapsed_seconds"] = round(
                    time.monotonic() - attempt_started, 4
                )
                attempts.append(attempt_record)
                summary["failure_rate"] = last_failure_rate
                summary["failure_percentage"] = (
                    round(last_failure_rate * 100, 2)
                    if last_failure_rate is not None
                    else None
                )
                persist_summary()
                if not quiet:
                    print(
                        f"Attempt {attempt_number}/{max_attempts} failed: {error_message}",
                        file=sys.stderr,
                    )
                continue
            fallback_llm_latency = round(time.monotonic() - llm_started, 4)
            response_file = attempt_dir / "response.txt"
            response_file.write_text(str(raw_response), encoding="utf-8")
            attempt_record["response_file"] = str(response_file)
            attempt_record["model"] = getattr(raw_response, "model", None) or llm_config.model
            attempt_record["served_model"] = getattr(raw_response, "served_model", None)
            llm_latency = getattr(raw_response, "llm_latency_seconds", None)
            if not isinstance(llm_latency, (int, float)):
                llm_latency = fallback_llm_latency
            attempt_record["llm_latency_seconds"] = round(float(llm_latency), 4)
            for token_field in ("prompt_tokens", "completion_tokens", "total_tokens"):
                token_value = getattr(raw_response, token_field, None)
                if isinstance(token_value, int) and not isinstance(token_value, bool):
                    attempt_record[token_field] = token_value

            try:
                parsed = parse_patch_result(raw_response)
                diagnosis = parsed.diagnosis
                edits = parsed.edits
                attempt_record["diagnosis"] = diagnosis
                attempt_record["edits"] = edits
                attempt_record["confidence"] = parsed.confidence
                attempt_record["scenario_before"] = parsed.scenario_before
                attempt_record["scenario_after"] = parsed.scenario_after
                attempt_record["intended_changes"] = list(parsed.intended_changes)
                attempt_record["side_effects"] = list(parsed.side_effects)
                attempt_record["behavior_changes"] = list(parsed.behavior_changes)
                summary["intended_changes"] = list(parsed.intended_changes)
                summary["side_effects"] = list(parsed.side_effects)
                summary["behavior_changes"] = list(parsed.behavior_changes)
                attempt_record["model_fix_type"] = parsed.fix_type

                model_fix_type = normalize_fix_type(parsed.fix_type)
                attempt_record["fix_type"] = model_fix_type
                attempt_record["fix_type_source"] = (
                    "model" if model_fix_type is not None else None
                )

                if not edits:
                    raise PatchError("LLM returned no edits")

                edits_file = attempt_dir / "edits.json"
                edits_file.write_text(
                    json.dumps(edits, indent=2) + "\n", encoding="utf-8"
                )
                attempt_record["edits_file"] = str(edits_file)

                planned_files = patch_paths(edits)
                final_fix_type = model_fix_type
                fix_type_source = "model" if model_fix_type is not None else None
                test_files = [path for path in planned_files if is_test_file(path)]
                app_files = [path for path in planned_files if not is_test_file(path)]
                if test_files and app_files:
                    final_fix_type = APP_AND_TEST_CHANGE
                    fix_type_source = "patch_inspection"
                elif test_files:
                    if model_fix_type != TEST_CHANGE:
                        fix_type_source = "patch_inspection"
                    final_fix_type = TEST_CHANGE
                elif final_fix_type is None and planned_files:
                    final_fix_type = APP_FIX
                    fix_type_source = "inferred"
                attempt_record["fix_type"] = final_fix_type
                attempt_record["fix_type_source"] = fix_type_source

                work_removal = assess_patch_work(edits, final_fix_type)
                attempt_record["removes_work"] = bool(
                    work_removal.get("removes_work")
                )
                attempt_record["removed_work_lines"] = int(
                    work_removal.get("removed_work_lines", 0)
                )
                attempt_record["added_work_lines"] = int(
                    work_removal.get("added_work_lines", 0)
                )
                raw_work_terms = work_removal.get("work_terms")
                attempt_record["work_terms"] = (
                    [str(item) for item in raw_work_terms]
                    if isinstance(raw_work_terms, list)
                    else []
                )
                if attempt_record["removes_work"]:
                    if not removal_retry_granted:
                        removal_retry_granted = True
                        attempt_record["removes_work_rejected"] = True
                        attempt_record["changed_files"] = planned_files
                        attempt_limit = max(attempt_limit, attempt_number + 1)
                        summary["removes_work"] = False
                        raise PatchError(WORK_REMOVAL_FEEDBACK)
                    attempt_record["removes_work_accepted"] = True
                    summary["removes_work"] = True
                else:
                    summary["removes_work"] = False

                masking = assess_patch_masking(edits, final_fix_type)
                raw_mask_terms = masking.get("mask_terms")
                mask_terms = (
                    [str(item) for item in raw_mask_terms]
                    if isinstance(raw_mask_terms, list)
                    else []
                )
                attempt_record["masks_failure_path"] = bool(
                    masking.get("masks_failure_path")
                )
                attempt_record["mask_terms"] = mask_terms
                if mask_terms:
                    attempt_record["changed_files"] = planned_files
                    summary["masks_failure_path"] = True
                    if not mask_retry_granted:
                        mask_retry_granted = True
                        attempt_limit = max(attempt_limit, attempt_number + 1)
                    raise PatchError(
                        "masks_failure_path: test-change edit adds "
                        + ", ".join(mask_terms)
                        + " to mask the failing code path; retry without "
                        "stubbing, mocking, seeding, freezing, or monkeypatching "
                        "away the failure path."
                    )

                changed_files = apply_edits(
                    edits,
                    work_root,
                    backup_dir=attempt_dir / "backup",
                )
                attempt_record["changed_files"] = changed_files
                all_changed_files.update(changed_files)
                attempt_record["assertion_modified"] = patch_modifies_assertion(edits)

                commit_line = " ".join((diagnosis or target).split())[:120]
                commit = workspace.commit(
                    f"deflake attempt {attempt_number}: {commit_line}"
                )
                attempt_record["commit"] = commit
                if commit:
                    summary["fix_commit"] = commit
                    summary["diff"] = workspace.diff(
                        workspace.base_commit,
                        commit,
                    )
                elif workspace.mode == "copy":
                    summary["diff"] = _copy_unified_diff(
                        project_root,
                        work_root,
                        sorted(all_changed_files),
                    )

                if any(is_test_file(path) for path in changed_files):
                    original_check = _run_original_code_check(
                        original_project_root=project_root,
                        work_root=work_root,
                        attempt_dir=attempt_dir,
                        changed_files=changed_files,
                        target=target,
                        path_arg=path_arg,
                        test_arg=test_arg,
                        quiet=quiet,
                        **_setup_kwargs(setup_command),
                    )
                    if original_check is not None:
                        attempt_record["original_code_check"] = original_check
                        attempt_record["fix_suspect"] = bool(
                            original_check.get("fix_suspect")
                        )
                        summary["original_code_check"] = original_check
                        if attempt_record["fix_suspect"]:
                            summary["fix_suspect"] = True
            except (LLMError, PatchError) as exc:
                error_message = str(exc)
                attempt_record["error"] = error_message
                attempt_record["edit_failed"] = isinstance(exc, PatchError)
                attempt_record["total_elapsed_seconds"] = round(
                    time.monotonic() - attempt_started, 4
                )
                if isinstance(attempt_record.get("fix_type"), str):
                    summary["fix_type"] = attempt_record["fix_type"]
                attempts.append(attempt_record)
                summary["failure_rate"] = last_failure_rate
                summary["failure_percentage"] = (
                    round(last_failure_rate * 100, 2)
                    if last_failure_rate is not None
                    else None
                )
                persist_summary()
                if not quiet:
                    print(
                        f"Attempt {attempt_number}/{max_attempts} failed: {error_message}",
                        file=sys.stderr,
                    )
                continue

            if not quiet:
                print(
                    f"Attempt {attempt_number}/{max_attempts}: applied patch to "
                    f"{', '.join(changed_files)}",
                    file=sys.stderr,
                    flush=True,
                )

            def verification_progress(record: dict[str, object]) -> None:
                if quiet:
                    return
                run_number = int(record["run"])
                interval = max(1, runs // 10)
                if run_number == 1 or run_number == runs or run_number % interval == 0:
                    print(
                        f"  verification run {run_number}/{runs}: {record['status']}",
                        file=sys.stderr,
                        flush=True,
                    )

            verification = collect_runs(
                project_root=work_root,
                target=target,
                path=path_arg,
                test=test_arg,
                runs=runs,
                output_dir=attempt_dir / "runs",
                quiet=quiet,
                progress=verification_progress,
                stop_on_failure=True,
                **_setup_kwargs(setup_command),
            )
            verification_record = _verification_record(verification)
            attempt_record["verification"] = verification_record
            if isinstance(attempt_record.get("fix_type"), str):
                summary["fix_type"] = attempt_record["fix_type"]

            verification_rate = verification["failure_rate"]
            if isinstance(verification_rate, (int, float)):
                last_failure_rate = float(verification_rate)
                summary["failure_rate"] = last_failure_rate
                summary["failure_percentage"] = verification["failure_percentage"]

            if verification["failed"] == 0:
                if not quiet:
                    print(
                        f"Attempt {attempt_number}/{max_attempts}: target test verified "
                        f"{verification['passed']}/{verification['runs']} passed; "
                        "running full test suite ...",
                        file=sys.stderr,
                        flush=True,
                    )
                full_suite = _full_suite_with_regressions(
                    work_root=work_root,
                    baseline_project_root=project_root,
                    attempt_dir=attempt_dir,
                    suite_target=suite_target,
                    baseline=summary.get("baseline_full_suite"),  # type: ignore[arg-type]
                    quiet=quiet,
                    **_setup_kwargs(setup_command),
                )
                attempt_record["full_suite"] = full_suite
                summary["full_suite"] = full_suite
                regressions = full_suite.get("regressions")
                regression_list = (
                    [str(item) for item in regressions]
                    if isinstance(regressions, list)
                    else []
                )
                summary["regressions"] = regression_list
                attempt_record["total_elapsed_seconds"] = round(
                    time.monotonic() - attempt_started, 4
                )
                if regression_list:
                    attempt_record["success"] = False
                    attempts.append(attempt_record)
                    full_suite_logs = _logs_from_file(full_suite.get("log_file"))
                    if full_suite_logs:
                        current_logs = full_suite_logs
                    persist_summary()
                    if not quiet:
                        print(
                            f"Attempt {attempt_number}/{max_attempts}: full suite "
                            f"regressed ({', '.join(regression_list)}); counts as failed.",
                            file=sys.stderr,
                            flush=True,
                        )
                    continue

                attempt_record["success"] = True
                attempts.append(attempt_record)
                summary["success"] = True
                summary["fixed"] = True
                summary["failure_rate"] = 0.0
                summary["failure_percentage"] = 0.0
                persist_summary()
                if not quiet:
                    print(
                        f"Attempt {attempt_number}/{max_attempts}: verified "
                        f"{verification['passed']}/{verification['runs']} passed "
                        "(0% failure rate) with no full-suite regressions.",
                        file=sys.stderr,
                    )
                return summary

            current_logs = load_failing_logs_from_summary(verification)
            if not current_logs:
                raise DeflakeError(
                    f"verification on attempt {attempt_number} had failures but no failing logs"
                )
            verification_record["failure_excerpt"] = extract_assertion_excerpt(current_logs)
            attempt_record["total_elapsed_seconds"] = round(
                time.monotonic() - attempt_started, 4
            )
            attempts.append(attempt_record)
            persist_summary()
            if not quiet:
                print(
                    f"Attempt {attempt_number}/{max_attempts}: failure rate is "
                    f"{verification['failure_percentage']}% "
                    f"({verification['failed']}/{verification['runs']}); trying again.",
                    file=sys.stderr,
                )

        summary["success"] = False
        summary["fixed"] = False
        summary["failure_rate"] = last_failure_rate
        summary["failure_percentage"] = (
            round(last_failure_rate * 100, 2) if last_failure_rate is not None else None
        )
        persist_summary()
        return summary
    finally:
        workspace.cleanup()
