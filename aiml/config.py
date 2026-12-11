from __future__ import annotations

import json
import os
import re
import zoneinfo
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Models:
    worklog: str = "haiku"
    distill: str = "opus"


@dataclass(frozen=True)
class RedactPattern:
    name: str
    regex: str


@dataclass(frozen=True)
class ProjectSettings:
    project: Optional[str]
    capture: Optional[bool]
    ignore_paths: Tuple[str, ...]


@dataclass(frozen=True)
class Config:
    memory_root: Path
    worklog_root: Optional[Path]
    capture_roots: Tuple[Path, ...]
    timezone: str
    brief_max_chars: int
    commit_interval_minutes: int
    raw_retention_days: int
    redact_extra_patterns: Tuple[RedactPattern, ...]
    redact_allowlist: Tuple[str, ...]
    models: Models
    worklog_min_new_events: int
    worklog_interval_minutes: int
    distill_min_events: int
    distill_min_minutes: int
    distill_max_sessions_per_run: int
    native_memory_dir: Optional[Path]
    git_sign_commits: bool
    projects: Dict[Path, ProjectSettings] = field(default_factory=dict)
    statusline_command: Optional[Path] = None


DEFAULT_CONFIG_PATH = Path("~/.config/ai-memory-lite/config.json")
CONFIG_ENV_VAR = "AIML_CONFIG"

_PATTERN_NAME = re.compile(r"[a-z0-9_]{1,40}")
_PATTERN_KEYS = frozenset(("name", "regex"))
_MODEL_KEYS = ("worklog", "distill")
_MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:\[\]-]{0,99}")
_ALLOWLIST_MIN_LENGTH = 8
_PROJECT_KEYS = frozenset(("project", "capture", "ignore_paths"))
_INT_RANGES: Dict[str, Tuple[int, Optional[int], int]] = {
    "brief_max_chars": (1500, 9500, 4000),
    "commit_interval_minutes": (0, None, 10),
    "raw_retention_days": (0, None, 0),
    "worklog_min_new_events": (1, None, 8),
    "worklog_interval_minutes": (0, None, 20),
    "distill_min_events": (1, None, 8),
    "distill_min_minutes": (0, None, 2),
    "distill_max_sessions_per_run": (1, None, 3),
}
_KNOWN_KEYS = frozenset(
    (
        "memory_root",
        "worklog_root",
        "capture_roots",
        "timezone",
        "redact_extra_patterns",
        "redact_allowlist",
        "models",
        "native_memory_dir",
        "git_sign_commits",
        "projects",
        "statusline_command",
        *_INT_RANGES,
    )
)


def config_path() -> Path:
    value = os.environ.get(CONFIG_ENV_VAR, "")
    raw = Path(value) if value else DEFAULT_CONFIG_PATH
    try:
        return raw.expanduser()
    except RuntimeError as err:
        raise ConfigError(f"{raw}: cannot expand ~: {err}") from err


def load_config(path: Optional[Path] = None) -> Config:
    """Read the JSON config file at `path` (default `config_path()`) and validate every value."""
    target = config_path() if path is None else path
    data = _read_object(target)
    unknown = sorted(set(data) - _KNOWN_KEYS)
    if unknown:
        raise ConfigError(f"{unknown[0]}: unknown key")
    if "memory_root" not in data:
        raise ConfigError("memory_root: required")
    ints = {name: _int_value(data, name, low, high, default) for name, (low, high, default) in _INT_RANGES.items()}
    return Config(
        memory_root=_absolute_path("memory_root", data["memory_root"]),
        worklog_root=_optional_path(data, "worklog_root"),
        capture_roots=_capture_roots(data.get("capture_roots", [])),
        timezone=_timezone(data.get("timezone", "UTC")),
        redact_extra_patterns=_patterns(data.get("redact_extra_patterns", [])),
        redact_allowlist=_allowlist(data.get("redact_allowlist", [])),
        models=_models(data.get("models", {})),
        native_memory_dir=_optional_path(data, "native_memory_dir"),
        git_sign_commits=_bool_value(data, "git_sign_commits"),
        projects=_projects(data.get("projects", {})),
        statusline_command=_optional_path(data, "statusline_command"),
        **ints,
    )


def _read_object(path: Path) -> Dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as err:
        raise ConfigError(f"{path}: cannot read config file: {err}") from err
    try:
        data = json.loads(text)
    except json.JSONDecodeError as err:
        raise ConfigError(f"{path}: not valid JSON: {err}") from err
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: must contain a JSON object")
    return data


def _absolute_path(key: str, value: Any) -> Path:
    if not isinstance(value, str):
        raise ConfigError(f"{key}: must be a string")
    try:
        path = Path(value).expanduser()
    except RuntimeError as err:
        raise ConfigError(f"{key}: cannot expand ~: {err}") from err
    if not path.is_absolute():
        raise ConfigError(f"{key}: must be an absolute path")
    return path


