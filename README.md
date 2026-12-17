# Deflake

Deflake runs a pytest target repeatedly inside Docker, records the result and
log of every run, and prints the measured failure rate as JSON. It can also ask
an LLM to diagnose and patch a flaky test, verify the patch by repeating the
test inside Docker, and generate a markdown repair report. A small local web
dashboard shows live run counts and a flake-rate chart.

The bundled demo app contains an intentionally unsafe counter and a real
in-memory cache. Its `refresh()` method holds the cache lock during a slow
recompute (about 20% of calls) while `get()` takes the same lock, so a slow
refresh blocks readers. Its pytest suite contains two intentionally
probabilistic failures:

- A threaded read-modify-write race, exposed on roughly 20% of runs.
- A timing-dependent deadline assertion around concurrent `refresh()` and
  `get()` calls, exposed on roughly 20% of runs. The test itself has no
  randomness; it asserts a fixed deadline.

Deterministic demo behavior tests verify that a missed key returns the
recomputed value and is then served from cache, and that `refresh()` recomputes
and updates the cached value.

The failure rates are approximate and can vary with platform load and thread
scheduling. These tests are teaching fixtures, not a model for production
testing.

## Requirements

- Python 3.9+
- Docker CLI with a running Docker daemon

## Install

```bash
python -m pip install -r requirements.txt
```

This installs the `deflake` command in editable mode and installs pytest for
running the demo suite directly on the host.

## Run a test with Deflake

```bash
deflake run <path> <test> --runs 50
```

`path` is a test file or directory. `test` can be a bare test name or a pytest
node ID. For example:

```bash
deflake run demo/tests/test_flaky.py \
  test_counter_is_safe_for_concurrent_updates --runs 50

deflake run demo/tests \
  test_flaky.py::test_operation_finishes_before_deadline --runs 50

deflake run . \
  demo/tests/test_flaky.py::test_counter_is_safe_for_concurrent_updates --runs 10
```

For a directory and a bare test name, Deflake locates the test file if the name
is unique within that directory.

The first invocation builds a local image based on `python:<major>.<minor>-slim`
with `git` and pytest installed. If the project root contains `pyproject.toml`,
`setup.py`, or `requirements*.txt`, Deflake prints a notice and installs the
project dependencies into the image by default (`pip install -e .` and each
`requirements*.txt`). Pass `--setup "<command>"` (for example
`--setup "pip install -e .[test]"`) to run a custom dependency setup command
once while building the cached image instead. Each run starts a fresh container
with the project mounted read-only at `/workspace` and runs:

```bash
python -m pytest -p no:cacheprovider --color=no -q <target>
```

Progress is written to stderr. Stdout contains only the JSON summary:

```json
{
  "path": "demo/tests/test_flaky.py",
  "test": "test_counter_is_safe_for_concurrent_updates",
  "target": "demo/tests/test_flaky.py::test_counter_is_safe_for_concurrent_updates",
  "project_root": "/path/to/deflake",
  "runs": 50,
  "passed": 39,
  "failed": 11,
  "failure_rate": 0.22,
  "failure_percentage": 22.0,
  "image": "deflake-pytest:...",
  "output_dir": "/path/to/deflake/.deflake/runs/20261216T143345Z-0a8dc1f1",
  "summary_file": "/path/to/deflake/.deflake/runs/20261216T143345Z-0a8dc1f1/summary.json",
  "results": [
    {
      "run": 1,
      "status": "passed",
      "passed": true,
      "exit_code": 0,
      "duration_seconds": 0.59,
      "log_file": "/path/to/deflake/.deflake/runs/20261216T143345Z-0a8dc1f1/run-001.log"
    }
  ]
}
```

`failure_rate` is the fraction of failed runs in the range 0 to 1.
`failure_percentage` is the same value as a percentage. Each run's pass/fail
record and pytest output are stored under `.deflake/runs/<run-id>/` as
`run-NNN.log`, with the latest `summary.json` updated after every run.

The command exits with status 0 after all requested runs complete, even when
the test fails; it exits nonzero for operational errors such as a missing path,
an unresolvable test target, or an unavailable Docker daemon.

## CLI options

```text
deflake run <path> <test> --runs 50 [--output-dir .deflake/runs] [--quiet]
```

- `--runs N` - number of container runs (default: 10)
- `--output-dir DIR` - base directory for run artifacts
- `--quiet` - suppress progress messages on stderr

