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


class Adapter(Protocol):
    name: str

    def parse(self, event_name: str, payload: Dict[str, Any], now: str) -> Optional[Event]: ...

    def render(self, event_name: str, result: HookResult) -> str: ...

    def plan_install(self, tool_dir: Path, python: Path, config: Config) -> List[InstallChange]: ...

    def plan_uninstall(self) -> List[InstallChange]: ...


def apply_changes(changes: Sequence[InstallChange]) -> None:
    for change in changes:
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


def get_adapter(name: str) -> Adapter:
    if name == "claude-code":
        from aiml.adapters.claude_code import ClaudeCodeAdapter

        return ClaudeCodeAdapter()
    raise AdapterError(f"unknown adapter: {name!r}")
