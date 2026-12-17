import pytest

from deflake.fixer import assess_patch_masking, assess_patch_work
from deflake.patch import (
    PatchError,
    apply_edits,
    patch_modifies_assertion,
    patch_work_removal,
)


def test_apply_edits_exact_match_and_backup(tmp_path) -> None:
    target = tmp_path / "sample.py"
    original = "def f():\n    return 1\n"
    target.write_text(original, encoding="utf-8")
    edits = [
        {
            "file": "sample.py",
            "search": "    return 1",
            "replace": "    return 2",
        }
    ]

    changed = apply_edits(edits, tmp_path, backup_dir=tmp_path / "backup")

    assert changed == ["sample.py"]
    assert target.read_text(encoding="utf-8") == "def f():\n    return 2\n"
    assert (tmp_path / "backup" / "sample.py").read_text(encoding="utf-8") == original


def test_apply_edits_falls_back_to_whitespace_normalized_match(tmp_path) -> None:
    target = tmp_path / "sample.py"
    target.write_text("def  f():\n\treturn   1\n", encoding="utf-8")
    edits = [
        {
            "file": "sample.py",
            "search": "def f():\n    return 1",
            "replace": "def f():\n    return 2",
        }
    ]

    apply_edits(edits, tmp_path)

    assert target.read_text(encoding="utf-8") == "def f():\n    return 2\n"


def test_apply_edits_reports_snippet_not_found(tmp_path) -> None:
    target = tmp_path / "sample.py"
    target.write_text("value = 1\n", encoding="utf-8")
    edits = [
        {
            "file": "sample.py",
            "search": "missing = True",
            "replace": "missing = False",
        }
    ]

    with pytest.raises(PatchError) as exc_info:
        apply_edits(edits, tmp_path)

    message = str(exc_info.value)
    assert "sample.py" in message
    assert "not found" in message


def test_apply_edits_reports_snippet_not_unique(tmp_path) -> None:
    target = tmp_path / "sample.py"
    target.write_text("value = 1\nvalue = 1\n", encoding="utf-8")
    edits = [
        {
            "file": "sample.py",
            "search": "value = 1",
            "replace": "value = 2",
        }
    ]

    with pytest.raises(PatchError) as exc_info:
        apply_edits(edits, tmp_path)

    message = str(exc_info.value)
    assert "sample.py" in message
    assert "not unique" in message


def test_apply_edits_rejects_paths_outside_project(tmp_path) -> None:
    root = tmp_path / "inside"
    root.mkdir()
    edits = [
        {
            "file": "../outside.py",
            "search": "old",
            "replace": "new",
        }
    ]

    with pytest.raises(PatchError) as exc_info:
        apply_edits(edits, root)

    assert "parent-directory" in str(exc_info.value)


def test_patch_modifies_assertion_detects_assert_change() -> None:
    edits = [
        {
            "file": "test_demo.py",
            "search": "    assert elapsed < 0.04",
            "replace": "    assert elapsed < 0.05",
        }
    ]
    assert patch_modifies_assertion(edits) is True


def test_patch_modifies_assertion_detects_loosened_numeric_threshold() -> None:
    loosened = [
        {
            "file": "demo/app.py",
            "search": "    if timeout < 5:",
            "replace": "    if timeout < 10:",
        }
    ]
    tightened = [
        {
            "file": "demo/app.py",
            "search": "    if timeout < 10:",
            "replace": "    if timeout < 5:",
        }
    ]
    assert patch_modifies_assertion(loosened) is True
    assert patch_modifies_assertion(tightened) is False


def test_patch_modifies_assertion_detects_loosened_deadline_assignment() -> None:
    edits = [
        {
            "file": "demo/app.py",
            "search": "    DEADLINE_SECONDS = 0.04",
            "replace": "    DEADLINE_SECONDS = 0.08",
        }
    ]
    assert patch_modifies_assertion(edits) is True


def test_patch_work_removal_flags_net_deleted_sleep_line() -> None:
    edits = [
        {
            "file": "demo/app.py",
            "search": "    time.sleep(0.05)\n",
            "replace": "    pass\n",
        }
    ]
    result = patch_work_removal(edits)
    assert result["removes_work"] is True
    assert "sleep" in result["work_terms"]
    assert assess_patch_work(edits, "app fix")["removes_work"] is True
    assert assess_patch_work(edits, "test change")["removes_work"] is False


def test_patch_work_removal_allows_balanced_rewrites() -> None:
    edits = [
        {
            "file": "demo/app.py",
            "search": "    time.sleep(0.05)\n",
            "replace": "    time.sleep(0.05)\n",
        }
    ]
    assert patch_work_removal(edits)["removes_work"] is False


def test_masking_heuristic_flags_monkeypatch_patch() -> None:
    edits = [
        {
            "file": "demo/tests/test_flaky.py",
            "search": "def test_flaky():\n    assert True",
            "replace": (
                "def test_flaky():\n"
                '    monkeypatch.setattr("demo.app.random.random", lambda: 1.0)\n'
                "    assert True"
            ),
        }
    ]
    assessment = assess_patch_masking(edits, "test change")
    assert assessment["masks_failure_path"] is True
    assert "monkeypatch" in assessment["mask_terms"]
