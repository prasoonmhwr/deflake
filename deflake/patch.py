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


def _parse_hunk(lines: list[str], index: int) -> tuple[tuple[int, list[str], list[str]], int]:
    header = lines[index]
    match = _HUNK_RE.match(header)
    if match is None:
        raise PatchError(f"malformed hunk header: {header!r}")

    old_start = int(match.group(1))
    old_count = int(match.group(2)) if match.group(2) is not None else 1
    new_count = int(match.group(4)) if match.group(4) is not None else 1
    index += 1

    old_lines: list[str] = []
    new_lines: list[str] = []
    old_seen = 0
    new_seen = 0

    while index < len(lines) and (old_seen < old_count or new_seen < new_count):
        body = lines[index]
        if body.startswith("\\ No newline at end of file"):
            index += 1
            continue
        if (
            _HUNK_RE.match(body)
            or body.startswith("diff --git ")
            or (
                body.startswith("--- ")
                and index + 1 < len(lines)
                and lines[index + 1].startswith("+++ ")
            )
        ):
            break
        if body == "":
            body = " "

        prefix = body[0]
        content = body[1:]
        if prefix == " ":
            old_lines.append(content)
            new_lines.append(content)
            old_seen += 1
            new_seen += 1
        elif prefix == "-":
            old_lines.append(content)
            old_seen += 1
        elif prefix == "+":
            new_lines.append(content)
            new_seen += 1
        else:
            raise PatchError(f"malformed hunk line: {body!r}")
        index += 1

    if old_seen != old_count or new_seen != new_count:
        raise PatchError(
            f"hunk line count mismatch: expected -{old_count}/+{new_count}, "
            f"got -{old_seen}/+{new_seen}"
        )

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
                for delta in range(1, len(lines) + 1):
                    for candidate in (expected - delta, expected + delta):
                        if (
                            0 <= candidate <= max_start
                            and lines[candidate : candidate + old_count] == old_block
                        ):
                            position = candidate
                            break
                    if position != -1:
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
