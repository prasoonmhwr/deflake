import json
import os
import subprocess
from pathlib import Path

from deflake.cli import main


def run_git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )


def test_pr_pushes_branch_and_uses_report_as_body(tmp_path, monkeypatch, capsys) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    run_git(repo, "init", "-q")
    run_git(repo, "config", "user.email", "test@example.com")
    run_git(repo, "config", "user.name", "Test User")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "initial")
    base_branch = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    remote = tmp_path / "remote.git"
    subprocess.run(
        ["git", "init", "--bare", "-q", str(remote)],
        check=True,
        capture_output=True,
        text=True,
    )
    run_git(repo, "remote", "add", "origin", str(remote))
    run_git(repo, "push", "-q", "origin", base_branch)
    subprocess.run(
        ["git", "--git-dir", str(remote), "symbolic-ref", "HEAD", f"refs/heads/{base_branch}"],
        check=True,
        capture_output=True,
        text=True,
    )

    run_git(repo, "checkout", "-q", "-b", "deflake/test_flaky")
    (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "fix")

    fix_dir = repo / ".deflake" / "fixes" / "fix-1"
    fix_dir.mkdir(parents=True)
    report = fix_dir / "report.md"
    report.write_text("# Deflake Fix Report\n\nPR body from report.\n", encoding="utf-8")
    (fix_dir / "summary.json").write_text(
        json.dumps(
            {
                "branch": "deflake/test_flaky",
                "target": "demo/tests/test_flaky.py::test_flaky",
                "report_file": str(report),
            }
        ),
        encoding="utf-8",
    )

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh_log = tmp_path / "gh-args.json"
    gh = bin_dir / "gh"
    gh.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "from pathlib import Path\n"
        f"Path({str(gh_log)!r}).write_text(json.dumps(sys.argv[1:]))\n"
        "print('https://github.com/example/repo/pull/7')\n",
        encoding="utf-8",
    )
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.chdir(repo)

    exit_code = main(["pr", "deflake/test_flaky"])

    assert exit_code == 0
    output = json.loads(capsys.readouterr().out)
    assert output["branch"] == "deflake/test_flaky"
    assert output["base"] == base_branch
    assert output["report_file"] == ".deflake/fixes/fix-1/report.md"
    assert output["pushed"] is True
    assert output["pr_url"] == "https://github.com/example/repo/pull/7"

    gh_args = json.loads(gh_log.read_text(encoding="utf-8"))
    assert gh_args[:3] == ["pr", "create", "--head"]
    assert "deflake/test_flaky" in gh_args
    assert "--base" in gh_args
    assert base_branch in gh_args
    assert "--body-file" in gh_args
    assert str(report.resolve()) in gh_args
    assert "--title" in gh_args

    pushed = subprocess.run(
        [
            "git",
            "--git-dir",
            str(remote),
            "show-ref",
            "--verify",
            "refs/heads/deflake/test_flaky",
        ],
        capture_output=True,
        text=True,
    )
    assert pushed.returncode == 0


def test_pr_errors_when_report_is_missing(tmp_path, monkeypatch, capsys) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(repo, "init", "-q")
    run_git(repo, "config", "user.email", "test@example.com")
    run_git(repo, "config", "user.name", "Test User")
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "initial")
    monkeypatch.chdir(repo)

    exit_code = main(["pr", "deflake/missing"])

    assert exit_code == 1
    assert "no fix report found" in capsys.readouterr().err


def make_pr_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    run_git(repo, "init", "-q")
    run_git(repo, "config", "user.email", "test@example.com")
    run_git(repo, "config", "user.name", "Test User")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "initial")
    base = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    run_git(repo, "checkout", "-q", "-b", "deflake/test_flaky")
    (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "fix")
    fix_dir = repo / ".deflake" / "fixes" / "fix-1"
    fix_dir.mkdir(parents=True)
    (fix_dir / "report.md").write_text("# report\n", encoding="utf-8")
    (fix_dir / "summary.json").write_text(
        json.dumps(
            {
                "branch": "deflake/test_flaky",
                "target": "demo/tests/test_flaky.py::test_flaky",
                "report_file": str(fix_dir / "report.md"),
            }
        ),
        encoding="utf-8",
    )
    return repo, base


def test_pr_requires_remote(tmp_path, monkeypatch, capsys) -> None:
    repo, _base = make_pr_repo(tmp_path)
    monkeypatch.chdir(repo)

    exit_code = main(["pr", "deflake/test_flaky"])

    assert exit_code == 1
    assert "git remote 'origin' does not exist" in capsys.readouterr().err


def test_pr_requires_base_branch_on_remote(tmp_path, monkeypatch, capsys) -> None:
    repo, _base = make_pr_repo(tmp_path)
    remote = tmp_path / "remote.git"
    subprocess.run(
        ["git", "init", "--bare", "-q", str(remote)],
        check=True,
        capture_output=True,
        text=True,
    )
    run_git(repo, "remote", "add", "origin", str(remote))
    monkeypatch.chdir(repo)

    exit_code = main(["pr", "deflake/test_flaky", "--base", "main"])

    assert exit_code == 1
    assert "base branch 'main' does not exist on remote 'origin'" in capsys.readouterr().err


def test_pr_requires_commit_ahead_of_base(tmp_path, monkeypatch, capsys) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    run_git(repo, "init", "-q")
    run_git(repo, "config", "user.email", "test@example.com")
    run_git(repo, "config", "user.name", "Test User")
    run_git(repo, "add", ".")
    run_git(repo, "commit", "-q", "-m", "initial")
    base = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    remote = tmp_path / "remote.git"
    subprocess.run(
        ["git", "init", "--bare", "-q", str(remote)],
        check=True,
        capture_output=True,
        text=True,
    )
    run_git(repo, "remote", "add", "origin", str(remote))
    run_git(repo, "push", "-q", "origin", base)
    run_git(repo, "checkout", "-q", "-b", "deflake/test_flaky")
    fix_dir = repo / ".deflake" / "fixes" / "fix-1"
    fix_dir.mkdir(parents=True)
    (fix_dir / "report.md").write_text("# report\n", encoding="utf-8")
    (fix_dir / "summary.json").write_text(
        json.dumps(
            {
                "branch": "deflake/test_flaky",
                "target": "demo/tests/test_flaky.py::test_flaky",
                "report_file": str(fix_dir / "report.md"),
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(repo)

    exit_code = main(["pr", "deflake/test_flaky", "--base", base])

    assert exit_code == 1
    assert "has no commits ahead of base" in capsys.readouterr().err
