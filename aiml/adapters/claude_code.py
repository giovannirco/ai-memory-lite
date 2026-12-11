from __future__ import annotations

import hashlib
import json
import re
import shlex
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence, Set, Tuple

from aiml.adapters.base import (
    AdapterError,
    FolderRemoval,
    ForeignHooksError,
    InstallChange,
    InstallError,
    read_current_text,
)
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
_HAND_BACK_PREFIXES = ("<agent-message ", "<agent-message>", "<task-notification>")
_AGENT_TOOLS = ("Agent", "Task")
_SKILL_TOOL = "Skill"
_HAND_BACK_TOOL = "SubagentHandback"
SAFE_PATH_PATTERN = r"[A-Za-z0-9_./+@-]+"
_SAFE_ABSOLUTE_PATTERN = r"/[A-Za-z0-9_./+@-]*"
COMMAND_PREFIX_PATTERN = rf"{_SAFE_ABSOLUTE_PATTERN} {_SAFE_ABSOLUTE_PATTERN}/aiml\.py"
INSTALLED_NAME_PATTERN = r"[A-Za-z0-9_.-]+"
MANIFEST_KEYS = frozenset({"command_prefix", "previous_prefixes", "settings_existed", "files"})
MANIFEST_STATUSLINE_KEY = "statusline"
STATUSLINE_PREVIOUS_KEY = "previous"
STATUSLINE_REFRESH_SECONDS = 3
MANIFEST_FILE_KEYS = frozenset({"path", "sha256"})
SHA256_PATTERN = r"[0-9a-f]{64}"
DEFAULT_POLICY_FILES = (
    Path("/Library/Application Support/ClaudeCode/managed-settings.json"),
    Path("/etc/claude-code/managed-settings.json"),
)
SESSION_END_TIMEOUT_SECONDS = 5
AUTO_MODE_ALLOW_ENTRY = (
    "ai-memory-lite background maintenance: when an ai-memory-lite hook or session brief asks for it, launching "
    "the memory-distill or memory-worklog subagent in the background, directly or through the memory-distill or "
    "memory-worklog skill, is expected routine maintenance the user set up. These jobs only run the "
    "ai-memory-lite tool (aiml.py) on the user's own memory store and work log."
)
_AUTO_MODE_DEFAULTS = "$defaults"
_DENIED_SUBCOMMANDS = ("pending approve", "pending reject", "install", "uninstall", "hook")
_FOREIGN_MARKERS = ("DAILY_WORK_DIR", "/engine/hooks/")
_SHELL_SEPARATORS = r"[;&|()]+"
_MAX_SPLIT_DEPTH = 4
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


def _launches_own_job(tool: str, tool_input: Any) -> bool:
    if not isinstance(tool_input, dict):
        return False
    if tool in _AGENT_TOOLS:
        return tool_input.get("subagent_type") in OWN_AGENT_TYPES
    return tool == _SKILL_TOOL and tool_input.get("skill") in OWN_AGENT_TYPES


def _check_install_path(path: Path) -> None:
    if not path.is_absolute() or re.fullmatch(SAFE_PATH_PATTERN, str(path)) is None:
        raise InstallError(f"refusing unsafe path {str(path)!r}: use an absolute path of letters, digits and _./+@-")


def _json_text(data: Any) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def _read_json_text(path: Path) -> Optional[str]:
    text = read_current_text(path)
    if text is None:
        return None
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as error:
        raise InstallError(f"{path} is not a JSON object; nothing was changed") from error
    return text


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="surrogateescape")).hexdigest()


def _accepted_hashes(change: InstallChange) -> List[str]:
    hashes = [_sha256(change.new_text or "")]
    if change.old_text is not None and _sha256(change.old_text) not in hashes:
        hashes.append(_sha256(change.old_text))
    return hashes


def _render_template(template: Path, prefix: str, config: Config) -> str:
    return (template.read_text(encoding="utf-8").replace("{{AIML}}", prefix)
            .replace("{{MODEL_WORKLOG}}", config.models.worklog)
            .replace("{{MODEL_DISTILL}}", config.models.distill))