## Automatically fix a flaky test

```bash
deflake fix <path> <test>
```

`deflake fix` uses the same path and test selectors as `deflake run`. By
default it works through up to 5 attempts and runs the test 200 times after
each proposed patch.

1. It gathers failing logs. Pass `--logs` with an existing run artifact
   directory or log file to reuse logs; otherwise it runs the test
   `--initial-runs` times (default: 50) to collect failing examples.
2. It creates an isolated workspace: a git worktree on a new branch named
   `deflake/<test-name>-<timestamp>-<run-id>` when the project is a git
   repository, or an isolated copy otherwise. The user's working tree is never
   modified. The branch name is reported in the JSON summary and markdown
   report. If the working tree is dirty, Deflake prints a warning, syncs the
   uncommitted changes into the worktree, and creates a snapshot commit named
   `deflake: working-tree snapshot`; that snapshot commit is used as
   `base_commit` for diffs and PR base comparisons.
3. It gathers the test file, source files referenced in tracebacks, and
   project modules reachable through Python imports from the isolated
   workspace.
4. It sends the failing logs, source, and any previous attempts to the
   configured LLM and asks for a JSON response containing `diagnosis`,
   `fix_type`, `confidence`, `scenario_before`, `scenario_after`,
   `intended_changes`, `side_effects`, and `edits`: a list of `{file, search,
   replace}` search/replace edits. Patch mechanics
   are kept out of the diagnosis field. The prompt requires observable behavior
   to be preserved, docstrings/comments to stay accurate (including class and
   function docstrings that describe the fixed bug), and legitimate application
   requirements to be fixed in the application rather than masked by stubbing,
   mocking, seeding, or monkeypatching.
5. It applies each edit inside the isolated workspace by exact snippet match,
   falling back to whitespace-normalized matching. Missing or non-unique
   snippets produce specific edit errors. Edits are written only after all
   edits validate successfully; backups are saved and the attempt is committed
   to the fix branch in git mode. Any LLM, patch, or edit error records the
   attempt and triggers the next attempt, with the error and current file
   contents included in the retry prompt. Original search/replace edits are
   kept in `edits.json`.
6. Patches touching both application and test files are labeled
   `app fix + test change`, capped at **Medium** confidence, and flagged with
   the **Needs human review** warning.
7. If a patch changes any test file, Deflake copies the modified test into a
   temporary original-code worktree and runs it 5 times against the unfixed
   application code. The report includes `fails on original code: N/N`; if the
   modified test passes on the original code, the fix is marked suspect.
8. If a test-change patch adds monkeypatch/mock/patch/seed/freeze, Deflake sets
   `masks_failure_path: true`, rejects the masked patch, retries once with that
   feedback, and shows a strong warning in the report.
9. If an application patch has `removes_work: true` because it net-deletes lines
   mentioning sleep, delay, retry, wait, or timeout, Deflake rejects it once
   and retries with the feedback: "Do not remove or shorten simulated work.
   Restructure locking or concurrency so the requirement holds while the work
   still happens." A second removal is accepted with a strong warning.
10. It runs the target test 200 times in Docker using about 8 parallel
    containers, printing progress in run order. Verification stops as soon as
    the first failed run proves the attempt is failing. If the target still
    fails, it uses the new failing logs for the next attempt, up to 5 attempts.
11. Once the target test passes, it runs the full test suite scoped to the
    target project directory (for example `demo/`) and compares it against a
    scoped baseline full-suite run. Console logs and report sections are labeled
    `baseline` vs `after fix`.
12. Regression gate: whenever a full-suite run has failures, only the failed
    tests are rerun 5 times and classified as `consistent-fail`, `flaky`, or
    `pass`. A regression is reported only when a test passed reliably at
    baseline and is classified `consistent-fail` after the fix. When an
    after-fix failure is classified `flaky`, the same 5 reruns are also run on
    the baseline worktree and both results are shown. A fix with regressions
    counts as failed and triggers another attempt. Classifications are shown in
    the report.
13. The report diff is generated with `git diff` from the base commit to the
    fix commit, rather than rendering search/replace blocks.

The command prints a JSON summary containing `success`, `fixed`, `branch`,
`failure_rate`, `initial_failure_rate`, `report_file`, `full_suite`, parallel
worker and speedup details, and per-attempt details.
It exits 0 when the target passes with no full-suite regressions and 1 when all
attempts are exhausted or an operational error occurs. Every edit list,
backup, prompt, LLM response, full-suite log, and verification log is saved
under `.deflake/fixes/<fix-id>/`.

