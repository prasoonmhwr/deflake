import json
import os
import subprocess
from pathlib import Path

from deflake.cli import main
from deflake.fixer import (
    _full_suite_with_regressions,
    classify_failed_tests,
    resolve_full_suite_scope,
)
from deflake.isolation import branch_name_for_target
from deflake.llm import LLMResponse, parse_patch_response
from deflake.patch import PatchError, apply_edits


def make_edit(path: str, old: str, new: str) -> dict[str, str]:
    return {"file": path, "search": old, "replace": new}


def install_fake_docker(bin_dir: Path, monkeypatch, flaky_file: Path) -> None:
    bin_dir.mkdir()
    script = bin_dir / "docker"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import os\n"
        "import sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "if args and args[0] == 'run':\n"
        "    mount = next((a for a in args if a.startswith('type=bind,source=')), '')\n"
        "    source = mount.split('source=', 1)[1].split(',', 1)[0] if mount else os.environ['FAKE_FLAKY_FILE']\n"
        "    relative = os.environ.get('FAKE_FLAKY_RELATIVE', Path(os.environ['FAKE_FLAKY_FILE']).name)\n"
        "    contents = (Path(source) / relative).read_text()\n"
        "    target = args[-1] if args[-1] != '-q' else None\n"
        "    if target is not None:\n"
        "        if 'test_other' in target and 'REGRESSION = True' in contents:\n"
        "            print('FAILED test_demo.py::test_other')\n"
        "            sys.exit(1)\n"
        "        if 'FIXED = True' in contents:\n"
        "            print('1 passed')\n"
        "            sys.exit(0)\n"
        "        print('FAILED test_demo.py::test_flaky')\n"
        "        print('E       assert BROKEN')\n"
        "        sys.exit(1)\n"
        "    if 'REGRESSION = True' in contents:\n"
        "        print('FAILED test_demo.py::test_other')\n"
        "        sys.exit(1)\n"
        "    print('2 passed')\n"
        "    sys.exit(0)\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("FAKE_FLAKY_FILE", str(flaky_file))
    monkeypatch.setenv("FAKE_FLAKY_RELATIVE", flaky_file.name)
    monkeypatch.setenv("FIREWORKS_API_KEY", "fw_test_key")
    monkeypatch.delenv("DEFLAKE_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("DEFLAKE_CONFIG", raising=False)


def make_project(tmp_path: Path) -> tuple[Path, Path]:
    project = tmp_path / "project"
    project.mkdir()
    test_file = project / "test_demo.py"
    test_file.write_text(
        "BROKEN = True\n"
        "def test_flaky():\n"
        "    assert BROKEN\n",
        encoding="utf-8",
    )
    return project, test_file


def test_fix_applies_patch_and_verifies_until_zero_failures(
    tmp_path, monkeypatch, capsys
) -> None:
    project, test_file = make_project(tmp_path)
    install_fake_docker(tmp_path / "bin", monkeypatch, test_file)
    old = test_file.read_text(encoding="utf-8")
    new = old.replace("BROKEN = True", "FIXED = True")
    edit = make_edit("test_demo.py", old, new)
    calls: list[str] = []

    def fake_generate(system_prompt, user_prompt, config):
        calls.append(user_prompt)
        payload = json.dumps(
            {
                "diagnosis": "The flag is still broken.",
                "fix_type": "app fix",
                "confidence": "The lock removes the race.",
                "edits": [edit],
            }
        )
        return LLMResponse(
            payload,
            model="auto",
            served_model="glm-5p3",
            prompt_tokens=120,
            completion_tokens=80,
            total_tokens=200,
            llm_latency_seconds=1.25,
        )

    monkeypatch.setattr("deflake.fixer.generate_patch", fake_generate)
    output_dir = tmp_path / "fixes"

    exit_code = main(
        [
            "fix",
            str(test_file),
            "test_flaky",
            "--runs",
            "4",
            "--attempts",
            "2",
            "--initial-runs",
            "3",
            "--quiet",
            "--output-dir",
            str(output_dir),
        ]
    )

    assert exit_code == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    summary = json.loads(captured.out)
    assert summary["success"] is True
    assert summary["fixed"] is True
    assert summary["failure_rate"] == 0.0
    assert summary["failure_percentage"] == 0.0
    assert summary["initial_failure_rate"] == 1.0
    assert len(summary["attempts"]) == 1
    assert len(calls) == 1

    attempt = summary["attempts"][0]
    assert attempt["diagnosis"] == "The flag is still broken."
    assert attempt["edits"] == [edit]
    assert attempt["edit_failed"] is False
    assert attempt["changed_files"] == ["test_demo.py"]
    assert attempt["model_fix_type"] == "app fix"
    assert attempt["fix_type"] == "test change"
    assert attempt["model"] == "auto"
    assert attempt["served_model"] == "glm-5p3"
    assert attempt["llm_latency_seconds"] == 1.25
    assert attempt["prompt_tokens"] == 120
    assert attempt["completion_tokens"] == 80
    assert attempt["total_tokens"] == 200
    assert isinstance(attempt["total_elapsed_seconds"], float)
    assert attempt["verification"]["runs"] == 4
    assert attempt["verification"]["passed"] == 4
    assert attempt["verification"]["failed"] == 0
    assert attempt["verification"]["failure_rate"] == 0.0
    assert attempt["full_suite"]["passed"] is True
    assert attempt["full_suite"]["regressions"] == []
    assert attempt["success"] is True
    assert test_file.read_text(encoding="utf-8") == old
    isolated_file = Path(summary["output_dir"]) / "isolated-project" / "test_demo.py"
    assert isolated_file.read_text(encoding="utf-8") == new
    assert "assert BROKEN" in calls[0]
    assert "## test_demo.py" in calls[0]
    assert "E       assert BROKEN" in summary["failure_excerpt"]

    attempt_dir = Path(summary["output_dir"]) / "attempt-01"
    assert (attempt_dir / "prompt.txt").is_file()
    assert (attempt_dir / "response.txt").is_file()
    assert (attempt_dir / "edits.json").is_file()
    assert (attempt_dir / "backup" / "test_demo.py").read_text(encoding="utf-8") == old
    assert (Path(summary["output_dir"]) / "summary.json").is_file()

    report_file = Path(summary["report_file"])
    assert report_file.is_file()
    report = report_file.read_text(encoding="utf-8")
    assert "# Deflake Fix Report" in report
    assert "**Status:** Fixed" in report
    assert summary["branch"].startswith("deflake/test_flaky-")
    assert "**Branch:** `" + summary["branch"] + "`" in report
    assert "**Fix type:** test change" in report
    assert "**Before failure rate:** 100.0% (3/3 failed)" in report
    assert "**After failure rate:** 0.0% (0/4 failed)" in report
    assert "**Needs human review:**" in report
    assert "**baseline full suite:** passed (scope: `.`)" in report
    assert "**after fix full suite:** passed (scope: `.`)" in report
    assert "## Full suite" in report
    assert "### baseline" in report
    assert "### after fix" in report
    assert "**Result:** passed" in report
    assert "The flag is still broken." in report
    assert "## Diff" in report
    assert "--- a/test_demo.py" in report
    assert "+FIXED = True" in report
    assert "Search:" not in report
    assert "## Initial failure excerpt" in report
    assert "E       assert BROKEN" in report
    assert "**Confidence:**" in report
    assert "The lock removes the race." in report
    assert "| Attempt | Result | Full suite | Failure rate | Fix type | Model | LLM latency | Tokens (prompt/completion/total) | Total elapsed | Error | Diagnosis |" in report
    assert "auto (served: glm-5p3)" in report
    assert "1.25s" in report
    assert "120 / 80 / 200" in report
    assert "deflake run test_demo.py test_flaky --runs 3" in report
    assert str(tmp_path) not in report


def test_fix_retry_prompt_includes_edit_error_and_current_file_contents(
    tmp_path, monkeypatch, capsys
) -> None:
    project, test_file = make_project(tmp_path)
    install_fake_docker(tmp_path / "bin", monkeypatch, test_file)
    old = test_file.read_text(encoding="utf-8")
    new = old.replace("BROKEN = True", "FIXED = True")
    edit = make_edit("test_demo.py", old, new)
    calls: list[str] = []

    def fake_generate(system_prompt, user_prompt, config):
        calls.append(user_prompt)
        if len(calls) == 1:
            return json.dumps(
                {
                    "diagnosis": "bad edit",
                    "edits": [
                        {
                            "file": "test_demo.py",
                            "search": "NOT PRESENT IN FILE",
                            "replace": "replacement",
                        }
                    ],
                }
            )
        return json.dumps({"diagnosis": "make it fixed", "edits": [edit]})

    monkeypatch.setattr("deflake.fixer.generate_patch", fake_generate)

    exit_code = main(
        [
            "fix",
            str(test_file),
            "test_flaky",
            "--runs",
            "2",
            "--attempts",
            "2",
            "--initial-runs",
            "1",
            "--quiet",
            "--output-dir",
            str(tmp_path / "fixes"),
        ]
    )

    assert exit_code == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["success"] is True
    assert len(summary["attempts"]) == 2
    assert summary["attempts"][0]["error"] is not None
    assert summary["attempts"][0]["edit_failed"] is True
    assert "not found" in summary["attempts"][0]["error"]
    assert summary["attempts"][0]["verification"] is None
    assert summary["attempts"][1]["changed_files"] == ["test_demo.py"]
    assert summary["attempts"][1]["verification"]["failure_rate"] == 0.0
    assert "Previous attempts" in calls[1]
    assert "Edit/application error" in calls[1]
    assert "not found" in calls[1]
    assert "BROKEN = True" in calls[1]
    assert "## test_demo.py" in calls[1]
    second_prompt = (
        Path(summary["output_dir"]) / "attempt-02" / "prompt.txt"
    ).read_text(encoding="utf-8")
    assert "search snippet not found" in second_prompt
    assert "BROKEN = True" in second_prompt
    assert "## test_demo.py" in second_prompt
    report = Path(summary["report_file"]).read_text(encoding="utf-8")
    assert summary["attempts"][0]["error"] in report
    assert "not found" in report


def test_fix_stops_after_max_attempts_with_nonzero_exit(
    tmp_path, monkeypatch, capsys
) -> None:
    project, test_file = make_project(tmp_path)
    install_fake_docker(tmp_path / "bin", monkeypatch, test_file)
    old = test_file.read_text(encoding="utf-8")
    noop = old + "# no-op\n"
    edit = make_edit("test_demo.py", old, noop)
    calls: list[str] = []

    def fake_generate(system_prompt, user_prompt, config):
        calls.append(user_prompt)
        return json.dumps(
            {
                "diagnosis": "still guessing",
                "edits": [edit] if len(calls) == 1 else [],
            }
        )

    monkeypatch.setattr("deflake.fixer.generate_patch", fake_generate)

    exit_code = main(
        [
            "fix",
            str(test_file),
            "test_flaky",
            "--runs",
            "2",
            "--attempts",
            "2",
            "--initial-runs",
            "1",
            "--quiet",
            "--output-dir",
            str(tmp_path / "fixes"),
        ]
    )

    assert exit_code == 1
    summary = json.loads(capsys.readouterr().out)
    assert summary["success"] is False
    assert summary["fixed"] is False
    assert summary["failure_rate"] == 1.0
    assert len(summary["attempts"]) == 2
    assert summary["attempts"][0]["verification"]["failure_rate"] == 1.0
    assert summary["attempts"][1]["error"] == "LLM returned no edits"


def test_fix_uses_git_worktree_branch_and_retries_regressions(
    tmp_path, monkeypatch, capsys
) -> None:
    project, test_file = make_project(tmp_path)
    install_fake_docker(tmp_path / "bin", monkeypatch, test_file)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=project, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=project, check=True)
    subprocess.run(["git", "add", "."], cwd=project, check=True)
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "commit", "-q", "-m", "initial"],
        cwd=project,
        check=True,
    )

    old = test_file.read_text(encoding="utf-8")
    new_with_regression = (
        "FIXED = True\n"
        "REGRESSION = True\n"
        "def test_flaky():\n"
        "    assert FIXED\n"
    )
    final_content = (
        "FIXED = True\n"
        "def test_flaky():\n"
        "    assert FIXED\n"
    )
    edit_one = make_edit("test_demo.py", old, new_with_regression)
    edit_two = make_edit("test_demo.py", new_with_regression, final_content)
    calls: list[str] = []

    def fake_generate(system_prompt, user_prompt, config):
        calls.append(user_prompt)
        if len(calls) == 1:
            return json.dumps(
                {
                    "diagnosis": "First attempt fixes target but breaks another test.",
                    "fix_type": "app fix",
                    "edits": [edit_one],
                }
            )
        return json.dumps(
            {
                "diagnosis": "Second attempt removes the regression.",
                "fix_type": "app fix",
                "edits": [edit_two],
            }
        )

    monkeypatch.setattr("deflake.fixer.generate_patch", fake_generate)

    exit_code = main(
        [
            "fix",
            str(test_file),
            "test_flaky",
            "--runs",
            "2",
            "--attempts",
            "2",
            "--initial-runs",
            "1",
            "--quiet",
            "--output-dir",
            str(tmp_path / "fixes"),
        ]
    )

    assert exit_code == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["success"] is True
    assert summary["branch"].startswith("deflake/test_flaky-")
    assert "deflake/test_flaky-" in summary["branch"]
    branch_name = summary["branch"]
    assert summary["isolation"] == "git-worktree"
    assert len(summary["attempts"]) == 2
    assert len(calls) == 2

    first, second = summary["attempts"]
    assert first["verification"]["failed"] == 0
    assert first["full_suite"]["passed"] is False
    assert first["full_suite"]["regressions"] == ["test_demo.py::test_other"]
    assert (
        first["full_suite"]["classifications"]["test_demo.py::test_other"][
            "classification"
        ]
        == "consistent-fail"
    )
    assert first["success"] is False
    assert first["commit"]
    assert second["verification"]["failed"] == 0
    assert second["full_suite"]["passed"] is True
    assert second["full_suite"]["regressions"] == []
    assert second["success"] is True
    assert second["commit"]
    assert "Full test suite: failed." in calls[1]
    assert "Regressions: test_demo.py::test_other" in calls[1]

    assert test_file.read_text(encoding="utf-8") == old
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=project,
        check=True,
        capture_output=True,
        text=True,
    )
    assert status.stdout == ""
    branches = subprocess.run(
        ["git", "branch", "--list", branch_name],
        cwd=project,
        check=True,
        capture_output=True,
        text=True,
    )
    assert branch_name in branches.stdout
    branch_file = subprocess.run(
        ["git", "show", f"{branch_name}:test_demo.py"],
        cwd=project,
        check=True,
        capture_output=True,
        text=True,
    )
    assert branch_file.stdout == final_content
    worktrees = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=project,
        check=True,
        capture_output=True,
        text=True,
    )
    assert worktrees.stdout.count("worktree ") == 1

    report = Path(summary["report_file"]).read_text(encoding="utf-8")
    assert "**Branch:** `" + branch_name + "`" in report
    assert "## Full suite" in report
    assert "### baseline" in report
    assert "### after fix" in report
    assert "Failed: regression" in report
    assert "Regressed" in report
    assert "test_demo.py::test_other" in report
    assert "Failure classification (5 reruns)" in report
    assert "consistent-fail (0/5 passed)" in report
    assert "diff --git a/test_demo.py b/test_demo.py" in report
    assert "Search:" not in report
    attempt_two_dir = Path(summary["output_dir"]) / "attempt-02"
    assert (attempt_two_dir / "edits.json").is_file()


