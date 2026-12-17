from deflake.fixer import assess_patch_masking, assess_patch_work
from deflake.patch import apply_patch, patch_modifies_assertion, patch_work_removal


def test_apply_patch_recomputes_wrong_hunk_counts(tmp_path) -> None:
    target = tmp_path / "sample.txt"
    target.write_text("one\ntwo\nthree\n", encoding="utf-8")
    patch = (
        "--- a/sample.txt\n"
        "+++ b/sample.txt\n"
        "@@ -1,99 +1,99 @@\n"
        " one\n"
        "-two\n"
        "+TWO\n"
        " three\n"
    )

    changed = apply_patch(patch, tmp_path)

    assert changed == ["sample.txt"]
    assert target.read_text(encoding="utf-8") == "one\nTWO\nthree\n"


def test_apply_patch_finds_shifted_context_with_wrong_start(tmp_path) -> None:
    target = tmp_path / "sample.txt"
    target.write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
    patch = (
        "--- a/sample.txt\n"
        "+++ b/sample.txt\n"
        "@@ -50,2 +50,2 @@\n"
        "-beta\n"
        "+BETA\n"
        " gamma\n"
    )

    apply_patch(patch, tmp_path)

    assert target.read_text(encoding="utf-8") == "alpha\nBETA\ngamma\n"


def test_patch_modifies_assertion_detects_assert_change() -> None:
    patch = (
        "--- a/test_demo.py\n"
        "+++ b/test_demo.py\n"
        "@@ -1 +1 @@\n"
        "-    assert elapsed < 0.04\n"
        "+    assert elapsed < 0.05\n"
    )
    assert patch_modifies_assertion(patch) is True


def test_patch_modifies_assertion_detects_loosened_numeric_threshold() -> None:
    loosened = (
        "--- a/demo/app.py\n"
        "+++ b/demo/app.py\n"
        "@@ -1 +1 @@\n"
        "-    if timeout < 5:\n"
        "+    if timeout < 10:\n"
    )
    tightened = (
        "--- a/demo/app.py\n"
        "+++ b/demo/app.py\n"
        "@@ -1 +1 @@\n"
        "-    if timeout < 10:\n"
        "+    if timeout < 5:\n"
    )
    assert patch_modifies_assertion(loosened) is True
    assert patch_modifies_assertion(tightened) is False


def test_patch_modifies_assertion_detects_loosened_deadline_assignment() -> None:
    loosened = (
        "--- a/demo/app.py\n"
        "+++ b/demo/app.py\n"
        "@@ -1 +1 @@\n"
        "-    DEADLINE_SECONDS = 0.04\n"
        "+    DEADLINE_SECONDS = 0.08\n"
    )
    assert patch_modifies_assertion(loosened) is True


def test_apply_patch_tolerates_trailing_whitespace_mismatch(tmp_path) -> None:
    target = tmp_path / "sample.txt"
    target.write_text("alpha  \nbeta\ngamma\n", encoding="utf-8")
    patch = (
        "--- a/sample.txt\n"
        "+++ b/sample.txt\n"
        "@@ -1,3 +1,3 @@\n"
        "-alpha\n"
        "-beta\n"
        "+ALPHA\n"
        "+BETA\n"
        " gamma\n"
    )

    apply_patch(patch, tmp_path)

    assert target.read_text(encoding="utf-8") == "ALPHA\nBETA\ngamma\n"


def test_patch_work_removal_flags_net_deleted_sleep_line() -> None:
    patch = (
        "--- a/demo/app.py\n"
        "+++ b/demo/app.py\n"
        "@@ -1 +1 @@\n"
        "-    time.sleep(0.05)\n"
        "+    pass\n"
    )
    result = patch_work_removal(patch)
    assert result["removes_work"] is True
    assert "sleep" in result["work_terms"]
    assert assess_patch_work(patch, "app fix")["removes_work"] is True
    assert assess_patch_work(patch, "test change")["removes_work"] is False


def test_patch_work_removal_allows_balanced_rewrites() -> None:
    patch = (
        "--- a/demo/app.py\n"
        "+++ b/demo/app.py\n"
        "@@ -1 +1 @@\n"
        "-    time.sleep(0.05)\n"
        "+    time.sleep(0.05)\n"
    )
    assert patch_work_removal(patch)["removes_work"] is False


def test_masking_heuristic_flags_monkeypatch_patch() -> None:
    patch = (
        "--- a/demo/tests/test_flaky.py\n"
        "+++ b/demo/tests/test_flaky.py\n"
        "@@ -20,0 +21,1 @@\n"
        '+    monkeypatch.setattr("demo.app.random.random", lambda: 1.0)\n'
    )
    assessment = assess_patch_masking(patch, "test change")
    assert assessment["masks_failure_path"] is True
    assert "monkeypatch" in assessment["mask_terms"]
