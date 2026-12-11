from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

from aiml.adapters.base import FolderRemoval, ForeignHooksError, InstallError, apply_changes
from aiml.adapters.claude_code import AUTO_MODE_ALLOW_ENTRY, ClaudeCodeAdapter, read_managed_policy
from aiml.config import Models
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
                     "Bash(%s install*)" % self.prefix, "Bash(%s uninstall*)" % self.prefix,
                     "Bash(%s hook*)" % self.prefix]})
        self.assertEqual(stat.S_IMODE(self.settings.stat().st_mode), 0o600)
        self.assertTrue(self.adapter.status()["installed"])

    def test_the_deny_list_holds_the_hook_command(self) -> None:
        self.install()
        self.assertIn("Bash(%s hook*)" % self.prefix, self.data()["permissions"]["deny"])

    def test_merge_keeps_every_other_entry(self) -> None:
        self.write_settings(ORIGINAL)
        self.install()
        data = self.data()
        self.assertEqual((data["theme"], data["statusLine"]["command"]), ("dark", self.prefix + " statusline"))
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
        self.assertEqual(len(self.data()["permissions"]["deny"]), 5)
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

    def test_fresh_install_adds_one_auto_mode_allow_entry_after_the_defaults(self) -> None:
        self.install()
        self.assertEqual(self.data()["autoMode"], {"allow": ["$defaults", AUTO_MODE_ALLOW_ENTRY]})
        for word in ("memory-distill", "memory-worklog", "ai-memory-lite", "background"):
            self.assertIn(word, AUTO_MODE_ALLOW_ENTRY)
        self.assertNotIn(str(self.tool), AUTO_MODE_ALLOW_ENTRY)

    def test_an_existing_auto_mode_allow_list_gets_the_entry_appended_once(self) -> None:
        for allow in (["$defaults", "Writing to s3://scratch is allowed"], ["Only my rule"], []):
            with self.subTest(allow=allow):
                self.write_settings(json.dumps({"autoMode": {"environment": ["$defaults", "Repo: x"],
                                                             "allow": allow}}))
                self.install()
                self.install()
                self.assertEqual(self.data()["autoMode"], {"environment": ["$defaults", "Repo: x"],
                                                           "allow": allow + [AUTO_MODE_ALLOW_ENTRY]})
                self.uninstall()
                self.assertEqual(json.loads(self.settings.read_text(encoding="utf-8")),
                                 {"autoMode": {"environment": ["$defaults", "Repo: x"], "allow": allow}})

    def test_uninstall_removes_only_the_auto_mode_entry_after_other_edits(self) -> None:
        self.write_settings(ORIGINAL)
        self.install()
        edited = self.data()
        edited["autoMode"]["allow"].append("Deploying to staging is allowed")
        edited["autoMode"]["soft_deny"] = ["$defaults", "Never run terraform apply"]
        self.settings.write_text(json.dumps(edited), encoding="utf-8")
        self.uninstall()
        self.assertEqual(self.data()["autoMode"], {"allow": ["$defaults", "Deploying to staging is allowed"],
                                                   "soft_deny": ["$defaults", "Never run terraform apply"]})

    def test_uninstall_drops_the_auto_mode_keys_it_created_after_other_edits(self) -> None:
        self.write_settings(ORIGINAL)
        self.install()
        edited = self.data()
        edited["model"] = "opus"
        self.settings.write_text(json.dumps(edited), encoding="utf-8")
        self.uninstall()
        self.assertNotIn("autoMode", self.data())

    def test_reinstall_over_an_install_without_the_auto_mode_entry_adds_it(self) -> None:
        self.write_settings(ORIGINAL)
        self.install()
        earlier = self.data()
        del earlier["autoMode"]
        self.settings.write_text(json.dumps(earlier), encoding="utf-8")
        self.install()
        self.assertEqual(self.data()["autoMode"], {"allow": ["$defaults", AUTO_MODE_ALLOW_ENTRY]})
        self.uninstall()
        self.assertEqual(self.settings.read_bytes(), ORIGINAL.encode("utf-8"))

    def test_a_malformed_auto_mode_stops_the_install(self) -> None:
        for settings in ({"autoMode": []}, {"autoMode": {"allow": "x"}}):
            with self.subTest(settings=settings):
                self.write_settings(json.dumps(settings))
                with self.assertRaises(InstallError):
                    self.adapter.plan_install(self.tool, PYTHON, self.config)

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
        self.assertFalse((self.claude / "skills").exists())
        self.assertFalse((self.claude / "agents").exists())
        self.assertTrue(self.claude.is_dir())

    def test_uninstall_keeps_skills_and_agents_folders_that_hold_other_files(self) -> None:
        self.write_template("skills/claude-code/memory-demo/SKILL.md.tmpl")
        self.write_template("agents/claude-code/memory-worklog.md.tmpl")
        self.install()
        theirs = self.claude / "skills" / "theirs" / "SKILL.md"
        theirs.parent.mkdir()
        theirs.write_text("theirs", encoding="utf-8")
        (self.claude / "agents" / "theirs").mkdir()
        self.uninstall()
        self.assertEqual(theirs.read_text(encoding="utf-8"), "theirs")
        self.assertTrue((self.claude / "agents" / "theirs").is_dir())
        self.assertFalse((self.claude / "skills" / "memory-demo").exists())
        self.assertFalse((self.claude / "agents" / "memory-worklog.md").exists())

    def test_a_folder_that_fills_before_removal_is_an_install_error(self) -> None:
        folder = self.claude / "skills"
        folder.mkdir(parents=True)
        with mock.patch.object(Path, "rmdir", side_effect=OSError(66, "Directory not empty")):
            with self.assertRaisesRegex(InstallError, "cannot remove .*skills: Directory not empty"):
                apply_changes([FolderRemoval(folder, "remove the empty folder", None, None)])
        self.assertTrue(folder.is_dir())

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

    def write_template(self, relative: str, text: str = "x") -> Path:
        template = self.tool / relative
        template.parent.mkdir(parents=True, exist_ok=True)
        template.write_text(text, encoding="utf-8")
        return template

    def write_manifest(self, manifest: Any) -> None:
        text = manifest if isinstance(manifest, str) else json.dumps(manifest)
        self.adapter.manifest_path.write_text(text, encoding="utf-8")

    def test_damaged_manifest_stops_uninstall_and_install(self) -> None:
        victim = self.tmp / "victim.txt"
        victim.write_text("keep", encoding="utf-8")
        user_hook = {"type": "command", "command": "/bin/sh /opt/u.sh"}
        user_settings = json.dumps({"hooks": {"Stop": [{"hooks": [user_hook]}]},
                                    "permissions": {"allow": ["Bash(/bin/sh *)"]}})
        self.write_settings(user_settings)
        self.write_template("skills/claude-code/memory-demo/SKILL.md.tmpl")
        (self.claude / "somedir").mkdir()
        self.install()
        good = json.loads(self.adapter.manifest_path.read_text(encoding="utf-8"))
        skill = str(self.claude / "skills" / "memory-demo" / "SKILL.md")
        digest = "0" * 64
        variants: List[Any] = ['{"command_prefix": "x"', "[]", "null"]
        bad_paths = (str(victim), str(self.claude / ".." / ".claude" / "settings.json"),
                     str(self.claude / "skills" / ".." / "agents" / "x.md"), str(self.claude / "settings.json"),
                     "relative/x", "", str(self.claude / "somedir"), str(self.claude / "skills" / "memory-demo"),
                     str(self.claude / "agents" / "a b.md"), 1)
        bad_files: List[Any] = [skill, [skill], [{"path": skill}], [{"path": skill, "sha256": digest}],
                                [{"path": skill, "sha256": []}], [{"path": skill, "sha256": ["zz"]}],
                                [{"path": skill, "sha256": [digest[:-1]]}], [{"path": skill, "sha256": ["A" * 64]}],
                                [{"path": skill, "sha256": [digest, None]}],
                                [{"path": skill, "sha256": [digest], "extra": 1}]]
        bad_files.extend([{"path": path, "sha256": [digest]}] for path in bad_paths)
        for key, value in [("command_prefix", 1), ("command_prefix", "/bin/sh"), ("command_prefix", ""),
                           ("command_prefix", "/usr/bin/python3 /opt/x;id/aiml.py"),
                           ("command_prefix", "python3 /opt/tool/aiml.py"),
                           ("previous_prefixes", "/usr/bin/python3 /opt/t/aiml.py"), ("previous_prefixes", ["/bin/sh"]),
                           ("previous_prefixes", [None]), ("settings_existed", "yes"), ("settings_existed", None)] + [
                               ("files", value) for value in bad_files]:
            manifest = dict(good)
            manifest[key] = value
            variants.append(manifest)
        variants.append(dict(good, extra=1))
        for missing in ("command_prefix", "previous_prefixes", "settings_existed", "files"):
            variants.append({key: value for key, value in good.items() if key != missing})
        settings_before = self.settings.read_bytes()
        for manifest in variants:
            self.write_manifest(manifest)
            plans = (self.adapter.plan_uninstall, lambda: self.adapter.plan_install(self.tool, PYTHON, self.config))
            for plan in plans:
                with self.assertRaises(InstallError) as caught:
                    plan()
                self.assertIn("is damaged; nothing was changed", str(caught.exception), manifest)
            self.assertEqual(self.settings.read_bytes(), settings_before)
            self.assertTrue(victim.exists())
            self.assertTrue(Path(skill).exists())

    def test_manifest_entry_through_a_symlink_is_damaged(self) -> None:
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "SKILL.md").write_text("precious", encoding="utf-8")
        self.install()
        (self.claude / "skills").mkdir()
        (self.claude / "skills" / "memory-demo").symlink_to(outside)
        manifest = json.loads(self.adapter.manifest_path.read_text(encoding="utf-8"))
        manifest["files"] = [{"path": str(self.claude / "skills" / "memory-demo" / "SKILL.md"),
                              "sha256": [hashlib.sha256(b"precious").hexdigest()]}]
        self.write_manifest(manifest)
        with self.assertRaises(InstallError):
            self.adapter.plan_uninstall()
        self.assertEqual((outside / "SKILL.md").read_text(encoding="utf-8"), "precious")

    def test_symlinked_settings_is_refused(self) -> None:
        real = self.tmp / "dotfiles" / "settings.json"
        real.parent.mkdir()
        real.write_text('{"theme": "x"}', encoding="utf-8")
        self.claude.mkdir()
        self.settings.symlink_to(real)
        with self.assertRaises(InstallError):
            self.adapter.plan_install(self.tool, PYTHON, self.config)
        self.settings.unlink()
        self.install()
        self.settings.unlink()
        self.settings.symlink_to(real)
        with self.assertRaises(InstallError):
            self.adapter.plan_uninstall()
        self.assertTrue(self.settings.is_symlink())

    def test_symlinked_destination_folder_is_refused(self) -> None:
        outside = self.tmp / "dot-skills"
        outside.mkdir()
        self.claude.mkdir()
        (self.claude / "skills").symlink_to(outside)
        self.write_template("skills/claude-code/memory-demo/SKILL.md.tmpl")
        with self.assertRaises(InstallError):
            self.adapter.plan_install(self.tool, PYTHON, self.config)
        self.assertEqual(list(outside.iterdir()), [])

    def test_unsafe_template_names_are_refused(self) -> None:
        self.write_template("agents/claude-code/a b.md.tmpl")
        with self.assertRaises(InstallError):
            self.adapter.plan_install(self.tool, PYTHON, self.config)

    def test_empty_containers_round_trip_to_the_exact_bytes(self) -> None:
        for text in ('{"permissions":{"allow":["Bash(ls)"],"deny":[]}}', '{"hooks":{}}', '{"hooks":{"Stop":[]}}\n',
                     '{"theme":"x","permissions":{}}\r\n', "{}"):
            self.write_settings(text)
            self.install()
            self.uninstall()
            self.assertEqual(self.settings.read_bytes(), text.encode("utf-8"), text)

    def test_reinstall_from_another_path_leaves_nothing_of_the_old_one(self) -> None:
        self.write_settings(ORIGINAL)
        self.write_template("skills/claude-code/memory-old/SKILL.md.tmpl")
        self.install()
        (self.tool / "skills" / "claude-code" / "memory-old" / "SKILL.md.tmpl").unlink()
        other = self.tmp / "other-tool"
        other.mkdir()
        apply_changes(self.adapter.plan_install(other, PYTHON, self.config))
        other_prefix = "/usr/bin/python3 %s/aiml.py" % other
        self.assertEqual(self.data()["permissions"]["allow"], ["Bash(%s *)" % other_prefix])
        self.assertTrue(all(rule.startswith("Bash(%s " % other_prefix) for rule in self.data()["permissions"]["deny"]))
        self.assertFalse((self.claude / "skills" / "memory-old").exists())
        self.uninstall()
        self.assertEqual(self.settings.read_bytes(), ORIGINAL.encode("utf-8"))

    def manifest(self) -> Dict[str, Any]:
        return json.loads(self.adapter.manifest_path.read_text(encoding="utf-8"))

    def own_status_line(self, prefix: str = "") -> Dict[str, Any]:
        return {"type": "command", "command": (prefix or self.prefix) + " statusline", "padding": 0,
                "refreshInterval": 3}

    def test_fresh_install_adds_the_status_line(self) -> None:
        self.install()
        self.assertEqual(self.data()["statusLine"], self.own_status_line())
        self.assertEqual(self.manifest()["statusline"], {})
        self.uninstall()
        self.assertFalse(self.settings.exists())

    def test_a_replaced_status_line_is_kept_and_restored(self) -> None:
        self.write_settings(ORIGINAL)
        plan = self.adapter.plan_install(self.tool, PYTHON, self.config)
        settings_change = [change for change in plan if change.path == self.settings][0]
        self.assertIn(self.prefix + " statusline", settings_change.new_text)
        apply_changes(plan)
        self.install()
        previous = json.loads(ORIGINAL)["statusLine"]
        self.assertEqual(self.manifest()["statusline"], {"previous": previous})
        self.assertEqual(self.data()["statusLine"], self.own_status_line())
        self.uninstall()
        self.assertEqual(self.settings.read_bytes(), ORIGINAL.encode("utf-8"))

    def test_a_status_line_set_after_install_is_left_alone(self) -> None:
        self.write_settings(ORIGINAL)
        self.install()
        edited = self.data()
        edited["statusLine"] = {"type": "command", "command": "/opt/tools/newer"}
        self.settings.write_text(json.dumps(edited), encoding="utf-8")
        self.uninstall()
        self.assertEqual(self.data()["statusLine"], {"type": "command", "command": "/opt/tools/newer"})
        self.write_settings(json.dumps(edited))
        self.install()
        self.assertEqual(self.manifest()["statusline"], {"previous": {"type": "command", "command": "/opt/tools/newer"}})

    def test_without_the_status_line_nothing_of_it_is_installed(self) -> None:
        self.write_settings(ORIGINAL)
        apply_changes(self.adapter.plan_install(self.tool, PYTHON, self.config, statusline=False))
        self.assertEqual(self.data()["statusLine"], json.loads(ORIGINAL)["statusLine"])
        self.assertNotIn("statusline", self.manifest())
        self.uninstall()
        self.assertEqual(self.settings.read_bytes(), ORIGINAL.encode("utf-8"))

    def test_reinstall_without_the_status_line_puts_the_previous_back(self) -> None:
        self.write_settings(ORIGINAL)
        self.install()
        apply_changes(self.adapter.plan_install(self.tool, PYTHON, self.config, statusline=False))
        self.assertEqual(self.data()["statusLine"], json.loads(ORIGINAL)["statusLine"])
        self.assertNotIn("statusline", self.manifest())
        self.install()
        apply_changes(self.adapter.plan_install(self.tool, PYTHON, self.config, statusline=False))
        self.uninstall()
        self.assertEqual(self.settings.read_bytes(), ORIGINAL.encode("utf-8"))

    def test_reinstall_from_another_path_moves_the_status_line(self) -> None:
        self.write_settings(ORIGINAL)
        self.install()
        other = self.tmp / "other-tool"
        other.mkdir()
        apply_changes(self.adapter.plan_install(other, PYTHON, self.config))
        other_prefix = "/usr/bin/python3 %s/aiml.py" % other
        self.assertEqual(self.data()["statusLine"], self.own_status_line(other_prefix))
        self.assertEqual(self.manifest()["statusline"], {"previous": json.loads(ORIGINAL)["statusLine"]})
        self.uninstall()
        self.assertEqual(self.settings.read_bytes(), ORIGINAL.encode("utf-8"))

    def test_a_status_line_entry_left_without_its_record_is_removed(self) -> None:
        self.install()
        manifest = self.manifest()
        del manifest["statusline"]
        self.write_manifest(manifest)
        apply_changes(self.adapter.plan_install(self.tool, PYTHON, self.config, statusline=False))
        self.assertNotIn("statusLine", self.data())
        self.install()
        manifest = self.manifest()
        del manifest["statusline"]
        self.write_manifest(manifest)
        self.uninstall()
        self.assertFalse(self.settings.exists())

    def test_a_manifest_from_before_the_status_line_is_read(self) -> None:
        self.write_settings(ORIGINAL)
        apply_changes(self.adapter.plan_install(self.tool, PYTHON, self.config, statusline=False))
        manifest = self.manifest()
        self.assertNotIn("statusline", manifest)
        self.install()
        self.assertEqual(self.manifest()["statusline"], {"previous": json.loads(ORIGINAL)["statusLine"]})

    def test_a_damaged_status_line_record_stops_install_and_uninstall(self) -> None:
        self.install()
        good = self.manifest()
        for value in ("x", None, [], {"previous": 1, "extra": 2}, {"other": 1}):
            with self.subTest(value=value):
                self.write_manifest(dict(good, statusline=value))
                for plan in (self.adapter.plan_uninstall,
                             lambda: self.adapter.plan_install(self.tool, PYTHON, self.config)):
                    with self.assertRaises(InstallError) as caught:
                        plan()
                    self.assertIn("is damaged; nothing was changed", str(caught.exception))

    def test_changes_made_after_planning_stop_the_apply(self) -> None:
        self.write_settings('{"theme": "x"}')
        plan = self.adapter.plan_install(self.tool, PYTHON, self.config)
        self.write_settings('{"theme": "x", "model": "opus"}')
        with self.assertRaises(InstallError):
            apply_changes(plan)
        self.assertFalse(self.adapter.manifest_path.exists())
        self.assertEqual(self.data(), {"theme": "x", "model": "opus"})
        self.install()
        plan = self.adapter.plan_uninstall()
        edited = self.data()
        edited["env"] = {"A": "1"}
        self.settings.write_text(json.dumps(edited), encoding="utf-8")
        with self.assertRaises(InstallError):
            apply_changes(plan)
        self.assertEqual(self.data(), edited)

    def test_a_file_that_appears_after_planning_stops_the_apply(self) -> None:
        self.write_template("skills/claude-code/memory-demo/SKILL.md.tmpl")
        plan = self.adapter.plan_install(self.tool, PYTHON, self.config)
        existing = self.claude / "skills" / "memory-demo" / "SKILL.md"
        existing.parent.mkdir(parents=True)
        existing.write_text("theirs", encoding="utf-8")
        with self.assertRaises(InstallError):
            apply_changes(plan)
        self.assertEqual(existing.read_text(encoding="utf-8"), "theirs")

    def test_hooks_inside_shell_scripts_are_foreign(self) -> None:
        for foreign in ("bash -c '/opt/bin/ai-memory hook --event stop'", "ai-memory hook;true",
                        "sh -c \"cd /x && (ai-memory hook --event stop)\""):
            self.write_settings(json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": foreign}]}]}}))
            with self.assertRaises(ForeignHooksError, msg=foreign):
                self.adapter.plan_install(self.tool, PYTHON, self.config)
        for harmless in ("grep ai-memory hook.log", "/usr/bin/ai-memory status && /x/hook"):
            hook = {"type": "command", "command": harmless}
            self.write_settings(json.dumps({"hooks": {"Stop": [{"hooks": [hook]}]}}))
            self.adapter.plan_install(self.tool, PYTHON, self.config)

    def test_write_order_puts_the_manifest_before_the_files_it_owns(self) -> None:
        self.write_settings("{}")
        self.write_template("skills/claude-code/memory-demo/SKILL.md.tmpl")
        self.write_template("agents/claude-code/memory-worklog.md.tmpl")
        self.install()
        self.write_template("skills/claude-code/memory-gone/SKILL.md.tmpl")
        self.install()
        (self.tool / "skills" / "claude-code" / "memory-gone" / "SKILL.md.tmpl").unlink()
        paths = [change.path for change in self.adapter.plan_install(self.tool, PYTHON, self.config)]
        self.assertEqual(paths, [self.claude / "skills" / "memory-gone" / "SKILL.md", self.adapter.manifest_path,
                                 self.claude / "skills" / "memory-demo" / "SKILL.md",
                                 self.claude / "agents" / "memory-worklog.md", self.settings])
        self.uninstall()
        self.write_settings("{}")
        paths = [change.path for change in self.adapter.plan_install(self.tool, PYTHON, self.config)]
        self.assertEqual(paths[:2], [self.adapter.backup_path, self.adapter.manifest_path])

    def test_wrong_type_permission_lists_stop_the_install(self) -> None:
        for text in ('{"permissions": {"allow": null}}', '{"permissions": {"deny": "x"}}',
                     '{"permissions": {"allow": {}}}', '{"permissions": []}'):
            self.write_settings(text)
            with self.assertRaises(InstallError):
                self.adapter.plan_install(self.tool, PYTHON, self.config)
            self.assertEqual(self.settings.read_text(encoding="utf-8"), text)

    def interrupt_reinstall(self, other: Path) -> None:
        plan = self.adapter.plan_install(other, PYTHON, self.config)
        cut = [change.path for change in plan].index(self.adapter.manifest_path)
        apply_changes(plan[:cut + 1])

    def test_interrupted_reinstall_then_uninstall_strands_nothing(self) -> None:
        self.write_settings(ORIGINAL)
        self.install()
        other = self.tmp / "other-tool"
        other.mkdir()
        self.interrupt_reinstall(other)
        self.uninstall()
        self.assertEqual(self.settings.read_bytes(), ORIGINAL.encode("utf-8"))
        self.assertFalse((self.claude / "ai-memory-lite").exists())

    def test_interrupted_reinstall_then_reinstall_strands_nothing(self) -> None:
        self.write_settings(ORIGINAL)
        self.install()
        other = self.tmp / "other-tool"
        other.mkdir()
        self.interrupt_reinstall(other)
        apply_changes(self.adapter.plan_install(other, PYTHON, self.config))
        self.assertNotIn(self.prefix, self.settings.read_text(encoding="utf-8"))
        apply_changes(self.adapter.plan_install(other, PYTHON, self.config))
        manifest = json.loads(self.adapter.manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["previous_prefixes"], [])
        self.uninstall()
        self.assertEqual(self.settings.read_bytes(), ORIGINAL.encode("utf-8"))

    def test_manifest_records_a_hash_for_each_file(self) -> None:
        self.write_template("skills/claude-code/memory-demo/SKILL.md.tmpl", "hello")
        self.install()
        manifest = json.loads(self.adapter.manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["files"], [{"path": str(self.claude / "skills" / "memory-demo" / "SKILL.md"),
                                              "sha256": [hashlib.sha256(b"hello").hexdigest()]}])

    def test_tampered_manifest_does_not_delete_the_owners_skill(self) -> None:
        self.install()
        mine = self.claude / "skills" / "mine" / "SKILL.md"
        mine.parent.mkdir(parents=True)
        mine.write_text("user", encoding="utf-8")
        manifest = json.loads(self.adapter.manifest_path.read_text(encoding="utf-8"))
        manifest["files"].append({"path": str(mine), "sha256": [hashlib.sha256(b"other").hexdigest()]})
        self.write_manifest(manifest)
        plan = self.adapter.plan_uninstall()
        self.assertTrue(any(str(mine) in change.description and "changed" in change.description for change in plan))
        apply_changes(plan)
        self.assertEqual(mine.read_text(encoding="utf-8"), "user")
        self.assertFalse(self.adapter.manifest_path.exists())

    def test_installed_file_edited_by_the_owner_is_kept(self) -> None:
        self.write_template("skills/claude-code/memory-demo/SKILL.md.tmpl")
        self.write_template("skills/claude-code/memory-gone/SKILL.md.tmpl")
        self.install()
        demo = self.claude / "skills" / "memory-demo" / "SKILL.md"
        gone = self.claude / "skills" / "memory-gone" / "SKILL.md"
        demo.write_text("edited", encoding="utf-8")
        gone.write_text("edited", encoding="utf-8")
        os.chmod(gone, 0o644)
        with self.assertRaises(InstallError):
            self.adapter.plan_install(self.tool, PYTHON, self.config)
        demo.write_text("x", encoding="utf-8")
        (self.tool / "skills" / "claude-code" / "memory-gone" / "SKILL.md.tmpl").unlink()
        self.install()
        self.assertEqual((gone.read_text(encoding="utf-8"), stat.S_IMODE(gone.stat().st_mode)), ("edited", 0o644))
        manifest = json.loads(self.adapter.manifest_path.read_text(encoding="utf-8"))
        self.assertEqual([item["path"] for item in manifest["files"]], [str(demo)])
        demo.write_text("edited", encoding="utf-8")
        self.uninstall()
        self.assertEqual(demo.read_text(encoding="utf-8"), "edited")

    def interrupted_upgrade(self, change_path: bool, cut_after: str, reinstall_first: bool) -> None:
        self.write_settings(ORIGINAL)
        for relative in ("skills/claude-code/memory-demo/SKILL.md.tmpl", "agents/claude-code/memory-worklog.md.tmpl"):
            self.write_template(relative, "run {{AIML}} v1 {{MODEL_WORKLOG}}\n")
        self.install()
        target = self.tool
        if change_path:
            target = self.tool.parent / "other-tool"
            target.mkdir()
            for relative in ("skills/claude-code/memory-demo/SKILL.md.tmpl",
                             "agents/claude-code/memory-worklog.md.tmpl"):
                destination = target / relative
                destination.parent.mkdir(parents=True)
                destination.write_text("run {{AIML}} v1 {{MODEL_WORKLOG}}\n", encoding="utf-8")
        else:
            for template in self.tool.rglob("*.tmpl"):
                template.write_text(template.read_text(encoding="utf-8").replace("v1", "v2"), encoding="utf-8")
        plan = self.adapter.plan_install(target, PYTHON, self.config)
        paths = [change.path for change in plan]
        first_template = self.claude / "skills" / "memory-demo" / "SKILL.md"
        cut = paths.index(self.adapter.manifest_path if cut_after == "manifest" else first_template)
        apply_changes(plan[:cut + 1])
        if reinstall_first:
            apply_changes(self.adapter.plan_install(target, PYTHON, self.config))
            manifest = json.loads(self.adapter.manifest_path.read_text(encoding="utf-8"))
            apply_changes(self.adapter.plan_install(target, PYTHON, self.config))
            settled = json.loads(self.adapter.manifest_path.read_text(encoding="utf-8"))
            self.assertTrue(all(len(entry["sha256"]) == 1 for entry in settled["files"]), manifest)
        self.uninstall()
        self.assertEqual(self.settings.read_bytes(), ORIGINAL.encode("utf-8"))
        self.assertEqual(sorted(path.name for path in self.claude.rglob("*") if not path.is_dir()), ["settings.json"])

    def test_interrupted_upgrade_recovers_without_refusal(self) -> None:
        cases = [(change_path, cut_after, reinstall_first) for change_path in (False, True)
                 for cut_after in ("manifest", "first template") for reinstall_first in (False, True)]
        for index, (change_path, cut_after, reinstall_first) in enumerate(cases):
            with self.subTest(change_path=change_path, cut_after=cut_after, reinstall_first=reinstall_first):
                self.use_fresh_home(self.tmp / ("case%d" % index))
                self.interrupted_upgrade(change_path, cut_after, reinstall_first)

    def use_fresh_home(self, home: Path) -> None:
        self.tool = home / "ai-memory-lite"
        self.tool.mkdir(parents=True)
        self.claude = home / ".claude"
        self.settings = self.claude / "settings.json"
        self.adapter = ClaudeCodeAdapter(home=home, policy_files=[])
        self.prefix = "/usr/bin/python3 %s/aiml.py" % self.tool

class InstallOutdatedTests(MemoryCase):
    def setUp(self) -> None:
        super().setUp()
        self.tool = self.tmp / "ai-memory-lite"
        self.tool.mkdir()
        self.adapter = ClaudeCodeAdapter(home=self.home, policy_files=[])
        self.skill = self.write_template("skills/claude-code/memory-demo/SKILL.md.tmpl", "Run `{{AIML}} search`.\n")
        self.write_template("agents/claude-code/memory-worklog.md.tmpl", "model: {{MODEL_WORKLOG}}\n")

    def test_no_install_is_not_outdated(self) -> None:
        self.assertFalse(self.adapter.install_outdated(self.tool, self.config))

    def test_fresh_install_is_current(self) -> None:
        self.install()
        self.assertFalse(self.adapter.install_outdated(self.tool, self.config))

    def test_a_changed_template_makes_the_install_outdated(self) -> None:
        self.install()
        self.skill.write_text("Run `{{AIML}} search --lease`.\n", encoding="utf-8")
        self.assertTrue(self.adapter.install_outdated(self.tool, self.config))
        self.install()
        self.assertFalse(self.adapter.install_outdated(self.tool, self.config))

    def test_a_new_or_removed_template_makes_the_install_outdated(self) -> None:
        self.install()
        added = self.write_template("skills/claude-code/memory-new/SKILL.md.tmpl")
        self.assertTrue(self.adapter.install_outdated(self.tool, self.config))
        added.unlink()
        self.skill.unlink()
        self.assertTrue(self.adapter.install_outdated(self.tool, self.config))

    def test_a_changed_model_makes_the_install_outdated(self) -> None:
        self.install()
        config = self.make_config(models=Models(worklog="sonnet", distill="opus"))
        self.assertTrue(self.adapter.install_outdated(self.tool, config))

    def settings(self) -> Path:
        return self.home / ".claude" / "settings.json"

    def test_settings_from_an_older_install_make_the_install_outdated(self) -> None:
        self.install()
        prefix = "/usr/bin/python3 %s/aiml.py" % self.tool
        data = json.loads(self.settings().read_text(encoding="utf-8"))
        data["permissions"]["deny"] = ["Bash(%s %s*)" % (prefix, name)
                                       for name in ("pending approve", "pending reject", "install", "uninstall")]
        del data["autoMode"]
        self.settings().write_text(json.dumps(data), encoding="utf-8")
        self.assertTrue(self.adapter.install_outdated(self.tool, self.config))
        self.install()
        self.assertFalse(self.adapter.install_outdated(self.tool, self.config))

    def test_each_missing_settings_entry_makes_the_install_outdated(self) -> None:
        self.install()
        current = json.loads(self.settings().read_text(encoding="utf-8"))
        removals = (lambda data: data["hooks"].pop("Stop"), lambda data: data["permissions"].pop("allow"),
                    lambda data: data["permissions"]["deny"].pop(), lambda data: data.pop("autoMode"))
        for index, remove in enumerate(removals):
            with self.subTest(index=index):
                data = json.loads(json.dumps(current))
                remove(data)
                self.settings().write_text(json.dumps(data), encoding="utf-8")
                self.assertTrue(self.adapter.install_outdated(self.tool, self.config))

    def test_a_missing_status_line_is_outdated_only_when_the_install_added_one(self) -> None:
        self.install()
        data = json.loads(self.settings().read_text(encoding="utf-8"))
        del data["statusLine"]
        self.settings().write_text(json.dumps(data), encoding="utf-8")
        self.assertTrue(self.adapter.install_outdated(self.tool, self.config))
        apply_changes(self.adapter.plan_install(self.tool, PYTHON, self.config, statusline=False))
        self.assertFalse(self.adapter.install_outdated(self.tool, self.config))
        self.install()
        data = json.loads(self.settings().read_text(encoding="utf-8"))
        data["statusLine"]["refreshInterval"] = 10
        self.settings().write_text(json.dumps(data), encoding="utf-8")
        self.assertFalse(self.adapter.install_outdated(self.tool, self.config))
        apply_changes(self.adapter.plan_install(self.tool, PYTHON, self.config, statusline=False))
        data = json.loads(self.settings().read_text(encoding="utf-8"))
        data["statusLine"] = {"type": "command", "command": "/opt/tools/mine"}
        self.settings().write_text(json.dumps(data), encoding="utf-8")
        self.assertFalse(self.adapter.install_outdated(self.tool, self.config))

    def test_unreadable_settings_are_not_reported_as_outdated(self) -> None:
        self.install()
        self.settings().write_text("{broken", encoding="utf-8")
        self.assertFalse(self.adapter.install_outdated(self.tool, self.config))

    def test_a_damaged_manifest_or_unreadable_template_is_not_reported(self) -> None:
        self.install()
        with mock.patch.object(Path, "read_text", side_effect=OSError("denied")):
            self.assertFalse(self.adapter.install_outdated(self.tool, self.config))
        self.adapter.manifest_path.write_text(json.dumps({"broken": True}), encoding="utf-8")
        self.assertFalse(self.adapter.install_outdated(self.tool, self.config))

    def install(self) -> None:
        apply_changes(self.adapter.plan_install(self.tool, PYTHON, self.config))

    def write_template(self, relative: str, text: str = "x") -> Path:
        template = self.tool / relative
        template.parent.mkdir(parents=True, exist_ok=True)
        template.write_text(text, encoding="utf-8")
        return template


class ManagedPolicyTests(MemoryCase):
    def test_no_policy(self) -> None:
        report = read_managed_policy([self.tmp / "missing.json"])
        self.assertEqual((report["present"], report["hooks_blocked"], report["skills_blocked"]), (False, False, False))

    def test_policy_flags(self) -> None:
        policy = self.tmp / "managed-settings.json"
        policy.write_text(json.dumps({"allowManagedHooksOnly": True, "strictPluginOnlyCustomization": ["skills"],
                                      "allowManagedPermissionRulesOnly": True}), encoding="utf-8")
        report = read_managed_policy([policy])
        self.assertEqual(report, {"present": True, "files": [str(policy)], "unreadable": [], "hooks_blocked": True,
                                  "skills_blocked": True, "agents_blocked": False, "permission_rules_blocked": True})

    def test_strict_customization_true_blocks_everything(self) -> None:
        policy = self.tmp / "managed-settings.json"
        policy.write_text(json.dumps({"strictPluginOnlyCustomization": True}), encoding="utf-8")
        report = read_managed_policy([policy])
        self.assertEqual((report["hooks_blocked"], report["skills_blocked"], report["agents_blocked"]),
                         (True, True, True))

    def write_policy(self, base_object: Any, *dropins: Any) -> Path:
        base = self.tmp / "managed-settings.json"
        if base_object is not None:
            base.write_text(json.dumps(base_object), encoding="utf-8")
        folder = self.tmp / "managed-settings.d"
        folder.mkdir()
        for index, dropin in enumerate(dropins):
            text = dropin if isinstance(dropin, str) else json.dumps(dropin)
            (folder / ("%02d.json" % index)).write_text(text, encoding="utf-8")
        return base

    def test_flags_combine_across_files(self) -> None:
        base = self.write_policy({"allowManagedHooksOnly": True, "strictPluginOnlyCustomization": ["hooks"]},
                                 {"allowManagedHooksOnly": False, "strictPluginOnlyCustomization": ["agents"]})
        report = read_managed_policy([base])
        self.assertEqual((report["hooks_blocked"], report["agents_blocked"], report["skills_blocked"]),
                         (True, True, False))
        self.assertEqual(len(report["files"]), 2)

    def test_drop_in_alone_counts(self) -> None:
        report = read_managed_policy([self.write_policy(None, {"disableAllHooks": True})])
        self.assertEqual((report["present"], report["hooks_blocked"]), (True, True))

    def test_unreadable_files_are_listed(self) -> None:
        base = self.write_policy({"disableAllHooks": True}, "{bad", "[1]")
        report = read_managed_policy([base, self.tmp / "missing.json"])
        folder = self.tmp / "managed-settings.d"
        self.assertEqual(report["files"], [str(base)])
        self.assertEqual(report["unreadable"], [str(folder / "00.json"), str(folder / "01.json")])
        self.assertTrue(report["hooks_blocked"])

    def test_folder_that_cannot_be_entered_is_unreadable(self) -> None:
        locked = self.tmp / "locked"
        (locked / "managed-settings.d").mkdir(parents=True)
        (locked / "managed-settings.json").write_text('{"disableAllHooks": true}', encoding="utf-8")
        os.chmod(locked, 0)
        self.addCleanup(os.chmod, locked, 0o700)
        report = read_managed_policy([locked / "managed-settings.json"])
        self.assertEqual(report["files"], [])
        self.assertIn(str(locked / "managed-settings.d"), report["unreadable"])
        self.assertTrue(report["present"])
