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
        "diff": (
            "--- a/demo/app.py\n"
            "+++ b/demo/app.py\n"
            "@@ -1 +1 @@\n"
            "-old\n"
            "+new\n"
        ),
        "attempts": [
            {
                "attempt": 1,
                "diagnosis": "The read-modify-write is not atomic.",
                "fix_type": fix_type,
                "confidence": "The lock makes increments atomic.",
                "edits": [
                    {
                        "file": "demo/app.py",
                        "search": "old",
                        "replace": "new",
                    }
                ],
                "changed_files": ["demo/app.py"],
                "error": "boom: edit did not apply",
                "edit_failed": True,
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
                "edits": [
                    {
                        "file": "demo/app.py",
                        "search": "old",
                        "replace": "new",
                    }
                ],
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
    assert "boom: edit did not apply" in report
    assert "## Diff" in report
    assert "```diff" in report
    assert "-old" in report and "+new" in report
    assert "Search:" not in report
    assert "auto (served: glm-5p3)" in report
    assert "1.23s" in report
    assert "100 / 50 / 150" in report
    assert "12.50s" in report
    assert "15.50s" in report
    assert "E       assert 1 == 2" in report
    assert "deflake run demo/tests/test_flaky.py test_counter_is_safe_for_concurrent_updates --runs 50" in report
    assert "**Confidence:** High confidence" in report
    assert "1.5% upper bound at 95% confidence (rule of three: 3/200" in report
    assert "Assertion modified" not in report
    assert "/abs/project" not in report
    assert "`.deflake/fixes/fix-1/report.md`" in report


def test_report_warns_for_test_change_and_model_fix_type() -> None:
    report = render_fix_report(make_summary(fix_type="test change"))

    assert "**Fix type:** test change" in report
    assert "**Needs human review:**" in report
    assert "changes test code" in report
    assert "**Confidence:** Medium confidence" in report
    assert "capped at Medium for test changes" in report
    assert "High confidence" not in report


def test_report_lowers_confidence_for_small_verification_count() -> None:
    summary = make_summary()
    summary["attempts"][1]["verification"]["runs"] = 20
    summary["attempts"][1]["verification"]["passed"] = 20

    report = render_fix_report(summary)

    assert "**Confidence:** Low confidence" in report
    assert "15.0% upper bound at 95% confidence (rule of three: 3/20" in report


def test_report_labels_baseline_and_after_fix_full_suite_scope() -> None:
    summary = make_summary()
    summary["suite_scope"] = "demo/"
    summary["baseline_full_suite"] = {
        "passed": True,
        "failed_tests": [],
        "scope": "demo",
        "log_file": "/abs/project/.deflake/baseline.log",
    }
    summary["attempts"][1]["full_suite"] = {
        "passed": False,
        "failed_tests": ["demo/tests/test_x.py::test_regression"],
        "regressions": ["demo/tests/test_x.py::test_regression"],
        "scope": "demo",
        "log_file": "/abs/project/.deflake/after.log",
    }

    report = render_fix_report(summary)

    assert "**baseline full suite:** passed (scope: `demo/`)" in report
    assert "**after fix full suite:** failed (1 regression(s)) (scope: `demo/`)" in report
    assert "### baseline" in report
    assert "### after fix" in report
    assert "- **Scope:** `demo/`" in report
    assert "`demo/tests/test_x.py::test_regression`" in report
    assert "`.deflake/baseline.log`" in report
    assert "`.deflake/after.log`" in report
    assert "/abs/project" not in report


def test_report_warns_when_test_change_narrows_scenario() -> None:
    summary = make_summary(fix_type="test change")
    summary["attempts"][1]["scenario_before"] = "cache hits and cache misses"
    summary["attempts"][1]["scenario_after"] = "cache hits only"

    report = render_fix_report(summary)

    assert "**Needs human review:**" in report
    assert "Test now covers a narrower scenario" in report
    assert "- **scenario_before:** cache hits and cache misses" in report
    assert "- **scenario_after:** cache hits only" in report


def test_report_labels_mixed_app_and_test_change_and_caps_confidence() -> None:
    summary = make_summary(fix_type="app fix + test change")

    report = render_fix_report(summary)

    assert "**Fix type:** app fix + test change" in report
    assert "**Needs human review:**" in report
    assert "**Confidence:** Medium confidence" in report
    assert "capped at Medium for test changes" in report


def test_report_shows_original_code_check_and_suspect_warning() -> None:
    summary = make_summary(fix_type="test change")
    summary["attempts"][1]["scenario_before"] = "before"
    summary["attempts"][1]["scenario_after"] = "after"
    summary["attempts"][1]["original_code_check"] = {
        "runs": 5,
        "failed": 5,
        "passed": 0,
        "fails_on_original": "5/5",
        "fix_suspect": False,
    }

    report = render_fix_report(summary)
    assert "fails on original code: 5/5" in report
    assert "Suspect fix" not in report

    summary["attempts"][1]["original_code_check"]["fails_on_original"] = "0/5"
    summary["attempts"][1]["original_code_check"]["failed"] = 0
    summary["attempts"][1]["original_code_check"]["passed"] = 5
    summary["attempts"][1]["original_code_check"]["fix_suspect"] = True
    summary["attempts"][1]["fix_suspect"] = True
    report = render_fix_report(summary)
    assert "fails on original code: 0/5" in report
    assert "**Suspect fix:**" in report


def test_report_does_not_warn_when_scenarios_match() -> None:
    summary = make_summary(fix_type="test change")
    summary["attempts"][1]["scenario_before"] = "same scenario"
    summary["attempts"][1]["scenario_after"] = "same scenario"

    report = render_fix_report(summary)

    assert "Test now covers a narrower scenario" not in report


def test_report_warns_and_caps_confidence_when_work_is_removed() -> None:
    summary = make_summary(fix_type="app fix")
    summary["attempts"][1]["removes_work"] = True
    summary["attempts"][1]["work_terms"] = ["sleep"]

    report = render_fix_report(summary)

    assert "removes_work: true" in report
    assert "**Review warning" in report
    assert "**Confidence:** Medium confidence" in report
    assert "capped at Medium because removes_work is true" in report


def test_report_shows_known_flaky_full_suite_without_failed_label() -> None:
    summary = make_summary(fix_type="app fix")
    summary["attempts"][1]["full_suite"] = {
        "passed": False,
        "failed_tests": ["demo/tests/test_flaky.py::test_timing"],
        "regressions": [],
        "classifications": {
            "demo/tests/test_flaky.py::test_timing": {
                "classification": "flaky",
                "runs": 5,
                "passed": 3,
                "failed": 2,
                "baseline": {
                    "classification": "pass",
                    "runs": 5,
                    "passed": 5,
                    "failed": 0,
                },
            }
        },
        "scope": "demo",
    }

    report = render_fix_report(summary)

    assert (
        "Full suite: 1 known-flaky test(s), no regressions" in report
    )
    assert "**after fix full suite:** failed" not in report
    assert "**after fix full suite:** Full suite: 1 known-flaky test(s), no regressions" in report
    assert "after fix: flaky (3/5 passed); baseline: pass (5/5 passed)" in report


def test_report_guardrail_for_earlier_masked_attempt() -> None:
    summary = make_summary()
    summary["masks_failure_path"] = True
    summary["attempts"][0]["masks_failure_path"] = True
    summary["attempts"][0]["mask_terms"] = ["monkeypatch"]

    report = render_fix_report(summary)

    assert "**Guardrail:**" in report
    assert "monkeypatch" in report
    assert "a retry followed" in report
    assert "WARNING — failure path masked" not in report


def test_report_strong_warning_when_final_attempt_is_masked() -> None:
    summary = make_summary()
    summary["masks_failure_path"] = True
    summary["attempts"][1]["masks_failure_path"] = True
    summary["attempts"][1]["mask_terms"] = ["monkeypatch"]

    report = render_fix_report(summary)

    assert "WARNING — failure path masked" in report
    assert "masks_failure_path: true" in report
    assert "monkeypatch" in report


def test_report_shows_intended_changes_without_capping_confidence() -> None:
    summary = make_summary(fix_type="app fix")
    summary["attempts"][1]["intended_changes"] = [
        "cache reads no longer block behind refresh"
    ]

    report = render_fix_report(summary)

    assert "- **intended_changes:**" in report
    assert "cache reads no longer block behind refresh" in report
    assert "Review warning (`side_effects`)" not in report
    assert "**Confidence:** High confidence" in report


def test_report_shows_side_effects_and_caps_confidence() -> None:
    summary = make_summary(fix_type="app fix")
    summary["attempts"][1]["intended_changes"] = [
        "cache reads no longer block behind refresh"
    ]
    summary["attempts"][1]["side_effects"] = [
        "get() on a cache miss is no longer slow"
    ]

    report = render_fix_report(summary)

    assert "- **intended_changes:**" in report
    assert "cache reads no longer block behind refresh" in report
    assert "- **side_effects:**" in report
    assert "get() on a cache miss is no longer slow" in report
    assert "Review warning (`side_effects`)" in report
    assert "**Confidence:** Medium confidence" in report
    assert "capped at Medium because side_effects is not empty" in report


def test_report_summary_has_time_line() -> None:
    summary = make_summary()
    report = render_fix_report(summary)

    assert "**Time:** total LLM 2.47s; verification wall 0.00s; total elapsed 28.00s" in report
    assert "tokens/sec per LLM call:" in report
    assert "attempt 1: 121.6 tokens/sec (total), 40.5 tokens/sec (completion)" in report
    assert "attempt 2: 121.6 tokens/sec (total), 40.5 tokens/sec (completion)" in report


def test_report_warns_when_patch_modifies_assertion() -> None:
    summary = make_summary()
    summary["attempts"][1]["edits"] = [
        {
            "file": "demo/tests/test_flaky.py",
            "search": "    assert elapsed < 0.04",
            "replace": "    assert elapsed < 0.05",
        }
    ]

    report = render_fix_report(summary)

    assert "**Assertion modified:**" in report
    assert "assert line or loosens a numeric threshold" in report


def test_report_labels_failed_edit_as_proposed_patch_not_applied() -> None:
    summary = make_summary(fix_type="app fix")
    failed_attempt = summary["attempts"][0]
    failed_attempt["diagnosis"] = "The lock is held too long."
    failed_attempt["error"] = "edit for demo/app.py failed: search snippet not found"
    failed_attempt["edits"] = [
        {
            "file": "demo/app.py",
            "search": "not-present",
            "replace": "replacement",
        }
    ]
    summary["attempts"] = [failed_attempt]
    summary["success"] = False
    summary["fixed"] = False

    report = render_fix_report(summary)

    assert "## Proposed patch (not applied)" in report
    assert "**Edit error:** edit for demo/app.py failed: search snippet not found" in report
    diagnosis_section = report.split("## Diagnosis", 1)[1].split("##", 1)[0]
    assert "The lock is held too long." in diagnosis_section
    assert "search snippet not found" not in diagnosis_section


def test_report_infers_test_change_for_test_only_patch_without_fix_type() -> None:
    summary = make_summary()
    summary["attempts"][1]["fix_type"] = None
    summary["attempts"][1]["changed_files"] = ["demo/tests/test_flaky.py"]

    report = render_fix_report(summary)

    assert "**Fix type:** test change" in report
    assert "**Needs human review:**" in report
