from __future__ import annotations

import json
import stat
from pathlib import Path
from typing import Any, Dict, List

from aiml.adapters.base import ForeignHooksError, InstallError, apply_changes
from aiml.adapters.claude_code import ClaudeCodeAdapter, read_managed_policy
from tests.builders import MemoryCase

PYTHON = Path("/usr/bin/python3")
ORIGINAL = """{
    "theme":"dark",
  "statusLine": {"type": "command", "command": "/opt/tools/status-line"},
  "hooks": {
    "Stop": [{"hooks": [{"type": "command", "command": "/opt/tools/notify done"}]}],
    "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "/opt/tools/guard.sh", "timeout": 10}]}]
  }
}"""


class InstallerTests(MemoryCase):
    def setUp(self) -> None:
        super().setUp()
        self.tool = self.tmp / "ai-memory-lite"
        self.tool.mkdir()
        self.claude = self.home / ".claude"
        self.settings = self.claude / "settings.json"
        self.adapter = ClaudeCodeAdapter(home=self.home, policy_files=[])
        self.prefix = "/usr/bin/python3 %s/aiml.py" % self.tool

    def write_settings(self, text: str) -> None:
        self.claude.mkdir(parents=True, exist_ok=True)
        self.settings.write_text(text, encoding="utf-8")

    def install(self) -> None:
        apply_changes(self.adapter.plan_install(self.tool, PYTHON, self.config))

    def uninstall(self) -> None:
        apply_changes(self.adapter.plan_uninstall())

    def data(self) -> Dict[str, Any]:
        return json.loads(self.settings.read_text(encoding="utf-8"))

    def commands(self, event: str) -> List[str]:
        return [hook["command"] for group in self.data()["hooks"][event] for hook in group["hooks"]]

    def test_plan_writes_nothing(self) -> None:
        self.adapter.plan_install(self.tool, PYTHON, self.config)
        self.assertFalse(self.claude.exists())

    def test_fresh_install(self) -> None:
        self.install()
        data = self.data()
        self.assertEqual(sorted(data["hooks"]), ["PostToolUse", "PostToolUseFailure", "PreCompact", "SessionEnd",
                                                 "SessionStart", "Stop", "UserPromptSubmit"])
        self.assertEqual(data["hooks"]["Stop"],
                         [{"hooks": [{"type": "command",
                                      "command": self.prefix + " hook --agent claude-code --event stop"}]}])
        self.assertEqual(data["hooks"]["SessionEnd"][0]["hooks"][0]["timeout"], 5)
        self.assertEqual(self.commands("PostToolUseFailure"),
                         [self.prefix + " hook --agent claude-code --event post-tool-use-failure"])
        self.assertEqual(data["permissions"], {
            "allow": ["Bash(%s *)" % self.prefix],
            "deny": ["Bash(%s pending approve*)" % self.prefix, "Bash(%s pending reject*)" % self.prefix,
                     "Bash(%s install*)" % self.prefix, "Bash(%s uninstall*)" % self.prefix]})
        self.assertEqual(stat.S_IMODE(self.settings.stat().st_mode), 0o600)
        self.assertTrue(self.adapter.status()["installed"])

    def test_merge_keeps_every_other_entry(self) -> None:
        self.write_settings(ORIGINAL)
        self.install()
        data = self.data()
        self.assertEqual((data["theme"], data["statusLine"]["command"]), ("dark", "/opt/tools/status-line"))
        self.assertEqual(data["hooks"]["PreToolUse"], json.loads(ORIGINAL)["hooks"]["PreToolUse"])
        self.assertEqual(self.commands("Stop"),
                         ["/opt/tools/notify done", self.prefix + " hook --agent claude-code --event stop"])
        self.assertEqual((self.claude / "ai-memory-lite" / "settings.backup.json").read_text(encoding="utf-8"),
                         ORIGINAL)

    def test_install_twice_then_uninstall_restores_the_exact_bytes(self) -> None:
        self.write_settings(ORIGINAL)
        self.install()
        self.install()
        self.assertEqual(len(self.commands("Stop")), 2)
        self.assertEqual(self.data()["permissions"]["allow"], ["Bash(%s *)" % self.prefix])
        self.assertEqual(len(self.data()["permissions"]["deny"]), 4)
        self.uninstall()
        self.assertEqual(self.settings.read_bytes(), ORIGINAL.encode("utf-8"))
        self.assertFalse((self.claude / "ai-memory-lite").exists())
        self.assertFalse(self.adapter.status()["installed"])

    def test_uninstall_keeps_what_the_user_changed_since(self) -> None:
        self.write_settings(ORIGINAL)
        self.install()
        edited = self.data()
        edited["model"] = "opus"
        edited["permissions"]["allow"].append("Bash(ls *)")
        edited["permissions"]["deny"].insert(0, "Bash(rm -rf *)")
        self.settings.write_text(json.dumps(edited), encoding="utf-8")
        self.uninstall()
        expected = json.loads(ORIGINAL)
        expected["model"] = "opus"
        expected["permissions"] = {"allow": ["Bash(ls *)"], "deny": ["Bash(rm -rf *)"]}
        self.assertEqual(self.data(), expected)

    def test_no_settings_before_means_no_settings_after(self) -> None:
        self.install()
        self.uninstall()
        self.assertFalse(self.settings.exists())
        self.assertEqual(self.adapter.plan_uninstall(), [])

    def test_ai_memory_hooks_stop_the_install(self) -> None:
        foreign = "/opt/bin/ai-memory --data-dir '/data/ai-memory' hook --event stop --agent claude-code"
        self.write_settings(json.dumps({"hooks": {"Stop": [{"matcher": "", "hooks": [
            {"type": "command", "command": foreign}]}]}}))
        before = self.settings.read_bytes()
        with self.assertRaises(ForeignHooksError) as caught:
            self.adapter.plan_install(self.tool, PYTHON, self.config)
        self.assertEqual(caught.exception.commands, (foreign,))
        self.assertEqual(self.settings.read_bytes(), before)

    def test_daily_work_hooks_stop_the_install(self) -> None:
        foreign = ("bash -c 'export DAILY_WORK_DIR=\"/w/daily-work\";  "
                   "\"/w/daily-work/engine/hooks/capture/stop.sh\" 2>/dev/null || true'")
        self.write_settings(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": foreign}]}]}}))
        with self.assertRaises(ForeignHooksError):
            self.adapter.plan_install(self.tool, PYTHON, self.config)

    def test_own_entries_and_lookalike_paths_are_not_foreign(self) -> None:
        self.write_settings(json.dumps({"hooks": {"Stop": [{"hooks": [
            {"type": "command", "command": "/opt/ai-memory-tools/notify hook"}]}]}}))
        self.install()
        self.install()
        self.assertEqual(len(self.commands("Stop")), 2)

    def test_broken_settings_stop_the_install(self) -> None:
        for text in ("{ not json", "[1, 2]"):
            self.write_settings(text)
            with self.assertRaises(InstallError):
                self.adapter.plan_install(self.tool, PYTHON, self.config)
            self.assertEqual(self.settings.read_text(encoding="utf-8"), text)

    def test_wrong_shapes_stop_the_install(self) -> None:
        for text in ('{"hooks": null}', '{"hooks": []}', '{"permissions": null}', '{"hooks": {"Stop": null}}'):
            self.write_settings(text)
            with self.assertRaises(InstallError):
                self.adapter.plan_install(self.tool, PYTHON, self.config)
            self.assertEqual(self.settings.read_text(encoding="utf-8"), text)

    def test_unsafe_paths_are_refused(self) -> None:
        for python, tool in ((Path("/opt/my python/bin/python3"), self.tool), (Path("python3"), self.tool),
                             (PYTHON, Path("/opt/x;rm -rf ~")), (PYTHON, Path("/opt/$(id)"))):
            with self.assertRaises(InstallError):
                self.adapter.plan_install(tool, python, self.config)

    def test_templates_are_found_by_directory_and_filled(self) -> None:
        skill = self.tool / "skills" / "claude-code" / "memory-demo" / "SKILL.md.tmpl"
        agent = self.tool / "agents" / "claude-code" / "memory-worklog.md.tmpl"
        for path, text in ((skill, "Run `{{AIML}} search <query>`.\n"),
                           (agent, "---\nname: memory-worklog\nmodel: {{MODEL_WORKLOG}}\n---\n{{MODEL_DISTILL}}\n")):
            path.parent.mkdir(parents=True)
            path.write_text(text, encoding="utf-8")
        self.install()
        self.assertEqual((self.claude / "skills" / "memory-demo" / "SKILL.md").read_text(encoding="utf-8"),
                         "Run `%s search <query>`.\n" % self.prefix)
        self.assertEqual((self.claude / "agents" / "memory-worklog.md").read_text(encoding="utf-8"),
                         "---\nname: memory-worklog\nmodel: haiku\n---\nopus\n")
        self.install()
        self.uninstall()
        self.assertFalse((self.claude / "skills" / "memory-demo").exists())
        self.assertFalse((self.claude / "agents" / "memory-worklog.md").exists())

    def test_someone_elses_skill_is_not_overwritten(self) -> None:
        template = self.tool / "skills" / "claude-code" / "memory-demo" / "SKILL.md.tmpl"
        template.parent.mkdir(parents=True)
        template.write_text("ours", encoding="utf-8")
        existing = self.claude / "skills" / "memory-demo" / "SKILL.md"
        existing.parent.mkdir(parents=True)
        existing.write_text("theirs", encoding="utf-8")
        with self.assertRaises(InstallError):
            self.adapter.plan_install(self.tool, PYTHON, self.config)
        self.assertEqual(existing.read_text(encoding="utf-8"), "theirs")


class ManagedPolicyTests(MemoryCase):
    def test_no_policy(self) -> None:
        report = read_managed_policy([self.tmp / "missing.json"])
        self.assertEqual((report["present"], report["hooks_blocked"], report["skills_blocked"]), (False, False, False))

    def test_policy_flags(self) -> None:
        policy = self.tmp / "managed-settings.json"
        policy.write_text(json.dumps({"allowManagedHooksOnly": True, "strictPluginOnlyCustomization": ["skills"],
                                      "allowManagedPermissionRulesOnly": True}), encoding="utf-8")
        report = read_managed_policy([policy])
        self.assertEqual(report, {"present": True, "files": [str(policy)], "hooks_blocked": True,
                                  "skills_blocked": True, "agents_blocked": False, "permission_rules_blocked": True})

    def test_strict_customization_true_blocks_everything(self) -> None:
        policy = self.tmp / "managed-settings.json"
        policy.write_text(json.dumps({"strictPluginOnlyCustomization": True}), encoding="utf-8")
        report = read_managed_policy([policy])
        self.assertEqual((report["hooks_blocked"], report["skills_blocked"], report["agents_blocked"]),
                         (True, True, True))
