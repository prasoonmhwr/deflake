import json
import os
from pathlib import Path

from deflake.cli import main
from deflake.scanner import _scan_docker_command


def install_fake_docker(bin_dir: Path, monkeypatch) -> None:
    bin_dir.mkdir()
    script = bin_dir / "docker"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "args = sys.argv[1:]\n"
        "if args and args[0] == 'run':\n"
        "    seed = 0\n"
        "    for arg in args:\n"
        "        if arg.startswith('DEFLAKE_SEED='):\n"
        "            seed = int(arg.split('=', 1)[1])\n"
        "    failed = ['consistent']\n"
        "    if seed % 2 == 0:\n"
        "        failed.append('flaky')\n"
        "    print('F' * len(failed))\n"
        "    for name in failed:\n"
        "        print(f'_____ test_{name} _____')\n"
        "        print('    def test():')\n"
        "        print(f'>       assert {name}')\n"
        "        print(f'E       assert False  # {name}')\n"
        "    print('=== short test summary info ===')\n"
        "    for name in failed:\n"
        "        print(f'FAILED demo/tests/test_sample.py::test_{name} - AssertionError')\n"
        "    sys.exit(1)\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")


def test_scan_ranks_tests_and_marks_consistently_broken(
    tmp_path, monkeypatch, capsys
) -> None:
    install_fake_docker(tmp_path / "bin", monkeypatch)
    project = tmp_path / "project"
    test_file = project / "demo" / "tests" / "test_sample.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_consistent():\n    assert False\n", encoding="utf-8")
    scan_root = tmp_path / "scans"

    exit_code = main(
        [
            "scan",
            str(project),
            "--runs",
            "4",
            "--quiet",
            "--output-dir",
            str(scan_root),
        ]
    )

    assert exit_code == 0
    output = capsys.readouterr().out
    assert "Test ID" in output
    assert "Failures/Runs" in output
    assert "First failure excerpt" in output
    assert "demo/tests/test_sample.py::test_consistent" in output
    assert "4/4" in output
    assert "consistently broken" in output
    assert "demo/tests/test_sample.py::test_flaky" in output
    assert "2/4" in output
    assert "flaky" in output
    assert "assert False # consistent" in output

    scan_dirs = [path for path in scan_root.iterdir() if path.is_dir()]
    assert len(scan_dirs) == 1
    scan_file = scan_dirs[0] / "scan.json"
    assert scan_file.is_file()
    data = json.loads(scan_file.read_text(encoding="utf-8"))
    assert data["runs"] == 4
    assert data["stress"] is False
    assert len(set(data["seeds"])) == 4
    assert len(data["run_records"]) == 4
    assert {record["seed"] for record in data["run_records"]} == set(data["seeds"])

    by_test = {item["test"]: item for item in data["tests"]}
    consistent = by_test["demo/tests/test_sample.py::test_consistent"]
    flaky = by_test["demo/tests/test_sample.py::test_flaky"]
    assert consistent["failures"] == 4
    assert consistent["status"] == "consistently broken"
    assert consistent["flaky"] is False
    assert "assert False" in consistent["first_failure_excerpt"]
    assert "consistent" in consistent["first_failure_excerpt"]
    assert flaky["failures"] == 2
    assert flaky["status"] == "flaky"
    assert flaky["flaky"] is True
    assert "assert False" in flaky["first_failure_excerpt"]
    assert "flaky" in flaky["first_failure_excerpt"]


def test_scan_stress_command_runs_busy_loop(tmp_path) -> None:
    normal = _scan_docker_command(
        "docker",
        "image",
        tmp_path,
        target="demo",
        seed=42,
        stress=False,
    )
    stressed = _scan_docker_command(
        "docker",
        "image",
        tmp_path,
        target="demo",
        seed=42,
        stress=True,
    )
    assert "DEFLAKE_SEED=42" in normal
    assert "PYTHONHASHSEED=42" in " ".join(normal) or "PYTHONHASHSEED=42" in normal
    assert not any("while True: pass" in arg for arg in normal)
    assert any("while True: pass" in arg for arg in stressed)


def install_fake_docker_with_script(bin_dir: Path, monkeypatch, body: str) -> None:
    bin_dir.mkdir()
    script = bin_dir / "docker"
    script.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")


