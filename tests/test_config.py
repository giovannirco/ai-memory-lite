from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from typing import Any, Dict

from aiml.config import (
    CONFIG_ENV_VAR,
    DEFAULT_CONFIG_PATH,
    Config,
    ConfigError,
    Models,
    ProjectSettings,
    RedactPattern,
    config_path,
    load_config,
)
from tests.support import isolate_environment, make_config, write_config_file


class ConfigPathTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = isolate_environment(self)

    def test_default_path_is_under_the_home_directory(self) -> None:
        self.assertEqual(DEFAULT_CONFIG_PATH, Path("~/.config/ai-memory-lite/config.json"))
        del os.environ[CONFIG_ENV_VAR]
        self.assertEqual(config_path(), self.tmp / ".config" / "ai-memory-lite" / "config.json")

    def test_environment_variable_overrides_the_default(self) -> None:
        os.environ[CONFIG_ENV_VAR] = "~/elsewhere.json"
        self.assertEqual(config_path(), self.tmp / "elsewhere.json")

    def test_empty_environment_variable_is_ignored(self) -> None:
        os.environ[CONFIG_ENV_VAR] = ""
        self.assertEqual(config_path(), self.tmp / ".config" / "ai-memory-lite" / "config.json")


class LoadConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = isolate_environment(self)

    def write(self, data: Any) -> Path:
        path = self.tmp / "config.json"
        path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        return path

    def base(self, **extra: Any) -> Dict[str, Any]:
        data: Dict[str, Any] = {"memory_root": "/srv/memory"}
        data.update(extra)
        return data

    def patterns(self, entry: Any) -> Dict[str, Any]:
        return self.base(redact_extra_patterns=[entry])

    def test_minimal_file_gets_every_default(self) -> None:
        self.assertEqual(
            load_config(self.write(self.base())),
            Config(
                memory_root=Path("/srv/memory"),
                worklog_root=None,
                capture_roots=(),
                timezone="UTC",
                brief_max_chars=4000,
                commit_interval_minutes=10,
                raw_retention_days=0,
                redact_extra_patterns=(),
                redact_allowlist=(),
                models=Models(worklog="haiku", distill="opus"),
                worklog_min_new_events=8,
                worklog_interval_minutes=20,
                distill_min_events=8,
                distill_min_minutes=2,
                distill_max_sessions_per_run=3,
                native_memory_dir=None,
                git_sign_commits=False,
            ),
        )

    def test_full_file_is_read(self) -> None:
        config = load_config(
            self.write(
                {
                    "memory_root": "~/work-memory",
                    "worklog_root": "~/daily-work",
                    "capture_roots": ["~/work", "/opt/src"],
                    "timezone": "America/Sao_Paulo",
                    "brief_max_chars": 9500,
                    "commit_interval_minutes": 0,
                    "raw_retention_days": 30,
                    "redact_extra_patterns": [{"name": "canary", "regex": "CANARY-[0-9]+"}],
                    "redact_allowlist": ["PROJECT_TOKEN_PUBLIC"],
                    "models": {"worklog": "sonnet"},
                    "worklog_min_new_events": 1,
                    "worklog_interval_minutes": 5,
                    "distill_min_events": 2,
                    "distill_min_minutes": 0,
                    "distill_max_sessions_per_run": 1,
                    "native_memory_dir": "~/.claude/projects/x/memory",
                    "git_sign_commits": True,
                }
            )
        )
        self.assertEqual(config.memory_root, self.tmp / "work-memory")
        self.assertEqual(config.worklog_root, self.tmp / "daily-work")
        self.assertEqual(config.capture_roots, (self.tmp / "work", Path("/opt/src")))
        self.assertEqual(config.timezone, "America/Sao_Paulo")
        self.assertEqual(config.brief_max_chars, 9500)
        self.assertEqual((config.commit_interval_minutes, config.raw_retention_days), (0, 30))
        self.assertEqual(config.redact_extra_patterns, (RedactPattern(name="canary", regex="CANARY-[0-9]+"),))
        self.assertEqual(config.redact_allowlist, ("PROJECT_TOKEN_PUBLIC",))
        self.assertEqual(config.models, Models(worklog="sonnet", distill="opus"))
        self.assertEqual(config.native_memory_dir, self.tmp / ".claude" / "projects" / "x" / "memory")
        self.assertTrue(config.git_sign_commits)

    def test_an_allowlist_entry_shorter_than_eight_characters_is_refused(self) -> None:
        for entry in ("abc", "TOKEN", "1234567"):
            with self.subTest(entry=entry):
                with self.assertRaisesRegex(ConfigError, r"redact_allowlist\[0\]"):
                    load_config(self.write(self.base(redact_allowlist=[entry])))
        self.assertEqual(load_config(self.write(self.base(redact_allowlist=["12345678"]))).redact_allowlist,
                         ("12345678",))

    def test_model_names_are_limited_to_a_safe_character_set(self) -> None:
        for name in ("haiku", "opus", "inherit", "claude-sonnet-4-5-20250929", "claude-x[1m]", "a" * 100):
            with self.subTest(name=name):
                config = load_config(self.write(self.base(models={"worklog": name, "distill": name})))
                self.assertEqual(config.models, Models(worklog=name, distill=name))
        for name in ("haiku\ntools: Read", "haiku\n", "my model", "a" * 101, "haiku;id", "{{AIML}}", "-haiku", "[x]",
                     "_x", ".x"):
            for key in ("worklog", "distill"):
                with self.subTest(name=name, key=key):
                    with self.assertRaisesRegex(ConfigError, r"models\.%s" % key):
                        load_config(self.write(self.base(models={key: name})))

    def test_statusline_command_is_an_absolute_or_home_path(self) -> None:
        self.assertIsNone(load_config(self.write(self.base())).statusline_command)
        config = load_config(self.write(self.base(statusline_command="~/bin/extra-status")))
        self.assertEqual(config.statusline_command, self.tmp / "bin" / "extra-status")
        self.assertEqual(load_config(self.write(self.base(statusline_command="/opt/s"))).statusline_command,
                         Path("/opt/s"))
        for value in ("bin/extra", "", 3, ["/opt/s"]):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ConfigError, "statusline_command"):
                    load_config(self.write(self.base(statusline_command=value)))

    def test_path_argument_defaults_to_config_path(self) -> None:
        os.environ[CONFIG_ENV_VAR] = str(self.write(self.base()))
        self.assertEqual(load_config().memory_root, Path("/srv/memory"))

    def test_invalid_values_raise_naming_the_key(self) -> None:
        cases = (
            ({}, "memory_root"),
            (self.base(memory_root="relative/dir"), "memory_root"),
            (self.base(memory_root=5), "memory_root"),
            (self.base(colour="blue"), "colour"),
            (self.base(worklog_root="relative"), "worklog_root"),
            (self.base(capture_roots="~/work"), "capture_roots"),
            (self.base(capture_roots=["ok/relative"]), r"capture_roots\[0\]"),
            (self.base(timezone="Mars/Olympus"), "timezone"),
            (self.base(timezone=3), "timezone"),
            (self.base(brief_max_chars=1499), "brief_max_chars"),
            (self.base(brief_max_chars=9501), "brief_max_chars"),
            (self.base(brief_max_chars="4000"), "brief_max_chars"),
            (self.base(brief_max_chars=True), "brief_max_chars"),
            (self.base(brief_max_chars=4000.5), "brief_max_chars"),
            (self.base(commit_interval_minutes=-1), "commit_interval_minutes"),
            (self.base(raw_retention_days=-1), "raw_retention_days"),
            (self.base(worklog_min_new_events=0), "worklog_min_new_events"),
            (self.base(worklog_interval_minutes=-1), "worklog_interval_minutes"),
            (self.base(distill_min_events=0), "distill_min_events"),
            (self.base(distill_min_minutes=-1), "distill_min_minutes"),
            (self.base(distill_max_sessions_per_run=0), "distill_max_sessions_per_run"),
            (self.base(git_sign_commits="yes"), "git_sign_commits"),
            (self.base(models="opus"), "models"),
            (self.base(models={"recap": "haiku"}), r"models\.recap"),
            (self.base(models={"distill": ""}), r"models\.distill"),
            (self.base(redact_allowlist=[""]), "redact_allowlist"),
            (self.base(redact_allowlist="x"), "redact_allowlist"),
            (self.patterns({"name": "x", "regex": "[unterminated"}), r"redact_extra_patterns\[0\]\.regex"),
            (self.patterns({"name": "x", "regex": "a*"}), r"redact_extra_patterns\[0\]\.regex"),
            (self.patterns({"name": "Bad Name]", "regex": "a"}), r"redact_extra_patterns\[0\]\.name"),
            (self.patterns({"regex": "a"}), r"redact_extra_patterns\[0\]"),
            (self.patterns({"name": "x", "regex": "a", "flags": "i"}), r"redact_extra_patterns\[0\]"),
            (self.patterns("a+"), r"redact_extra_patterns\[0\]"),
            (self.base(redact_extra_patterns={"name": "x", "regex": "a"}), "redact_extra_patterns"),
        )
        for data, key in cases:
            with self.subTest(key=key, data=data):
                with self.assertRaisesRegex(ConfigError, key):
                    load_config(self.write(data))

    def test_projects_map_a_repository_root_to_its_settings(self) -> None:
        (self.tmp / "work" / "api").mkdir(parents=True)
        config = load_config(self.write(self.base(projects={
            "~/work/api": {"project": "acme/api", "capture": True, "ignore_paths": ["secrets/**"]},
            str(self.tmp / "work" / "private"): {"capture": False},
            "/srv/repos/empty": {},
        })))
        self.assertEqual(config.projects, {
            self.tmp / "work" / "api": ProjectSettings(project="acme/api", capture=True,
                                                       ignore_paths=("secrets/**",)),
            self.tmp / "work" / "private": ProjectSettings(project=None, capture=False, ignore_paths=()),
            Path("/srv/repos/empty").resolve(): ProjectSettings(project=None, capture=None, ignore_paths=()),
        })

    def test_project_roots_are_resolved_through_symlinks(self) -> None:
        (self.tmp / "real").mkdir()
        (self.tmp / "link").symlink_to(self.tmp / "real")
        config = load_config(self.write(self.base(projects={"~/link/../link": {"capture": False}})))
        self.assertEqual(list(config.projects), [self.tmp / "real"])

    def test_invalid_projects_raise_naming_the_key(self) -> None:
        root = "/srv/repos/api"
        (self.tmp / "loop").symlink_to(self.tmp / "loop")
        cases = (
            (self.base(projects=["/srv/repos/api"]), "^projects: "),
            (self.base(projects={"repos/api": {}}), r"^projects\.repos/api: "),
            (self.base(projects={"~nosuchuser_zz/api": {}}), r"^projects\.~nosuchuser_zz/api: "),
            (self.base(projects={root: "acme"}), r"^projects\./srv/repos/api: "),
            (self.base(projects={root: {"colour": "blue"}}), r"^projects\./srv/repos/api\.colour: "),
            (self.base(projects={root: {"project": 5}}), r"^projects\./srv/repos/api\.project: "),
            (self.base(projects={root: {"project": "  "}}), r"^projects\./srv/repos/api\.project: "),
            (self.base(projects={root: {"project": None}}), r"^projects\./srv/repos/api\.project: "),
            (self.base(projects={root: {"capture": "no"}}), r"^projects\./srv/repos/api\.capture: "),
            (self.base(projects={root: {"ignore_paths": "x"}}), r"^projects\./srv/repos/api\.ignore_paths: "),
            (self.base(projects={root: {"ignore_paths": [""]}}), r"^projects\./srv/repos/api\.ignore_paths: "),
            (self.base(projects={root: {"ignore_paths": [3]}}), r"^projects\./srv/repos/api\.ignore_paths: "),
            (self.base(projects={root: {}, root + "/": {}}), r"^projects\./srv/repos/api/: "),
            (self.base(projects={str(self.tmp / "loop"): {}}), r"^projects\..*/loop: "),
            (self.base(projects={"/srv/a\u0000b": {}}), r"^projects\./srv/a"),
        )
        for data, pattern in cases:
            with self.subTest(pattern=pattern):
                with self.assertRaisesRegex(ConfigError, pattern):
                    load_config(self.write(data))

    def test_unreadable_or_malformed_file_raises(self) -> None:
        with self.assertRaisesRegex(ConfigError, "missing.json"):
            load_config(self.tmp / "missing.json")
        with self.assertRaisesRegex(ConfigError, "JSON"):
            load_config(self.write("{not json"))
        with self.assertRaisesRegex(ConfigError, "object"):
            load_config(self.write([1, 2]))

    def test_unresolvable_home_prefix_raises_naming_the_key(self) -> None:
        cases = (
            (self.base(memory_root="~nosuchuser_zz/mem"), "memory_root"),
            (self.base(worklog_root="~nosuchuser_zz/log"), "worklog_root"),
            (self.base(native_memory_dir="~nosuchuser_zz/native"), "native_memory_dir"),
            (self.base(capture_roots=["~nosuchuser_zz/work"]), r"capture_roots\[0\]"),
        )
        for data, key in cases:
            with self.subTest(key=key):
                with self.assertRaisesRegex(ConfigError, f"^{key}: "):
                    load_config(self.write(data))

    def test_unresolvable_home_prefix_in_the_path_argument_raises(self) -> None:
        with self.assertRaisesRegex(ConfigError, "~nosuchuser_zz/c.json"):
            load_config(Path("~nosuchuser_zz/c.json"))

    def test_unresolvable_home_prefix_in_the_environment_variable_raises(self) -> None:
        os.environ[CONFIG_ENV_VAR] = "~nosuchuser_zz/c.json"
        with self.assertRaisesRegex(ConfigError, "~nosuchuser_zz/c.json"):
            config_path()
        with self.assertRaisesRegex(ConfigError, "~nosuchuser_zz/c.json"):
            load_config()


class BuilderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = isolate_environment(self)

    def test_make_config_has_the_defaults_of_a_minimal_file(self) -> None:
        minimal = self.tmp / "minimal.json"
        minimal.write_text(json.dumps({"memory_root": str(self.tmp / "memory")}), encoding="utf-8")
        self.assertEqual(make_config(self.tmp / "memory"), load_config(minimal))

    def test_make_config_takes_field_values_as_overrides(self) -> None:
        config = make_config(self.tmp / "memory", capture_roots=(self.tmp / "work",), brief_max_chars=2000)
        self.assertEqual(config.memory_root, self.tmp / "memory")
        self.assertEqual(config.capture_roots, (self.tmp / "work",))
        self.assertEqual(config.brief_max_chars, 2000)
        with self.assertRaises(TypeError):
            make_config(self.tmp / "memory", no_such_field=1)

    def test_write_config_file_round_trips_through_load_config(self) -> None:
        config = make_config(
            self.tmp / "memory",
            worklog_root=self.tmp / "daily-work",
            capture_roots=(self.tmp / "work", Path("/opt/src")),
            timezone="America/Sao_Paulo",
            redact_extra_patterns=(RedactPattern(name="canary", regex="CANARY-[0-9]+"),),
            redact_allowlist=("PROJECT_TOKEN_PUBLIC",),
            models=Models(worklog="sonnet", distill="opus"),
            git_sign_commits=True,
            projects={
                self.tmp / "work" / "api": ProjectSettings(project="acme/api", capture=None,
                                                           ignore_paths=("secrets/**",)),
                self.tmp / "work" / "private": ProjectSettings(project=None, capture=False, ignore_paths=()),
            },
        )
        target = self.tmp / "nested" / "config.json"
        self.assertEqual(write_config_file(target, config), target)
        self.assertEqual(load_config(target), config)
        default = make_config(self.tmp / "memory")
        self.assertEqual(load_config(write_config_file(self.tmp / "config.json", default)), default)
        self.assertEqual(load_config(), default)


if __name__ == "__main__":
    unittest.main()
