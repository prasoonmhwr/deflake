from __future__ import annotations

import re
from pathlib import Path

from deflake.runner import DeflakeError

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class PatchError(DeflakeError):
    """Raised when an LLM-provided patch cannot be parsed or applied."""


def _strip_code_fence(text: str) -> str:
    stripped = text.strip()
    lines = stripped.splitlines()
    if lines and lines[0].strip().startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    return "\n".join(lines)


def _normalize_patch_path(raw_path: str) -> str:
    path = raw_path.strip().split("\t", 1)[0].strip()
    if path.startswith('"') and path.endswith('"') and len(path) >= 2:
        path = path[1:-1]

    if path == "/dev/null":
        return path

    if path.startswith(("a/", "b/")):
        path = path[2:]
    while path.startswith("./"):
        path = path[2:]

    if not path:
        raise PatchError("patch contains an empty file path")
    if path.startswith("/") or Path(path).is_absolute():
        raise PatchError(f"absolute paths are not allowed in patches: {path!r}")
    if ".." in Path(path).parts:
        raise PatchError(f"parent-directory traversal is not allowed in patches: {path!r}")
    if Path(path).parts[0] in (".git", ".deflake"):
        raise PatchError(f"patches may not modify {Path(path).parts[0]}/")
    return path


def _resolve_target(project_root: Path, relative_path: str) -> Path:
    target = (project_root / relative_path).resolve()
    try:
        target.relative_to(project_root.resolve())
    except ValueError as exc:
        raise PatchError(f"patch path escapes the project root: {relative_path!r}") from exc
    return target


def _is_file_header(lines: list[str], index: int) -> bool:
    line = lines[index]
    return line.startswith("diff --git ") or (
        line.startswith("--- ")
        and index + 1 < len(lines)
        and lines[index + 1].startswith("+++ ")
    )


def _next_header_index(lines: list[str], index: int) -> int | None:
    cursor = index
    while cursor < len(lines) and not lines[cursor].strip():
        cursor += 1
    if cursor >= len(lines):
        return cursor
    if _HUNK_RE.match(lines[cursor]) or _is_file_header(lines, cursor):
        return cursor
    return None


def _parse_hunk(lines: list[str], index: int) -> tuple[tuple[int, list[str], list[str]], int]:
    header = lines[index]
    match = _HUNK_RE.match(header)
    if match is None:
        raise PatchError(f"malformed hunk header: {header!r}")

    old_start = int(match.group(1))
    index += 1
    old_lines: list[str] = []
    new_lines: list[str] = []

    while index < len(lines):
        line = lines[index]
        if line.startswith("\\ No newline at end of file"):
            index += 1
            continue
        if _HUNK_RE.match(line) or _is_file_header(lines, index):
            break
        if line == "":
            header_index = _next_header_index(lines, index)
            if header_index is not None:
                index = header_index
                break
            body = " "
        else:
            body = line

        prefix = body[0]
        if prefix not in (" ", "+", "-"):
            # Ignore any trailing prose, but do not loop forever on malformed data.
            break
        content = body[1:]
        if prefix == " ":
            old_lines.append(content)
            new_lines.append(content)
        elif prefix == "-":
            old_lines.append(content)
        else:
            new_lines.append(content)
        index += 1

    if not old_lines and not new_lines:
        raise PatchError(f"hunk at line {header!r} contains no lines")
    while index < len(lines) and lines[index].startswith("\\ No newline at end of file"):
        index += 1
    return (old_start, old_lines, new_lines), index


