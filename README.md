# Deflake

Flaky tests waste hours: they fail intermittently in CI, pass on rerun, and hide real regressions. Deflake scans a pytest suite, diagnoses and fixes flaky tests with Fireworks Nexus, verifies each fix with 200 parallel reruns, and opens a pull request for review.

Demo video: _TODO — add demo video link_

## Quickstart

Requirements: Python 3.9+ and Docker CLI with a running Docker daemon.

```bash
python -m pip install -r requirements.txt
export FIREWORKS_API_KEY="<your-fireworks-api-key>"
```

- `deflake scan . --runs 30 --stress` runs the whole pytest suite repeatedly in parallel Docker containers with random seeds and CPU stress, then ranks flaky tests.
- `deflake fix demo/tests/test_flaky.py test_counter_is_safe_for_concurrent_updates` asks Fireworks Nexus Auto to diagnose and patch a flaky test in an isolated git branch, verifies it with 200 parallel reruns, and writes a report.
- `deflake pr <branch printed by deflake fix>` pushes the fix branch and opens a pull request using `report.md` as the body.
- `deflake dashboard` serves a local web dashboard with live run counts and a flake-rate chart.

## How it works

- **Scan:** runs the whole pytest suite in parallel Docker containers with distinct random seeds and optional CPU stress, ranking flaky tests and separating environment errors.
- **Isolated git branch:** creates a temporary worktree or copy on a `deflake/<test-name>` branch, never modifying the user's working tree.
- **Diagnosis and edits via LLM:** sends failing logs and current source to Fireworks Nexus Auto and receives a diagnosis plus search/replace edits.
- **200 parallel verification runs:** applies accepted edits and reruns the target test in parallel containers, stopping early when an attempt is already failing.
- **Original-code check and regression gate:** runs a modified test against the unfixed code and the scoped full suite against baseline, classifying failures before calling them regressions.
- **Guardrails against masking:** rejects monkeypatch/mock/seed/freeze test changes once, rejects work removal once, and warns when a second work removal is accepted.
- **Report:** writes a markdown report with diagnosis, diff, before/after failure rates, guardrails, full-suite results, LLM latency, token counts, and tokens/sec.
- **PR:** verifies remote, base branch, commits ahead, and push before opening a pull request with `gh`.

