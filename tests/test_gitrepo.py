from __future__ import annotations

import os
import stat
import subprocess
import unittest
from pathlib import Path

from aiml.gitrepo import GIT_TIMEOUT_SECONDS, GitError, dirty_paths, find_git_root, has_remote, init_repo
from aiml.storage import write_atomic
from tests.support import isolate_environment, make_git_repo, make_memory_root


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)
    return done.stdout


class RepositoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = isolate_environment(self)

    def test_timeout_constant(self) -> None:
        self.assertEqual(GIT_TIMEOUT_SECONDS, 1.5)

    def test_find_git_root(self) -> None:
        repo = make_git_repo(self.tmp / "repo")
        (repo / "mem" / "projects").mkdir(parents=True)
        self.assertEqual(find_git_root(repo / "mem" / "projects"), repo)
        self.assertEqual(find_git_root(repo / "mem" / "not-created-yet"), repo)
        self.assertIsNone(find_git_root(self.tmp))

    def test_find_git_root_of_a_worktree_is_the_worktree(self) -> None:
        repo = make_git_repo(self.tmp / "repo", remote_url="git@github.com:acme/memory.git")
        git(repo, "commit", "-q", "--allow-empty", "-m", "test: init")
        worktree = self.tmp / "wt"
        git(repo, "worktree", "add", "-q", "-b", "wt", str(worktree))
        self.assertEqual(find_git_root(worktree), worktree)
        self.assertTrue(has_remote(worktree))

    def test_init_repo_creates_a_repository_without_a_remote(self) -> None:
        target = self.tmp / "fresh" / "memory"
        init_repo(target)
        self.assertTrue((target / ".git").is_dir())
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o700)
        self.assertFalse(has_remote(target))
        self.assertEqual(git(target, "remote").strip(), "")

    def test_init_repo_does_nothing_inside_an_existing_repository(self) -> None:
        repo = make_git_repo(self.tmp / "repo")
        (repo / "mem").mkdir()
        init_repo(repo / "mem")
        init_repo(repo)
        self.assertFalse((repo / "mem" / ".git").exists())
        self.assertIn("name = Test User", (repo / ".git" / "config").read_text(encoding="utf-8"))

    def test_has_remote_reads_the_repository_config(self) -> None:
        plain = make_git_repo(self.tmp / "plain")
        self.assertFalse(has_remote(plain))
        self.assertTrue(has_remote(make_git_repo(self.tmp / "origin", remote_url="git@github.com:acme/memory.git")))
        git(plain, "remote", "add", "backup", "/Volumes/usb/memory.git")
        self.assertTrue(has_remote(plain))
        git(plain, "remote", "remove", "backup")
        git(plain, "config", "branch.main.remote", "origin")
        self.assertFalse(has_remote(plain))
        self.assertFalse(has_remote(self.tmp))

    def test_find_git_root_and_has_remote_start_no_process(self) -> None:
        repo = make_git_repo(self.tmp / "repo", remote_url="git@github.com:acme/memory.git")
        os.environ["PATH"] = str(self.tmp / "empty-bin")
        self.assertEqual(find_git_root(repo), repo)
        self.assertTrue(has_remote(repo))

    def test_git_failure_raises_git_error(self) -> None:
        (self.tmp / "plain" / "sub").mkdir(parents=True)
        with self.assertRaises(GitError):
            dirty_paths(self.tmp / "plain", [self.tmp / "plain" / "sub"])


class DirtyPathsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = isolate_environment(self)
        self.paths = make_memory_root(self.tmp / "memory")
        self.repo = self.paths.root
        git(self.repo, "add", ".gitignore")
        git(self.repo, "commit", "-q", "-m", "chore: ignore local")
        self.sessions = self.paths.sessions_dir("acme-api")

    def test_lists_untracked_modified_and_deleted_files_under_the_pathspecs(self) -> None:
        for name in ("kept.md", "changed.md", "removed.md"):
            write_atomic(self.sessions / name, "v1")
        git(self.repo, "add", "projects")
        git(self.repo, "commit", "-q", "-m", "test: seed")
        write_atomic(self.sessions / "changed.md", "v2")
        (self.sessions / "removed.md").unlink()
        write_atomic(self.sessions / "new" / "nested file.md", "v1")
        write_atomic(self.paths.project_dir("acme-api") / "decisions" / "outside.md", "v1")
        write_atomic(self.paths.raw_dir("acme-api") / "abc.jsonl", "{}")
        self.assertEqual(
            dirty_paths(self.repo, [self.sessions]),
            [self.sessions / "changed.md", self.sessions / "new" / "nested file.md", self.sessions / "removed.md"],
        )

    def test_clean_or_missing_pathspecs_give_an_empty_list(self) -> None:
        self.assertEqual(dirty_paths(self.repo, [self.sessions]), [])
        self.assertEqual(dirty_paths(self.repo, []), [])

    def test_pathspecs_outside_the_repository_or_equal_to_it_are_refused(self) -> None:
        for spec in (self.tmp, self.repo, self.repo / ".." / "elsewhere"):
            with self.subTest(spec=spec):
                with self.assertRaises(GitError):
                    dirty_paths(self.repo, [spec])

    def test_ignored_local_folder_is_never_listed(self) -> None:
        write_atomic(self.paths.raw_dir("acme-api") / "abc.jsonl", "{}")
        self.assertEqual(dirty_paths(self.repo, [self.paths.local_dir()]), [])


if __name__ == "__main__":
    unittest.main()
