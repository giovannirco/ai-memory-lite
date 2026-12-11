from __future__ import annotations

import configparser
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Mapping, Optional, Tuple

from aiml.config import ProjectSettings

MARKER_FILENAME = ".ai-memory-lite.json"

_MARKER_KEYS = frozenset({"project", "capture", "ignore_paths"})
_REMOTE_NAMES = ("upstream", "origin")
_PORT_PATTERN = re.compile(r":[0-9]+$")
_SLUG_INVALID_RUN = re.compile(r"[^a-z0-9._-]+")
_SLUG_MAX_LENGTH = 80
_UNNAMED = "unnamed"


class MarkerError(Exception):
    pass


@dataclass(frozen=True)
class Marker:
    project: Optional[str]
    capture: Optional[bool]
    ignore_paths: Tuple[str, ...]


@dataclass(frozen=True)
class ProjectIdentity:
    key: str
    name: str
    source: str
    repo_root: Path
    marker: Optional[Marker]


def find_repo_root(cwd: Path) -> Optional[Path]:
    """Return the main repository folder holding cwd, following linked worktrees, or None outside any repository."""
    start = cwd.resolve()
    for folder in (start, *start.parents):
        entry = folder / ".git"
        if entry.is_dir():
            return folder
        if entry.is_file():
            return _root_from_git_file(folder, entry)
    return None


def read_marker(repo_root: Path) -> Optional[Marker]:
    path = repo_root / MARKER_FILENAME
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as error:
        if os.path.lexists(path):
            raise MarkerError(f"{path}: cannot be read: {error}") from error
        return None
    except (OSError, UnicodeDecodeError) as error:
        raise MarkerError(f"{path}: cannot be read: {error}") from error
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, RecursionError) as error:
        raise MarkerError(f"{path}: invalid JSON: {error}") from error
    return _parse_marker(path, data)


def normalize_remote_url(url: str) -> Optional[str]:
    """Reduce a git remote URL to a lowercase host/path identity, or None for local paths and bare hosts."""
    text = url.strip()
    if not text:
        return None
    has_scheme = "://" in text
    rest = text
    if has_scheme:
        scheme, rest = text.split("://", 1)
        if scheme.lower() == "file":
            return None
    rest = _drop_credentials(rest)
    split = _split_with_scheme(rest) if has_scheme else _split_scp(rest)
    if split is None:
        return None
    host, path = split
    if not host or not path:
        return None
    identity = f"{host}/{path}".lower().rstrip("/")
    if identity.endswith(".git"):
        identity = identity[: -len(".git")]
    identity = identity.rstrip("/")
    while "//" in identity:
        identity = identity.replace("//", "/")
    if "/" not in identity:
        return None
    return identity


def read_remote_url(repo_root: Path) -> Optional[str]:
    git_dir = _find_git_dir(repo_root)
    if git_dir is None:
        return None
    parser = configparser.RawConfigParser(strict=False, allow_no_value=True)
    try:
        with (git_dir / "config").open(encoding="utf-8") as handle:
            parser.read_file(handle)
    except (OSError, UnicodeDecodeError, configparser.Error):
        return None
    for name in _REMOTE_NAMES:
        section = f'remote "{name}"'
        if parser.has_section(section):
            value = parser.get(section, "url", fallback=None)
            if value:
                return value
    return None


def slugify_key(value: str) -> str:
    slug = _SLUG_INVALID_RUN.sub("-", value.lower()).lstrip(".-")[:_SLUG_MAX_LENGTH]
    return slug or _UNNAMED


def resolve_project(cwd: Path, projects: Optional[Mapping[Path, ProjectSettings]] = None) -> ProjectIdentity:
    """Name the project at cwd from its config entry, its marker, its upstream or origin remote, then its folder."""
    repo_root = find_repo_root(cwd) or cwd.resolve()
    settings = project_settings(projects, repo_root)
    file_marker = read_marker(repo_root)
    marker = _merge(settings, file_marker)
    if settings is not None and settings.project is not None:
        return _identity(settings.project, "config", repo_root, marker)
    if file_marker is not None and file_marker.project is not None:
        return _identity(file_marker.project, "marker", repo_root, marker)
    remote = read_remote_url(repo_root)
    normalized = normalize_remote_url(remote) if remote is not None else None
    if normalized is not None:
        return _identity(normalized.split("/", 1)[1], "remote", repo_root, marker)
    return _identity(repo_root.name or _UNNAMED, "folder", repo_root, marker)


