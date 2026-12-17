from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from deflake.runner import DeflakeError


class PatchError(DeflakeError):
    """Raised when model-proposed search/replace edits cannot be applied."""


@dataclass(frozen=True)
class Edit:
    file: str
    search: str
    replace: str


_MASKING_KEYWORD_RE = re.compile(
    r"\b(?:monkeypatch|mock|mocker|patch|seed|freeze|freezegun|stub)\b",
    re.IGNORECASE,
)
_WORK_KEYWORD_RE = re.compile(r"(?:sleep|delay|retry|wait|timeout)", re.IGNORECASE)
_THRESHOLD_RE = re.compile(r"([<>]=?|==|!=)\s*(-?(?:\d+\.\d+|\d+))")
_NUMBER_RE = re.compile(r"-?(?:\d+\.\d+|\d+)")
_THRESHOLD_WORD_RE = re.compile(
    r"\b(?:deadline|timeout|limit|threshold|budget|max_|min_|wait)\w*\b",
    re.IGNORECASE,
)


def _normalize_path(raw_path: str) -> str:
    path = raw_path.strip().split("\t", 1)[0].strip()
    if path.startswith('"') and path.endswith('"') and len(path) >= 2:
        path = path[1:-1]
    while path.startswith("./"):
        path = path[2:]
    if not path:
        raise PatchError("edit contains an empty file path")
    if path.startswith("/") or Path(path).is_absolute():
        raise PatchError(f"absolute paths are not allowed in edits: {path!r}")
    if ".." in Path(path).parts:
        raise PatchError(f"parent-directory traversal is not allowed in edits: {path!r}")
    if Path(path).parts[0] in (".git", ".deflake"):
        raise PatchError(f"edits may not modify {Path(path).parts[0]}/")
    return path


def _coerce_edit(raw: Any, index: int) -> Edit:
    if isinstance(raw, Edit):
        file_value, search, replace = raw.file, raw.search, raw.replace
    elif isinstance(raw, dict):
        file_value = raw.get("file")
        search = raw.get("search")
        replace = raw.get("replace")
    else:
        raise PatchError(
            f"edit {index} is malformed: expected an object with file, search, replace"
        )
    if not isinstance(file_value, str) or not file_value.strip():
        raise PatchError(f"edit {index} is missing a non-empty 'file' string")
    if not isinstance(search, str) or not search:
        raise PatchError(f"edit {index} ({file_value}) is missing a non-empty 'search' string")
    if not isinstance(replace, str):
        raise PatchError(f"edit {index} ({file_value}) is missing a 'replace' string")
    return Edit(
        file=_normalize_path(file_value),
        search=search,
        replace=replace,
    )


def coerce_edits(edits: Any) -> list[Edit]:
    if not isinstance(edits, list):
        raise PatchError("edits must be a list of {file, search, replace} objects")
    if not edits:
        raise PatchError("model returned no edits")
    return [_coerce_edit(raw, index) for index, raw in enumerate(edits, start=1)]


def _resolve_target(project_root: Path, relative_path: str) -> Path:
    target = (project_root / relative_path).resolve()
    try:
        target.relative_to(project_root.resolve())
    except ValueError as exc:
        raise PatchError(f"edit path escapes the project root: {relative_path!r}") from exc
    return target


def _whitespace_pattern(search: str) -> re.Pattern[str]:
    parts = re.split(r"(\s+)", search)
    pattern = "".join(
        r"\s+" if part.isspace() else re.escape(part)
        for part in parts
        if part
    )
    return re.compile(pattern)


def _apply_search_replace(content: str, edit: Edit) -> str:
    exact_count = content.count(edit.search)
    if exact_count == 1:
        return content.replace(edit.search, edit.replace, 1)
    if exact_count > 1:
        raise PatchError(
            f"edit for {edit.file} failed: search snippet is not unique "
            f"({exact_count} exact matches)"
        )

    pattern = _whitespace_pattern(edit.search)
    matches = list(pattern.finditer(content))
    if not matches:
        raise PatchError(
            f"edit for {edit.file} failed: search snippet not found "
            "(exact and whitespace-normalized matching both failed)"
        )
    if len(matches) > 1:
        raise PatchError(
            f"edit for {edit.file} failed: search snippet is not unique "
            f"({len(matches)} whitespace-normalized matches)"
        )
    match = matches[0]
    return content[: match.start()] + edit.replace + content[match.end() :]


def apply_edits(
    edits: Any,
    project_root: Path,
    *,
    backup_dir: Path | None = None,
) -> list[str]:
    """Apply search/replace edits, returning changed relative paths."""
    project_root = project_root.resolve()
    coerced = coerce_edits(edits)
    state: dict[str, dict[str, object]] = {}

    for edit in coerced:
        target = _resolve_target(project_root, edit.file)
        if not target.is_file():
            raise PatchError(f"edit for {edit.file} failed: file does not exist")
        if edit.file in state:
            current_text = str(state[edit.file]["new_text"])
            existed = bool(state[edit.file]["existed"])
            original_bytes = state[edit.file]["original_bytes"]
        else:
            original_bytes = target.read_bytes()
            current_text = original_bytes.decode("utf-8")
            existed = True
        new_text = _apply_search_replace(current_text, edit)
        state[edit.file] = {
            "target": target,
            "new_text": new_text,
            "existed": existed,
            "original_bytes": original_bytes,
        }

    if backup_dir is not None:
        backup_dir = backup_dir.resolve()
        backup_dir.mkdir(parents=True, exist_ok=True)
        for relative_path, info in state.items():
            original_bytes = info["original_bytes"]
            if original_bytes is None:
                continue
            backup_path = backup_dir / relative_path
            backup_path.parent.mkdir(parents=True, exist_ok=True)
            backup_path.write_bytes(original_bytes)  # type: ignore[arg-type]

    for relative_path, info in state.items():
        target = info["target"]
        assert isinstance(target, Path)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_name(target.name + ".deflake.tmp")
            temporary.write_text(str(info["new_text"]), encoding="utf-8")
            temporary.replace(target)
        except OSError as exc:
            raise PatchError(f"could not write {relative_path}: {exc}") from exc

    return list(state)


