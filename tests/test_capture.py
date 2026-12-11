from __future__ import annotations

import dataclasses
import os
import stat
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Tuple
from unittest import mock

from aiml.capture import (
    ASSISTANT_MAX_BYTES,
    PROMPT_MAX_BYTES,
    TOOL_RESULT_MAX_BYTES,
    append_event,
    is_captured,
    is_path_ignored,
    list_project_keys,
    list_session_ids,
    prune_raw,
    read_events,
    sanitize_event,
)
from aiml.event import Event, EventKind, event_to_json
from aiml.identity import MARKER_FILENAME, Marker, ProjectIdentity, resolve_project
from aiml.redact import TRUNCATION_MARKER, Redactor
from tests.support import isolate_environment, make_config, make_git_repo, make_memory_root

TOKEN = "ghp_FAKEfakeFAKEfakeFAKEfake012345678"


def make_event(kind: EventKind = EventKind.USER_PROMPT, session_id: str = "abc", **fields: object) -> Event:
    base = Event(kind=kind, agent="claude-code", session_id=session_id, cwd="/w/api", ts="2026-12-10T14:03:22Z")
    return dataclasses.replace(base, **fields)


def make_identity(repo_root: Path, capture: Optional[bool] = None, ignore_paths: Tuple[str, ...] = (),
                  with_marker: bool = True) -> ProjectIdentity:
    marker = Marker(project=None, capture=capture, ignore_paths=ignore_paths) if with_marker else None
    return ProjectIdentity(key="acme-api", name="acme/api", source="remote", repo_root=repo_root, marker=marker)


class IsCapturedTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = isolate_environment(self)
        self.work = self.tmp / "work"
        self.repo = self.work / "api"
        self.repo.mkdir(parents=True)
        self.other = self.tmp / "personal" / "blog"
        self.other.mkdir(parents=True)

    def test_off_when_no_capture_root_is_configured(self) -> None:
        config = make_config(self.tmp / "memory")
        self.assertFalse(is_captured(make_identity(self.repo, with_marker=False), self.repo, config))

    def test_on_only_inside_a_capture_root(self) -> None:
        config = make_config(self.tmp / "memory", capture_roots=(self.work,))
        self.assertTrue(is_captured(make_identity(self.repo, with_marker=False), self.repo, config))
        self.assertTrue(is_captured(make_identity(self.work, with_marker=False), self.work, config))
        self.assertFalse(is_captured(make_identity(self.other, with_marker=False), self.other, config))

    def test_a_sibling_sharing_the_name_prefix_is_not_inside(self) -> None:
        sibling = self.tmp / "work-private" / "api"
        sibling.mkdir(parents=True)
        config = make_config(self.tmp / "memory", capture_roots=(self.work,))
        self.assertFalse(is_captured(make_identity(sibling, with_marker=False), sibling, config))

    def test_marker_can_turn_capture_off_but_not_on(self) -> None:
        config = make_config(self.tmp / "memory", capture_roots=(self.work,))
        self.assertFalse(is_captured(make_identity(self.repo, capture=False), self.repo, config))
        self.assertFalse(is_captured(make_identity(self.other, capture=True), self.other, config))
        self.assertTrue(is_captured(make_identity(self.repo, capture=None), self.repo, config))

    def test_a_committed_marker_cannot_switch_capture_on_without_capture_roots(self) -> None:
        config = make_config(self.tmp / "memory")
        self.assertFalse(is_captured(make_identity(self.other, capture=True), self.other, config))
        self.assertTrue(is_captured(make_identity(self.repo, capture=True), self.repo,
                                    make_config(self.tmp / "memory", capture_roots=(self.work,))))

    def test_the_repository_root_decides_not_the_working_directory(self) -> None:
        config = make_config(self.tmp / "memory", capture_roots=(self.work,))
        self.assertFalse(is_captured(make_identity(self.other, with_marker=False), self.repo, config))

    def test_a_capture_root_given_through_a_symlink_matches(self) -> None:
        os.symlink(self.work, self.tmp / "work-link")
        config = make_config(self.tmp / "memory", capture_roots=(self.tmp / "work-link",))
        self.assertTrue(is_captured(make_identity(self.repo, with_marker=False), self.repo, config))


