from __future__ import annotations

import json
import re
import shlex
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence, Tuple

from aiml.adapters.base import AdapterError, ForeignHooksError, InstallChange, InstallError
from aiml.brief import INJECTION_HARD_CAP
from aiml.event import SESSION_ID_PATTERN, Event, EventKind

if TYPE_CHECKING:
    from aiml.config import Config
    from aiml.hooks import HookResult

HOOK_EVENTS = (("SessionStart", "session-start"), ("UserPromptSubmit", "user-prompt-submit"),
               ("PostToolUse", "post-tool-use"), ("PostToolUseFailure", "post-tool-use-failure"),
               ("Stop", "stop"), ("PreCompact", "pre-compact"), ("SessionEnd", "session-end"))
OWN_AGENT_TYPES = ("memory-worklog", "memory-distill")
AGENT_NAME = "claude-code"
LABEL_MAX_CHARS = 200
_CLI_NAMES = frozenset(cli for _, cli in HOOK_EVENTS)
_INJECT_LABELS = {"session-start": "SessionStart", "user-prompt-submit": "UserPromptSubmit"}
_SOURCE_KEYS = {"session-start": "source", "pre-compact": "trigger", "session-end": "reason"}
SAFE_PATH_PATTERN = r"[A-Za-z0-9_./+@-]+"
DEFAULT_POLICY_FILES = (
    Path("/Library/Application Support/ClaudeCode/managed-settings.json"),
    Path("/etc/claude-code/managed-settings.json"),
)
SESSION_END_TIMEOUT_SECONDS = 5
_DENIED_SUBCOMMANDS = ("pending approve", "pending reject", "install", "uninstall")
_FOREIGN_MARKERS = ("DAILY_WORK_DIR", "/engine/hooks/")
_SOURCE_KINDS = {
    "session-start": EventKind.SESSION_START,
    "pre-compact": EventKind.PRE_COMPACT,
    "session-end": EventKind.SESSION_END,
}


def _string_or_none(value: Any) -> Optional[str]:
    return value if isinstance(value, str) else None


def _label(value: Any) -> Optional[str]:
    return value[:LABEL_MAX_CHARS] if isinstance(value, str) else None


def _tool_text(value: Any) -> Optional[str]:
    if value is None or isinstance(value, str):
        return value
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _prompt_text(value: Any) -> Optional[str]:
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        return None
    parts = [
        block["text"]
        for block in value
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
    ]
    return "\n".join(parts) if parts else None


def _subagent_id(value: Any) -> Optional[str]:
    if isinstance(value, str) and value.strip():
        return value[:LABEL_MAX_CHARS]
    return None


def _check_install_path(path: Path) -> None:
    if not path.is_absolute() or re.fullmatch(SAFE_PATH_PATTERN, str(path)) is None:
        raise InstallError(f"refusing unsafe path {str(path)!r}: use an absolute path of letters, digits and _./+@-")


def _json_text(data: Any) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def _read_text(path: Path) -> Optional[str]:
    try:
        return path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return None
    except UnicodeDecodeError as error:
        raise InstallError(f"{path} is not a JSON object; nothing was changed") from error


def _parse_object(path: Path, text: str) -> Dict[str, Any]:
    try:
        data = json.loads(text)
    except ValueError as error:
        raise InstallError(f"{path} is not a JSON object; nothing was changed") from error
    if not isinstance(data, dict):
        raise InstallError(f"{path} is not a JSON object; nothing was changed")
    return data


def _permission_rules(prefix: str) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    allow = (f"Bash({prefix} *)",)
    deny = tuple(f"Bash({prefix} {subcommand}*)" for subcommand in _DENIED_SUBCOMMANDS)
    return allow, deny


def _hook_entries(hooks: Dict[str, Any]) -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    for groups in hooks.values():
        if not isinstance(groups, list):
            continue
        for group in groups:
            inner = group.get("hooks") if isinstance(group, dict) else None
            if isinstance(inner, list):
                entries.extend(entry for entry in inner if isinstance(entry, dict))
    return entries


def _is_owned(entry: Any, prefixes: Sequence[str]) -> bool:
    command = entry.get("command") if isinstance(entry, dict) else None
    return isinstance(command, str) and any(command.startswith(prefix + " ") for prefix in prefixes)


