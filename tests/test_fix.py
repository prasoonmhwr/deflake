import difflib
import json
import os
from pathlib import Path

from deflake.cli import main
from deflake.llm import LLMResponse, parse_patch_response
from deflake.patch import PatchError, apply_patch


def make_diff(path: str, old: str, new: str) -> str:
    return "".join(
        difflib.unified_diff(
            old.splitlines(True),
            new.splitlines(True),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
        )
    )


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
        "    contents = Path(os.environ['FAKE_FLAKY_FILE']).read_text()\n"
        "    if 'FIXED = True' in contents:\n"
        "        print('1 passed')\n"
        "        sys.exit(0)\n"
        "    print('FAILED test_demo.py::test_flaky')\n"
        "    print('E       assert BROKEN')\n"
        "    sys.exit(1)\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("FAKE_FLAKY_FILE", str(flaky_file))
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
    patch = make_diff("test_demo.py", old, new)
    calls: list[str] = []

    def fake_generate(system_prompt, user_prompt, config):
        calls.append(user_prompt)
        payload = json.dumps(
            {
                "diagnosis": "The flag is still broken.",
                "fix_type": "app fix",
                "confidence": "The lock removes the race.",
                "patch": patch,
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
    assert test_file.read_text(encoding="utf-8") == new
    assert "assert BROKEN" in calls[0]
    assert "## test_demo.py" in calls[0]
    assert "E       assert BROKEN" in summary["failure_excerpt"]

    attempt_dir = Path(summary["output_dir"]) / "attempt-01"
    assert (attempt_dir / "prompt.txt").is_file()
    assert (attempt_dir / "response.txt").is_file()
    assert (attempt_dir / "patch.diff").is_file()
    assert (attempt_dir / "backup" / "test_demo.py").read_text(encoding="utf-8") == old
    assert (Path(summary["output_dir"]) / "summary.json").is_file()

    report_file = Path(summary["report_file"])
    assert report_file.is_file()
    report = report_file.read_text(encoding="utf-8")
    assert "# Deflake Fix Report" in report
    assert "**Status:** Fixed" in report
    assert "**Fix type:** test change" in report
    assert "**Before failure rate:** 100.0% (3/3 failed)" in report
    assert "**After failure rate:** 0.0% (0/4 failed)" in report
    assert "**Needs human review:**" in report
    assert "The flag is still broken." in report
    assert "```diff" in report
    assert "FIXED = True" in report
    assert "## Initial failure excerpt" in report
    assert "E       assert BROKEN" in report
    assert "**Confidence:**" in report
    assert "The lock removes the race." in report
    assert "| Attempt | Result | Failure rate | Fix type | Model | LLM latency | Tokens (prompt/completion/total) | Total elapsed | Error | Diagnosis |" in report
    assert "auto (served: glm-5p3)" in report
    assert "1.25s" in report
    assert "120 / 80 / 200" in report
    assert "deflake run test_demo.py test_flaky --runs 3" in report
    assert str(tmp_path) not in report


def test_fix_retries_after_patch_error_and_reports_failure_rate(
    tmp_path, monkeypatch, capsys
) -> None:
    project, test_file = make_project(tmp_path)
    install_fake_docker(tmp_path / "bin", monkeypatch, test_file)
    old = test_file.read_text(encoding="utf-8")
    new = old.replace("BROKEN = True", "FIXED = True")
    patch = make_diff("test_demo.py", old, new)
    calls: list[str] = []

    def fake_generate(system_prompt, user_prompt, config):
        calls.append(user_prompt)
        if len(calls) == 1:
            return json.dumps({"diagnosis": "not a diff", "patch": "this is invalid"})
        return json.dumps({"diagnosis": "make it fixed", "patch": patch})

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
    assert summary["attempts"][0]["verification"] is None
    assert summary["attempts"][1]["changed_files"] == ["test_demo.py"]
    assert summary["attempts"][1]["verification"]["failure_rate"] == 0.0
    assert "Previous attempts" in calls[1]
    assert "Patch/application error" in calls[1]
    report = Path(summary["report_file"]).read_text(encoding="utf-8")
    assert summary["attempts"][0]["error"] in report
    assert "LLM response did not contain a unified diff" in report


def test_fix_stops_after_max_attempts_with_nonzero_exit(
    tmp_path, monkeypatch, capsys
) -> None:
    project, test_file = make_project(tmp_path)
    install_fake_docker(tmp_path / "bin", monkeypatch, test_file)
    old = test_file.read_text(encoding="utf-8")
    noop = old + "# no-op\n"
    patch = make_diff("test_demo.py", old, noop)
    calls: list[str] = []

    def fake_generate(system_prompt, user_prompt, config):
        calls.append(user_prompt)
        return json.dumps({"diagnosis": "still guessing", "patch": patch if len(calls) == 1 else ""})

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
    assert summary["attempts"][1]["error"] == "LLM returned an empty patch"


def test_patch_rejects_paths_outside_project(tmp_path) -> None:
    root = tmp_path / "inside"
    root.mkdir()
    patch = (
        "--- a/../outside.py\n"
        "+++ b/../outside.py\n"
        "@@ -1 +1 @@\n"
        "-old\n"
        "+new\n"
    )
    try:
        apply_patch(patch, root)
    except PatchError as exc:
        assert "parent-directory" in str(exc)
    else:
        raise AssertionError("expected patch to be rejected")


def test_parse_patch_response_accepts_fenced_json() -> None:
    diagnosis, patch = parse_patch_response(
        '```json\n{"diagnosis": "reason", "patch": "--- a/x.py\\n+++ b/x.py\\n@@ -1 +1 @@\\n-a\\n+b"}\n```'
    )
    assert diagnosis == "reason"
    assert patch.startswith("--- a/x.py")
