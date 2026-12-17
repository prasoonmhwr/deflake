from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from deflake.dashboard import create_server
from deflake.fixer import fix_test
from deflake.llm import load_llm_config
from deflake.pr import open_pull_request
from deflake.runner import DeflakeError, collect_runs, resolve_project_root, resolve_target
from deflake.scanner import render_scan_table, scan_suite


def positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return parsed


def port_number(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if not 0 <= parsed <= 65535:
        raise argparse.ArgumentTypeError("must be between 0 and 65535")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="deflake",
        description="Run a test repeatedly inside Docker and report its failure rate.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_parser = subparsers.add_parser(
        "run",
        help="Run one pytest target N times in Docker.",
    )
    run_parser.add_argument("path", help="Test file or directory to mount and run.")
    run_parser.add_argument(
        "test",
        help="Pytest node ID or test name (for example test_file.py::test_name).",
    )
    run_parser.add_argument(
        "--runs",
        type=positive_int,
        default=10,
        help="Number of times to run the test (default: 10).",
    )
    run_parser.add_argument(
        "--output-dir",
        default=".deflake/runs",
        help="Directory where run artifacts are written (default: .deflake/runs).",
    )
    run_parser.add_argument(
        "--quiet",
        action="store_true",
        help="Do not print progress to stderr.",
    )
    run_parser.add_argument(
        "--setup",
        help=(
            "Command to run once while building the Docker image "
            '(for example "pip install -e .[test]").'
        ),
    )
    run_parser.set_defaults(func=command_run)

    fix_parser = subparsers.add_parser(
        "fix",
        help="Use an LLM to diagnose, patch, and verify a flaky test.",
    )
    fix_parser.add_argument("path", help="Test file or directory to mount and run.")
    fix_parser.add_argument(
        "test",
        help="Pytest node ID or test name (for example test_file.py::test_name).",
    )
    fix_parser.add_argument(
        "--logs",
        help=(
            "Existing run directory or log file containing failing logs. "
            "If omitted, collect initial failing logs by running the test."
        ),
    )
    fix_parser.add_argument(
        "--runs",
        type=positive_int,
        default=200,
        help="Verification runs after each patch attempt (default: 200).",
    )
    fix_parser.add_argument(
        "--attempts",
        type=positive_int,
        default=5,
        help="Maximum LLM patch attempts (default: 5).",
    )
    fix_parser.add_argument(
        "--initial-runs",
        type=positive_int,
        default=50,
        help="Runs used to collect initial failing logs when --logs is omitted (default: 50).",
    )
    fix_parser.add_argument(
        "--output-dir",
        default=".deflake/fixes",
        help="Directory where fix artifacts are written (default: .deflake/fixes).",
    )
    fix_parser.add_argument(
        "--config",
        help=(
            "Path to deflake.toml containing [llm] model "
            "(default: auto-discover)."
        ),
    )
    fix_parser.add_argument(
        "--model",
        help="Fireworks model ID override (default: [llm] model from deflake.toml).",
    )
    fix_parser.add_argument(
        "--quiet",
        action="store_true",
        help="Do not print progress to stderr.",
    )
    fix_parser.add_argument(
        "--setup",
        help=(
            "Command to run once while building the Docker image "
            '(for example "pip install -e .[test]").'
        ),
    )
    fix_parser.set_defaults(func=command_fix)

    dashboard_parser = subparsers.add_parser(
        "dashboard",
        help="Serve a local web dashboard for live run counts and flake rates.",
    )
    dashboard_parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Host interface to bind (default: 127.0.0.1).",
    )
    dashboard_parser.add_argument(
        "--port",
        type=port_number,
        default=8000,
        help="Port to listen on; use 0 for an ephemeral port (default: 8000).",
    )
    dashboard_parser.add_argument(
        "--artifacts-dir",
        default=".deflake",
        help="Directory containing run and fix artifacts (default: .deflake).",
    )
    dashboard_parser.set_defaults(func=command_dashboard)

    pr_parser = subparsers.add_parser(
        "pr",
        help="Push a fix branch and open a PR with report.md as the body.",
    )
    pr_parser.add_argument(
        "branch",
        help="Fix branch name to push and open a PR for (for example deflake/my-test).",
    )
    pr_parser.add_argument(
        "--base",
        help="Base branch for the pull request (optional).",
    )
    pr_parser.add_argument(
        "--remote",
        default="origin",
        help="Git remote to push to (default: origin).",
    )
    pr_parser.set_defaults(func=command_pr)

    scan_parser = subparsers.add_parser(
        "scan",
        help="Run the whole pytest suite repeatedly with different seeds and rank failures.",
    )
    scan_parser.add_argument("path", help="Project directory or test path to scan.")
    scan_parser.add_argument(
        "--runs",
        type=positive_int,
        default=30,
        help="Number of seeded suite runs (default: 30).",
    )
    scan_parser.add_argument(
        "--stress",
        action="store_true",
        help="Run a busy-loop CPU stress process alongside each test run.",
    )
    scan_parser.add_argument(
        "--output-dir",
        default=".deflake/scans",
        help="Directory where scan artifacts are written (default: .deflake/scans).",
    )
    scan_parser.add_argument(
        "--setup",
        help=(
            "Command to run once while building the Docker image "
            '(for example "pip install -e .[test]").'
        ),
    )
    scan_parser.add_argument(
        "--quiet",
        action="store_true",
        help="Do not print progress to stderr.",
    )
    scan_parser.set_defaults(func=command_scan)
    return parser


