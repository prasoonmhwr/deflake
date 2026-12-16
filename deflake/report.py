from __future__ import annotations

from pathlib import Path
from typing import Any


def _format_failure_rate(
    rate: Any,
    percentage: Any = None,
    passed: Any = None,
    runs: Any = None,
) -> str:
    if not isinstance(rate, (int, float)):
        return "not available"
    if not isinstance(percentage, (int, float)):
        percentage = rate * 100
    text = f"{percentage:.1f}%"
    if isinstance(passed, int) and isinstance(runs, int):
        text += f" ({passed}/{runs})"
    return text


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
            and verification.get("failed") == 0
            and isinstance(verification.get("failure_rate"), (int, float))
        ):
            fixed_attempts.append(attempt)
    if fixed_attempts:
        return fixed_attempts[-1]

    patched_attempts = [
        attempt
        for attempt in attempts
        if isinstance(attempt.get("patch"), str) and attempt["patch"].strip()
    ]
    if patched_attempts:
        return patched_attempts[-1]
    return attempts[-1]


def render_fix_report(summary: dict[str, Any]) -> str:
    target = str(summary.get("target") or "")
    project_root = str(summary.get("project_root") or "")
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
    initial_passed = summary.get("initial_passed")
    initial_runs = summary.get("initial_runs")
    if initial_percentage is None and isinstance(initial_rate, (int, float)):
        initial_percentage = initial_rate * 100
    before_text = _format_failure_rate(
        initial_rate,
        initial_percentage,
        initial_passed,
        initial_runs,
    )

    if summary.get("already_passing"):
        after_text = _format_failure_rate(
            0.0,
            0.0,
            initial_passed if isinstance(initial_passed, int) else None,
            initial_runs if isinstance(initial_runs, int) else None,
        )
    elif isinstance(verification, dict):
        after_text = _format_failure_rate(
            verification.get("failure_rate"),
            verification.get("failure_percentage"),
            verification.get("passed"),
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

    diagnosis = ""
    patch = ""
    changed_files: list[str] = []
    if primary is not None:
        if isinstance(primary.get("diagnosis"), str):
            diagnosis = primary["diagnosis"].strip()
        if isinstance(primary.get("patch"), str):
            patch = primary["patch"].strip()
        changed = primary.get("changed_files")
        if isinstance(changed, list):
            changed_files = [str(item) for item in changed]

    lines: list[str] = [
        "# Deflake Fix Report",
        "",
        "## Summary",
        "",
        f"- **Target:** {_inline_code(target)}",
        f"- **Project root:** {_inline_code(project_root)}",
        f"- **Status:** {status}",
        f"- **Before failure rate:** {before_text}",
        f"- **After failure rate:** {after_text}",
        f"- **Attempts:** {attempts_text}",
    ]
    if changed_files:
        lines.append(
            "- **Changed files:** "
            + ", ".join(_inline_code(path) for path in changed_files)
        )
    lines.extend(["", "## Diagnosis", ""])
    if diagnosis:
        lines.append(diagnosis)
    elif primary is not None and primary.get("error"):
        lines.append(f"No diagnosis was produced. Last error: {primary['error']}")
    else:
        lines.append("No diagnosis was produced.")

    if primary is not None and primary.get("error") and diagnosis:
        lines.extend(["", f"Patch/application error: {primary['error']}"])

    lines.extend(["", "## Diff", ""])
    if patch:
        fence = "````" if "```" in patch else "```"
        lines.extend([f"{fence}diff", patch, fence])
    else:
        lines.append("No patch was produced.")

    lines.extend(["", "## Attempt history", ""])
    if attempts_list:
        lines.extend(
            [
                "| Attempt | Result | Failure rate | Diagnosis / error |",
                "| --- | --- | --- | --- |",
            ]
        )
        for index, attempt in enumerate(attempts_list, start=1):
            if not isinstance(attempt, dict):
                continue
            attempt_number = attempt.get("attempt", index)
            attempt_verification = attempt.get("verification")
            if isinstance(attempt_verification, dict):
                failed = attempt_verification.get("failed")
                if failed == 0:
                    result = "Fixed"
                else:
                    result = "Still flaky"
                rate_text = _format_failure_rate(
                    attempt_verification.get("failure_rate"),
                    attempt_verification.get("failure_percentage"),
                    attempt_verification.get("passed"),
                    attempt_verification.get("runs"),
                )
            elif attempt.get("error"):
                result = "Patch error"
                rate_text = "not verified"
            else:
                result = "Not verified"
                rate_text = "not verified"

            notes_parts = []
            if isinstance(attempt.get("diagnosis"), str) and attempt["diagnosis"].strip():
                notes_parts.append(attempt["diagnosis"].strip())
            if isinstance(attempt.get("error"), str) and attempt["error"].strip():
                notes_parts.append(f"Error: {attempt['error'].strip()}")
            notes = _table_cell("; ".join(notes_parts) or "-")
            lines.append(
                f"| {attempt_number} | {result} | {rate_text} | {notes} |"
            )
    else:
        lines.append("No fix attempts were needed.")

    lines.extend(["", "## Artifacts", ""])
    output_dir = summary.get("output_dir")
    summary_file = summary.get("summary_file")
    report_file = summary.get("report_file")
    if output_dir:
        lines.append(f"- **Output directory:** {_inline_code(str(output_dir))}")
    if summary_file:
        lines.append(f"- **Summary:** {_inline_code(str(summary_file))}")
    if report_file:
        lines.append(f"- **Report:** {_inline_code(str(report_file))}")

    return "\n".join(lines).rstrip() + "\n"


def write_fix_report(summary: dict[str, Any], report_path: Path) -> Path:
    report_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = report_path.with_suffix(".md.tmp")
    temporary.write_text(render_fix_report(summary), encoding="utf-8")
    temporary.replace(report_path)
    return report_path