# Backward-compatible import name; inputs are search/replace edits.
apply_patch = apply_edits


def patch_paths(edits: Any) -> list[str]:
    """Return target file paths declared by search/replace edits."""
    paths: list[str] = []
    for edit in coerce_edits(edits):
        if edit.file not in paths:
            paths.append(edit.file)
    return paths


def _diff_lines(edit: Edit) -> tuple[list[str], list[str]]:
    old_lines = edit.search.splitlines()
    new_lines = edit.replace.splitlines()
    removed: list[str] = []
    added: list[str] = []
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag in ("replace", "delete"):
            removed.extend(old_lines[i1:i2])
        if tag in ("replace", "insert"):
            added.extend(new_lines[j1:j2])
    return removed, added


def patch_adds_masking(edits: Any) -> list[str]:
    """Return masking-related keywords added by search/replace edits."""
    terms: list[str] = []
    for edit in coerce_edits(edits):
        _removed, added = _diff_lines(edit)
        for line in added:
            for match in _MASKING_KEYWORD_RE.finditer(line):
                term = match.group(0).lower()
                if term not in terms:
                    terms.append(term)
    return terms


def patch_work_removal(edits: Any) -> dict[str, object]:
    """Assess whether edits net-delete lines mentioning work/time keywords."""
    removed_work: list[str] = []
    added_work: list[str] = []
    terms: set[str] = set()
    for edit in coerce_edits(edits):
        removed, added = _diff_lines(edit)
        for line in removed:
            matches = _WORK_KEYWORD_RE.findall(line)
            if matches:
                removed_work.append(line)
                terms.update(match.lower() for match in matches)
        for line in added:
            matches = _WORK_KEYWORD_RE.findall(line)
            if matches:
                added_work.append(line)
                terms.update(match.lower() for match in matches)
    net_deleted = len(removed_work) - len(added_work)
    return {
        "removes_work": net_deleted > 0,
        "removed_work_lines": len(removed_work),
        "added_work_lines": len(added_work),
        "net_deleted_work_lines": net_deleted,
        "work_terms": sorted(terms),
    }


def _numeric_thresholds(line: str) -> list[tuple[str, float]]:
    return [
        (match.group(1), float(match.group(2)))
        for match in _THRESHOLD_RE.finditer(line)
    ]


def _line_template(line: str) -> str:
    return re.sub(r"-?\d+(?:\.\d+)?", "<N>", line.strip())


def _threshold_assignment_loosened(old_line: str, new_line: str) -> bool:
    if not _THRESHOLD_WORD_RE.search(old_line) and not _THRESHOLD_WORD_RE.search(new_line):
        return False
    old_numbers = [float(value) for value in _NUMBER_RE.findall(old_line)]
    new_numbers = [float(value) for value in _NUMBER_RE.findall(new_line)]
    if len(old_numbers) != len(new_numbers):
        return False
    lower_bound = bool(re.search(r"\bmin_|\bfloor", old_line, re.IGNORECASE))
    for old_value, new_value in zip(old_numbers, new_numbers):
        if old_value == new_value:
            continue
        if lower_bound:
            return new_value < old_value
        return new_value > old_value
    return False


def patch_modifies_assertion(edits: Any) -> bool:
    """Return True if edits edit an assert line or loosen a numeric bound."""
    coerced = coerce_edits(edits)
    all_removed: list[str] = []
    all_added: list[str] = []
    for edit in coerced:
        removed, added = _diff_lines(edit)
        all_removed.extend(removed)
        all_added.extend(added)

    if any(re.search(r"\bassert\b", line) for line in all_removed + all_added):
        return True

    for edit in coerced:
        matcher = difflib.SequenceMatcher(
            None, edit.search.splitlines(), edit.replace.splitlines()
        )
        old_lines = edit.search.splitlines()
        new_lines = edit.replace.splitlines()
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag != "replace":
                continue
            for old_line in old_lines[i1:i2]:
                old_template = _line_template(old_line)
                old_thresholds = _numeric_thresholds(old_line)
                for new_line in new_lines[j1:j2]:
                    if _line_template(new_line) != old_template:
                        continue
                    if old_thresholds:
                        new_thresholds = _numeric_thresholds(new_line)
                        for (old_op, old_value), (new_op, new_value) in zip(
                            old_thresholds, new_thresholds
                        ):
                            if old_op != new_op:
                                continue
                            if old_op in ("<", "<=") and new_value > old_value:
                                return True
                            if old_op in (">", ">=") and new_value < old_value:
                                return True
                    if _threshold_assignment_loosened(old_line, new_line):
                        return True
    return False