class IsPathIgnoredTests(unittest.TestCase):
    def test_glob_matching(self) -> None:
        identity = make_identity(Path("/w/api"), ignore_paths=("secrets/**", "*.pem", "config/local.json"))
        cases = (
            ("/w/api/secrets/prod/db.env", True),
            ("/w/api/secrets/key.txt", True),
            ("secrets/prod/db.env", True),
            ("/w/api/certs/deep/server.pem", True),
            ("/elsewhere/server.pem", True),
            ("server.pem", True),
            ("/w/api/config/local.json", True),
            ("config/local.json", True),
            ("/w/api/nested/secrets/key.txt", False),
            ("/elsewhere/checkout/secrets/key.txt", False),
            ("/w/api-other/secrets/key.txt", False),
            ("/w/api/nested/config/local.json", False),
            ("/w/api/src/secrets.py", False),
            ("/w/api/src/login.py", False),
            ("/w/api/config/local.json.example", False),
            ("/w/api/my-secrets/readme.md", False),
            ("/w/api/certs/SERVER.PEM", False),
            ("", False),
            (None, False),
        )
        for file_path, expected in cases:
            with self.subTest(file_path=file_path):
                self.assertEqual(is_path_ignored(identity, file_path), expected)

    def test_a_glob_is_tried_against_the_base_name_too(self) -> None:
        identity = make_identity(Path("/w/api"), ignore_paths=("id_rsa", ".env*", "**/*.key"))
        cases = (
            ("/w/api/deploy/keys/id_rsa", True),
            ("/w/api/services/web/.env.production", True),
            ("/w/api/a/b/c.key", True),
            ("/w/api/c.key", False),
            ("/w/api/deploy/keys/id_rsa.pub", False),
        )
        for file_path, expected in cases:
            with self.subTest(file_path=file_path):
                self.assertEqual(is_path_ignored(identity, file_path), expected)

    def test_dot_segments_are_normalized_before_matching(self) -> None:
        identity = make_identity(Path("/w/api"), ignore_paths=("secrets/**",))
        cases = (
            ("/w/api/nested/../secrets/key.txt", True),
            ("/w/api/./secrets/key.txt", True),
            ("nested/../secrets/key.txt", True),
            ("/w/api/secrets/../src/a.py", False),
            ("/w/api/../other/secrets/key.txt", False),
            ("/w/api/../api/secrets/key.txt", True),
        )
        for file_path, expected in cases:
            with self.subTest(file_path=file_path):
                self.assertEqual(is_path_ignored(identity, file_path), expected)

    def test_nothing_is_ignored_without_a_marker_or_patterns(self) -> None:
        self.assertFalse(is_path_ignored(make_identity(Path("/w/api"), with_marker=False), "/w/api/secrets/x"))
        self.assertFalse(is_path_ignored(make_identity(Path("/w/api")), "/w/api/secrets/x"))


class IsPathIgnoredThroughSymlinkTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = isolate_environment(self)
        self.repo = make_git_repo(self.tmp / "repo")
        (self.repo / MARKER_FILENAME).write_text('{"ignore_paths": ["secrets/**"]}', encoding="utf-8")
        (self.repo / "secrets").mkdir()
        (self.repo / "secrets" / "k.txt").write_text("FAKE", encoding="utf-8")
        self.link = self.tmp / "repo-link"
        os.symlink(self.repo, self.link)

    def test_a_path_given_through_a_symlink_to_the_repository_is_ignored(self) -> None:
        identity = resolve_project(self.link)
        self.assertEqual(identity.repo_root, self.repo)
        self.assertTrue(is_path_ignored(identity, str(self.link / "secrets" / "k.txt")))
        self.assertTrue(is_path_ignored(identity, str(self.repo / "secrets" / "k.txt")))
        self.assertFalse(is_path_ignored(identity, str(self.link / "src" / "a.py")))