def test_fix_mixed_change_checks_original_code_and_shows_scenarios(
    tmp_path, monkeypatch, capsys
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    app_file = project / "app.py"
    test_file = project / "test_demo.py"
    old_app = "BROKEN = True\n"
    new_app = "BROKEN = True\nFIXED = True\n"
    old_test = "from app import BROKEN\n\ndef test_flaky():\n    assert BROKEN\n"
    new_test = "from app import BROKEN, FIXED\n\ndef test_flaky():\n    assert BROKEN and FIXED\n"
    app_file.write_text(old_app, encoding="utf-8")
    test_file.write_text(old_test, encoding="utf-8")
    install_fake_docker(tmp_path / "bin", monkeypatch, app_file)
    edits = [
        make_edit("app.py", old_app, new_app),
        make_edit("test_demo.py", old_test, new_test),
    ]

    def fake_generate(system_prompt, user_prompt, config):
        return json.dumps(
            {
                "diagnosis": "The app lacks the fixed flag and the test is updated.",
                "fix_type": "app fix",
                "scenario_before": "original scenario",
                "scenario_after": "updated scenario",
                "edits": edits,
            }
        )

    monkeypatch.setattr("deflake.fixer.generate_patch", fake_generate)

    exit_code = main(
        [
            "fix",
            str(test_file),
            "test_flaky",
            "--runs",
            "2",
            "--attempts",
            "1",
            "--initial-runs",
            "1",
            "--quiet",
            "--output-dir",
            str(tmp_path / "fixes"),
        ]
    )

    assert exit_code == 0
    summary = json.loads(capsys.readouterr().out)
    attempt = summary["attempts"][0]
    assert attempt["fix_type"] == "app fix + test change"
    assert attempt["original_code_check"]["fails_on_original"] == "5/5"
    assert attempt["fix_suspect"] is False

    report = Path(summary["report_file"]).read_text(encoding="utf-8")
    assert "**Fix type:** app fix + test change" in report
    assert "**Needs human review:**" in report
    assert "fails on original code: 5/5" in report
    assert "- **scenario_before:** original scenario" in report
    assert "- **scenario_after:** updated scenario" in report
    assert "## Diff" in report
    assert "--- a/app.py" in report
    assert "Search:" not in report


def test_fix_snapshots_dirty_working_tree_as_base_commit(
    tmp_path, monkeypatch, capsys
) -> None:
    project, test_file = make_project(tmp_path)
    install_fake_docker(tmp_path / "bin", monkeypatch, test_file)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=project, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=project, check=True)
    subprocess.run(["git", "add", "."], cwd=project, check=True)
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "commit", "-q", "-m", "initial"],
        cwd=project,
        check=True,
    )
    (project / "dirty.txt").write_text("uncommitted local notes\n", encoding="utf-8")

    old = test_file.read_text(encoding="utf-8")
    new = old.replace("BROKEN = True", "FIXED = True")
    edit = make_edit("test_demo.py", old, new)

    def fake_generate(system_prompt, user_prompt, config):
        return json.dumps(
            {
                "diagnosis": "Fix the flag.",
                "fix_type": "app fix",
                "edits": [edit],
            }
        )

    monkeypatch.setattr("deflake.fixer.generate_patch", fake_generate)

    exit_code = main(
        [
            "fix",
            str(test_file),
            "test_flaky",
            "--runs",
            "2",
            "--attempts",
            "1",
            "--initial-runs",
            "1",
            "--quiet",
            "--output-dir",
            str(tmp_path / "fixes"),
        ]
    )

    assert exit_code == 0
    captured = capsys.readouterr()
    assert "working tree is dirty" in captured.err
    summary = json.loads(captured.out)
    assert summary["working_tree_dirty"] is True
    snapshot = summary["snapshot_commit"]
    assert snapshot
    assert summary["base_commit"] == snapshot
    subject = subprocess.run(
        ["git", "show", "-s", "--format=%s", snapshot],
        cwd=project,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert subject == "deflake: working-tree snapshot"
    assert "dirty.txt" not in str(summary.get("diff") or "")
    branch_name = summary["branch"]
    dirty_in_branch = subprocess.run(
        ["git", "show", f"{branch_name}:dirty.txt"],
        cwd=project,
        check=True,
        capture_output=True,
        text=True,
    )
    assert dirty_in_branch.stdout == "uncommitted local notes\n"
    assert "dirty.txt" not in Path(summary["report_file"]).read_text(encoding="utf-8")


def test_patch_rejects_paths_outside_project(tmp_path) -> None:
    root = tmp_path / "inside"
    root.mkdir()
    edits = [
        {
            "file": "../outside.py",
            "search": "old",
            "replace": "new",
        }
    ]
    try:
        apply_edits(edits, root)
    except PatchError as exc:
        assert "parent-directory" in str(exc)
    else:
        raise AssertionError("expected edit to be rejected")


def test_branch_name_contains_run_id_instead_of_numeric_suffix() -> None:
    name = branch_name_for_target(
        "demo/tests/test_flaky.py::test_flaky",
        run_id="20261217T142858Z-abcd1234",
    )
    assert name == "deflake/test_flaky-20261217T142858Z-abcd1234"
    generated = branch_name_for_target("demo/tests/test_flaky.py::test_flaky")
    assert generated.startswith("deflake/test_flaky-")
    assert not generated.endswith("-2")


def test_classify_failed_tests_labels_pass_flaky_and_consistent_fail(
    tmp_path, monkeypatch
) -> None:
    outcomes = {
        "test_pass.py::test_a": (5, 0),
        "test_flaky.py::test_b": (2, 3),
        "test_fail.py::test_c": (0, 5),
    }

    def fake_collect_runs(**kwargs):
        passed, failed = outcomes[kwargs["target"]]
        return {
            "passed": passed,
            "failed": failed,
            "summary_file": str(tmp_path / "summary.json"),
            "output_dir": str(tmp_path / "out"),
        }

    monkeypatch.setattr("deflake.fixer.collect_runs", fake_collect_runs)

    classifications = classify_failed_tests(
        tmp_path,
        list(outcomes),
        output_dir=tmp_path / "out",
        label="after fix",
        quiet=True,
    )

    assert classifications["test_pass.py::test_a"]["classification"] == "pass"
    assert classifications["test_flaky.py::test_b"]["classification"] == "flaky"
    assert classifications["test_fail.py::test_c"]["classification"] == "consistent-fail"


def test_full_suite_flaky_failure_reruns_baseline_and_shows_both(
    tmp_path, monkeypatch
) -> None:
    test_name = "demo/tests/test_x.py::test_flaky"
    calls: list[tuple[str, list[str], Path]] = []

    def fake_run_full_suite(**kwargs):
        return {
            "passed": False,
            "failed_tests": [test_name],
            "scope": kwargs.get("target") or ".",
            "log_file": str(tmp_path / "after.log"),
        }

    def fake_classify_failed_tests(
        project_root,
        failed_tests,
        *,
        output_dir,
        label,
        repeats=5,
        quiet=False,
    ):
        calls.append((label, list(failed_tests), Path(project_root)))
        if label == "after fix":
            return {
                test_name: {
                    "classification": "flaky",
                    "runs": repeats,
                    "passed": 3,
                    "failed": 2,
                }
            }
        return {
            test_name: {
                "classification": "pass",
                "runs": repeats,
                "passed": 5,
                "failed": 0,
            }
        }

    monkeypatch.setattr("deflake.fixer.run_full_suite", fake_run_full_suite)
    monkeypatch.setattr(
        "deflake.fixer.classify_failed_tests", fake_classify_failed_tests
    )

    result = _full_suite_with_regressions(
        work_root=tmp_path / "work",
        baseline_project_root=tmp_path / "baseline",
        attempt_dir=tmp_path / "attempt",
        suite_target="demo",
        baseline={"passed": True, "failed_tests": [], "scope": "demo"},
        quiet=True,
    )

    assert result["regressions"] == []
    info = result["classifications"][test_name]
    assert info["classification"] == "flaky"
    assert info["baseline"]["classification"] == "pass"
    assert info["baseline_passed"] == 5
    assert [call[0] for call in calls] == ["after fix", "baseline"]
    assert calls[1][2] == tmp_path / "baseline"


def test_fix_scope_resolves_nested_project_directory(tmp_path) -> None:
    project = tmp_path / "repo"
    test_file = project / "demo" / "tests" / "test_flaky.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_x():\n    pass\n", encoding="utf-8")
    root_file = project / "test_root.py"
    root_file.write_text("def test_root():\n    pass\n", encoding="utf-8")

    assert resolve_full_suite_scope(project, "demo/tests/test_flaky.py::test_x") == (
        "demo",
        "demo/",
    )
    assert resolve_full_suite_scope(project, "demo/tests") == ("demo", "demo/")
    assert resolve_full_suite_scope(project, "test_root.py::test_root") == (None, ".")