### Markdown report

Every fix run writes `.deflake/fixes/<fix-id>/report.md` (also listed as
`report_file` in the JSON summary). The report contains:

- The isolated branch name (`deflake/<test-name>-<timestamp>-<run-id>`)
- The diagnosis and fix type (`app fix`, `test change`, or
  `app fix + test change`) from the successful or final patch attempt, with a
  **Needs human review** warning for test changes and mixed app/test changes
- `scenario_before` and `scenario_after` shown in the report; if they differ
  for a test change, the report also adds **Test now covers a narrower
  scenario**
- `fails on original code: N/N` when a test file changes, plus a **Suspect
  fix** warning if the modified test passes on the original unfixed code
- An **Assertion modified** warning if the patch changes an assert line or
  loosens a numeric threshold
- A strong **WARNING — failure path masked** block only when the final attempt
  has `masks_failure_path: true`; earlier rejected masked attempts show an
  informational **Guardrail** line with the rejected pattern and that a retry
  followed
- A strong review warning and a **Medium** confidence cap when an app patch has
  `removes_work: true` (net-deleting lines mentioning sleep, delay, retry,
  wait, or timeout); a first removal is rejected with a retry, while a second
  removal is accepted with the strong warning
- `intended_changes` and `side_effects` shown in the report; only non-empty
  `side_effects` triggers a review warning and a **Medium** confidence cap
- A **Time** summary line with total LLM time, verification wall time, total
  elapsed time, and tokens/sec per LLM call
- The unified diff from the base commit to the fix commit, or `Proposed patch
  (not applied)` with the edit error when an edit failed (the error is kept out
  of the diagnosis field; raw edits remain in `edits.json`)
- Separate `baseline` and `after fix` full-suite results with their scope,
  failed tests, regressions, 5-run failure classifications, and log paths;
  flaky after-fix failures show both after-fix and baseline rerun results
- `Full suite: N known-flaky test(s), no regressions` when failures are
  classified as flaky; `failed` is reserved for real regressions
- Before and after failure rates with failed/run counts (for example,
  `16.0% (8/50 failed)`)
- An excerpt of the initial failing assertion
- Per-attempt results, actual errors, model name, LLM latency, token counts,
  and total elapsed time
- A confidence note based on verification run count and fix type (capped at
  **Medium** for test changes), plus the rule-of-three 95% upper bound
- A command to reproduce the original failure
- Attempt history and artifact paths, all relative to the project root

Example:

```bash
deflake fix demo/tests/test_flaky.py \
  test_counter_is_safe_for_concurrent_updates

deflake fix demo/tests/test_flaky.py \
  test_operation_finishes_before_deadline \
  --logs .deflake/runs/<run-id> --runs 200 --attempts 5
```

### LLM configuration

Deflake calls the Fireworks OpenAI-compatible Chat Completions API at
`https://api.fireworks.ai/inference/v1/chat/completions` using Nexus Auto.
The Fireworks API key comes from the `FIREWORKS_API_KEY` environment variable:

```bash
export FIREWORKS_API_KEY="fw_..."
```

The model ID lives in the repository's [deflake.toml](deflake.toml):

```toml
[llm]
model = "auto"
```

