from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Protocol, Sequence, Tuple

from aiml.event import Event
from aiml.storage import ensure_dir, write_atomic

if TYPE_CHECKING:
    from aiml.config import Config
    from aiml.hooks import HookResult


class AdapterError(Exception):
    pass


class InstallError(Exception):
    pass


class ForeignHooksError(InstallError):
    def __init__(self, commands: Sequence[str]) -> None:
        self.commands: Tuple[str, ...] = tuple(commands)
        super().__init__("hooks of another memory system are installed: " + ", ".join(self.commands))


@dataclass(frozen=True)
class InstallChange:
    path: Path
    description: str
    new_text: Optional[str]
    old_text: Optional[str]


@dataclass(frozen=True)
class FolderRemoval(InstallChange):
    pass


class Adapter(Protocol):
    name: str

    @property
    def claude_dir(self) -> Path: ...

    def parse(self, event_name: str, payload: Dict[str, Any], now: str) -> Optional[Event]: ...

    def render(self, event_name: str, result: HookResult) -> str: ...

    def plan_install(self, tool_dir: Path, python: Path, config: Config,
                     statusline: bool = True) -> List[InstallChange]: ...

    def plan_uninstall(self) -> List[InstallChange]: ...

    def status(self) -> Dict[str, Any]: ...

    def install_outdated(self, tool_dir: Path, config: Config) -> bool: ...


def read_current_text(path: Path) -> Optional[str]:
    """Return the file's text, or None when it does not exist."""
    try:
        return path.read_bytes().decode("utf-8", errors="surrogateescape")
    except FileNotFoundError:
        return None
    except OSError as error:
        raise InstallError(f"cannot read {path}: {error.strerror}; nothing was changed") from error


def apply_changes(changes: Sequence[InstallChange]) -> None:
    """Check that no target changed since planning, then write or delete each in order; equal text is left as is."""
    for change in changes:
        if isinstance(change, FolderRemoval):
            continue
        if read_current_text(change.path) != change.old_text:
            raise InstallError(f"{change.path} changed after the plan was made; nothing was changed")
    for change in changes:
        if isinstance(change, FolderRemoval):
            _remove_empty_folder(change.path)
            continue
        if change.new_text is not None and change.new_text == change.old_text:
            continue
        if change.new_text is not None:
            ensure_dir(change.path.parent)
            write_atomic(change.path, change.new_text)
            continue
        try:
            change.path.unlink()
        except FileNotFoundError:
            pass
        parent = change.path.parent
        if parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()


def _remove_empty_folder(path: Path) -> None:
    if path.is_symlink() or not path.is_dir() or any(path.iterdir()):
        return
    try:
        path.rmdir()
    except OSError as error:
        raise InstallError(f"cannot remove {path}: {error.strerror}") from error


def get_adapter(name: str) -> Adapter:
    if name == "claude-code":
        from aiml.adapters.claude_code import ClaudeCodeAdapter

        return ClaudeCodeAdapter()
    raise AdapterError(f"unknown adapter: {name!r}")