def test_fix_rejects_test_change_that_masks_failure_path_and_retries(
    tmp_path, monkeypatch, capsys
) -> None:
    project, test_file = make_project(tmp_path)
    install_fake_docker(tmp_path / "bin", monkeypatch, test_file)
    old = test_file.read_text(encoding="utf-8")
    masked_test = old.replace(
        "def test_flaky():",
        "def test_flaky(monkeypatch):\n"
        "    monkeypatch.setattr('demo.app.random.random', lambda: 0.0)\n",
    )
    final_content = old.replace("BROKEN = True", "FIXED = True")
    masked_edit = make_edit("test_demo.py", old, masked_test)
    final_edit = make_edit("test_demo.py", old, final_content)
    calls: list[str] = []

    def fake_generate(system_prompt, user_prompt, config):
        calls.append(user_prompt)
        if len(calls) == 1:
            return json.dumps(
                {
                    "diagnosis": "Mask the test instead of fixing it.",
                    "fix_type": "test change",
                    "edits": [masked_edit],
                }
            )
        return json.dumps(
            {
                "diagnosis": "Fix the application state.",
                "fix_type": "app fix",
                "edits": [final_edit],
            }
        )

    monkeypatch.setattr("deflake.fixer.generate_patch", fake_generate)

    exit_code = main(
        [
            "fix",
            str(test_file),
            "test_flaky",
            "--runs",
            "2",
            "--attempts",
            "1",
            "--initial-runs",
            "1",
            "--quiet",
            "--output-dir",
            str(tmp_path / "fixes"),
        ]
    )

    assert exit_code == 0
    summary = json.loads(capsys.readouterr().out)
    assert len(calls) == 2
    assert len(summary["attempts"]) == 2
    assert summary["masks_failure_path"] is True

    first, second = summary["attempts"]
    assert first["masks_failure_path"] is True
    assert "monkeypatch" in first["mask_terms"]
    assert first["verification"] is None
    assert first["success"] is False
    assert "masks_failure_path" in first["error"]
    assert second["masks_failure_path"] is False
    assert second["success"] is True
    assert "masks_failure_path: true" in calls[1]
    assert "monkeypatch" in calls[1]

    report = Path(summary["report_file"]).read_text(encoding="utf-8")
    assert "**Guardrail:**" in report
    assert "monkeypatch" in report
    assert "a retry followed" in report
    assert "WARNING — failure path masked" not in report
    assert "Failed: masked path" in report