`auto` is the Nexus Auto model ID. See the Fireworks documentation for
[Nexus Auto](https://docs.fireworks.ai/nexus/auto) and
[APIs and SDKs](https://docs.fireworks.ai/nexus/apis-and-sdks).

Config file discovery checks:

1. `--config PATH`
2. `DEFLAKE_CONFIG` environment variable
3. `deflake.toml` (or `.deflake.toml`) in the project root
4. `deflake.toml` (or `.deflake.toml`) in the current directory
5. `deflake.toml` next to the Deflake package

`DEFLAKE_LLM_TIMEOUT` controls the request timeout in seconds (default: 120).
`--model MODEL` overrides the config file model for one invocation. For
testing or a compatible gateway, `DEFLAKE_LLM_BASE_URL` can override the
Fireworks base URL.

### `fix` options

```text
deflake fix <path> <test> [--logs PATH] [--runs 200] [--attempts 5]
            [--initial-runs 50] [--output-dir .deflake/fixes]
            [--config PATH] [--model MODEL] [--quiet]
```

- `--logs PATH` - existing run directory or log file containing failing logs
- `--runs N` - verification runs after each patch (default: 200)
- `--attempts N` - maximum LLM patch attempts (default: 5)
- `--initial-runs N` - runs used to collect initial failing logs when `--logs`
  is omitted (default: 50)
- `--output-dir DIR` - base directory for fix artifacts (default:
  `.deflake/fixes`)
- `--config PATH` - path to `deflake.toml` containing the model ID
- `--model MODEL` - Fireworks model override for this invocation
- `--quiet` - suppress progress messages on stderr

## Local web dashboard

Start the dashboard in one terminal and run `deflake run` or `deflake fix` in
another:

```bash
deflake dashboard
```

Then open <http://127.0.0.1:8000>. The dashboard polls the local artifact
directory every second and shows:

- Aggregate live counts: total completed runs, passed, failed, and failure rate
- Per-session progress, including a `running` badge while a run is in progress
- A selectable flake-rate chart plotting cumulative failure rate per run for the
  chosen session

No external network resources are required; the HTML, CSS, JavaScript, and SVG
chart are served by the local Python process.

Options:

```text
deflake dashboard [--host 127.0.0.1] [--port 8000] [--artifacts-dir .deflake]
```

- `--host HOST` - interface to bind (default: `127.0.0.1`)
- `--port PORT` - port to listen on; use `0` for an ephemeral port (default:
  `8000`)
- `--artifacts-dir DIR` - directory to scan for run/fix `summary.json` files
  (default: `.deflake`). Point this at your custom `--output-dir` if you do not
  use `.deflake`.

The dashboard also exposes `GET /api/state` for the current aggregate and
session data and `GET /healthz` for a simple health check.

## Scan the whole suite for flaky tests

```bash
deflake scan <path> --runs 30
```

`scan` runs the whole pytest suite inside Docker `--runs` times in parallel
containers (8 at a time). Every run gets a distinct random seed, exposed via
`PYTHONHASHSEED`, `DEFLAKE_SEED`, and `random.seed(...)` before pytest starts.

Use `--stress` to start a busy-loop process (`while True: pass`) alongside each
pytest run inside its container.

The scan parses failed test IDs and the first failure excerpt per test, ranks
tests by failure rate, and prints a table with:

- Test ID
- Failures/Runs
- Status (`flaky`, or `consistently broken` when failed in every run)
- Reproducible (`yes` when the failure rate is at least 5% over the runs,
  otherwise `no`)
- First failure excerpt

Failures that are caused by the environment (`ModuleNotFoundError`,
`FileNotFoundError` for a missing binary, `command not found`, missing
executables, or network errors) are excluded from the flaky/consistently broken
table and listed in a separate "Environment errors" section. A summary line
reports them, for example `3 tests excluded: environment errors (missing: git)`.

At the end of the scan Deflake prints the total wall time, the parallel speedup
(sum of per-run times divided by wall time), the seeds used, and whether CPU
stress was enabled. Results, per-run logs, and environment-error details are
written to `.deflake/scans/<scan-id>/scan.json` and `run-NNN.log`.

Options:

```text
deflake scan <path> [--runs 30] [--stress] [--setup "<command>"] [--output-dir .deflake/scans] [--quiet]
```

`--setup` builds a cached dependency image with the project dependencies
installed once (for example `--setup "pip install -e .[test]"`). Without it,
dependency files at the project root trigger a default install automatically.

## Open a pull request for a fix branch

After `deflake fix` completes, push the branch name reported in its JSON
summary/report and open a PR using the matching `report.md` as the PR body:

```bash
deflake pr deflake/<test-name>-<timestamp>-<run-id>
```

The command finds the latest fix report associated with the branch under
`.deflake/fixes/`, pushes the branch to `origin`, and runs:

```bash
gh pr create --head <branch> --title "deflake: fix <test>" \
  --body-file .deflake/fixes/<fix-id>/report.md
```

Options:

```text
deflake pr <branch> [--base BASE] [--remote origin]
```

Before creating the PR, Deflake verifies that:

1. The git remote exists.
2. The base branch exists on the remote.
3. The fix branch has at least one commit ahead of the base branch.
4. The fix branch was pushed successfully.

If any check fails, Deflake prints an actionable message explaining what to do
instead of passing through a raw GraphQL error. `gh` and `git` must be
installed and authenticated.

## Run the demo without Docker

```bash
python -m demo.app
python -m pytest demo/tests
```

Failures are expected when running the flaky suite directly.
