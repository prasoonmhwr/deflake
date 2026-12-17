import threading
import time
from types import SimpleNamespace

import deflake.runner as runner


def test_collect_runs_prints_progress_in_order(tmp_path, monkeypatch) -> None:
    lock = threading.Lock()
    counter = [0]
    sleep_times = [0.08, 0.01, 0.06, 0.02]

    def fake_subprocess_run(command, **kwargs):
        with lock:
            index = counter[0]
            counter[0] += 1
        time.sleep(sleep_times[index])
        return SimpleNamespace(returncode=0, stdout=f"ok {index}\n", stderr="")

    monkeypatch.setattr(runner, "_docker_executable", lambda: "docker")
    monkeypatch.setattr(runner, "_build_image", lambda *args, **kwargs: "image")
    monkeypatch.setattr(runner.subprocess, "run", fake_subprocess_run)

    progress_records: list[dict] = []
    summary = runner.collect_runs(
        project_root=tmp_path,
        target="test_demo.py::test_flaky",
        path="test_demo.py",
        test="test_flaky",
        runs=4,
        output_dir=tmp_path / "runs",
        quiet=True,
        progress=progress_records.append,
        max_workers=4,
    )

    assert [record["run"] for record in progress_records] == [1, 2, 3, 4]
    assert [result["run"] for result in summary["results"]] == [1, 2, 3, 4]
    assert summary["workers"] == 4
    assert summary["speedup"] > 1


def test_collect_runs_stops_early_on_first_failure(tmp_path, monkeypatch) -> None:
    def fake_subprocess_run(command, **kwargs):
        return SimpleNamespace(returncode=1, stdout="FAILED test_x\n", stderr="")

    monkeypatch.setattr(runner, "_docker_executable", lambda: "docker")
    monkeypatch.setattr(runner, "_build_image", lambda *args, **kwargs: "image")
    monkeypatch.setattr(runner.subprocess, "run", fake_subprocess_run)

    summary = runner.collect_runs(
        project_root=tmp_path,
        target="test_demo.py::test_flaky",
        path="test_demo.py",
        test="test_flaky",
        runs=20,
        output_dir=tmp_path / "runs",
        quiet=True,
        max_workers=4,
        stop_on_failure=True,
    )

    assert summary["stopped_early"] is True
    assert summary["completed_runs"] < 20
    assert summary["failed"] >= 1
    assert summary["failure_rate"] > 0


def test_run_full_suite_scopes_target_and_labels_phase(
    tmp_path, monkeypatch, capsys
) -> None:
    commands: list[list[str]] = []

    def fake_subprocess_run(command, **kwargs):
        commands.append(command)
        return SimpleNamespace(returncode=0, stdout="2 passed\n", stderr="")

    monkeypatch.setattr(runner, "_docker_executable", lambda: "docker")
    monkeypatch.setattr(runner, "_build_image", lambda *args, **kwargs: "image")
    monkeypatch.setattr(runner.subprocess, "run", fake_subprocess_run)

    result = runner.run_full_suite(
        project_root=tmp_path,
        output_dir=tmp_path / "suites",
        target="demo",
        label="baseline",
        quiet=False,
    )

    assert commands[0][-1] == "demo"
    assert result["scope"] == "demo"
    assert result["label"] == "baseline"
    assert "[baseline] full suite (demo) passed" in capsys.readouterr().err


def test_parse_failed_tests_extracts_pytest_failures() -> None:
    output = (
        "FAILED demo/tests/test_flaky.py::test_counter - AssertionError\n"
        "demo/tests/test_flaky.py::test_timing FAILED\n"
        "ERROR demo/tests/test_app.py\n"
    )
    assert runner._parse_failed_tests(output) == [
        "demo/tests/test_flaky.py::test_counter",
        "demo/tests/test_flaky.py::test_timing",
        "demo/tests/test_app.py",
    ]
