from deflake.report import render_fix_report


def make_summary(*, fix_type="app fix") -> dict:
    return {
        "path": "/abs/project/demo/tests/test_flaky.py",
        "test": "test_counter_is_safe_for_concurrent_updates",
        "target": "demo/tests/test_flaky.py::test_counter_is_safe_for_concurrent_updates",
        "project_root": "/abs/project",
        "max_attempts": 5,
        "initial_runs": 50,
        "initial_failure_rate": 0.16,
        "initial_failure_percentage": 16.0,
        "initial_passed": 42,
        "initial_failed": 8,
        "failure_excerpt": "E       assert 1 == 2\nE        +  where 1 = Counter().value",
        "success": True,
        "fixed": True,
        "failure_rate": 0.0,
        "failure_percentage": 0.0,
        "failure_excerpt_initial": True,
        "output_dir": "/abs/project/.deflake/fixes/fix-1",
        "summary_file": "/abs/project/.deflake/fixes/fix-1/summary.json",
        "report_file": "/abs/project/.deflake/fixes/fix-1/report.md",
        "attempts": [
            {
                "attempt": 1,
                "diagnosis": "The read-modify-write is not atomic.",
                "fix_type": fix_type,
                "confidence": "The lock makes increments atomic.",
                "patch": "--- a/demo/app.py\n+++ b/demo/app.py\n@@ -1 +1 @@\n-old\n+new",
                "changed_files": ["demo/app.py"],
                "error": "boom: patch did not apply",
                "model": "auto",
                "served_model": "glm-5p3",
                "llm_latency_seconds": 1.234,
                "prompt_tokens": 100,
                "completion_tokens": 50,
                "total_tokens": 150,
                "total_elapsed_seconds": 12.5,
                "verification": None,
            },
            {
                "attempt": 2,
                "diagnosis": "The read-modify-write is not atomic.",
                "fix_type": fix_type,
                "confidence": "The lock makes increments atomic.",
                "patch": "--- a/demo/app.py\n+++ b/demo/app.py\n@@ -1 +1 @@\n-old\n+new",
                "changed_files": ["demo/app.py"],
                "error": None,
                "model": "auto",
                "served_model": "glm-5p3",
                "llm_latency_seconds": 1.234,
                "prompt_tokens": 100,
                "completion_tokens": 50,
                "total_tokens": 150,
                "total_elapsed_seconds": 15.5,
                "verification": {
                    "runs": 200,
                    "passed": 200,
                    "failed": 0,
                    "failure_rate": 0.0,
                    "failure_percentage": 0.0,
                },
            },
        ],
    }


def test_report_shows_failed_counts_fix_type_metadata_and_relative_paths() -> None:
    report = render_fix_report(make_summary(fix_type="app fix"))

    assert "**Fix type:** app fix" in report
    assert "**Before failure rate:** 16.0% (8/50 failed)" in report
    assert "**After failure rate:** 0.0% (0/200 failed)" in report
    assert "Needs human review" not in report
    assert "boom: patch did not apply" in report
    assert "auto (served: glm-5p3)" in report
    assert "1.23s" in report
    assert "100 / 50 / 150" in report
    assert "12.50s" in report
    assert "15.50s" in report
    assert "E       assert 1 == 2" in report
    assert "deflake run demo/tests/test_flaky.py test_counter_is_safe_for_concurrent_updates --runs 50" in report
    assert "/abs/project" not in report
    assert "`.deflake/fixes/fix-1/report.md`" in report


def test_report_warns_for_test_change_and_model_fix_type() -> None:
    report = render_fix_report(make_summary(fix_type="test change"))

    assert "**Fix type:** test change" in report
    assert "**Needs human review:**" in report
    assert "changes test code" in report


def test_report_infers_test_change_for_test_only_patch_without_fix_type() -> None:
    summary = make_summary()
    summary["attempts"][1]["fix_type"] = None
    summary["attempts"][1]["changed_files"] = ["demo/tests/test_flaky.py"]

    report = render_fix_report(summary)

    assert "**Fix type:** test change" in report
    assert "**Needs human review:**" in report