See [Reference](#reference) for details.

## Built with Fireworks Nexus

**Building:** The project was built with VS Code + GitHub Copilot Chat connected via Nexus Desktop, using the model option Nexus Auto.

**Runtime:** Deflake calls the Fireworks OpenAI-compatible Chat Completions API at `https://api.fireworks.ai/inference/v1/chat/completions` with model `auto` (Nexus Auto). Each report records the served model, LLM latency, token counts, and tokens/sec per attempt. See [LLM configuration](#llm-configuration) and the Fireworks documentation for [Nexus Auto](https://docs.fireworks.ai/nexus/auto) and [APIs and SDKs](https://docs.fireworks.ai/nexus/apis-and-sdks).

## Demo app

The bundled demo app contains an intentionally unsafe `Counter` whose threaded read-modify-write `increment()` can lose updates, and a real in-memory `Cache` whose `refresh()` holds the lock during a slow recompute while `get()` takes the same lock. Its pytest suite includes a deadline test around concurrent `refresh()` and `get()` calls, plus deterministic behavior tests. These flaky tests are planted fixtures for demonstrating Deflake, not production tests; their failure rates vary with platform load and thread scheduling.

## Results from our runs

Each figure below names the run that produced it. Sources are `summary.json`, `report.md`, and `scan.json` under `.deflake`:

- `.deflake/fixes/20261217T110210Z-436ce045/summary.json`
- `.deflake/fixes/20261217T110210Z-436ce045/report.md`
- `.deflake/fixes/20261217T113645Z-28d007bd/summary.json`
- `.deflake/fixes/20261217T113645Z-28d007bd/report.md`
- `.deflake/scans/20261217T111746Z-9454a457/scan.json`

### Scan results

Run `20261217T111746Z-9454a457`, from `scan.json`.

| Metric | Value |
| --- | --- |
| Suite runs and settings | 30 runs, 8 workers, stress enabled |
| Failure rate range across demo flaky tests | 10.0% (3/30 failed) to 23.33% (7/30 failed) |
| Counter test failure rate | 23.33% (7/30 failed) |
| Deadline test failure rate | 10.0% (3/30 failed) |
| Total wall time | 125.3097s |
| Sum of run durations | 952.2675s |
| Parallel speedup | 7.6x |

### Per-test results

Runs `20261217T110210Z-436ce045` and `20261217T113645Z-28d007bd`, from `summary.json` and `report.md`.

| Demo flaky test | Initial failure rate | After-fix rate | Fix type |
| --- | --- | --- | --- |
| `demo/tests/test_flaky.py::test_counter_is_safe_for_concurrent_updates` | 16.0% (8/50 failed) | 0.0% (0/200 failed) | app fix |
| `demo/tests/test_flaky.py::test_operation_finishes_before_deadline` | 26.0% (13/50 failed) | 0/200, but flagged suspect (test weakened) | test change |

### Clean example: counter test

Run `20261217T110210Z-436ce045`, from `summary.json`.

| Metric | Value |
| --- | --- |
| Before failure rate | 16.0% (8/50 failed) |
| After-fix failure rate | 0.0% (0/200 failed) |
| Fix type | app fix |
| Served model | `deepseek-v4p1-flash-1214-ultrafast` |
| LLM latency | 2.0558s |
| Tokens (prompt / completion / total; total includes prompt tokens) | 3387 / 831 / 4218 |

### Guardrail example: deadline test

Run `20261217T113645Z-28d007bd`, from `summary.json` and `report.md`. This run is not presented as a success: the final test change is flagged suspect and weakens the test.

| Attempt | Fix type | Served model | LLM latency | Completion tokens/sec | Total tokens/sec (includes prompt tokens) | Tokens (prompt / completion / total; total includes prompt tokens) | Verification / outcome |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | app fix | `glm-5p3` | 11.78s | 106.5 | 399.4 | 3450 / 1255 / 4705 | 3.1% (1/32 failed); stopped early |
| 2 | test change | `deepseek-v4p1-flash-1214-ultrafast` | 6.01s | 797.6 | 1245.0 | 2690 / 4795 / 7485 | Not verified; rejected by masking guard (`masks_failure_path: true`) |
| 3 | test change | `deepseek-v4p1-flash-1214-ultrafast` | 5.49s | 785.1 | 1383.6 | 3284 / 4308 / 7592 | 0.0% (0/200 failed); SUSPECT: modified test fails on original code only 1/5 |

- **Run timing:** total LLM 23.28s; verification wall 44.96s; total elapsed 90.98s (run `20261217T113645Z-28d007bd`, `report.md`; raw values in `summary.json` are 23.2786s, 44.9599s, and 90.9773s).
- **Masking guard:** the first masked test-change proposal was attempt 2; it was rejected for adding `monkeypatch` (`masks_failure_path: true`) and a retry followed (run `20261217T113645Z-28d007bd`, `report.md` Guardrail and `summary.json` attempt 2).
- **Original-code check:** fails on original code: 1/5; the report flags a suspect fix because the modified test passed on the original unfixed code 4/5 times (run `20261217T113645Z-28d007bd`, `report.md` and `summary.json`).
- _single runs, different tasks; observed, not a benchmark_

## Limitations

- Python and pytest only.
- Docker is required.
- Patches are model-generated and need human review.
- Confidence is statistical: 0/200 gives about a 1.5% upper bound at 95% confidence (run `20261217T113645Z-28d007bd`, `report.md` rule of three).
- 30-run scan rates are rough (run `20261217T111746Z-9454a457`, `scan.json`).
- The main demo is a bundled repo, and no third-party project results are claimed.

## Reference

### Install and requirements

- Python 3.9+
- Docker CLI with a running Docker daemon

```bash
python -m pip install -r requirements.txt
```

### Commands

```text
deflake run <path> <test> --runs N
deflake fix <path> <test>
deflake scan <path> --runs N [--stress]
deflake pr <branch>
deflake dashboard
```

#### `deflake run`

Runs one pytest target repeatedly inside Docker, recording pass/fail and logs for each run and printing the failure rate as JSON. Run artifacts are stored under `.deflake/runs/<run-id>/`.

Options: `--runs N`, `--output-dir DIR`, `--setup "<command>"`, `--quiet`.

#### `deflake fix`

Runs the fix loop in an isolated git worktree or copy on a `deflake/<test-name>` branch. Pass `--logs PATH` to reuse existing failing logs. The command handles diagnosis, search/replace patch application, retries, original-code checks, scoped full-suite checks, and report generation.

Options: `--logs PATH`, `--runs N`, `--attempts N`, `--initial-runs N`, `--output-dir DIR`, `--setup "<command>"`, `--config PATH`, `--model MODEL`, `--quiet`.

#### `deflake scan`

Runs the whole pytest suite in parallel Docker containers with distinct seeds; `--stress` adds a busy-loop CPU stress process to each container. Results, logs, and environment-error details are saved under `.deflake/scans/<scan-id>/scan.json` and `run-NNN.log`.

Options: `--runs N`, `--stress`, `--setup "<command>"`, `--output-dir DIR`, `--quiet`.

#### `deflake pr`

Pushes the fix branch and opens a PR using the matching `report.md` as the body via the `gh` CLI. It verifies that a remote exists, the base branch exists on the remote, the fix branch has at least one commit ahead of the base, and the push succeeds before calling `gh`.

Options: `--base BASE`, `--remote origin`.

#### `deflake dashboard`

Serves a local web dashboard showing live run counts and a flake-rate chart from artifacts under `.deflake` by default.

Options: `--host HOST`, `--port PORT`, `--artifacts-dir DIR`.

### LLM configuration

Deflake calls the Fireworks OpenAI-compatible Chat Completions API at `https://api.fireworks.ai/inference/v1/chat/completions` using Nexus Auto. The API key comes from the `FIREWORKS_API_KEY` environment variable, and the model ID is read from `deflake.toml`:

```toml
[llm]
model = "auto"
```

`--config PATH` and `DEFLAKE_CONFIG` select an alternate config file. `--model MODEL` overrides the configured model for one invocation. `DEFLAKE_LLM_BASE_URL` and `DEFLAKE_LLM_TIMEOUT` provide gateway and timeout overrides.

### Guardrails and review signals

- Test changes and mixed app/test patches are capped at Medium confidence and marked **Needs human review**.
- A test-change patch that adds monkeypatch/mock/patch/seed/freeze is rejected once with feedback; the final attempt shows a strong failure-path-masked warning, while earlier rejected attempts show an informational **Guardrail** line.
- A patch with `removes_work: true` (net-deleting lines mentioning sleep, delay, retry, wait, or timeout) is rejected once with the feedback to restructure locking or concurrency instead; a second removal is accepted with a strong warning.
- `intended_changes` and `side_effects` are shown in the report; only non-empty `side_effects` triggers a review warning and a Medium confidence cap.
- Test changes run against the original unfixed code; passing there marks the fix suspect.
- Assertion changes, narrowed test scenarios, and `masks_failure_path` warnings are reported explicitly.

### Report and artifacts

Each fix writes `.deflake/fixes/<fix-id>/report.md` and `summary.json`, with relative artifact paths. The report includes the diagnosis, unified diff from the base commit to the fix commit, before/after failure rates, guardrails, scenario details, full-suite results, per-attempt model/latency/token/tokens-per-second metadata, confidence and rule-of-three upper bound, and a reproduce command. A generated example is available at [docs/sample-report.md](docs/sample-report.md).

### Demo without Docker

```bash
python -m demo.app
python -m pytest demo/tests
```

Failures are expected when running the intentionally flaky demo suite directly on the host.