def _remove_own_hooks(data: Dict[str, Any], prefixes: Sequence[str], path: Path) -> None:
    hooks = data.get("hooks")
    if hooks is None:
        return
    if not isinstance(hooks, dict):
        raise InstallError(f"{path}: 'hooks' is not a JSON object; nothing was changed")
    removed_any = False
    for event in list(hooks):
        groups = hooks[event]
        if not isinstance(groups, list):
            continue
        kept_groups: List[Any] = []
        removed = False
        for group in groups:
            inner = group.get("hooks") if isinstance(group, dict) else None
            if not isinstance(inner, list):
                kept_groups.append(group)
                continue
            kept = [entry for entry in inner if not _is_owned(entry, prefixes)]
            if len(kept) == len(inner):
                kept_groups.append(group)
                continue
            removed = True
            if kept:
                group["hooks"] = kept
                kept_groups.append(group)
        if not removed:
            continue
        removed_any = True
        if kept_groups:
            hooks[event] = kept_groups
        else:
            del hooks[event]
    if removed_any and not hooks:
        del data["hooks"]


def _remove_own_permissions(data: Dict[str, Any], prefix: str) -> None:
    permissions = data.get("permissions")
    if not isinstance(permissions, dict):
        return
    allow, deny = _permission_rules(prefix)
    removed_any = False
    for key, rules in (("allow", allow), ("deny", deny)):
        current = permissions.get(key)
        if not isinstance(current, list):
            continue
        kept = [rule for rule in current if rule not in rules]
        if len(kept) == len(current):
            continue
        removed_any = True
        if kept:
            permissions[key] = kept
        else:
            del permissions[key]
    if removed_any and not permissions:
        del data["permissions"]


def _split_command(command: str) -> List[str]:
    try:
        return shlex.split(command)
    except ValueError:
        return command.split()


def _is_foreign(command: str) -> bool:
    if any(marker in command for marker in _FOREIGN_MARKERS):
        return True
    tokens = _split_command(command)
    return "hook" in tokens and any(token.rsplit("/", 1)[-1] == "ai-memory" for token in tokens)


def _object_member(container: Dict[str, Any], key: str, path: Path) -> Dict[str, Any]:
    value = container.setdefault(key, {})
    if not isinstance(value, dict):
        raise InstallError(f"{path}: {key!r} is not a JSON object; nothing was changed")
    return value


def _list_member(container: Dict[str, Any], key: str, path: Path) -> List[Any]:
    value = container.setdefault(key, [])
    if not isinstance(value, list):
        raise InstallError(f"{path}: {key!r} is not a JSON list; nothing was changed")
    return value


def _policy_candidates(bases: Sequence[Path]) -> List[Path]:
    candidates: List[Path] = []
    for base in bases:
        candidates.append(base)
        try:
            candidates.extend(sorted((base.parent / "managed-settings.d").glob("*.json")))
        except OSError:
            continue
    return candidates


