from __future__ import annotations

import os
import shlex
from pathlib import Path
from typing import Any

from deflake.patch import patch_modifies_assertion, patch_work_removal


def _format_failure_rate(
    rate: Any,
    percentage: Any = None,
    failed: Any = None,
    runs: Any = None,
) -> str:
    if not isinstance(rate, (int, float)):
        return "not available"
    if not isinstance(percentage, (int, float)):
        percentage = rate * 100
    text = f"{percentage:.1f}%"
    if isinstance(failed, int) and isinstance(runs, int):
        text += f" ({failed}/{runs} failed)"
    return text


def _relative_path(value: Any, project_root: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    path = Path(value)
    if not path.is_absolute():
        return path.as_posix()
    if isinstance(project_root, str) and project_root.strip():
        root = Path(project_root).resolve()
        try:
            return path.resolve().relative_to(root).as_posix()
        except (OSError, ValueError):
            try:
                return Path(os.path.relpath(path.resolve(), root)).as_posix()
            except ValueError:
                pass
    return path.name


def _relative_target(target: str, project_root: Any) -> str:
    if "::" in target:
        file_part, node_part = target.split("::", 1)
        return f"{_relative_path(file_part, project_root)}::{node_part}"
    return _relative_path(target, project_root)


def _is_test_path(value: str) -> bool:
    parts = [part.lower() for part in Path(value).parts]
    name = parts[-1] if parts else ""
    directories = set(parts[:-1])
    if directories & {"test", "tests", "testing", "__tests__"}:
        return True
    return (
        name.startswith("test_")
        or name.endswith("_test.py")
        or name == "conftest.py"
    )


def _fix_type_for(attempt: dict[str, Any] | None) -> tuple[str, str | None]:
    if attempt is None:
        return "unknown", None
    raw = attempt.get("fix_type")
    if isinstance(raw, str) and raw.strip():
        return raw.strip(), attempt.get("fix_type_source") if isinstance(attempt.get("fix_type_source"), str) else None
    changed = attempt.get("changed_files")
    if isinstance(changed, list) and changed:
        changed_paths = [str(item) for item in changed]
    else:
        edits = attempt.get("edits")
        changed_paths = (
            [
                str(edit.get("file"))
                for edit in edits
                if isinstance(edit, dict) and isinstance(edit.get("file"), str)
            ]
            if isinstance(edits, list)
            else []
        )
    if changed_paths:
        test_paths = [path for path in changed_paths if _is_test_path(path)]
        app_paths = [path for path in changed_paths if not _is_test_path(path)]
        if test_paths and app_paths:
            return "app fix + test change", "patch_inspection"
        if test_paths:
            return "test change", "patch_inspection"
        return "app fix", "inferred"
    return "unknown", None


def _format_duration(value: Any) -> str:
    if isinstance(value, (int, float)):
        return f"{float(value):.2f}s"
    return "-"


def _format_tokens(attempt: dict[str, Any]) -> str:
    prompt = attempt.get("prompt_tokens")
    completion = attempt.get("completion_tokens")
    total = attempt.get("total_tokens")
    if isinstance(prompt, int) and isinstance(completion, int) and isinstance(total, int):
        return f"{prompt} / {completion} / {total}"
    if isinstance(prompt, int) or isinstance(completion, int) or isinstance(total, int):
        return f"{prompt if isinstance(prompt, int) else '-'} / {completion if isinstance(completion, int) else '-'} / {total if isinstance(total, int) else '-'}"
    return "-"


def _format_model(attempt: dict[str, Any]) -> str:
    model = attempt.get("model")
    served = attempt.get("served_model")
    if isinstance(model, str) and model:
        if isinstance(served, str) and served and served != model:
            return f"{model} (served: {served})"
        return model
    if isinstance(served, str) and served:
        return served
    return "-"


def _attempt_error_text(attempt: dict[str, Any]) -> str:
    error = attempt.get("error")
    if isinstance(error, str) and error.strip():
        return error.strip()
    full_suite = attempt.get("full_suite")
    if isinstance(full_suite, dict):
        regressions = full_suite.get("regressions")
        if isinstance(regressions, list) and regressions:
            return "Full-suite regressions: " + ", ".join(str(item) for item in regressions)
        if full_suite.get("passed") is False:
            return _suite_result_label(full_suite)
    verification = attempt.get("verification")
    if isinstance(verification, dict):
        failed = verification.get("failed")
        if isinstance(failed, int) and failed > 0:
            excerpt = verification.get("failure_excerpt")
            if isinstance(excerpt, str) and excerpt.strip():
                return excerpt.strip()
            runs = verification.get("runs")
            return f"Verification failed: {failed}/{runs} runs failed"
    return "-"


def _attempt_succeeded(attempt: dict[str, Any]) -> bool:
    recorded = attempt.get("success")
    if isinstance(recorded, bool):
        return recorded
    verification = attempt.get("verification")
    if not isinstance(verification, dict) or verification.get("failed") != 0:
        return False
    full_suite = attempt.get("full_suite")
    if isinstance(full_suite, dict):
        regressions = full_suite.get("regressions")
        if isinstance(regressions, list) and regressions:
            return False
    return True


def _full_suite_status(attempt: dict[str, Any]) -> str:
    full_suite = attempt.get("full_suite")
    if not isinstance(full_suite, dict):
        return "Not run"
    regressions = full_suite.get("regressions")
    if isinstance(regressions, list) and regressions:
        return "Regressed"
    if full_suite.get("passed"):
        return "Passed"
    classifications = full_suite.get("classifications")
    if isinstance(classifications, dict):
        if any(
            isinstance(info, dict) and info.get("classification") == "flaky"
            for info in classifications.values()
        ):
            return "Known-flaky"
    return "No regressions"


def _classification_summary(info: dict[str, Any]) -> str:
    after_text = (
        f"{info.get('classification', 'unknown')} "
        f"({info.get('passed', 0)}/{info.get('runs', 5)} passed)"
    )
    baseline = info.get("baseline")
    if isinstance(baseline, dict):
        return (
            f"after fix: {after_text}; baseline: "
            f"{baseline.get('classification', 'unknown')} "
            f"({baseline.get('passed', 0)}/{baseline.get('runs', 5)} passed)"
        )
    return after_text


def _suite_scope_text(record: dict[str, Any] | None, summary: dict[str, Any]) -> str:
    scope = record.get("scope") if isinstance(record, dict) else None
    if not isinstance(scope, str) or not scope:
        scope = summary.get("suite_scope")
    if not isinstance(scope, str) or not scope:
        scope = "."
    if scope != "." and not scope.endswith("/"):
        scope += "/"
    return scope


def _suite_result_label(record: dict[str, Any] | None) -> str:
    if not isinstance(record, dict):
        return "not run"
    regressions = record.get("regressions")
    if isinstance(regressions, list) and regressions:
        return f"failed ({len(regressions)} regression(s))"
    if record.get("passed"):
        return "passed"
    classifications = record.get("classifications")
    if isinstance(classifications, dict):
        flaky_count = sum(
            1
            for info in classifications.values()
            if isinstance(info, dict) and info.get("classification") == "flaky"
        )
        if flaky_count:
            return (
                f"Full suite: {flaky_count} known-flaky test(s), no regressions"
            )
        passed_count = sum(
            1
            for info in classifications.values()
            if isinstance(info, dict) and info.get("classification") == "pass"
        )
        if passed_count:
            return f"Full suite: {passed_count} transient failure(s), no regressions"
    failed_tests = record.get("failed_tests")
    if isinstance(failed_tests, list) and failed_tests:
        return "no regressions"
    return "could not complete"


def _verification_counts(verification: dict[str, Any] | None) -> tuple[int, int]:
    if not isinstance(verification, dict):
        return 0, 0
    runs = verification.get("runs")
    failed = verification.get("failed")
    if not isinstance(runs, int):
        runs = 0
    if not isinstance(failed, int) and isinstance(verification.get("passed"), int):
        failed = runs - verification["passed"]
    if not isinstance(failed, int):
        failed = 0
    return max(runs, 0), max(failed, 0)


def _confidence_assessment(
    summary: dict[str, Any],
    primary: dict[str, Any] | None,
    verification: dict[str, Any] | None,
    fix_type: str,
    initial_runs: Any,
    removes_work: bool = False,
    side_effects: list[str] | None = None,
) -> tuple[str, str]:
    attempts = summary.get("attempts")
    attempts_used = len(attempts) if isinstance(attempts, list) else 0
    runs, failed = _verification_counts(verification)

    if summary.get("already_passing"):
        initial_count = initial_runs if isinstance(initial_runs, int) else 0
        failed = 0
        runs = max(initial_count, 0)
        reason = (
            f"{runs} initial run(s) passed with 0 failures; no patch was required"
        )
    elif summary.get("success") or summary.get("fixed"):
        if runs > 0:
            reason = f"{failed}/{runs} failed verification runs; fix type: {fix_type}"
        else:
            reason = "no verification runs were completed"
    elif runs > 0:
        reason = (
            f"failure rate remained {failed}/{runs} failed runs after "
            f"{attempts_used} attempt(s); fix type: {fix_type}"
        )
    else:
        reason = "no verification run completed"

    if runs >= 200:
        level = "High"
    elif runs >= 50:
        level = "Medium"
    else:
        level = "Low"

    if not (summary.get("success") or summary.get("fixed") or summary.get("already_passing")):
        level = "Low"
    elif failed > 0:
        level = "Low"

    cap_reasons: list[str] = []
    if (
        fix_type.lower() in ("test change", "app fix + test change")
        and level == "High"
    ):
        level = "Medium"
        cap_reasons.append("capped at Medium for test changes")
    if removes_work and level == "High":
        level = "Medium"
        cap_reasons.append("capped at Medium because removes_work is true")
    if side_effects and level == "High":
        level = "Medium"
        cap_reasons.append("capped at Medium because side_effects is not empty")

    note = f"{level} confidence: {reason}."
    if cap_reasons:
        note = note.rstrip(".") + " (" + "; ".join(cap_reasons) + ")."

    if primary is not None and isinstance(primary.get("confidence"), str):
        model_note = " ".join(primary["confidence"].split())
        if model_note:
            if len(model_note) > 220:
                model_note = model_note[:217].rstrip() + "..."
            note = f"{note} Model note: {model_note}"
    return level, " ".join(note.split())


def _rule_of_three_text(verification: dict[str, Any] | None) -> str:
    runs, failed = _verification_counts(verification)
    if runs <= 0:
        return "not available (no verification runs completed)"
    if failed == 0:
        upper_bound = (3.0 / runs) * 100.0
        return (
            f"{upper_bound:.1f}% upper bound at 95% confidence "
            f"(rule of three: 3/{runs} runs with 0 failures)"
        )
    return (
        f"not applicable with {failed}/{runs} observed failures "
        "(rule of three assumes zero failures)"
    )


def _reproduce_command(summary: dict[str, Any]) -> str:
    project_root = summary.get("project_root")
    target = str(summary.get("target") or "")
    path_value = summary.get("path")
    test_value = summary.get("test")
    if not isinstance(path_value, str) or not path_value:
        path_value = target.split("::", 1)[0] if target else ""
    if not isinstance(test_value, str) or not test_value:
        test_value = target.split("::", 1)[1] if "::" in target else target
    path_display = _relative_path(path_value, project_root)
    initial_runs = summary.get("initial_runs")
    runs = initial_runs if isinstance(initial_runs, int) and initial_runs > 0 else 50
    return f"deflake run {shlex.quote(path_display)} {shlex.quote(test_value)} --runs {runs}"


def _inline_code(value: str) -> str:
    return "`" + value.replace("`", "\\`") + "`"


def _table_cell(value: str, limit: int = 180) -> str:
    flattened = " ".join(value.split())
    if len(flattened) > limit:
        flattened = flattened[: limit - 3].rstrip() + "..."
    return flattened.replace("|", "\\|") or "-"


def _final_verification(summary: dict[str, Any]) -> dict[str, Any] | None:
    attempts = summary.get("attempts")
    if not isinstance(attempts, list):
        return None
    for attempt in reversed(attempts):
        if not isinstance(attempt, dict):
            continue
        verification = attempt.get("verification")
        if isinstance(verification, dict):
            return verification
    return None


def _primary_attempt(summary: dict[str, Any]) -> dict[str, Any] | None:
    attempts = summary.get("attempts")
    if not isinstance(attempts, list):
        return None
    attempts = [attempt for attempt in attempts if isinstance(attempt, dict)]
    if not attempts:
        return None

    fixed_attempts = []
    for attempt in attempts:
        verification = attempt.get("verification")
        if (
            isinstance(verification, dict)
            and isinstance(verification.get("failure_rate"), (int, float))
            and _attempt_succeeded(attempt)
        ):
            fixed_attempts.append(attempt)
    if fixed_attempts:
        return fixed_attempts[-1]

    edited_attempts = [
        attempt
        for attempt in attempts
        if isinstance(attempt.get("edits"), list) and attempt["edits"]
    ]
    if edited_attempts:
        return edited_attempts[-1]
    return attempts[-1]


def render_fix_report(summary: dict[str, Any]) -> str:
    project_root = summary.get("project_root")
    target = _relative_target(str(summary.get("target") or ""), project_root)
    attempts = summary.get("attempts")
    attempts_list = attempts if isinstance(attempts, list) else []
    primary = _primary_attempt(summary)
    verification = _final_verification(summary)

    if summary.get("already_passing"):
        status = "Already passing"
    elif summary.get("success") or summary.get("fixed"):
        status = "Fixed"
    else:
        status = "Not fixed"

    initial_rate = summary.get("initial_failure_rate")
    initial_percentage = summary.get("initial_failure_percentage")
    initial_runs = summary.get("initial_runs")
    initial_failed = summary.get("initial_failed")
    if (
        not isinstance(initial_failed, int)
        and isinstance(summary.get("initial_passed"), int)
        and isinstance(initial_runs, int)
    ):
        initial_failed = initial_runs - summary["initial_passed"]
    if initial_percentage is None and isinstance(initial_rate, (int, float)):
        initial_percentage = initial_rate * 100
    before_text = _format_failure_rate(
        initial_rate,
        initial_percentage,
        initial_failed,
        initial_runs,
    )

    if summary.get("already_passing"):
        after_failed = initial_failed if isinstance(initial_failed, int) else None
        after_text = _format_failure_rate(
            0.0,
            0.0,
            after_failed if after_failed is not None else 0,
            initial_runs if isinstance(initial_runs, int) else None,
        )
    elif isinstance(verification, dict):
        verification_failed = verification.get("failed")
        if (
            not isinstance(verification_failed, int)
            and isinstance(verification.get("passed"), int)
            and isinstance(verification.get("runs"), int)
        ):
            verification_failed = verification["runs"] - verification["passed"]
        after_text = _format_failure_rate(
            verification.get("failure_rate"),
            verification.get("failure_percentage"),
            verification_failed,
            verification.get("runs"),
        )
    else:
        after_text = "not verified"

    max_attempts = summary.get("max_attempts")
    attempts_used = len(attempts_list)
    attempts_text = (
        f"{attempts_used} of {max_attempts}"
        if isinstance(max_attempts, int)
        else str(attempts_used)
    )

    fix_type, _fix_type_source = _fix_type_for(primary)
    primary_edits = (
        [edit for edit in primary.get("edits", []) if isinstance(edit, dict)]
        if isinstance(primary, dict) and isinstance(primary.get("edits"), list)
        else []
    )
    removes_work = bool(summary.get("removes_work"))
    if primary is not None:
        recorded_removes_work = primary.get("removes_work")
        if isinstance(recorded_removes_work, bool):
            removes_work = recorded_removes_work
        elif fix_type.lower() == "app fix" and primary_edits:
            try:
                removes_work = removes_work or bool(
                    patch_work_removal(primary_edits).get("removes_work")
                )
            except Exception:
                pass

    def _change_list(field_name: str) -> list[str]:
        raw_primary = (
            primary.get(field_name) if isinstance(primary, dict) else None
        )
        raw_summary = summary.get(field_name)
        raw = raw_primary if isinstance(raw_primary, list) else raw_summary
        if not isinstance(raw, list):
            return []
        return [str(change).strip() for change in raw if str(change).strip()]

    intended_changes = _change_list("intended_changes")
    side_effects = _change_list("side_effects")
    if not side_effects:
        side_effects = _change_list("behavior_changes")
    _confidence_level, confidence_note = _confidence_assessment(
        summary,
        primary,
        verification,
        fix_type,
        initial_runs,
        removes_work=removes_work,
        side_effects=side_effects,
    )
    rule_of_three_text = _rule_of_three_text(verification)

    branch = summary.get("branch")
    branch_text = (
        _inline_code(branch)
        if isinstance(branch, str) and branch.strip()
        else "not created"
    )
    full_suite: dict[str, Any] | None = None
    if primary is not None and isinstance(primary.get("full_suite"), dict):
        full_suite = primary["full_suite"]
    elif isinstance(summary.get("full_suite"), dict):
        full_suite = summary["full_suite"]
    baseline_suite = (
        summary.get("baseline_full_suite")
        if isinstance(summary.get("baseline_full_suite"), dict)
        else None
    )
    baseline_suite_summary = _suite_result_label(baseline_suite)
    after_fix_suite_summary = _suite_result_label(full_suite)
    baseline_scope = _suite_scope_text(baseline_suite, summary)
    after_fix_scope = _suite_scope_text(full_suite, summary)

    diagnosis = ""
    changed_files: list[str] = []
    assertion_modified = False
    edit_failed = False
    edit_error = ""
    scenario_before = ""
    scenario_after = ""
    if primary is not None:
        if isinstance(primary.get("scenario_before"), str):
            scenario_before = " ".join(primary["scenario_before"].split())
        if isinstance(primary.get("scenario_after"), str):
            scenario_after = " ".join(primary["scenario_after"].split())
        if isinstance(primary.get("diagnosis"), str):
            diagnosis = primary["diagnosis"].strip()
        if isinstance(primary.get("error"), str):
            edit_error = primary["error"].strip()
        edit_failed = bool(primary.get("edit_failed"))
        changed = primary.get("changed_files")
        if isinstance(changed, list):
            changed_files = [
                _relative_path(str(item), project_root) for item in changed
            ]
        recorded_assertion_flag = primary.get("assertion_modified")
        if isinstance(recorded_assertion_flag, bool):
            assertion_modified = recorded_assertion_flag
        if primary_edits and not assertion_modified:
            try:
                assertion_modified = patch_modifies_assertion(primary_edits)
            except Exception:
                assertion_modified = False

    original_check: dict[str, Any] | None = None
    if primary is not None and isinstance(primary.get("original_code_check"), dict):
        original_check = primary["original_code_check"]
    elif isinstance(summary.get("original_code_check"), dict):
        original_check = summary["original_code_check"]
    fix_suspect = bool(summary.get("fix_suspect"))
    if isinstance(original_check, dict) and original_check.get("fix_suspect"):
        fix_suspect = True
    if primary is not None and primary.get("fix_suspect"):
        fix_suspect = True

    def _sum_attempt_field(field_name: str) -> float:
        total = 0.0
        for attempt in attempts_list:
            if not isinstance(attempt, dict):
                continue
            value = attempt.get(field_name)
            if isinstance(value, (int, float)):
                total += float(value)
        return total

    llm_time_value = summary.get("total_llm_seconds")
    if not isinstance(llm_time_value, (int, float)):
        llm_time_value = _sum_attempt_field("llm_latency_seconds")
    verification_wall_value = summary.get("verification_wall_seconds")
    if not isinstance(verification_wall_value, (int, float)):
        verification_wall_value = 0.0
        for attempt in attempts_list:
            if not isinstance(attempt, dict):
                continue
            verification_for_time = attempt.get("verification")
            if isinstance(verification_for_time, dict):
                wall = verification_for_time.get("wall_seconds")
                if isinstance(wall, (int, float)):
                    verification_wall_value += float(wall)
    total_elapsed_value = summary.get("total_elapsed_seconds")
    if not isinstance(total_elapsed_value, (int, float)):
        total_elapsed_value = _sum_attempt_field("total_elapsed_seconds")

    def _tokens_per_second_text() -> str:
        call_rates: list[str] = []
        for index, attempt in enumerate(attempts_list, start=1):
            if not isinstance(attempt, dict):
                continue
            latency = attempt.get("llm_latency_seconds")
            if not isinstance(latency, (int, float)) or float(latency) <= 0:
                continue
            total = attempt.get("total_tokens")
            completion = attempt.get("completion_tokens")
            if not isinstance(total, int):
                prompt = attempt.get("prompt_tokens")
                if isinstance(prompt, int) and isinstance(completion, int):
                    total = prompt + completion
            parts: list[str] = []
            if isinstance(total, int):
                parts.append(f"{total / float(latency):.1f} tokens/sec (total)")
            if isinstance(completion, int):
                parts.append(
                    f"{completion / float(latency):.1f} tokens/sec (completion)"
                )
            if parts:
                attempt_number = attempt.get("attempt", index)
                call_rates.append(
                    f"attempt {attempt_number}: " + ", ".join(parts)
                )
        if not call_rates:
            return "unavailable"
        return "; ".join(call_rates)

    tokens_per_second_text = _tokens_per_second_text()
    lines: list[str] = [
        "# Deflake Fix Report",
        "",
        "## Summary",
        "",
        f"- **Target:** {_inline_code(target)}",
        "- **Project root:** `.`",
        f"- **Branch:** {branch_text}",
        f"- **Status:** {status}",
        f"- **Fix type:** {fix_type}",
        f"- **Before failure rate:** {before_text}",
        f"- **After failure rate:** {after_text}",
        f"- **Attempts:** {attempts_text}",
        f"- **baseline full suite:** {baseline_suite_summary} (scope: `{baseline_scope}`)",
        f"- **after fix full suite:** {after_fix_suite_summary} (scope: `{after_fix_scope}`)",
        f"- **Confidence:** {confidence_note}",
        f"- **Rule of three upper bound:** {rule_of_three_text}",
        f"- **Time:** total LLM {float(llm_time_value):.2f}s; verification wall "
        f"{float(verification_wall_value):.2f}s; total elapsed "
        f"{float(total_elapsed_value):.2f}s; tokens/sec per LLM call: "
        f"{tokens_per_second_text}",
    ]
    if scenario_before:
        lines.append(f"- **scenario_before:** {scenario_before}")
    if scenario_after:
        lines.append(f"- **scenario_after:** {scenario_after}")
    if intended_changes:
        lines.append("- **intended_changes:**")
        for change in intended_changes:
            lines.append(f"  - {change}")
    if side_effects:
        lines.append("- **side_effects:**")
        for change in side_effects:
            lines.append(f"  - {change}")
    if isinstance(original_check, dict):
        fails_text = original_check.get("fails_on_original")
        if not isinstance(fails_text, str):
            fails_text = f"{original_check.get('failed', 0)}/{original_check.get('runs', 5)}"
        lines.append(
            f"- **Original-code check:** fails on original code: {fails_text}"
        )
    if changed_files:
        lines.append(
            "- **Changed files:** "
            + ", ".join(_inline_code(path) for path in changed_files)
        )

    if fix_type.lower() in ("test change", "app fix + test change"):
        lines.extend(
            [
                "",
                "> **Needs human review:** This fix changes test code. Confirm it "
                "addresses the root cause and does not weaken or skip the test.",
            ]
        )
    if assertion_modified:
        lines.extend(
            [
                "",
                "> **Assertion modified:** This patch changes an assert line or "
                "loosens a numeric threshold. Confirm the fix does not weaken the "
                "test.",
            ]
        )

    if removes_work:
        work_terms = primary.get("work_terms") if isinstance(primary, dict) else None
        terms_text = (
            ", ".join(str(item) for item in work_terms)
            if isinstance(work_terms, list) and work_terms
            else "sleep/delay/retry/wait/timeout"
        )
        lines.extend(
            [
                "",
                "> **Review warning (`removes_work: true`) — strong warning (WARNING):** This app patch "
                f"net-deletes lines mentioning {terms_text}. Confirm it preserves "
                "the required work and observable behavior instead of hiding the "
                "slow or failing path.",
            ]
        )

    if side_effects:
        lines.extend(
            [
                "",
                "> **Review warning (`side_effects`):** This fix reports observable "
                "side effects for other callers or tests: "
                + "; ".join(side_effects)
                + ". Confirm these changes are intentional and acceptable.",
            ]
        )

    final_attempt_index: int | None = None
    final_attempt: dict[str, Any] | None = None
    for index in range(len(attempts_list) - 1, -1, -1):
        candidate = attempts_list[index]
        if isinstance(candidate, dict):
            final_attempt_index = index
            final_attempt = candidate
            break
    final_masked = bool(
        final_attempt is not None and final_attempt.get("masks_failure_path")
    )
    earlier_masked_attempts = [
        attempt
        for index, attempt in enumerate(attempts_list)
        if index != final_attempt_index
        and isinstance(attempt, dict)
        and attempt.get("masks_failure_path")
    ]
    if final_masked and final_attempt is not None:
        terms = final_attempt.get("mask_terms")
        terms_text = (
            ", ".join(str(item) for item in terms)
            if isinstance(terms, list) and terms
            else "monkeypatch/mock/patch/seed/freeze"
        )
        lines.extend(
            [
                "",
                "> **WARNING — failure path masked (`masks_failure_path: true`):** "
                "The final test-change patch added "
                f"{terms_text} to mask the failing code path. This hides the failure "
                "instead of fixing it and must not be merged without human review.",
            ]
        )
    for attempt in earlier_masked_attempts:
        terms = attempt.get("mask_terms")
        terms_text = (
            ", ".join(str(item) for item in terms)
            if isinstance(terms, list) and terms
            else "monkeypatch/mock/patch/seed/freeze"
        )
        lines.extend(
            [
                "",
                f"> **Guardrail:** Attempt {attempt.get('attempt')} was rejected "
                f"for using a masked-failure pattern ({terms_text}); a retry followed.",
            ]
        )

    for attempt in attempts_list:
        if not isinstance(attempt, dict) or not attempt.get("removes_work_rejected"):
            continue
        work_terms = attempt.get("work_terms")
        terms_text = (
            ", ".join(str(item) for item in work_terms)
            if isinstance(work_terms, list) and work_terms
            else "sleep/delay/retry/wait/timeout"
        )
        lines.extend(
            [
                "",
                f"> **Guardrail:** Attempt {attempt.get('attempt')} was rejected "
                f"for removing or shortening simulated work ({terms_text}); a retry "
                "followed.",
            ]
        )

    if (
        fix_type.lower() in ("test change", "app fix + test change")
        and scenario_before
        and scenario_after
        and scenario_before != scenario_after
    ):
        lines.extend(
            [
                "",
                "> **Test now covers a narrower scenario:** "
                f"Before: {scenario_before} After: {scenario_after}",
            ]
        )

    if fix_suspect:
        fails_text = (
            str(original_check.get("fails_on_original"))
            if isinstance(original_check, dict)
            and original_check.get("fails_on_original") is not None
            else "unknown"
        )
        lines.extend(
            [
                "",
                "> **Suspect fix:** fails on original code: "
                f"{fails_text}. The modified test passed on the original unfixed "
                "code, so it may no longer detect the bug. Review this fix carefully.",
            ]
        )

    lines.extend(["", "## Diagnosis", ""])
    if diagnosis:
        lines.append(diagnosis)
    else:
        lines.append("No diagnosis was produced.")

    failure_excerpt = summary.get("failure_excerpt")
    lines.extend(["", "## Initial failure excerpt", ""])
    if isinstance(failure_excerpt, str) and failure_excerpt.strip():
        fence = "````" if "```" in failure_excerpt else "```"
        lines.extend([f"{fence}text", failure_excerpt.strip(), fence])
    else:
        lines.append("No assertion error excerpt was available.")

    patch_heading = (
        "## Proposed patch (not applied)" if edit_failed else "## Diff"
    )
    lines.extend(["", patch_heading, ""])
    if edit_failed:
        if edit_error:
            lines.extend([f"**Edit error:** {edit_error}", ""])
        lines.append(
            "No fix commit was created because the edit failed; see `edits.json` "
            "in the attempt directory."
        )
    else:
        diff_text = summary.get("diff")
        if isinstance(diff_text, str) and diff_text.strip():
            fence = "````" if "```" in diff_text else "```"
            lines.extend([f"{fence}diff", diff_text.rstrip(), fence])
        else:
            lines.append("No diff was produced.")

    lines.extend(["", "## Full suite", ""])

    def append_suite_details(label: str, record: dict[str, Any] | None) -> None:
        lines.extend([f"### {label}", ""])
        if not isinstance(record, dict):
            lines.append(f"{label} full suite was not run.")
            lines.append("")
            return
        lines.append(f"- **Result:** {_suite_result_label(record)}")
        lines.append(f"- **Scope:** {_inline_code(_suite_scope_text(record, summary))}")
        failed_tests = record.get("failed_tests")
        failed_names = (
            [str(item) for item in failed_tests]
            if isinstance(failed_tests, list)
            else []
        )
        lines.append(
            "- **Failed tests:** "
            + (
                ", ".join(_inline_code(name) for name in failed_names)
                if failed_names
                else "none"
            )
        )
        if label == "after fix":
            regressions = record.get("regressions")
            regression_names = (
                [str(item) for item in regressions]
                if isinstance(regressions, list)
                else []
            )
            lines.append(
                "- **Regressions:** "
                + (
                    ", ".join(_inline_code(name) for name in regression_names)
                    if regression_names
                    else "none"
                )
            )
        classifications = record.get("classifications")
        if isinstance(classifications, dict) and classifications:
            lines.append("- **Failure classification (5 reruns):**")
            for test_name in sorted(classifications):
                info = classifications[test_name]
                if not isinstance(info, dict):
                    continue
                lines.append(
                    f"  - {_inline_code(str(test_name))}: "
                    f"{_classification_summary(info)}"
                )
        log_file = record.get("log_file")
        if isinstance(log_file, str) and log_file:
            lines.append(
                f"- **Log:** {_inline_code(_relative_path(log_file, project_root))}"
            )
        lines.append("")

    append_suite_details("baseline", baseline_suite)
    append_suite_details("after fix", full_suite)
    attempt_classification_lines: list[str] = []
    for attempt in attempts_list:
        if not isinstance(attempt, dict):
            continue
        attempt_suite = attempt.get("full_suite")
        if not isinstance(attempt_suite, dict):
            continue
        classifications = attempt_suite.get("classifications")
        if not isinstance(classifications, dict) or not classifications:
            continue
        entries = []
        for test_name in sorted(classifications):
            info = classifications[test_name]
            if not isinstance(info, dict):
                continue
            entries.append(
                f"{_inline_code(str(test_name))}: {_classification_summary(info)}"
            )
        if entries:
            attempt_classification_lines.append(
                f"- **Attempt {attempt.get('attempt')} — Failure classification (5 reruns):** "
                + "; ".join(entries)
            )
    if attempt_classification_lines:
        lines.extend(["", "### failure classifications by attempt", ""])
        lines.extend(attempt_classification_lines)
    if lines and lines[-1] == "":
        lines.pop()

    lines.extend(["", "## Attempt history", ""])
    if attempts_list:
        lines.extend(
            [
                "| Attempt | Result | Full suite | Failure rate | Fix type | Model | LLM latency | Tokens (prompt/completion/total) | Total elapsed | Error | Diagnosis |",
                "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for index, attempt in enumerate(attempts_list, start=1):
            if not isinstance(attempt, dict):
                continue
            attempt_number = attempt.get("attempt", index)
            attempt_verification = attempt.get("verification")
            if attempt.get("masks_failure_path"):
                result = "Failed: masked path"
                rate_text = "not verified"
            elif isinstance(attempt_verification, dict):
                failed = attempt_verification.get("failed")
                if (
                    not isinstance(failed, int)
                    and isinstance(attempt_verification.get("passed"), int)
                    and isinstance(attempt_verification.get("runs"), int)
                ):
                    failed = attempt_verification["runs"] - attempt_verification["passed"]
                attempt_full_suite = attempt.get("full_suite")
                suite_regressions = (
                    attempt_full_suite.get("regressions")
                    if isinstance(attempt_full_suite, dict)
                    else None
                )
                if failed == 0:
                    if isinstance(suite_regressions, list) and suite_regressions:
                        result = "Failed: regression"
                    elif _attempt_succeeded(attempt):
                        result = "Fixed"
                    else:
                        result = "Failed"
                else:
                    result = "Still flaky"
                rate_text = _format_failure_rate(
                    attempt_verification.get("failure_rate"),
                    attempt_verification.get("failure_percentage"),
                    failed,
                    attempt_verification.get("runs"),
                )
            elif attempt.get("error"):
                result = "Patch error"
                rate_text = "not verified"
            else:
                result = "Not verified"
                rate_text = "not verified"

            attempt_fix_type, _ = _fix_type_for(attempt)
            diagnosis_cell = _table_cell(
                attempt["diagnosis"] if isinstance(attempt.get("diagnosis"), str) else "-",
                limit=180,
            )
            error_cell = _table_cell(_attempt_error_text(attempt), limit=400)
            cells = [
                str(attempt_number),
                result,
                _full_suite_status(attempt),
                rate_text,
                _table_cell(attempt_fix_type, limit=60),
                _table_cell(_format_model(attempt), limit=100),
                _format_duration(attempt.get("llm_latency_seconds")),
                _format_tokens(attempt),
                _format_duration(attempt.get("total_elapsed_seconds")),
                error_cell,
                diagnosis_cell,
            ]
            lines.append("| " + " | ".join(cells) + " |")
    else:
        lines.append("No fix attempts were needed.")

    lines.extend(
        [
            "",
            "## Reproduce",
            "",
            "Reproduce the original failure with:",
            "",
            "```bash",
            _reproduce_command(summary),
            "```",
        ]
    )

    lines.extend(["", "## Artifacts", ""])
    for label, key in (
        ("Output directory", "output_dir"),
        ("Summary", "summary_file"),
        ("Report", "report_file"),
    ):
        value = summary.get(key)
        if isinstance(value, str) and value:
            lines.append(
                f"- **{label}:** {_inline_code(_relative_path(value, project_root))}"
            )

    return "\n".join(lines).rstrip() + "\n"


def write_fix_report(summary: dict[str, Any], report_path: Path) -> Path:
    report_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = report_path.with_suffix(".md.tmp")
    temporary.write_text(render_fix_report(summary), encoding="utf-8")
    temporary.replace(report_path)
    return report_path