class SanitizeEventTests(unittest.TestCase):
    def setUp(self) -> None:
        self.redactor = Redactor()

    def test_caps(self) -> None:
        self.assertEqual((PROMPT_MAX_BYTES, TOOL_RESULT_MAX_BYTES, ASSISTANT_MAX_BYTES), (16384, 2000, 2000))

    def test_text_is_redacted_and_capped_by_kind(self) -> None:
        cases = (
            (EventKind.USER_PROMPT, 16384),
            (EventKind.TOOL_RESULT, 2000),
            (EventKind.ASSISTANT_TEXT, 2000),
            (EventKind.SESSION_END, 2000),
        )
        for kind, cap in cases:
            with self.subTest(kind=kind):
                out = sanitize_event(make_event(kind, text=TOKEN + " " + "é" * 20000), self.redactor)
                self.assertTrue(out.text.startswith("[REDACTED:github_token] é"))
                self.assertTrue(out.text.endswith(TRUNCATION_MARKER))
                self.assertLessEqual(len(out.text.encode("utf-8")), cap)
                self.assertGreater(len(out.text.encode("utf-8")), cap - 4)

    def test_file_path_is_redacted_and_other_fields_are_kept(self) -> None:
        event = make_event(EventKind.TOOL_RESULT, text="ok", tool="Read", tool_ok=True,
                           file_path="/Users/alice/.ssh/id_rsa", subagent_id="agent-7", source=None)
        out = sanitize_event(event, self.redactor)
        self.assertEqual(out, dataclasses.replace(event, file_path="[REDACTED:credential_path]"))

    def test_every_string_field_is_scrubbed(self) -> None:
        event = make_event(EventKind.TOOL_RESULT, text="ok", cwd="/w/" + TOKEN, tool="Read " + TOKEN,
                           source="startup " + TOKEN, subagent_id="agent \ud83d" + TOKEN, file_path="src/" + TOKEN)
        out = sanitize_event(event, self.redactor)
        for name in ("cwd", "tool", "source", "subagent_id", "file_path"):
            with self.subTest(field=name):
                value = getattr(out, name)
                self.assertNotIn("FAKEfake", value)
                self.assertIn("[REDACTED:github_token]", value)
        event_to_json(out).encode("utf-8")

    def test_cwd_and_file_path_are_capped(self) -> None:
        long_path = "/w/" + "a" * 20000
        out = sanitize_event(make_event(EventKind.TOOL_RESULT, cwd=long_path, file_path=long_path), self.redactor)
        for value in (out.cwd, out.file_path):
            self.assertLessEqual(len(value.encode("utf-8")), 4096)
            self.assertTrue(value.endswith(TRUNCATION_MARKER))

    def test_events_without_text_pass_through(self) -> None:
        event = make_event(EventKind.SESSION_START, source="startup")
        self.assertEqual(sanitize_event(event, self.redactor), event)

    def test_text_that_cannot_be_encoded_is_made_storable(self) -> None:
        out = sanitize_event(make_event(text="broken \ud83d surrogate \x1b[31mred"), self.redactor)
        self.assertEqual(out.text, "broken  surrogate red")
        event_to_json(out).encode("utf-8")


class RawFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = isolate_environment(self)
        self.paths = make_memory_root(self.tmp / "memory", git=False)

    def test_append_then_read_round_trips_in_order(self) -> None:
        first = make_event(text="fix the login timeout")
        second = make_event(EventKind.TOOL_RESULT, text="ok", tool="Edit", tool_ok=True, file_path="src/login.py")
        append_event(self.paths, "acme-api", first)
        append_event(self.paths, "acme-api", second)
        raw_file = self.paths.root / "local" / "raw" / "acme-api" / "abc.jsonl"
        expected = event_to_json(first) + "\n" + event_to_json(second) + "\n"
        self.assertEqual(raw_file.read_text(encoding="utf-8"), expected)
        self.assertEqual(stat.S_IMODE(raw_file.stat().st_mode), 0o600)
        self.assertEqual(read_events(self.paths, "acme-api", "abc"), [first, second])

    def test_read_events_of_a_missing_session_is_empty(self) -> None:
        self.assertEqual(read_events(self.paths, "acme-api", "nope"), [])

    def test_read_events_skips_damaged_lines(self) -> None:
        good = make_event(text="kept")
        raw_file = self.paths.raw_file("acme-api", "abc")
        raw_file.parent.mkdir(parents=True)
        raw_file.write_bytes(
            b"not json\n" + event_to_json(good).encode("utf-8") + b"\n" + b'{"kind":"user_prompt"}\n'
            + b"\xff\xfe broken bytes\n" + b"\n" + event_to_json(good).encode("utf-8")[:20]
        )
        self.assertEqual(read_events(self.paths, "acme-api", "abc"), [good])

    def test_list_session_ids_and_project_keys(self) -> None:
        self.assertEqual(list_project_keys(self.paths), [])
        self.assertEqual(list_session_ids(self.paths, "acme-api"), [])
        append_event(self.paths, "acme-api", make_event(session_id="s2"))
        append_event(self.paths, "acme-api", make_event(session_id="s1"))
        append_event(self.paths, "billing", make_event(session_id="s3"))
        (self.paths.raw_dir("acme-api") / "notes.txt").write_text("x", encoding="utf-8")
        (self.paths.raw_dir("acme-api") / "bad name.jsonl").write_text("x", encoding="utf-8")
        self.paths.sessions_dir("pages-only").mkdir(parents=True)
        (self.paths.projects_dir() / "stray-file.md").write_text("x", encoding="utf-8")
        self.assertEqual(list_session_ids(self.paths, "acme-api"), ["s1", "s2"])
        self.assertEqual(list_project_keys(self.paths), ["acme-api", "billing", "pages-only"])

    def test_symlinked_project_folders_are_not_listed(self) -> None:
        outside = self.paths.root.parent / "outside"
        (outside / "evil").mkdir(parents=True)
        append_event(self.paths, "acme-api", make_event(session_id="s1"))
        os.symlink(outside / "evil", self.paths.projects_dir() / "linked")
        os.symlink(outside / "evil", self.paths.local_dir() / "raw" / "linked-raw")
        self.assertEqual(list_project_keys(self.paths), ["acme-api"])

    def test_prune_raw_never_follows_a_linked_key_folder(self) -> None:
        now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
        outside = self.paths.root.parent / "outside"
        outside.mkdir()
        victim = outside / "old.jsonl"
        victim.write_text("{}", encoding="utf-8")
        stamp = now.timestamp() - 90 * 86400
        os.utime(victim, (stamp, stamp))
        self.paths.raw_root().mkdir(parents=True, exist_ok=True)
        os.symlink(outside, self.paths.raw_root() / "linked")
        self.assertEqual(prune_raw(self.paths, 30, now), 0)
        self.assertTrue(victim.exists())

    def test_prune_raw_removes_only_files_older_than_the_retention(self) -> None:
        now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
        for session_id, age_days in (("old", 31), ("edge", 29), ("new", 0)):
            append_event(self.paths, "acme-api", make_event(session_id=session_id))
            stamp = now.timestamp() - age_days * 86400
            os.utime(self.paths.raw_file("acme-api", session_id), (stamp, stamp))
        self.assertEqual(prune_raw(self.paths, 0, now), 0)
        self.assertEqual(list_session_ids(self.paths, "acme-api"), ["edge", "new", "old"])
        self.assertEqual(prune_raw(self.paths, 30, now), 1)
        self.assertEqual(list_session_ids(self.paths, "acme-api"), ["edge", "new"])
        self.assertEqual(prune_raw(self.paths, 30, now), 0)

    def test_prune_raw_tolerates_a_file_removed_by_another_process(self) -> None:
        now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
        append_event(self.paths, "acme-api", make_event(session_id="old"))
        stamp = now.timestamp() - 31 * 86400
        os.utime(self.paths.raw_file("acme-api", "old"), (stamp, stamp))
        with mock.patch.object(Path, "unlink", side_effect=FileNotFoundError("gone")):
            self.assertEqual(prune_raw(self.paths, 30, now), 0)


if __name__ == "__main__":
    unittest.main()