def _optional_path(data: Dict[str, Any], key: str) -> Optional[Path]:
    value = data.get(key)
    if value is None:
        return None
    return _absolute_path(key, value)


def _list_value(key: str, value: Any) -> List[Any]:
    if not isinstance(value, list):
        raise ConfigError(f"{key}: must be a list")
    return value


def _capture_roots(value: Any) -> Tuple[Path, ...]:
    items = _list_value("capture_roots", value)
    return tuple(_absolute_path(f"capture_roots[{index}]", item) for index, item in enumerate(items))


def _timezone(value: Any) -> str:
    if not isinstance(value, str):
        raise ConfigError("timezone: must be a string")
    try:
        zoneinfo.ZoneInfo(value)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError) as err:
        raise ConfigError(f"timezone: unknown time zone {value!r}") from err
    return value


def _int_value(data: Dict[str, Any], key: str, low: int, high: Optional[int], default: int) -> int:
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{key}: must be an integer")
    if high is not None and not low <= value <= high:
        raise ConfigError(f"{key}: must be between {low} and {high}")
    if value < low:
        raise ConfigError(f"{key}: must be {low} or more")
    return value


def _bool_value(data: Dict[str, Any], key: str) -> bool:
    value = data.get(key, False)
    if not isinstance(value, bool):
        raise ConfigError(f"{key}: must be true or false")
    return value


def _patterns(value: Any) -> Tuple[RedactPattern, ...]:
    items = _list_value("redact_extra_patterns", value)
    return tuple(_pattern(f"redact_extra_patterns[{index}]", item) for index, item in enumerate(items))


def _pattern(key: str, entry: Any) -> RedactPattern:
    if not isinstance(entry, dict) or set(entry) != _PATTERN_KEYS:
        raise ConfigError(f"{key}: must be an object with exactly the keys name and regex")
    name = entry["name"]
    if not isinstance(name, str) or not _PATTERN_NAME.fullmatch(name):
        raise ConfigError(f"{key}.name: must match [a-z0-9_]{{1,40}}")
    regex = entry["regex"]
    if not isinstance(regex, str):
        raise ConfigError(f"{key}.regex: must be a string")
    try:
        compiled = re.compile(regex)
    except re.error as err:
        raise ConfigError(f"{key}.regex: does not compile: {err}") from err
    if compiled.search("") is not None:
        raise ConfigError(f"{key}.regex: must not match the empty string")
    return RedactPattern(name=name, regex=regex)


def _allowlist(value: Any) -> Tuple[str, ...]:
    items = _list_value("redact_allowlist", value)
    for index, item in enumerate(items):
        if not isinstance(item, str) or len(item) < _ALLOWLIST_MIN_LENGTH:
            raise ConfigError(f"redact_allowlist[{index}]: needs {_ALLOWLIST_MIN_LENGTH} characters or more")
    return tuple(items)


def _models(value: Any) -> Models:
    if not isinstance(value, dict):
        raise ConfigError("models: must be an object")
    for key in value:
        if key not in _MODEL_KEYS:
            raise ConfigError(f"models.{key}: unknown key")
    for key, item in value.items():
        if not isinstance(item, str) or _MODEL_NAME.fullmatch(item) is None:
            raise ConfigError(f"models.{key}: must be 1 to 100 letters, digits or . _ : [ ] -, "
                              "starting with a letter or digit")
    return Models(**value)


def _projects(value: Any) -> Dict[Path, ProjectSettings]:
    if not isinstance(value, dict):
        raise ConfigError("projects: must be an object")
    projects: Dict[Path, ProjectSettings] = {}
    for raw_root, entry in value.items():
        key = f"projects.{raw_root}"
        try:
            root = _absolute_path(key, raw_root).resolve()
        except (OSError, RuntimeError, ValueError) as err:
            raise ConfigError(f"{key}: cannot resolve the path: {err}") from err
        if root in projects:
            raise ConfigError(f"{key}: names the same repository as another entry")
        projects[root] = _project_settings(key, entry)
    return projects


def _project_settings(key: str, entry: Any) -> ProjectSettings:
    if not isinstance(entry, dict):
        raise ConfigError(f"{key}: must be an object")
    for name in entry:
        if name not in _PROJECT_KEYS:
            raise ConfigError(f"{key}.{name}: unknown key")
    project = entry.get("project")
    if "project" in entry and (not isinstance(project, str) or not project.strip()):
        raise ConfigError(f"{key}.project: must be a non-empty string")
    capture = entry.get("capture")
    if "capture" in entry and not isinstance(capture, bool):
        raise ConfigError(f"{key}.capture: must be true or false")
    ignore_paths = entry.get("ignore_paths", [])
    if not isinstance(ignore_paths, list) or not all(isinstance(item, str) and item for item in ignore_paths):
        raise ConfigError(f"{key}.ignore_paths: must be a list of non-empty strings")
    return ProjectSettings(project=project.strip() if project is not None else None, capture=capture,
                           ignore_paths=tuple(ignore_paths))