def test_parse_patch_response_accepts_fenced_json() -> None:
    diagnosis, edits = parse_patch_response(
        '```json\n'
        '{"diagnosis": "reason", "edits": '
        '[{"file": "x.py", "search": "a", "replace": "b"}]}\n'
        '```'
    )
    assert diagnosis == "reason"
    assert edits == [{"file": "x.py", "search": "a", "replace": "b"}]


def make_app_project(tmp_path: Path) -> tuple[Path, Path, Path]:
    project = tmp_path / "project"
    project.mkdir()
    app_file = project / "app.py"
    app_file.write_text(
        "import time\n"
        "FIXED = False\n"
        "def work():\n"
        "    time.sleep(0.05)\n"
        "    return FIXED\n",
        encoding="utf-8",
    )
    test_file = project / "test_demo.py"
    test_file.write_text(
        "from app import work\n"
        "def test_flaky():\n"
        "    assert work()\n",
        encoding="utf-8",
    )
    return project, app_file, test_file


def install_fake_docker_for_app(
    tmp_path: Path, monkeypatch, app_file: Path, test_file: Path
) -> None:
    install_fake_docker(tmp_path / "bin", monkeypatch, test_file)
    monkeypatch.setenv("FAKE_FLAKY_FILE", str(app_file))
    monkeypatch.setenv("FAKE_FLAKY_RELATIVE", app_file.name)