def _parse_patch(patch_text: str) -> list[tuple[str, str, list[tuple[int, list[str], list[str]]]]]:
    text = _strip_code_fence(patch_text).replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    index = 0
    parsed_files: list[tuple[str, str, list[tuple[int, list[str], list[str]]]]] = []

    while index < len(lines):
        line = lines[index]
        if line.startswith("diff --git "):
            index += 1
            continue
        if not line.startswith("--- "):
            index += 1
            continue

        if index + 1 >= len(lines) or not lines[index + 1].startswith("+++ "):
            raise PatchError("malformed patch: expected '+++ ...' after '--- ...'")
        old_path = _normalize_patch_path(line[4:])
        new_path = _normalize_patch_path(lines[index + 1][4:])
        index += 2

        # Skip metadata lines such as "new file mode" and "index ...".
        while index < len(lines) and not lines[index].startswith(("@@", "--- ", "diff --git ")):
            index += 1

        hunks: list[tuple[int, list[str], list[str]]] = []
        while True:
            while index < len(lines) and not lines[index].strip():
                index += 1
            if index < len(lines) and lines[index].startswith("@@"):
                hunk, index = _parse_hunk(lines, index)
                hunks.append(hunk)
            else:
                break

        if not hunks:
            raise PatchError(f"patch for {new_path!r} contains no hunks")
        parsed_files.append((old_path, new_path, hunks))

    if not parsed_files:
        raise PatchError("LLM response did not contain a unified diff")
    return parsed_files


def _apply_hunks(
    original_text: str,
    hunks: list[tuple[int, list[str], list[str]]],
    relative_path: str,
) -> str:
    had_trailing_newline = original_text.endswith("\n") or original_text == ""
    lines = original_text.splitlines()
    offset = 0

    for hunk_number, (old_start, old_block, new_block) in enumerate(hunks, start=1):
        old_count = len(old_block)
        if old_count == 0:
            expected = old_start + offset
        else:
            expected = old_start - 1 + offset

        if old_count == 0:
            position = max(0, min(expected, len(lines)))
        else:
            max_start = len(lines) - old_count
            if max_start < 0:
                raise PatchError(
                    f"hunk {hunk_number} for {relative_path} does not fit the current file"
                )
            position = -1
            if 0 <= expected <= max_start and lines[expected : expected + old_count] == old_block:
                position = expected
            else:
                candidates = sorted(
                    range(max_start + 1),
                    key=lambda candidate: abs(candidate - expected),
                )
                for candidate in candidates:
                    if lines[candidate : candidate + old_count] == old_block:
                        position = candidate
                        break
                if position == -1:
                    trimmed_block = [line.rstrip() for line in old_block]
                    for candidate in candidates:
                        segment = lines[candidate : candidate + old_count]
                        if [line.rstrip() for line in segment] == trimmed_block:
                            position = candidate
                            break
            if position == -1:
                raise PatchError(
                    f"hunk {hunk_number} for {relative_path} does not match the current file"
                )

        lines[position : position + old_count] = new_block
        offset += len(new_block) - old_count

    result = "\n".join(lines)
    if had_trailing_newline and lines:
        result += "\n"
    return result


_MASKING_KEYWORD_RE = re.compile(
    r"\b(?:monkeypatch|mock|mocker|patch|seed|freeze|freezegun|stub)\b",
    re.IGNORECASE,
)
_WORK_KEYWORD_RE = re.compile(r"(?:sleep|delay|retry|wait|timeout)", re.IGNORECASE)
_THRESHOLD_RE = re.compile(r"([<>]=?|==|!=)\s*(-?(?:\d+\.\d+|\d+))")


def patch_paths(patch_text: str) -> list[str]:
    """Return the relative target paths declared by a unified diff."""
    parsed_files = _parse_patch(patch_text)
    paths: list[str] = []
    for old_path, new_path, _hunks in parsed_files:
        path = old_path if new_path == "/dev/null" else new_path
        if path not in paths:
            paths.append(path)
    return paths