def project_settings(projects: Optional[Mapping[Path, ProjectSettings]], repo_root: Path) -> Optional[ProjectSettings]:
    """Find the config entry for repo_root by path, then by file identity so other spellings of it match."""
    if not projects:
        return None
    exact = projects.get(repo_root)
    if exact is not None:
        return exact
    target = _file_identity(repo_root)
    if target is None:
        return None
    for root, settings in projects.items():
        if _file_identity(root) == target:
            return settings
    return None


def unmatched_project_roots(projects: Mapping[Path, ProjectSettings]) -> List[Path]:
    """List the config entries whose path is not the root of a repository."""
    unmatched: List[Path] = []
    for root in projects:
        identity = _file_identity(root)
        found = find_repo_root(root) if identity is not None and root.is_dir() else None
        if found is None or _file_identity(found) != identity:
            unmatched.append(root)
    return unmatched


def _file_identity(path: Path) -> Optional[Tuple[int, int]]:
    try:
        info = os.stat(path)
    except (OSError, ValueError):
        return None
    return info.st_dev, info.st_ino


def _merge(settings: Optional[ProjectSettings], marker: Optional[Marker]) -> Optional[Marker]:
    if settings is None:
        return marker
    if marker is None:
        return Marker(project=settings.project, capture=settings.capture, ignore_paths=settings.ignore_paths)
    captures = (settings.capture, marker.capture)
    capture = False if False in captures else next((value for value in captures if value is not None), None)
    ignore_paths = tuple(dict.fromkeys(settings.ignore_paths + marker.ignore_paths))
    return Marker(project=settings.project or marker.project, capture=capture, ignore_paths=ignore_paths)


def _identity(name: str, source: str, repo_root: Path, marker: Optional[Marker]) -> ProjectIdentity:
    return ProjectIdentity(key=slugify_key(name), name=name, source=source, repo_root=repo_root, marker=marker)


def _root_from_git_file(folder: Path, entry: Path) -> Path:
    git_dir = _read_gitdir(entry)
    if git_dir is None:
        return folder
    commondir_file = git_dir / "commondir"
    try:
        commondir = commondir_file.read_text(encoding="utf-8").splitlines()[0].strip()
    except (OSError, UnicodeDecodeError, IndexError):
        return folder
    common = (git_dir / commondir).resolve()
    if common.name == ".git":
        return common.parent
    return common


def _read_gitdir(entry: Path) -> Optional[Path]:
    try:
        lines = entry.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    if not lines or not lines[0].startswith("gitdir:"):
        return None
    target = lines[0][len("gitdir:") :].strip()
    if not target:
        return None
    return (entry.parent / target).resolve()


def _find_git_dir(repo_root: Path) -> Optional[Path]:
    entry = repo_root / ".git"
    if entry.is_dir():
        return entry
    if entry.is_file():
        return _read_gitdir(entry)
    if (repo_root / "HEAD").is_file() and (repo_root / "config").is_file():
        return repo_root
    return None


def _drop_credentials(rest: str) -> str:
    authority, slash, remainder = rest.partition("/")
    if "@" not in authority:
        return rest
    return authority.rsplit("@", 1)[1] + slash + remainder


def _split_with_scheme(rest: str) -> Tuple[str, str]:
    host, _, path = rest.partition("/")
    return _PORT_PATTERN.sub("", host), path


def _split_scp(rest: str) -> Optional[Tuple[str, str]]:
    colon = rest.find(":")
    if colon == -1:
        return None
    if "/" in rest[:colon]:
        return None
    host = rest[:colon]
    path = rest[colon + 1 :]
    if len(host) == 1 or "\\" in path:
        return None
    return host, path


def _parse_marker(path: Path, data: Any) -> Marker:
    if not isinstance(data, dict):
        raise MarkerError(f"{path}: must be a JSON object")
    unknown = sorted(set(data) - _MARKER_KEYS)
    if unknown:
        raise MarkerError(f"{path}: unknown keys {unknown}")
    project = data.get("project")
    if "project" in data and not isinstance(project, str):
        raise MarkerError(f"{path}: 'project' must be a string")
    capture = data.get("capture")
    if "capture" in data and not isinstance(capture, bool):
        raise MarkerError(f"{path}: 'capture' must be a boolean")
    ignore_paths = data.get("ignore_paths", [])
    if not isinstance(ignore_paths, list) or not all(isinstance(item, str) and item for item in ignore_paths):
        raise MarkerError(f"{path}: 'ignore_paths' must be a list of non-empty strings")
    stripped = project.strip() if project is not None else ""
    return Marker(project=stripped or None, capture=capture, ignore_paths=tuple(ignore_paths))
