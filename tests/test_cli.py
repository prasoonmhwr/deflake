import json
import os
from pathlib import Path

from deflake.cli import main
from deflake.runner import _container_requirements


def install_fake_docker(tmp_path: Path, monkeypatch) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "docker"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "args = sys.argv[1:]\n"
        "if args and args[0] == 'run':\n"
        "    target = args[-1]\n"
        "    print(f'fake pytest output for {target}')\n"
        "    sys.exit(1 if 'failing' in target else 0)\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")


def write_demo_test(project: Path) -> Path:
    project.mkdir()
    test_file = project / "test_demo.py"
    test_file.write_text(
        "def failing_test():\n"
        "    assert False\n"
        "\n"
        "def passing_test():\n"
        "    assert True\n",
        encoding="utf-8",
    )
    return test_file


def test_cli_records_runs_and_reports_failure_rate(tmp_path, monkeypatch, capsys) -> None:
    install_fake_docker(tmp_path, monkeypatch)
    test_file = write_demo_test(tmp_path / "project")
    output_dir = tmp_path / "artifacts"

    exit_code = main(
        [
            "run",
            str(test_file),
            "failing_test",
            "--runs",
            "4",
            "--quiet",
            "--output-dir",
            str(output_dir),
        ]
    )

    assert exit_code == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    summary = json.loads(captured.out)

    assert summary["runs"] == 4
    assert summary["passed"] == 0
    assert summary["failed"] == 4
    assert summary["failure_rate"] == 1.0
    assert summary["failure_percentage"] == 100.0
    assert summary["workers"] == 4
    assert summary["wall_seconds"] > 0
    assert summary["speedup"] > 0
    assert len(summary["results"]) == 4

    for run_number, result in enumerate(summary["results"], start=1):
        assert result["run"] == run_number
        assert result["status"] == "failed"
        assert result["passed"] is False
        assert result["exit_code"] == 1
        log_file = Path(result["log_file"])
        assert log_file.exists()
        assert "fake pytest output" in log_file.read_text(encoding="utf-8")

    summary_file = Path(summary["summary_file"])
    assert summary_file.exists()
    assert json.loads(summary_file.read_text(encoding="utf-8"))["failed"] == 4


def test_cli_resolves_bare_test_name_in_directory(tmp_path, monkeypatch, capsys) -> None:
    install_fake_docker(tmp_path, monkeypatch)
    project = tmp_path / "project"
    write_demo_test(project)

    exit_code = main(
        [
            "run",
            str(project),
            "passing_test",
            "--runs",
            "2",
            "--quiet",
            "--output-dir",
            str(tmp_path / "artifacts"),
        ]
    )

    assert exit_code == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    summary = json.loads(captured.out)
    assert summary["target"] == "test_demo.py::passing_test"
    assert summary["passed"] == 2
    assert summary["failed"] == 0
    assert summary["failure_rate"] == 0.0


def test_container_requirements_drops_editable_project_install() -> None:
    cleaned = _container_requirements(b"-e .[dev]\npytest>=8.0\n")
    assert cleaned == b"pytest>=8.0\n"