def read_managed_policy(policy_files: Optional[Sequence[Path]] = None) -> Dict[str, Any]:
    bases = DEFAULT_POLICY_FILES if policy_files is None else tuple(policy_files)
    merged: Dict[str, Any] = {}
    files: List[str] = []
    for candidate in _policy_candidates(bases):
        try:
            data = json.loads(candidate.read_bytes().decode("utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        merged.update(data)
        files.append(str(candidate))
    strict = merged.get("strictPluginOnlyCustomization")

    def strict_blocks(surface: str) -> bool:
        return strict is True or (isinstance(strict, list) and surface in strict)

    return {
        "present": bool(files),
        "files": files,
        "hooks_blocked": merged.get("allowManagedHooksOnly") is True or merged.get("disableAllHooks") is True
        or strict_blocks("hooks"),
        "skills_blocked": strict_blocks("skills"),
        "agents_blocked": strict_blocks("agents"),
        "permission_rules_blocked": merged.get("allowManagedPermissionRulesOnly") is True,
    }


class ClaudeCodeAdapter:
    name = AGENT_NAME

    def __init__(self, home: Optional[Path] = None, policy_files: Optional[Sequence[Path]] = None) -> None:
        self.home = home if home is not None else Path.home()
        self.policy_files: Optional[Tuple[Path, ...]] = tuple(policy_files) if policy_files is not None else None

    def parse(self, event_name: str, payload: Dict[str, Any], now: str) -> Optional[Event]:
        if not isinstance(payload, dict) or event_name not in _CLI_NAMES:
            return None
        session_id = payload.get("session_id")
        if not isinstance(session_id, str) or re.fullmatch(SESSION_ID_PATTERN, session_id) is None:
            return None
        cwd = payload.get("cwd")
        if not isinstance(cwd, str) or not cwd:
            return None
        if payload.get("agent_type") in OWN_AGENT_TYPES:
            return None
        fields: Dict[str, Any] = {
            "agent": AGENT_NAME,
            "session_id": session_id,
            "cwd": cwd,
            "ts": now,
            "subagent_id": _subagent_id(payload.get("agent_id")),
        }
        if event_name in _SOURCE_KINDS:
            return Event(kind=_SOURCE_KINDS[event_name], source=_label(payload.get(_SOURCE_KEYS[event_name])),
                         **fields)
        if event_name == "user-prompt-submit":
            text = _prompt_text(payload.get("prompt"))
            if text is None:
                return None
            return Event(kind=EventKind.USER_PROMPT, text=text, **fields)
        if event_name == "stop":
            return Event(kind=EventKind.ASSISTANT_TEXT, text=_string_or_none(payload.get("last_assistant_message")),
                         stop_hook_active=payload.get("stop_hook_active") is True, **fields)
        return self._tool_event(event_name, payload, fields)

    def _tool_event(self, event_name: str, payload: Dict[str, Any], fields: Dict[str, Any]) -> Optional[Event]:
        tool = payload.get("tool_name")
        if not isinstance(tool, str):
            return None
        tool_input = payload.get("tool_input")
        file_path = _string_or_none(tool_input.get("file_path")) if isinstance(tool_input, dict) else None
        succeeded = event_name == "post-tool-use"
        text = _tool_text(payload.get("tool_response") if succeeded else payload.get("error"))
        return Event(kind=EventKind.TOOL_RESULT, tool=tool[:LABEL_MAX_CHARS], tool_ok=succeeded, file_path=file_path,
                     text=text, **fields)

    def render(self, event_name: str, result: HookResult) -> str:
        if event_name == "stop" and result.block_stop_reason is not None:
            return json.dumps({"decision": "block", "reason": result.block_stop_reason})
        label = _INJECT_LABELS.get(event_name)
        if label is not None and result.inject is not None:
            if len(result.inject) > INJECTION_HARD_CAP:
                raise AdapterError(f"injection of {len(result.inject)} characters exceeds {INJECTION_HARD_CAP}")
            return json.dumps({"hookSpecificOutput": {"hookEventName": label, "additionalContext": result.inject}})
        return "{}"

    @property
    def claude_dir(self) -> Path:
        return self.home / ".claude"

    @property
    def settings_path(self) -> Path:
        return self.claude_dir / "settings.json"

    @property
    def manifest_path(self) -> Path:
        return self.claude_dir / "ai-memory-lite" / "install.json"

    @property
    def backup_path(self) -> Path:
        return self.claude_dir / "ai-memory-lite" / "settings.backup.json"

    def _read_manifest(self) -> Optional[Dict[str, Any]]:
        text = _read_text(self.manifest_path)
        if text is None:
            return None
        manifest = _parse_object(self.manifest_path, text)
        files = manifest.get("files")
        if (not isinstance(manifest.get("command_prefix"), str)
                or not isinstance(manifest.get("settings_existed"), bool)
                or not isinstance(files, list) or not all(isinstance(item, str) for item in files)):
            raise InstallError(f"{self.manifest_path} is damaged; nothing was changed")
        return manifest

    def _templates(self, tool_dir: Path) -> List[Tuple[Path, Path, str]]:
        found: List[Tuple[Path, Path, str]] = []
        for template in sorted((tool_dir / "skills" / "claude-code").glob("*/SKILL.md.tmpl")):
            found.append((template, self.claude_dir / "skills" / template.parent.name / "SKILL.md", "skill"))
        for template in sorted((tool_dir / "agents" / "claude-code").glob("*.md.tmpl")):
            found.append((template, self.claude_dir / "agents" / template.name[: -len(".tmpl")], "agent"))
        return found

    def plan_install(self, tool_dir: Path, python: Path, config: Config) -> List[InstallChange]:
        _check_install_path(python)
        _check_install_path(tool_dir)
        prefix = f"{python} {tool_dir}/aiml.py"
        manifest = self._read_manifest()
        settings_text = _read_text(self.settings_path)
        data = {} if settings_text is None else _parse_object(self.settings_path, settings_text)
        prefixes = [prefix] if manifest is None else [manifest["command_prefix"], prefix]
        _remove_own_hooks(data, prefixes, self.settings_path)
        foreign = [entry["command"] for entry in _hook_entries(data.get("hooks", {}))
                   if isinstance(entry.get("command"), str) and _is_foreign(entry["command"])]
        if foreign:
            raise ForeignHooksError(foreign)
        hooks = _object_member(data, "hooks", self.settings_path)
        for settings_name, cli_name in HOOK_EVENTS:
            entry: Dict[str, Any] = {"type": "command",
                                     "command": f"{prefix} hook --agent {AGENT_NAME} --event {cli_name}"}
            if settings_name == "SessionEnd":
                entry["timeout"] = SESSION_END_TIMEOUT_SECONDS
            _list_member(hooks, settings_name, self.settings_path).append({"hooks": [entry]})
        permissions = _object_member(data, "permissions", self.settings_path)
        allow, deny = _permission_rules(prefix)
        for key, rules in (("allow", allow), ("deny", deny)):
            current = _list_member(permissions, key, self.settings_path)
            current.extend(rule for rule in rules if rule not in current)
        installed = set() if manifest is None else set(manifest["files"])
        changes: List[InstallChange] = []
        if settings_text is not None and manifest is None:
            changes.append(InstallChange(self.backup_path, f"back up {self.settings_path}", settings_text))
        for template, destination, kind in self._templates(tool_dir):
            if (destination.exists() or destination.is_symlink()) and str(destination) not in installed:
                raise InstallError(f"refusing to overwrite {destination}")
            text = (template.read_text(encoding="utf-8").replace("{{AIML}}", prefix)
                    .replace("{{MODEL_WORKLOG}}", config.models.worklog)
                    .replace("{{MODEL_DISTILL}}", config.models.distill))
            changes.append(InstallChange(destination, f"write {kind} {destination}", text))
        settings_existed = settings_text is not None if manifest is None else manifest["settings_existed"]
        new_manifest = {"command_prefix": prefix, "settings_existed": settings_existed,
                        "files": [str(change.path) for change in changes if change.path != self.backup_path]}
        changes.append(InstallChange(self.manifest_path, f"write install manifest {self.manifest_path}",
                                     _json_text(new_manifest)))
        changes.append(InstallChange(self.settings_path, f"add hooks and permission rules to {self.settings_path}",
                                     _json_text(data)))
        return changes

    def plan_uninstall(self) -> List[InstallChange]:
        manifest = self._read_manifest()
        if manifest is None:
            return []
        changes: List[InstallChange] = []
        settings_text = _read_text(self.settings_path)
        if settings_text is not None:
            changes.append(self._restore_settings(manifest, settings_text))
        for item in manifest["files"]:
            changes.append(InstallChange(Path(item), f"delete {item}", None))
        if self.backup_path.exists():
            changes.append(InstallChange(self.backup_path, f"delete {self.backup_path}", None))
        changes.append(InstallChange(self.manifest_path, f"delete {self.manifest_path}", None))
        return changes

    def _restore_settings(self, manifest: Dict[str, Any], settings_text: str) -> InstallChange:
        data = _parse_object(self.settings_path, settings_text)
        prefix = manifest["command_prefix"]
        _remove_own_hooks(data, [prefix], self.settings_path)
        _remove_own_permissions(data, prefix)
        backup_text = _read_text(self.backup_path)
        if backup_text is not None and data == _parse_object(self.backup_path, backup_text):
            return InstallChange(self.settings_path, f"restore {self.settings_path} from the backup", backup_text)
        if not manifest["settings_existed"] and data == {}:
            return InstallChange(self.settings_path, f"delete {self.settings_path}", None)
        return InstallChange(self.settings_path, f"remove hooks and permission rules from {self.settings_path}",
                             _json_text(data))

    def status(self) -> Dict[str, Any]:
        return {"installed": self.manifest_path.exists(), "managed_policy": read_managed_policy(self.policy_files)}