def command_run(args: argparse.Namespace) -> int:
    source_path = Path(args.path).expanduser()
    if not source_path.exists():
        raise DeflakeError(f"path does not exist: {args.path}")

    source_path = source_path.resolve()
    project_root = resolve_project_root(source_path)
    target = resolve_target(source_path, args.test, project_root)

    def progress(record: dict[str, object]) -> None:
        if args.quiet:
            return
        run_number = record["run"]
        total = args.runs
        status = record["status"]
        elapsed = record["duration_seconds"]
        print(
            f"[{run_number}/{total}] {status} ({elapsed:.2f}s)",
            file=sys.stderr,
            flush=True,
        )

    summary = collect_runs(
        project_root=project_root,
        target=target,
        path=args.path,
        test=args.test,
        runs=args.runs,
        output_dir=Path(args.output_dir).expanduser().resolve(),
        quiet=args.quiet,
        progress=progress,
        setup_command=args.setup,
    )
    print(json.dumps(summary, indent=2))
    return 0


def command_fix(args: argparse.Namespace) -> int:
    source_path = Path(args.path).expanduser()
    if not source_path.exists():
        raise DeflakeError(f"path does not exist: {args.path}")

    source_path = source_path.resolve()
    project_root = resolve_project_root(source_path)
    target = resolve_target(source_path, args.test, project_root)
    logs_path = Path(args.logs).expanduser().resolve() if args.logs else None
    config_path = Path(args.config).expanduser().resolve() if args.config else None
    llm_config = load_llm_config(
        args.model,
        project_root=project_root,
        config_path=config_path,
    )

    summary = fix_test(
        project_root=project_root,
        target=target,
        path_arg=args.path,
        test_arg=args.test,
        runs=args.runs,
        max_attempts=args.attempts,
        initial_runs=args.initial_runs,
        logs_path=logs_path,
        output_dir=Path(args.output_dir).expanduser().resolve(),
        llm_config=llm_config,
        quiet=args.quiet,
        setup_command=args.setup,
    )
    print(json.dumps(summary, indent=2))
    return 0 if summary.get("success") else 1


def command_dashboard(args: argparse.Namespace) -> int:
    artifacts_dir = Path(args.artifacts_dir).expanduser().resolve()
    try:
        server = create_server(args.host, args.port, artifacts_dir)
    except OSError as exc:
        raise DeflakeError(
            f"could not start dashboard on {args.host}:{args.port}: {exc}"
        ) from exc

    host, port = server.server_address[0], server.server_address[1]
    display_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    print(f"Deflake dashboard: http://{display_host}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def command_pr(args: argparse.Namespace) -> int:
    summary = open_pull_request(
        args.branch,
        base=args.base,
        remote=args.remote,
    )
    print(json.dumps(summary, indent=2))
    return 0


def command_scan(args: argparse.Namespace) -> int:
    source_path = Path(args.path).expanduser()
    if not source_path.exists():
        raise DeflakeError(f"path does not exist: {args.path}")
    resolved_path = source_path.resolve()
    project_root = resolve_project_root(resolved_path)
    summary = scan_suite(
        project_root=project_root,
        source_path=resolved_path,
        path_arg=args.path,
        runs=args.runs,
        stress=args.stress,
        output_dir=Path(args.output_dir).expanduser().resolve(),
        quiet=args.quiet,
        setup_command=args.setup,
    )
    print(render_scan_table(summary))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except DeflakeError as exc:
        print(f"deflake: error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("deflake: interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