def test_fix_rejects_first_work_removal_and_retries_with_feedback(
    tmp_path, monkeypatch, capsys
) -> None:
    from deflake.fixer import WORK_REMOVAL_FEEDBACK

    _project, app_file, test_file = make_app_project(tmp_path)
    install_fake_docker_for_app(tmp_path, monkeypatch, app_file, test_file)
    removal_edit = make_edit("app.py", "    time.sleep(0.05)\n", "")
    balanced_edit = make_edit(
        "app.py",
        "FIXED = False\ndef work():\n    time.sleep(0.05)\n",
        "FIXED = True\ndef work():\n    time.sleep(0.05)\n",
    )
    calls: list[str] = []

    def fake_generate(system_prompt, user_prompt, config):
        calls.append(user_prompt)
        edits = [removal_edit] if len(calls) == 1 else [balanced_edit]
        return json.dumps(
            {
                "diagnosis": "app fix attempt",
                "fix_type": "app fix",
                "intended_changes": ["work returns fixed value"],
                "edits": edits,
            }
        )

    monkeypatch.setattr("deflake.fixer.generate_patch", fake_generate)

    exit_code = main(
        [
            "fix",
            str(test_file),
            "test_flaky",
            "--runs",
            "2",
            "--attempts",
            "2",
            "--initial-runs",
            "1",
            "--quiet",
            "--output-dir",
            str(tmp_path / "fixes"),
        ]
    )

    assert exit_code == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["success"] is True
    assert len(summary["attempts"]) == 2
    first, second = summary["attempts"]
    assert first["removes_work"] is True
    assert first["removes_work_rejected"] is True
    assert first["error"] == WORK_REMOVAL_FEEDBACK
    assert second["removes_work"] is False
    assert second["verification"]["failure_rate"] == 0.0
    assert summary["removes_work"] is False
    assert WORK_REMOVAL_FEEDBACK in calls[1]
    assert "time.sleep(0.05)" in calls[1]
    assert "## app.py" in calls[1]
    assert "FIXED = False" in calls[1]
    report = Path(summary["report_file"]).read_text(encoding="utf-8")
    assert "Guardrail" in report
    assert "removes_work: true" not in report