def patch_work_removal(patch_text: str) -> dict[str, object]:
    """Assess whether a patch net-deletes lines mentioning work/time keywords."""
    text = _strip_code_fence(patch_text).replace("\r\n", "\n").replace("\r", "\n")
    removed: list[str] = []
    added: list[str] = []
    terms: set[str] = set()
    for line in text.splitlines():
        if line.startswith(("+++ ", "--- ", "diff --git ", "@@", "\\ No newline")):
            continue
        if not line.startswith(("+", "-")):
            continue
        content = line[1:]
        matches = _WORK_KEYWORD_RE.findall(content)
        if not matches:
            continue
        terms.update(match.lower() for match in matches)
        if line.startswith("-"):
            removed.append(content)
        else:
            added.append(content)
    net_deleted = len(removed) - len(added)
    return {
        "removes_work": net_deleted > 0,
        "removed_work_lines": len(removed),
        "added_work_lines": len(added),
        "net_deleted_work_lines": net_deleted,
        "work_terms": sorted(terms),
    }


def patch_adds_masking(patch_text: str) -> list[str]:
    """Return masking-related keywords added by a patch."""
    text = _strip_code_fence(patch_text).replace("\r\n", "\n").replace("\r", "\n")
    terms: list[str] = []
    for line in text.splitlines():
        if line.startswith(("+++ ", "--- ")) or not line.startswith("+"):
            continue
        for match in _MASKING_KEYWORD_RE.finditer(line[1:]):
            term = match.group(0).lower()
            if term not in terms:
                terms.append(term)
    return terms
_NUMBER_RE = re.compile(r"-?(?:\d+\.\d+|\d+)")
_THRESHOLD_WORD_RE = re.compile(
    r"\b(?:deadline|timeout|limit|threshold|budget|max_|min_|wait)\w*\b",
    re.IGNORECASE,
)


def _numeric_thresholds(line: str) -> list[tuple[str, float]]:
    return [(match.group(1), float(match.group(2))) for match in _THRESHOLD_RE.finditer(line)]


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


def patch_modifies_assertion(patch_text: str) -> bool:
    """Return True if a patch edits an assert line or loosens a numeric bound."""
    text = _strip_code_fence(patch_text).replace("\r\n", "\n").replace("\r", "\n")
    removed: list[str] = []
    added: list[str] = []
    for line in text.splitlines():
        if line.startswith(("--- ", "+++ ", "diff --git ", "@@", "\\ No newline")):
            continue
        if line.startswith("-"):
            removed.append(line[1:])
        elif line.startswith("+"):
            added.append(line[1:])

    if any(re.search(r"\bassert\b", line) for line in removed + added):
        return True

    for old_line in removed:
        old_template = _line_template(old_line)
        old_thresholds = _numeric_thresholds(old_line)
        for new_line in added:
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


def apply_patch(
    patch_text: str,
    project_root: Path,
    *,
    backup_dir: Path | None = None,
) -> list[str]:
    """Apply a unified diff to project_root, returning changed relative paths."""
    project_root = project_root.resolve()
    parsed_files = _parse_patch(patch_text)
    state: dict[str, dict[str, object]] = {}

    for old_path, new_path, hunks in parsed_files:
        if new_path == "/dev/null":
            raise PatchError("deleting files is not supported")
        if old_path == "/dev/null":
            relative_path = new_path
            target = _resolve_target(project_root, relative_path)
            if target.exists():
                raise PatchError(f"new file already exists: {relative_path}")
            current_text = ""
            existed = False
            original_bytes: bytes | None = None
        else:
            if old_path != new_path:
                raise PatchError(
                    f"renaming files is not supported ({old_path!r} -> {new_path!r})"
                )
            relative_path = new_path
            target = _resolve_target(project_root, relative_path)
            if not target.is_file():
                raise PatchError(f"file does not exist: {relative_path}")
            if relative_path in state:
                current_text = str(state[relative_path]["new_text"])
                existed = bool(state[relative_path]["existed"])
                original_bytes = state[relative_path]["original_bytes"]  # type: ignore[assignment]
            else:
                original_bytes = target.read_bytes()
                current_text = original_bytes.decode("utf-8")
                existed = True

        new_text = _apply_hunks(current_text, hunks, relative_path)
        state[relative_path] = {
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
