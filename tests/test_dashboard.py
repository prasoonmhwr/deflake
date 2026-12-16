import json
import threading
import urllib.request
from pathlib import Path

from deflake.dashboard import collect_dashboard_state, create_server


def write_summary(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def make_run_summary(runs: int, outcomes: list[bool], **extra) -> dict:
    results = []
    for index, passed in enumerate(outcomes, start=1):
        results.append(
            {
                "run": index,
                "status": "passed" if passed else "failed",
                "passed": passed,
                "exit_code": 0 if passed else 1,
                "duration_seconds": 0.1,
                "log_file": f"/tmp/run-{index}.log",
            }
        )
    passed_count = sum(1 for passed in outcomes if passed)
    failed_count = len(outcomes) - passed_count
    payload = {
        "path": "demo/tests/test_flaky.py",
        "test": "test_counter_is_safe_for_concurrent_updates",
        "target": "demo/tests/test_flaky.py::test_counter_is_safe_for_concurrent_updates",
        "runs": runs,
        "passed": passed_count,
        "failed": failed_count,
        "failure_rate": failed_count / len(outcomes) if outcomes else 0.0,
        "failure_percentage": (failed_count / len(outcomes) * 100) if outcomes else 0.0,
        "output_dir": extra.pop("output_dir", ""),
        "summary_file": extra.pop("summary_file", ""),
        "results": results,
    }
    payload.update(extra)
    return payload


def test_collect_dashboard_state_aggregates_runs_and_series(tmp_path) -> None:
    artifacts = tmp_path / ".deflake"
    first_summary = artifacts / "runs" / "run-1" / "summary.json"
    second_summary = artifacts / "runs" / "run-2" / "summary.json"
    write_summary(first_summary, make_run_summary(4, [True, False, True, False]))
    write_summary(
        second_summary,
        make_run_summary(5, [True, False], target="demo/tests/test_flaky.py::other"),
    )
    fix_summary = artifacts / "fixes" / "fix-1" / "summary.json"
    write_summary(
        fix_summary,
        {
            "path": "demo/tests/test_flaky.py",
            "test": "other",
            "target": "demo/tests/test_flaky.py::other",
            "success": True,
            "fixed": True,
            "initial_failure_rate": 0.25,
            "failure_rate": 0.0,
            "report_file": str(fix_summary.with_name("report.md")),
            "attempts": [{"attempt": 1}],
        },
    )

    state = collect_dashboard_state(artifacts)

    assert state["aggregate"] == {
        "runs": 6,
        "passed": 3,
        "failed": 3,
        "failure_rate": 0.5,
        "failure_percentage": 50.0,
        "sessions": 2,
        "active_sessions": 1,
    }
    assert len(state["fixes"]) == 1
    assert state["fixes"][0]["success"] is True
    assert state["fixes"][0]["initial_failure_rate"] == 0.25

    sessions = {session["id"]: session for session in state["sessions"]}
    first = sessions["runs/run-1/summary.json"]
    assert first["completed_runs"] == 4
    assert first["failed"] == 2
    assert first["failure_percentage"] == 50.0
    assert first["in_progress"] is False
    assert [point["failure_percentage"] for point in first["series"]] == [
        0.0,
        50.0,
        33.33,
        50.0,
    ]

    second = sessions["runs/run-2/summary.json"]
    assert second["runs"] == 5
    assert second["completed_runs"] == 2
    assert second["in_progress"] is True
    assert second["failed"] == 1


def test_dashboard_server_serves_html_and_live_state(tmp_path) -> None:
    artifacts = tmp_path / ".deflake"
    summary_path = artifacts / "runs" / "run-1" / "summary.json"
    write_summary(summary_path, make_run_summary(3, [True, False]))

    server = create_server("127.0.0.1", 0, artifacts)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address[:2]
        base_url = f"http://{host}:{port}"

        with urllib.request.urlopen(f"{base_url}/", timeout=5) as response:
            assert response.status == 200
            assert response.headers.get("Content-Type", "").startswith("text/html")
            html = response.read().decode("utf-8")
        assert "Deflake Dashboard" in html
        assert "Flake-rate chart" in html
        assert "session-select" in html

        with urllib.request.urlopen(f"{base_url}/api/state", timeout=5) as response:
            state = json.loads(response.read().decode("utf-8"))
        assert state["aggregate"]["runs"] == 2
        assert state["aggregate"]["failed"] == 1
        assert state["sessions"][0]["in_progress"] is True

        write_summary(summary_path, make_run_summary(3, [True, False, True]))
        with urllib.request.urlopen(f"{base_url}/api/state", timeout=5) as response:
            updated = json.loads(response.read().decode("utf-8"))
        assert updated["aggregate"]["runs"] == 3
        assert updated["aggregate"]["failed"] == 1
        assert updated["sessions"][0]["in_progress"] is False
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