def test_fix_accepts_second_work_removal_with_strong_warning(
    tmp_path, monkeypatch, capsys
) -> None:
    _project, app_file, test_file = make_app_project(tmp_path)
    install_fake_docker_for_app(tmp_path, monkeypatch, app_file, test_file)
    removal_edit = make_edit("app.py", "    time.sleep(0.05)\n", "")
    removal_fix_edit = make_edit(
        "app.py",
        "FIXED = False\ndef work():\n    time.sleep(0.05)\n    return FIXED\n",
        "FIXED = True\ndef work():\n    return FIXED\n",
    )
    calls: list[str] = []

    def fake_generate(system_prompt, user_prompt, config):
        calls.append(user_prompt)
        edits = [removal_edit] if len(calls) == 1 else [removal_fix_edit]
        return json.dumps(
            {
                "diagnosis": "remove slow work",
                "fix_type": "app fix",
                "edits": edits,
            }
        )

    monkeypatch.setattr("deflake.fixer.generate_patch", fake_generate)

    exit_code = main(
        [
            "fix",
            str(test_file),
            "test_flaky",
            "--runs",
            "2",
            "--attempts",
            "2",
            "--initial-runs",
            "1",
            "--quiet",
            "--output-dir",
            str(tmp_path / "fixes"),
        ]
    )

    assert exit_code == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["success"] is True
    assert summary["removes_work"] is True
    assert summary["attempts"][0]["removes_work_rejected"] is True
    assert summary["attempts"][1]["removes_work"] is True
    assert summary["attempts"][1]["removes_work_accepted"] is True
    report = Path(summary["report_file"]).read_text(encoding="utf-8")
    assert "removes_work: true" in report
    assert "strong warning" in report
    assert "Guardrail" in report