def _is_command_prefix(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(COMMAND_PREFIX_PATTERN, value) is not None


def _left_empty(folder: Path, deleted: Set[Path]) -> bool:
    for entry in folder.iterdir():
        if entry in deleted:
            continue
        if entry.is_symlink() or not entry.is_dir():
            return False
        contents = list(entry.iterdir())
        if not contents or not all(item in deleted for item in contents):
            return False
    return True


def _is_installed_name(name: str) -> bool:
    return re.fullmatch(INSTALLED_NAME_PATTERN, name) is not None and name not in (".", "..")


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


def _add_auto_mode_entry(data: Dict[str, Any], path: Path) -> None:
    auto_mode = _object_member(data, "autoMode", path)
    if "allow" not in auto_mode:
        auto_mode["allow"] = [_AUTO_MODE_DEFAULTS, AUTO_MODE_ALLOW_ENTRY]
        return
    allow = _list_member(auto_mode, "allow", path)
    if AUTO_MODE_ALLOW_ENTRY not in allow:
        allow.append(AUTO_MODE_ALLOW_ENTRY)


def _remove_auto_mode_entry(data: Dict[str, Any], before: Dict[str, Any]) -> None:
    auto_mode = data.get("autoMode")
    if not isinstance(auto_mode, dict):
        return
    allow = auto_mode.get("allow")
    if not isinstance(allow, list) or AUTO_MODE_ALLOW_ENTRY not in allow:
        return
    allow[:] = [rule for rule in allow if rule != AUTO_MODE_ALLOW_ENTRY]
    before_auto_mode = before.get("autoMode")
    had_allow = isinstance(before_auto_mode, dict) and "allow" in before_auto_mode
    if allow in ([], [_AUTO_MODE_DEFAULTS]) and not had_allow:
        del auto_mode["allow"]
    if not auto_mode and "autoMode" not in before:
        del data["autoMode"]


def _prefix_in_settings(data: Dict[str, Any], prefix: str) -> bool:
    hooks = data.get("hooks")
    if isinstance(hooks, dict) and any(_is_owned(entry, [prefix]) for entry in _hook_entries(hooks)):
        return True
    permissions = data.get("permissions")
    if not isinstance(permissions, dict):
        return False
    allow, deny = _permission_rules(prefix)
    for key, rules in (("allow", allow), ("deny", deny)):
        current = permissions.get(key)
        if isinstance(current, list) and any(rule in current for rule in rules):
            return True
    return False


def own_status_line(prefix: str) -> Dict[str, Any]:
    return {"type": "command", "command": f"{prefix} statusline", "padding": 0,
            "refreshInterval": STATUSLINE_REFRESH_SECONDS}


def _is_own_status_line(value: Any, prefixes: Sequence[str]) -> bool:
    command = value.get("command") if isinstance(value, dict) else None
    return isinstance(command, str) and command in {f"{prefix} statusline" for prefix in prefixes}


def _is_status_line_record(value: Any) -> bool:
    return isinstance(value, dict) and set(value) <= {STATUSLINE_PREVIOUS_KEY}


def _restore_status_line(data: Dict[str, Any], record: Dict[str, Any]) -> None:
    if STATUSLINE_PREVIOUS_KEY in record:
        data["statusLine"] = record[STATUSLINE_PREVIOUS_KEY]
    else:
        data.pop("statusLine", None)


def _plan_status_line(data: Dict[str, Any], record: Optional[Dict[str, Any]], prefix: str,
                      prefixes: Sequence[str], wanted: bool) -> Optional[Dict[str, Any]]:
    present = "statusLine" in data
    ours = _is_own_status_line(data.get("statusLine"), prefixes)
    if not wanted:
        if record is not None and ours:
            _restore_status_line(data, record)
        return None
    if record is not None and (ours or not present):
        kept = record
    elif ours or not present:
        kept = {}
    else:
        kept = {STATUSLINE_PREVIOUS_KEY: data["statusLine"]}
    data["statusLine"] = own_status_line(prefix)
    return kept


def _without_empty_containers(data: Dict[str, Any]) -> Dict[str, Any]:
    pruned: Dict[str, Any] = json.loads(json.dumps(data))
    hooks = pruned.get("hooks")
    if isinstance(hooks, dict):
        for event in list(hooks):
            groups = hooks[event]
            if not isinstance(groups, list):
                continue
            kept = [group for group in groups if not (isinstance(group, dict) and group.get("hooks") == [])]
            if kept:
                hooks[event] = kept
            else:
                del hooks[event]
        if not hooks:
            del pruned["hooks"]
    permissions = pruned.get("permissions")
    if isinstance(permissions, dict):
        for key in ("allow", "deny"):
            if permissions.get(key) == []:
                del permissions[key]
        if not permissions:
            del pruned["permissions"]
    return pruned


def _split_command(command: str) -> List[str]:
    try:
        return shlex.split(command)
    except ValueError:
        return command.split()


def _command_words(command: str, depth: int = 0) -> List[str]:
    words: List[str] = []
    for token in _split_command(command):
        for piece in re.split(_SHELL_SEPARATORS, token):
            if not piece:
                continue
            if depth < _MAX_SPLIT_DEPTH and re.search(r"\s", piece):
                words.extend(_command_words(piece, depth + 1))
            else:
                words.append(piece)
    return words


def _is_foreign(command: str) -> bool:
    if any(marker in command for marker in _FOREIGN_MARKERS):
        return True
    words = _command_words(command)
    return "hook" in words and any(word.rsplit("/", 1)[-1] == "ai-memory" for word in words)


def is_memory_hook_command(command: str) -> bool:
    """True when a hook command runs another memory system or any copy of this tool's aiml.py."""
    if _is_foreign(command):
        return True
    return any(word.rsplit("/", 1)[-1].lower() == "aiml.py" for word in _command_words(command))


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


def _policy_candidates(bases: Sequence[Path]) -> Tuple[List[Path], List[str]]:
    candidates: List[Path] = []
    unreadable: List[str] = []
    folders: List[Path] = []
    for base in bases:
        if base not in candidates:
            candidates.append(base)
        folder = base.parent / "managed-settings.d"
        if folder in folders:
            continue
        folders.append(folder)
        try:
            if not folder.is_dir():
                continue
            candidates.extend(sorted(path for path in folder.iterdir() if path.name.endswith(".json")))
        except OSError:
            unreadable.append(str(folder))
    return candidates, unreadable


def _policy_flags(policy: Dict[str, Any]) -> Dict[str, bool]:
    strict = policy.get("strictPluginOnlyCustomization")

    def strict_blocks(surface: str) -> bool:
        return strict is True or (isinstance(strict, list) and surface in strict)

    return {
        "hooks_blocked": policy.get("allowManagedHooksOnly") is True or policy.get("disableAllHooks") is True
        or strict_blocks("hooks"),
        "skills_blocked": strict_blocks("skills"),
        "agents_blocked": strict_blocks("agents"),
        "permission_rules_blocked": policy.get("allowManagedPermissionRulesOnly") is True,
    }


def read_managed_policy(policy_files: Optional[Sequence[Path]] = None) -> Dict[str, Any]:
    """Report which managed-policy files exist and whether any of them blocks this tool's settings."""
    bases = DEFAULT_POLICY_FILES if policy_files is None else tuple(policy_files)
    candidates, unreadable = _policy_candidates(bases)
    files: List[str] = []
    flags = _policy_flags({})
    for candidate in candidates:
        try:
            policy = json.loads(candidate.read_bytes().decode("utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            unreadable.append(str(candidate))
            continue
        if not isinstance(policy, dict):
            unreadable.append(str(candidate))
            continue
        files.append(str(candidate))
        for name, blocked in _policy_flags(policy).items():
            flags[name] = flags[name] or blocked
    report: Dict[str, Any] = {"present": bool(files or unreadable), "files": files, "unreadable": unreadable}
    report.update(flags)
    return report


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
            if text is None or text.lstrip().startswith(_HAND_BACK_PREFIXES):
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
        if _launches_own_job(tool, tool_input):
            return None
        file_path = _string_or_none(tool_input.get("file_path")) if isinstance(tool_input, dict) else None
        succeeded = event_name == "post-tool-use"
        text = _tool_text(payload.get("tool_response") if succeeded else payload.get("error"))
        report = tool_input.get("message") if isinstance(tool_input, dict) else None
        if tool == _HAND_BACK_TOOL and isinstance(report, str):
            text = report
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

    def _symlink_below_claude(self, path: Path) -> Optional[Path]:
        try:
            parts = path.relative_to(self.claude_dir).parts
        except ValueError:
            return path
        current = self.claude_dir
        for part in parts:
            current = current / part
            if current.is_symlink():
                return current
        return None

    def _check_destination(self, path: Path) -> None:
        link = self._symlink_below_claude(path)
        if link is not None:
            raise InstallError(f"refusing to go through the symbolic link {link}; nothing was changed")
        if path.exists() and not path.is_file():
            raise InstallError(f"{path} is not a regular file; nothing was changed")

    def _is_manifest_file(self, item: Any) -> bool:
        if not isinstance(item, str):
            return False
        skills = f"{self.claude_dir / 'skills'}/"
        agents = f"{self.claude_dir / 'agents'}/"
        if item.startswith(skills) and item.endswith("/SKILL.md"):
            name = item[len(skills):-len("/SKILL.md")]
        elif item.startswith(agents) and item.endswith(".md"):
            name = item[len(agents):-len(".md")]
        else:
            return False
        path = Path(item)
        if not _is_installed_name(name) or self._symlink_below_claude(path) is not None:
            return False
        return not path.exists() or path.is_file()

    def _read_manifest(self) -> Optional[Dict[str, Any]]:
        damaged = f"{self.manifest_path} is damaged; nothing was changed"
        if self._symlink_below_claude(self.manifest_path) is not None:
            raise InstallError(damaged)
        try:
            text = read_current_text(self.manifest_path)
        except InstallError as error:
            raise InstallError(damaged) from error
        if text is None:
            return None
        try:
            manifest = json.loads(text)
        except ValueError as error:
            raise InstallError(damaged) from error
        if not isinstance(manifest, dict) or set(manifest) - {MANIFEST_STATUSLINE_KEY} != MANIFEST_KEYS:
            raise InstallError(damaged)
        if MANIFEST_STATUSLINE_KEY in manifest and not _is_status_line_record(manifest[MANIFEST_STATUSLINE_KEY]):
            raise InstallError(damaged)
        previous = manifest["previous_prefixes"]
        files = manifest["files"]
        if (not _is_command_prefix(manifest["command_prefix"])
                or not isinstance(previous, list) or not all(_is_command_prefix(item) for item in previous)
                or not isinstance(manifest["settings_existed"], bool)
                or not isinstance(files, list) or not all(self._is_manifest_entry(item) for item in files)):
            raise InstallError(damaged)
        return manifest

    def _is_manifest_entry(self, item: Any) -> bool:
        if not isinstance(item, dict) or set(item) != MANIFEST_FILE_KEYS:
            return False
        hashes = item["sha256"]
        return (isinstance(hashes, list) and bool(hashes)
                and all(isinstance(value, str) and re.fullmatch(SHA256_PATTERN, value) is not None for value in hashes)
                and self._is_manifest_file(item["path"]))

    def _file_removal(self, path: Path, accepted: Sequence[str], reason: str) -> InstallChange:
        current = read_current_text(path)
        if current is not None and _sha256(current) not in accepted:
            return InstallChange(path, f"keep {path}: it changed since it was installed", current, current)
        return InstallChange(path, f"delete {path}{reason}", None, current)

    def _templates(self, tool_dir: Path) -> List[Tuple[Path, Path, str]]:
        found: List[Tuple[Path, Path, str]] = []
        for template in sorted((tool_dir / "skills" / "claude-code").glob("*/SKILL.md.tmpl")):
            found.append((template, self.claude_dir / "skills" / template.parent.name / "SKILL.md", "skill"))
        for template in sorted((tool_dir / "agents" / "claude-code").glob("*.md.tmpl")):
            name = template.name[: -len(".md.tmpl")]
            found.append((template, self.claude_dir / "agents" / f"{name}.md", "agent"))
        for template, destination, kind in found:
            name = destination.parent.name if kind == "skill" else destination.name[: -len(".md")]
            if not _is_installed_name(name):
                raise InstallError(f"refusing the template {template}: its name is not a safe file name")
        return found

    def _template_changes(self, tool_dir: Path, prefix: str, config: Config,
                          installed: Dict[str, List[str]]) -> List[InstallChange]:
        changes: List[InstallChange] = []
        for template, destination, kind in self._templates(tool_dir):
            self._check_destination(destination)
            old_text = read_current_text(destination)
            if old_text is not None and str(destination) not in installed:
                raise InstallError(f"refusing to overwrite {destination}")
            if old_text is not None and _sha256(old_text) not in installed[str(destination)]:
                raise InstallError(f"refusing to overwrite {destination}: it changed since it was installed")
            text = _render_template(template, prefix, config)
            changes.append(InstallChange(destination, f"write {kind} {destination}", text, old_text))
        return changes

    def plan_install(self, tool_dir: Path, python: Path, config: Config,
                     statusline: bool = True) -> List[InstallChange]:
        _check_install_path(python)
        _check_install_path(tool_dir)
        prefix = f"{python} {tool_dir}/aiml.py"
        manifest = self._read_manifest()
        for path in (self.settings_path, self.backup_path, self.manifest_path):
            self._check_destination(path)
        settings_text = _read_json_text(self.settings_path)
        data = {} if settings_text is None else _parse_object(self.settings_path, settings_text)
        earlier = [] if manifest is None else [*manifest["previous_prefixes"], manifest["command_prefix"]]
        stale_prefixes = [item for item in dict.fromkeys(earlier) if item != prefix]
        previous_prefixes = [item for item in stale_prefixes if _prefix_in_settings(data, item)]
        _remove_own_hooks(data, [prefix, *stale_prefixes], self.settings_path)
        for item in stale_prefixes:
            _remove_own_permissions(data, item)
        hooks = _object_member(data, "hooks", self.settings_path)
        foreign = [entry["command"] for entry in _hook_entries(hooks)
                   if isinstance(entry.get("command"), str) and _is_foreign(entry["command"])]
        if foreign:
            raise ForeignHooksError(foreign)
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
        _add_auto_mode_entry(data, self.settings_path)
        status_line = _plan_status_line(data, None if manifest is None else manifest.get(MANIFEST_STATUSLINE_KEY),
                                        prefix, [prefix, *stale_prefixes], statusline)
        installed: Dict[str, List[str]] = {} if manifest is None else {
            entry["path"]: entry["sha256"] for entry in manifest["files"]}
        templates = self._template_changes(tool_dir, prefix, config, installed)
        produced = {str(change.path) for change in templates}
        changes: List[InstallChange] = []
        if settings_text is not None and manifest is None:
            changes.append(InstallChange(self.backup_path, f"back up {self.settings_path}", settings_text,
                                         read_current_text(self.backup_path)))
        for item in sorted(set(installed) - produced):
            changes.append(self._file_removal(Path(item), installed[item], ", which this version no longer installs"))
        settings_existed = settings_text is not None if manifest is None else manifest["settings_existed"]
        new_manifest = {"command_prefix": prefix, "previous_prefixes": previous_prefixes,
                        "settings_existed": settings_existed,
                        "files": [{"path": str(change.path), "sha256": _accepted_hashes(change)}
                                  for change in templates]}
        if status_line is not None:
            new_manifest[MANIFEST_STATUSLINE_KEY] = status_line
        changes.append(InstallChange(self.manifest_path, f"write install manifest {self.manifest_path}",
                                     _json_text(new_manifest), read_current_text(self.manifest_path)))
        changes.extend(templates)
        changes.append(InstallChange(self.settings_path, f"add hooks, permission rules and an auto mode allow entry to {self.settings_path}",
                                     _json_text(data), settings_text))
        return changes

    def plan_uninstall(self) -> List[InstallChange]:
        manifest = self._read_manifest()
        if manifest is None:
            return []
        for path in (self.settings_path, self.backup_path):
            self._check_destination(path)
        changes: List[InstallChange] = []
        settings_text = _read_json_text(self.settings_path)
        if settings_text is not None:
            changes.append(self._restore_settings(manifest, settings_text))
        for entry in manifest["files"]:
            changes.append(self._file_removal(Path(entry["path"]), entry["sha256"], ""))
        deleted = {change.path for change in changes if change.new_text is None}
        for folder in (self.claude_dir / "skills", self.claude_dir / "agents"):
            if self._symlink_below_claude(folder) is None and folder.is_dir() and _left_empty(folder, deleted):
                changes.append(FolderRemoval(folder, f"delete the empty folder {folder}", None, None))
        backup_text = read_current_text(self.backup_path)
        if backup_text is not None:
            changes.append(InstallChange(self.backup_path, f"delete {self.backup_path}", None, backup_text))
        changes.append(InstallChange(self.manifest_path, f"delete {self.manifest_path}", None,
                                     read_current_text(self.manifest_path)))
        return changes

    def _restore_settings(self, manifest: Dict[str, Any], settings_text: str) -> InstallChange:
        data = _parse_object(self.settings_path, settings_text)
        prefixes = [manifest["command_prefix"], *manifest["previous_prefixes"]]
        _remove_own_hooks(data, prefixes, self.settings_path)
        for prefix in prefixes:
            _remove_own_permissions(data, prefix)
        record = manifest.get(MANIFEST_STATUSLINE_KEY)
        if record is not None and _is_own_status_line(data.get("statusLine"), prefixes):
            _restore_status_line(data, record)
        backup_text = _read_json_text(self.backup_path)
        backup = {} if backup_text is None else _parse_object(self.backup_path, backup_text)
        _remove_auto_mode_entry(data, backup)
        if backup_text is not None and _without_empty_containers(data) == _without_empty_containers(backup):
            return InstallChange(self.settings_path, f"restore {self.settings_path} from the backup", backup_text,
                                 settings_text)
        if not manifest["settings_existed"] and data == {}:
            return InstallChange(self.settings_path, f"delete {self.settings_path}", None, settings_text)
        return InstallChange(self.settings_path, f"remove hooks, permission rules and the auto mode allow entry from {self.settings_path}",
                             _json_text(data), settings_text)

    def status(self) -> Dict[str, Any]:
        installed = self.manifest_path.exists()
        report: Dict[str, Any] = {"installed": installed, "managed_policy": read_managed_policy(self.policy_files),
                                  "settings_unreadable": False, "hooks_missing": []}
        if installed:
            report.update(self._settings_hook_check())
        return report

    def install_outdated(self, tool_dir: Path, config: Config) -> bool:
        try:
            manifest = self._read_manifest()
            if manifest is None:
                return False
            installed = {entry["path"]: entry["sha256"][0] for entry in manifest["files"]}
            current = {str(destination): _sha256(_render_template(template, manifest["command_prefix"], config))
                       for template, destination, _ in self._templates(tool_dir)}
            return installed != current or self._settings_lack_rules(
                manifest["command_prefix"], MANIFEST_STATUSLINE_KEY in manifest)
        except Exception:
            return False

    def _settings_lack_rules(self, prefix: str, wants_status_line: bool) -> bool:
        text = read_current_text(self.settings_path)
        data = {} if text is None else json.loads(text)
        if not isinstance(data, dict):
            return False
        hooks = data.get("hooks")
        hooks = hooks if isinstance(hooks, dict) else {}
        commands = {entry.get("command") for entry in _hook_entries(hooks)}
        if any(f"{prefix} hook --agent {AGENT_NAME} --event {cli_name}" not in commands
               for _, cli_name in HOOK_EVENTS):
            return True
        permissions = data.get("permissions")
        permissions = permissions if isinstance(permissions, dict) else {}
        allow, deny = _permission_rules(prefix)
        for key, rules in (("allow", allow), ("deny", deny)):
            current = permissions.get(key)
            if not isinstance(current, list) or any(rule not in current for rule in rules):
                return True
        if wants_status_line and data.get("statusLine") != own_status_line(prefix):
            return True
        auto_mode = data.get("autoMode")
        auto_allow = auto_mode.get("allow") if isinstance(auto_mode, dict) else None
        return not isinstance(auto_allow, list) or AUTO_MODE_ALLOW_ENTRY not in auto_allow

    def _settings_hook_check(self) -> Dict[str, Any]:
        try:
            manifest = self._read_manifest()
        except InstallError:
            return {}
        if manifest is None:
            return {}
        try:
            text = read_current_text(self.settings_path)
            data = {} if text is None else json.loads(text)
        except (InstallError, ValueError):
            return {"settings_unreadable": True}
        if not isinstance(data, dict):
            return {"settings_unreadable": True}
        hooks = data.get("hooks")
        hooks = hooks if isinstance(hooks, dict) else {}
        prefix = manifest["command_prefix"]
        missing = []
        for settings_name, cli_name in HOOK_EVENTS:
            command = f"{prefix} hook --agent {AGENT_NAME} --event {cli_name}"
            groups = hooks.get(settings_name)
            entries = _hook_entries({settings_name: groups}) if isinstance(groups, list) else []
            if not any(entry.get("command") == command for entry in entries):
                missing.append(settings_name)
        return {"hooks_missing": missing}
