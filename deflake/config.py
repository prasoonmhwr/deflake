from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from deflake.runner import DeflakeError

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.9/3.10 fallback
    tomllib = None  # type: ignore[assignment]

CONFIG_FILENAME = "deflake.toml"
ALTERNATE_CONFIG_FILENAME = ".deflake.toml"


class ConfigError(DeflakeError):
    """Raised when Deflake's configuration file is missing or invalid."""


def _parse_toml_fallback(text: str) -> dict[str, Any]:
    data: dict[str, Any] = {}
    current: dict[str, Any] | None = None
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            current = data.setdefault(section, {})
            continue
        if current is None or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        current[key.strip()] = value
    return data


def _load_toml(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"could not read config file {path}: {exc}") from exc
    try:
        if tomllib is not None:
            data = tomllib.loads(text)
        else:  # pragma: no cover
            data = _parse_toml_fallback(text)
    except Exception as exc:
        raise ConfigError(f"could not parse config file {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"config file {path} must contain a TOML table")
    return data


def find_config_file(
    *,
    project_root: Path | None = None,
    config_path: Path | None = None,
) -> Path:
    if config_path is not None:
        resolved = config_path.expanduser().resolve()
        if not resolved.is_file():
            raise ConfigError(f"config file does not exist: {config_path}")
        return resolved

    env_config = os.getenv("DEFLAKE_CONFIG", "").strip()
    if env_config:
        resolved = Path(env_config).expanduser().resolve()
        if not resolved.is_file():
            raise ConfigError(f"config file does not exist: {resolved}")
        return resolved

    candidates: list[Path] = []
    if project_root is not None:
        root = project_root.expanduser().resolve()
        candidates.extend([root / CONFIG_FILENAME, root / ALTERNATE_CONFIG_FILENAME])
    cwd = Path.cwd().resolve()
    candidates.extend([cwd / CONFIG_FILENAME, cwd / ALTERNATE_CONFIG_FILENAME])
    package_root = Path(__file__).resolve().parent.parent
    candidates.extend(
        [package_root / CONFIG_FILENAME, package_root / ALTERNATE_CONFIG_FILENAME]
    )

    seen: set[Path] = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        if candidate.is_file():
            return candidate
    raise ConfigError(
        f"could not find {CONFIG_FILENAME}; create one with:\n\n"
        "[llm]\n"
        'model = "auto"\n'
    )


def load_config(
    *,
    project_root: Path | None = None,
    config_path: Path | None = None,
) -> tuple[Path, dict[str, Any]]:
    path = find_config_file(project_root=project_root, config_path=config_path)
    data = _load_toml(path)
    llm = data.get("llm")
    if not isinstance(llm, dict):
        raise ConfigError(f"{path}: missing [llm] section")
    model = llm.get("model")
    if not isinstance(model, str) or not model.strip():
        raise ConfigError(f"{path}: [llm] model must be a non-empty string")
    return path, data
