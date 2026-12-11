from __future__ import annotations

import os
import stat
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Callable, List
from unittest import mock

from aiml.storage import (
    ConfinementError,
    TEMP_FILE_PREFIX,
    MemoryPaths,
    append_bytes,
    append_line,
    confine,
    ensure_dir,
    ensure_memory_root,
    read_json,
    update_json,
    write_atomic,
    write_json_atomic,
)
from tests.support import isolate_environment, make_memory_root

REPO_ROOT = Path(__file__).resolve().parent.parent

APPEND_SCRIPT = """
import sys
from pathlib import Path
from aiml.storage import append_line
for index in range(int(sys.argv[3])):
    append_line(Path(sys.argv[1]), sys.argv[2] * 4000 + str(index))
"""

def git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)
    return done.stdout


UPDATE_SCRIPT = """
import sys
from pathlib import Path
from aiml.storage import update_json
sys.stdin.readline()
for index in range(int(sys.argv[3])):
    update_json(Path(sys.argv[1]), {sys.argv[2] + str(index): index})
"""


def mode_of(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


class ConfineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = isolate_environment(self)
        self.root = self.tmp / "memory"
        self.root.mkdir()
        self.outside = self.tmp / "outside"
        self.outside.mkdir()

    def test_accepts_the_root_and_paths_inside_it(self) -> None:
        self.assertEqual(confine(self.root, self.root), self.root)
        inside = self.root / "projects" / "api" / "new.md"
        self.assertEqual(confine(self.root, inside), inside)
        self.assertEqual(confine(self.root, Path("projects/api")), self.root / "projects" / "api")
        self.assertEqual(confine(self.root, self.root / "a" / ".." / "b"), self.root / "b")

    def test_rejects_dot_dot_escape(self) -> None:
        candidates = (
            self.root / ".." / "outside",
            self.root / "projects" / ".." / ".." / "outside" / "x",
            Path("../outside"),
            self.outside,
            Path("/etc/passwd"),
        )
        for candidate in candidates:
            with self.subTest(candidate=candidate):
                with self.assertRaises(ConfinementError):
                    confine(self.root, candidate)

    def test_rejects_a_sibling_sharing_the_name_prefix(self) -> None:
        (self.tmp / "memory-other").mkdir()
        with self.assertRaises(ConfinementError):
            confine(self.root, self.tmp / "memory-other" / "x")

    def test_rejects_symlink_escape(self) -> None:
        os.symlink(self.outside, self.root / "link")
        os.symlink(self.outside / "secret.txt", self.root / "file-link")
        for candidate in (self.root / "link", self.root / "link" / "x.md", self.root / "file-link"):
            with self.subTest(candidate=candidate):
                with self.assertRaises(ConfinementError):
                    confine(self.root, candidate)

    def test_accepts_a_root_reached_through_a_symlink(self) -> None:
        os.symlink(self.root, self.tmp / "alias")
        self.assertEqual(confine(self.tmp / "alias", self.tmp / "alias" / "projects"), self.root / "projects")


class MemoryPathsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = isolate_environment(self)

    def test_layout(self) -> None:
        root = self.tmp / "memory"
        root.mkdir()
        paths = MemoryPaths(root=root)
        self.assertEqual(paths.projects_dir(), root / "projects")
        project = root / "projects" / "acme-api"
        self.assertEqual(paths.project_dir("acme-api"), project)
        self.assertEqual(paths.sessions_dir("acme-api"), project / "sessions")
        self.assertEqual(paths.handoffs_open_dir("acme-api"), project / "handoffs" / "open")
        self.assertEqual(paths.handoffs_claimed_dir("acme-api"), project / "handoffs" / "claimed")
        self.assertEqual(paths.pending_dir("acme-api"), project / "_pending")
        self.assertEqual(paths.local_dir(), root / "local")
        self.assertEqual(paths.raw_dir("acme-api"), root / "local" / "raw" / "acme-api")
        self.assertEqual(paths.raw_file("acme-api", "abc"), root / "local" / "raw" / "acme-api" / "abc.jsonl")
        self.assertEqual(paths.state_dir(), root / "local" / "state")
        self.assertEqual(paths.session_state_file("abc"), root / "local" / "state" / "sessions" / "abc.json")
        self.assertEqual(paths.errors_log(), root / "local" / "state" / "errors.log")
        self.assertEqual(paths.commit_lock(), root / "local" / "state" / "commit.lock")

    def single_argument_methods(self, paths: MemoryPaths) -> List[Callable[[str], Path]]:
        return [
            paths.project_dir,
            paths.sessions_dir,
            paths.handoffs_open_dir,
            paths.handoffs_claimed_dir,
            paths.pending_dir,
            paths.raw_dir,
            paths.session_state_file,
        ]

    def test_keys_and_session_ids_must_be_single_components(self) -> None:
        paths = MemoryPaths(root=self.tmp)
        for bad in ("", ".", "..", "../x", "a/b", "/etc", "a\\b", "a\x00b"):
            with self.subTest(bad=bad):
                for call in self.single_argument_methods(paths):
                    with self.assertRaises(ConfinementError):
                        call(bad)
                with self.assertRaises(ConfinementError):
                    paths.raw_file(bad, "abc")
                with self.assertRaises(ConfinementError):
                    paths.raw_file("acme-api", bad)

    def test_fixed_state_files_refuse_a_symlinked_local_or_state_folder(self) -> None:
        outside = self.tmp / "outside"
        (outside / "state").mkdir(parents=True)
        for link_name in ("local", "local/state"):
            with self.subTest(link=link_name):
                root = self.tmp / ("memory-" + link_name.replace("/", "-"))
                link = root / link_name
                link.parent.mkdir(parents=True)
                os.symlink(outside / "state" if link_name == "local/state" else outside, link)
                paths = MemoryPaths(root=root)
                for call in (paths.state_dir, paths.errors_log, paths.commit_lock, paths.health_file,
                             paths.skipped_sessions_file):
                    with self.assertRaises(ConfinementError):
                        call()

    def test_a_project_folder_that_is_a_symlink_out_of_the_root_is_rejected(self) -> None:
        root = self.tmp / "memory"
        (root / "projects").mkdir(parents=True)
        (self.tmp / "outside").mkdir()
        os.symlink(self.tmp / "outside", root / "projects" / "evil")
        with self.assertRaises(ConfinementError):
            MemoryPaths(root=root).sessions_dir("evil")


class WriteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = isolate_environment(self)

    def test_ensure_dir_creates_every_level_private(self) -> None:
        previous = os.umask(0o022)
        self.addCleanup(os.umask, previous)
        target = self.tmp / "a" / "b" / "c"
        ensure_dir(target)
        ensure_dir(target)
        modes = [mode_of(self.tmp / "a"), mode_of(self.tmp / "a" / "b"), mode_of(target)]
        self.assertEqual(modes, [0o700, 0o700, 0o700])

    def test_ensure_dir_leaves_existing_directories_alone(self) -> None:
        existing = self.tmp / "shared"
        existing.mkdir(mode=0o755)
        os.chmod(existing, 0o755)
        ensure_dir(existing / "child")
        self.assertEqual((mode_of(existing), mode_of(existing / "child")), (0o755, 0o700))

    def test_ensure_dir_rejects_a_file_in_the_way(self) -> None:
        (self.tmp / "file").write_text("x", encoding="utf-8")
        with self.assertRaises(OSError):
            ensure_dir(self.tmp / "file")

    def test_write_atomic_creates_parents_and_replaces_content(self) -> None:
        previous = os.umask(0o022)
        self.addCleanup(os.umask, previous)
        target = self.tmp / "nested" / "dir" / "page.md"
        write_atomic(target, "first")
        write_atomic(target, "second — ação\n")
        self.assertEqual(target.read_text(encoding="utf-8"), "second — ação\n")
        self.assertEqual(mode_of(target), 0o600)
        self.assertEqual(mode_of(target.parent), 0o700)
        self.assertEqual([p.name for p in target.parent.iterdir()], ["page.md"])

    def test_write_atomic_leaves_no_temporary_file_when_it_fails(self) -> None:
        target = self.tmp / "pages" / "page.md"
        write_atomic(target, "kept")
        with self.assertRaises(UnicodeEncodeError):
            write_atomic(target, "bad \ud83d surrogate")
        self.assertEqual(target.read_text(encoding="utf-8"), "kept")
        self.assertEqual([p.name for p in target.parent.iterdir()], ["page.md"])

    def test_write_atomic_names_its_temporary_file_with_the_shared_prefix(self) -> None:
        self.assertEqual(TEMP_FILE_PREFIX, ".aiml-tmp.")
        target = self.tmp / "pages" / "page.md"
        with mock.patch("aiml.storage.os.replace", wraps=os.replace) as replace:
            write_atomic(target, "text")
        self.assertTrue(Path(replace.call_args[0][0]).name.startswith(TEMP_FILE_PREFIX))

    def test_append_line_appends_one_line_with_private_mode(self) -> None:
        previous = os.umask(0o022)
        self.addCleanup(os.umask, previous)
        target = self.tmp / "raw" / "abc.jsonl"
        append_line(target, "one")
        append_line(target, "two")
        self.assertEqual(target.read_text(encoding="utf-8"), "one\ntwo\n")
        self.assertEqual((mode_of(target), mode_of(target.parent)), (0o600, 0o700))

    def test_append_bytes_appends_in_one_write_with_private_mode(self) -> None:
        previous = os.umask(0o022)
        self.addCleanup(os.umask, previous)
        target = self.tmp / "state" / "list.txt"
        real_write = os.write
        with mock.patch("aiml.storage.os.write", side_effect=real_write) as write:
            append_bytes(target, b"\xffone\n")
            append_bytes(target, b"two\n")
        self.assertEqual(write.call_count, 2)
        self.assertEqual(target.read_bytes(), b"\xffone\ntwo\n")
        self.assertEqual((mode_of(target), mode_of(target.parent)), (0o600, 0o700))

    def test_append_line_rejects_embedded_line_breaks(self) -> None:
        for line in ("a\nb", "a\rb"):
            with self.subTest(line=line):
                with self.assertRaises(ValueError):
                    append_line(self.tmp / "x.jsonl", line)
        self.assertFalse((self.tmp / "x.jsonl").exists())

    def test_parallel_appends_do_not_interleave(self) -> None:
        target = self.tmp / "raw" / "abc.jsonl"
        tags = "abcdefgh"
        workers = [
            subprocess.Popen([sys.executable, "-c", APPEND_SCRIPT, str(target), tag, "150"], cwd=str(REPO_ROOT))
            for tag in tags
        ]
        self.assertEqual([worker.wait(timeout=60) for worker in workers], [0] * len(tags))
        lines = target.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), len(tags) * 150)
        expected = {tag * 4000 + str(index) for tag in tags for index in range(150)}
        self.assertEqual(set(lines), expected)

    def test_json_round_trip_and_default(self) -> None:
        target = self.tmp / "state" / "sessions" / "abc.json"
        default = {"project_key": "acme-api"}
        self.assertEqual(read_json(target, default), default)
        self.assertIsNot(read_json(target, default), default)
        write_json_atomic(target, {"b": 1, "a": "ação"})
        self.assertEqual(read_json(target, {}), {"a": "ação", "b": 1})
        self.assertEqual(target.read_text(encoding="utf-8"), '{\n  "a": "ação",\n  "b": 1\n}\n')
        self.assertEqual(mode_of(target), 0o600)

    def test_read_json_raises_on_a_damaged_file(self) -> None:
        target = self.tmp / "state.json"
        for text in ("{broken", "[1, 2]"):
            with self.subTest(text=text):
                target.write_text(text, encoding="utf-8")
                with self.assertRaises(ValueError):
                    read_json(target, {})


class UpdateJsonTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = isolate_environment(self)
        self.target = self.tmp / "state" / "sessions" / "abc.json"

    def test_creates_the_file_and_merges_changes(self) -> None:
        previous = os.umask(0o022)
        self.addCleanup(os.umask, previous)
        self.assertEqual(update_json(self.target, {"project_key": "acme-api"}), {"project_key": "acme-api"})
        merged = update_json(self.target, {"brief_shown": True, "worklog_events_seen": 0})
        self.assertEqual(merged, {"project_key": "acme-api", "brief_shown": True, "worklog_events_seen": 0})
        self.assertEqual(read_json(self.target, {}), merged)
        self.assertEqual((mode_of(self.target), mode_of(self.target.parent)), (0o600, 0o700))
        self.assertEqual(mode_of(self.target.parent / "abc.json.lock"), 0o600)

    def test_a_none_value_removes_the_key(self) -> None:
        update_json(self.target, {"worklog_task": "2026/12/10/fix-login.md", "brief_shown": False})
        self.assertEqual(update_json(self.target, {"worklog_task": None, "never_set": None}), {"brief_shown": False})
        self.assertEqual(read_json(self.target, {}), {"brief_shown": False})

    def test_changes_made_by_another_writer_since_the_last_read_are_kept(self) -> None:
        stale = update_json(self.target, {"project_key": "acme-api"})
        write_json_atomic(self.target, {"project_key": "acme-api", "last_commit_ts": "2026-12-10T14:03:22Z"})
        merged = update_json(self.target, {"brief_shown": True})
        self.assertNotIn("last_commit_ts", stale)
        self.assertEqual(merged["last_commit_ts"], "2026-12-10T14:03:22Z")

    def test_empty_changes_return_the_current_data(self) -> None:
        update_json(self.target, {"a": 1})
        self.assertEqual(update_json(self.target, {}), {"a": 1})

    def test_a_damaged_file_raises_and_is_left_as_it_was(self) -> None:
        self.target.parent.mkdir(parents=True)
        self.target.write_text("{broken", encoding="utf-8")
        with self.assertRaises(ValueError):
            update_json(self.target, {"a": 1})
        self.assertEqual(self.target.read_text(encoding="utf-8"), "{broken")
        update_json(self.tmp / "other.json", {"a": 1})

    def test_a_lock_file_linked_out_of_its_folder_is_refused(self) -> None:
        self.target.parent.mkdir(parents=True)
        outside = self.tmp / "outside.lock"
        os.symlink(outside, self.target.parent / "abc.json.lock")
        with self.assertRaises(ConfinementError):
            update_json(self.target, {"a": 1})
        self.assertFalse(outside.exists())

    def test_two_processes_updating_different_keys_lose_nothing(self) -> None:
        rounds = 200
        workers = [
            subprocess.Popen([sys.executable, "-c", UPDATE_SCRIPT, str(self.target), tag, str(rounds)],
                             cwd=str(REPO_ROOT), stdin=subprocess.PIPE)
            for tag in ("hook", "cli")
        ]
        for worker in workers:
            worker.stdin.write(b"go\n")
            worker.stdin.flush()
        self.assertEqual([worker.wait(timeout=60) for worker in workers], [0, 0])
        for worker in workers:
            worker.stdin.close()
        expected = {tag + str(index): index for tag in ("hook", "cli") for index in range(rounds)}
        self.assertEqual(read_json(self.target, {}), expected)


class EnsureMemoryRootTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = isolate_environment(self)

    def test_creates_layout_and_gitignore(self) -> None:
        previous = os.umask(0o022)
        self.addCleanup(os.umask, previous)
        paths = MemoryPaths(root=self.tmp / "memory")
        ensure_memory_root(paths)
        ensure_memory_root(paths)
        created = (paths.root, paths.projects_dir(), paths.local_dir(), paths.local_dir() / "raw", paths.state_dir())
        for directory in created:
            with self.subTest(directory=directory):
                self.assertEqual(mode_of(directory), 0o700)
        self.assertEqual((paths.root / ".gitignore").read_text(encoding="utf-8"), "local/\n")
        self.assertFalse((paths.root / ".git").exists())

    def test_adds_the_ignore_line_to_an_existing_gitignore(self) -> None:
        paths = MemoryPaths(root=self.tmp / "memory")
        paths.root.mkdir()
        (paths.root / ".gitignore").write_text("*.swp", encoding="utf-8")
        ensure_memory_root(paths)
        ensure_memory_root(paths)
        self.assertEqual((paths.root / ".gitignore").read_text(encoding="utf-8"), "*.swp\nlocal/\n")

    def test_a_symlinked_gitignore_or_local_folder_is_refused_and_nothing_is_written_there(self) -> None:
        outside = self.tmp / "outside"
        outside.mkdir()
        target = outside / "victim"
        target.write_text("keep", encoding="utf-8")
        paths = MemoryPaths(root=self.tmp / "memory")
        paths.root.mkdir()
        os.symlink(target, paths.root / ".gitignore")
        with self.assertRaises(ConfinementError):
            ensure_memory_root(paths)
        self.assertEqual(target.read_text(encoding="utf-8"), "keep")
        other = MemoryPaths(root=self.tmp / "memory-2")
        other.root.mkdir()
        os.symlink(outside, other.root / "local")
        with self.assertRaises(ConfinementError):
            ensure_memory_root(other)
        self.assertEqual(sorted(path.name for path in outside.iterdir()), ["victim"])

    def test_builder_gives_a_git_repo_that_ignores_local(self) -> None:
        paths = make_memory_root(self.tmp / "memory")
        self.assertEqual(paths.root, paths.root.resolve())
        append_line(paths.raw_file("acme-api", "abc"), "{}")
        write_atomic(paths.sessions_dir("acme-api") / "s.md", "x")
        status = git(paths.root, "status", "--porcelain", "--untracked-files=all")
        self.assertIn("projects/acme-api/sessions/s.md", status)
        self.assertNotIn("local/", status)
        self.assertFalse((make_memory_root(self.tmp / "plain", git=False).root / ".git").exists())


if __name__ == "__main__":
    unittest.main()