def test_scan_excludes_environment_errors_and_reports_them_separately(
    tmp_path, monkeypatch, capsys
) -> None:
    body = """
import sys
args = sys.argv[1:]
if args and args[0] == 'run':
    failures = [
        ('assertion', 'assert False  # assertion'),
        ('git_missing', "FileNotFoundError: [Errno 2] No such file or directory: 'git'"),
        ('module_missing', "ModuleNotFoundError: No module named 'missing_dep'"),
        ('network', 'requests.exceptions.ConnectionError: connection refused'),
    ]
    print('F' * len(failures))
    for name, message in failures:
        print(f'_____ test_{name} _____')
        print('    def test():')
        print(f'>       {message}')
        print(f'E       {message}')
    print('=== short test summary info ===')
    for name, message in failures:
        print(f'FAILED demo/tests/test_sample.py::test_{name} - {message}')
    sys.exit(1)
sys.exit(0)
"""
    install_fake_docker_with_script(tmp_path / "bin", monkeypatch, body)
    project = tmp_path / "project"
    test_file = project / "demo" / "tests" / "test_sample.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    scan_root = tmp_path / "scans"

    exit_code = main(
        [
            "scan",
            str(project),
            "--runs",
            "4",
            "--quiet",
            "--output-dir",
            str(scan_root),
        ]
    )

    assert exit_code == 0
    output = capsys.readouterr().out
    assert "Environment errors" in output
    assert "3 tests excluded: environment errors" in output
    assert "missing: git, missing_dep, network" in output
    assert "Total wall time:" in output
    assert "parallel speedup:" in output
    assert "Seeds:" in output
    assert "Stress: off" in output

    scan_file = next(scan_root.iterdir()) / "scan.json"
    data = json.loads(scan_file.read_text(encoding="utf-8"))
    by_test = {item["test"]: item for item in data["tests"]}
    assert set(by_test) == {"demo/tests/test_sample.py::test_assertion"}
    env_by_test = {item["test"]: item for item in data["environment_errors"]}
    assert set(env_by_test) == {
        "demo/tests/test_sample.py::test_git_missing",
        "demo/tests/test_sample.py::test_module_missing",
        "demo/tests/test_sample.py::test_network",
    }
    assert all(
        item["status"] == "environment error" for item in env_by_test.values()
    )
    assert env_by_test["demo/tests/test_sample.py::test_git_missing"]["missing"] == [
        "git"
    ]
    assert "3 tests excluded" in data["environment_summary"]
    assert data["sum_run_seconds"] > 0
    assert data["speedup"] > 0


def test_scan_marks_reproducibility_at_five_percent(tmp_path, monkeypatch) -> None:
    body = """
import sys
args = sys.argv[1:]
if args and args[0] == 'run':
    seed = 0
    for arg in args:
        if arg.startswith('DEFLAKE_SEED='):
            seed = int(arg.split('=', 1)[1])
    failures = []
    if seed % 25 == 0:
        failures.append('one_in_25')
    if seed % 25 in (0, 1):
        failures.append('two_in_25')
    if failures:
        print('F' * len(failures))
        for name in failures:
            print(f'_____ test_{name} _____')
            print('    def test():')
            print('>       assert False')
            print(f'E       assert False  # {name}')
        print('=== short test summary info ===')
        for name in failures:
            print(f'FAILED demo/tests/test_sample.py::test_{name} - AssertionError')
        sys.exit(1)
    print('.')
    sys.exit(0)
sys.exit(0)
"""
    install_fake_docker_with_script(tmp_path / "bin", monkeypatch, body)
    project = tmp_path / "project"
    test_file = project / "demo" / "tests" / "test_sample.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    scan_root = tmp_path / "scans"

    exit_code = main(
        [
            "scan",
            str(project),
            "--runs",
            "25",
            "--quiet",
            "--output-dir",
            str(scan_root),
        ]
    )
    assert exit_code == 0
    scan_file = next(scan_root.iterdir()) / "scan.json"
    data = json.loads(scan_file.read_text(encoding="utf-8"))
    by_test = {item["test"]: item for item in data["tests"]}
    one = by_test["demo/tests/test_sample.py::test_one_in_25"]
    two = by_test["demo/tests/test_sample.py::test_two_in_25"]
    assert one["failures"] == 1
    assert one["reproducible"] is False
    assert one["reproducible_enough"] is False
    assert two["failures"] == 2
    assert two["reproducible"] is True
    assert two["reproducible_enough"] is True
