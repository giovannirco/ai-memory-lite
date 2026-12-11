from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import time
import unittest
from pathlib import Path
from typing import List, Optional, Sequence
from unittest import mock

from aiml import gitrepo
from aiml.gitrepo import (
    GIT_TIMEOUT_SECONDS,
    SCAN_MAX_BYTES,
    CommitResult,
    GitError,
    commit_contents,
    commit_paths,
    committed_blobs,
    dirty_paths,
    find_git_root,
    has_remote,
    init_repo,
    read_blob,
)
from aiml.redact import Redactor
from aiml.storage import TEMP_FILE_PREFIX, MemoryPaths, ensure_memory_root, write_atomic
from tests.support import git_log, isolate_environment, make_git_repo, make_memory_root

TOKEN = "ghp_FAKEfakeFAKEfakeFAKEfake012345678"
MESSAGE = "capture(acme-api): session 3b58f2d3"

HOLD_LOCK_SCRIPT = """
import fcntl, os, sys
fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX)
sys.stdout.write("locked\\n")
sys.stdout.flush()
sys.stdin.read()
"""

SLOW_GIT = """#!/bin/sh
[ "$1" = "--warm" ] && exit 0
if [ -n "$AIML_TEST_STUBBORN" ]; then
  trap '' TERM
else
  trap 'kill $child; echo terminated > "$AIML_TEST_MARKER"; exit 143' TERM
fi
sleep 5 >/dev/null 2>&1 &
child=$!
wait
"""

SLOW_ADD_GIT = """#!/bin/sh
for arg in "$@"; do
  if [ "$arg" = "add" ]; then
    trap 'echo terminated > "$AIML_TEST_MARKER"; exit 143' TERM
    sleep 1
    "$AIML_REAL_GIT" "$@"
    code=$?
    echo done > "$AIML_TEST_DONE"
    exit $code
  fi
done
exec "$AIML_REAL_GIT" "$@"
"""


class HookDeadline(BaseException):
    pass


def real_git() -> str:
    for folder in os.environ["PATH"].split(os.pathsep):
        candidate = os.path.join(folder, "git")
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    raise AssertionError("git not found on PATH")


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)
    return done.stdout


def committed_files(repo: Path) -> List[str]:
    return sorted(git(repo, "show", "--name-only", "--format=", "HEAD").split())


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

    def test_missing_git_executable_raises_git_error(self) -> None:
        paths = make_memory_root(self.tmp / "memory")
        write_atomic(paths.sessions_dir("acme-api") / "a.md", "v1")
        os.environ["PATH"] = str(self.tmp / "empty-bin")
        with self.assertRaises(GitError):
            dirty_paths(paths.root, [paths.sessions_dir("acme-api")])
        with self.assertRaises(GitError):
            commit_paths(paths.root, [paths.sessions_dir("acme-api")], MESSAGE, paths.commit_lock(), Redactor())

    def test_has_remote_is_false_when_the_config_cannot_be_read(self) -> None:
        repo = make_git_repo(self.tmp / "repo", remote_url="git@github.com:acme/memory.git")
        config = repo / ".git" / "config"
        config.chmod(0)
        self.addCleanup(config.chmod, 0o600)
        self.assertFalse(has_remote(repo))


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

    def test_a_root_that_is_not_the_git_top_level_is_refused(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        with self.assertRaises(GitError):
            dirty_paths(self.paths.projects_dir(), [self.sessions])

    def test_ignored_local_folder_is_never_listed(self) -> None:
        write_atomic(self.paths.raw_dir("acme-api") / "abc.jsonl", "{}")
        self.assertEqual(dirty_paths(self.repo, [self.paths.local_dir()]), [])


class CommitPathsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = isolate_environment(self)
        self.paths = make_memory_root(self.tmp / "memory")
        self.repo = self.paths.root
        git(self.repo, "add", ".gitignore")
        git(self.repo, "commit", "-q", "-m", "chore: ignore local")
        self.sessions = self.paths.sessions_dir("acme-api")
        self.handoffs = self.paths.project_dir("acme-api") / "handoffs"
        self.redactor = Redactor()

    def commit(self, **overrides: object) -> CommitResult:
        arguments = dict(repo_root=self.repo, pathspecs=[self.sessions, self.handoffs], message=MESSAGE,
                         lock_file=self.paths.commit_lock(), redactor=self.redactor)
        arguments.update(overrides)
        return commit_paths(**arguments)

    def head(self) -> str:
        return git(self.repo, "rev-parse", "HEAD").strip()

    def test_commits_new_modified_and_deleted_files(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        write_atomic(self.sessions / "gone.md", "v1")
        self.assertEqual(self.commit(), CommitResult(committed=True, reason="committed", skipped_files=()))
        write_atomic(self.sessions / "a.md", "v2")
        (self.sessions / "gone.md").unlink()
        write_atomic(self.handoffs / "open" / "auto-abc.md", "handoff")
        self.assertEqual(self.commit(), CommitResult(committed=True, reason="committed", skipped_files=()))
        self.assertEqual(git_log(self.repo), [MESSAGE, MESSAGE, "chore: ignore local"])
        self.assertEqual(
            committed_files(self.repo),
            ["projects/acme-api/handoffs/open/auto-abc.md", "projects/acme-api/sessions/a.md",
             "projects/acme-api/sessions/gone.md"],
        )
        self.assertEqual(git(self.repo, "status", "--porcelain").strip(), "")

    def test_commits_carry_the_tool_identity_not_the_users(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        self.assertTrue(self.commit().committed)
        people = git(self.repo, "log", "-1", "--format=%an <%ae>|%cn <%ce>").strip()
        self.assertEqual(people, "ai-memory-lite <ai-memory-lite@localhost>|ai-memory-lite <ai-memory-lite@localhost>")
        self.assertIn("name = Test User", (self.repo / ".git" / "config").read_text(encoding="utf-8"))

    def test_the_tool_identity_wins_over_environment_and_author_config(self) -> None:
        git(self.repo, "config", "author.name", "Owner")
        git(self.repo, "config", "committer.email", "owner@corp.invalid")
        write_atomic(self.sessions / "a.md", "v1")
        injected = {"GIT_AUTHOR_NAME": "Env Owner", "GIT_AUTHOR_EMAIL": "env@corp.invalid",
                    "GIT_COMMITTER_NAME": "Env Owner", "GIT_COMMITTER_EMAIL": "env@corp.invalid",
                    "GIT_AUTHOR_DATE": "2001-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2001-01-01T00:00:00Z"}
        os.environ.update(injected)
        try:
            self.assertTrue(self.commit().committed)
        finally:
            for name in injected:
                del os.environ[name]
        people = git(self.repo, "log", "-1", "--format=%an <%ae>|%cn <%ce>").strip()
        self.assertEqual(people, "ai-memory-lite <ai-memory-lite@localhost>|ai-memory-lite <ai-memory-lite@localhost>")
        self.assertNotIn("2001", git(self.repo, "log", "-1", "--format=%ad|%cd", "--date=iso"))

    def test_git_config_from_the_environment_does_not_reconfigure_git(self) -> None:
        excludes = self.tmp / "hide-pages"
        excludes.write_text("*.md\n", encoding="utf-8")
        write_atomic(self.sessions / "a.md", "v1")
        injections = (
            {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.excludesFile", "GIT_CONFIG_VALUE_0": str(excludes)},
            {"GIT_CONFIG_PARAMETERS": "'core.excludesFile'='" + str(excludes) + "'"},
        )
        for injected in injections:
            with self.subTest(injected=sorted(injected)):
                os.environ.update(injected)
                try:
                    listed = dirty_paths(self.repo, [self.sessions])
                finally:
                    for name in injected:
                        del os.environ[name]
                self.assertEqual(listed, [self.sessions / "a.md"])
        os.environ.update(injections[0])
        try:
            result = self.commit()
        finally:
            for name in injections[0]:
                del os.environ[name]
        self.assertTrue(result.committed)
        self.assertEqual(committed_files(self.repo), ["projects/acme-api/sessions/a.md"])

    def test_commit_succeeds_with_no_git_identity_configured_anywhere(self) -> None:
        Path(os.environ["GIT_CONFIG_GLOBAL"]).write_text("[user]\n\tuseConfigOnly = true\n", encoding="utf-8")
        bare_root = self.tmp / "fresh"
        init_repo(bare_root)
        paths = MemoryPaths(root=bare_root)
        ensure_memory_root(paths)
        write_atomic(paths.sessions_dir("acme-api") / "a.md", "v1")
        refused = subprocess.run(["git", "-C", str(bare_root), "commit", "-q", "--allow-empty", "-m", "x"],
                                 capture_output=True, text=True)
        self.assertNotEqual(refused.returncode, 0)
        result = commit_paths(bare_root, [paths.sessions_dir("acme-api")], MESSAGE, paths.commit_lock(), self.redactor)
        self.assertEqual(result, CommitResult(committed=True, reason="committed", skipped_files=()))
        self.assertEqual(git_log(bare_root), [MESSAGE])
        self.assertEqual(git(bare_root, "log", "-1", "--format=%an <%ae>").strip(),
                         "ai-memory-lite <ai-memory-lite@localhost>")

    def test_nothing_to_commit(self) -> None:
        before = self.head()
        self.assertEqual(self.commit(), CommitResult(committed=False, reason="nothing", skipped_files=()))
        self.assertEqual(self.head(), before)

    def test_folder_that_is_not_a_repository(self) -> None:
        plain = make_memory_root(self.tmp / "plain", git=False)
        write_atomic(plain.sessions_dir("acme-api") / "a.md", "v1")
        result = commit_paths(plain.root, [plain.sessions_dir("acme-api")], MESSAGE, plain.commit_lock(), self.redactor)
        self.assertEqual(result, CommitResult(committed=False, reason="no-repo", skipped_files=()))

    def test_other_staged_and_unstaged_files_are_left_alone(self) -> None:
        write_atomic(self.repo / "users-staged.txt", "staged by the user")
        write_atomic(self.paths.project_dir("acme-api") / "decisions" / "draft.md", "unstaged page")
        git(self.repo, "add", "users-staged.txt")
        write_atomic(self.sessions / "a.md", "v1")
        self.assertTrue(self.commit().committed)
        self.assertEqual(committed_files(self.repo), ["projects/acme-api/sessions/a.md"])
        self.assertEqual(git(self.repo, "diff", "--cached", "--name-only").split(), ["users-staged.txt"])
        self.assertIn("?? projects/acme-api/decisions/draft.md",
                      git(self.repo, "status", "--porcelain", "--untracked-files=all"))

    def test_a_file_with_a_finding_is_skipped_and_the_rest_commit(self) -> None:
        write_atomic(self.sessions / "clean.md", "fix the login timeout")
        write_atomic(self.sessions / "leaky.md", "token " + TOKEN)
        write_atomic(self.sessions / "redacted.md", "token [REDACTED:github_token]")
        (self.sessions / "binary.md").write_bytes(b"\xff\xfe\x00not text")
        result = self.commit()
        self.assertEqual(
            result,
            CommitResult(committed=True, reason="committed",
                         skipped_files=("projects/acme-api/sessions/binary.md", "projects/acme-api/sessions/leaky.md")),
        )
        self.assertEqual(committed_files(self.repo),
                         ["projects/acme-api/sessions/clean.md", "projects/acme-api/sessions/redacted.md"])
        self.assertNotIn(TOKEN, git(self.repo, "log", "-p", "--all"))
        status = git(self.repo, "status", "--porcelain", "--untracked-files=all")
        self.assertIn("?? projects/acme-api/sessions/leaky.md", status)

    def test_a_secret_split_by_an_escape_code_is_skipped(self) -> None:
        write_atomic(self.sessions / "clean.md", "clean")
        write_atomic(self.sessions / "hidden.md", "token ghp_FAKEfa\x1b[0mkeFAKEfakeFAKEfake012345678")
        result = self.commit()
        self.assertEqual(result, CommitResult(committed=True, reason="committed",
                                              skipped_files=("projects/acme-api/sessions/hidden.md",)))
        self.assertEqual(committed_files(self.repo), ["projects/acme-api/sessions/clean.md"])

    def test_only_skipped_files_means_nothing_is_committed(self) -> None:
        write_atomic(self.sessions / "leaky.md", "token " + TOKEN)
        before = self.head()
        self.assertEqual(
            self.commit(),
            CommitResult(committed=False, reason="nothing", skipped_files=("projects/acme-api/sessions/leaky.md",)),
        )
        self.assertEqual(self.head(), before)

    def test_a_previously_committed_file_that_gains_a_secret_is_skipped(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        self.commit()
        write_atomic(self.sessions / "a.md", "v2 " + TOKEN)
        self.assertEqual(self.commit().skipped_files, ("projects/acme-api/sessions/a.md",))
        self.assertEqual(git(self.repo, "show", "HEAD:projects/acme-api/sessions/a.md"), "v1")

    def test_lock_held_by_another_process(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        lock_file = self.paths.commit_lock()
        holder = subprocess.Popen([sys.executable, "-c", HOLD_LOCK_SCRIPT, str(lock_file)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline(), "locked\n")
            before = self.head()
            self.assertEqual(self.commit(), CommitResult(committed=False, reason="locked", skipped_files=()))
            self.assertEqual(self.head(), before)
        finally:
            holder.stdin.close()
            holder.wait(timeout=10)
            holder.stdout.close()
        self.assertTrue(self.commit().committed)

    def test_lock_is_released_after_each_call(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        self.assertTrue(self.commit().committed)
        write_atomic(self.sessions / "b.md", "v1")
        self.assertTrue(self.commit().committed)
        self.assertEqual(stat.S_IMODE(self.paths.commit_lock().stat().st_mode), 0o600)

    def test_repository_hooks_do_not_run(self) -> None:
        marker = self.tmp / "hook-ran"
        hook = self.repo / ".git" / "hooks" / "pre-commit"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\ntouch '" + str(marker) + "'\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
        write_atomic(self.sessions / "a.md", "v1")
        self.assertTrue(self.commit().committed)
        self.assertFalse(marker.exists())

    def test_signing_is_off_unless_asked_for(self) -> None:
        git(self.repo, "config", "commit.gpgsign", "true")
        git(self.repo, "config", "gpg.program", "/usr/bin/false")
        write_atomic(self.sessions / "a.md", "v1")
        self.assertTrue(self.commit().committed)
        write_atomic(self.sessions / "b.md", "v1")
        with self.assertRaises(GitError):
            self.commit(sign=True)

    def test_memory_root_inside_a_larger_repository(self) -> None:
        outer = make_git_repo(self.tmp / "repo")
        paths = MemoryPaths(root=outer / "notes" / "memory")
        ensure_memory_root(paths)
        write_atomic(outer / "src" / "app.py", "print('user work')")
        write_atomic(paths.sessions_dir("acme-api") / "a.md", "v1")
        repo_root = find_git_root(paths.root)
        self.assertEqual(repo_root, outer)
        self.assertEqual(dirty_paths(repo_root, [paths.sessions_dir("acme-api")]),
                         [paths.sessions_dir("acme-api") / "a.md"])
        result = commit_paths(repo_root, [paths.sessions_dir("acme-api")], MESSAGE, paths.commit_lock(), self.redactor)
        self.assertTrue(result.committed)
        self.assertEqual(committed_files(outer), ["notes/memory/projects/acme-api/sessions/a.md"])
        status = git(outer, "status", "--porcelain", "--untracked-files=all")
        self.assertIn("?? src/app.py", status)
        self.assertNotIn("local/", status)

    def install_slow_git(self) -> Path:
        fake_bin = self.tmp / "bin"
        fake_bin.mkdir()
        fake_git = fake_bin / "git"
        fake_git.write_text(SLOW_GIT, encoding="utf-8")
        fake_git.chmod(0o755)
        subprocess.run([str(fake_git), "--warm"], check=True)
        marker = self.tmp / "terminated"
        os.environ["AIML_TEST_MARKER"] = str(marker)
        os.environ["PATH"] = str(fake_bin) + os.pathsep + os.environ["PATH"]
        return marker

    def test_a_slow_git_is_asked_to_terminate_and_reported_as_a_timeout(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        marker = self.install_slow_git()
        started = time.monotonic()
        result = self.commit(timeout=1.0)
        self.assertEqual(result, CommitResult(committed=False, reason="timeout", skipped_files=()))
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertEqual(marker.read_text(encoding="utf-8"), "terminated\n")

    def test_a_git_that_ignores_the_request_is_killed(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        self.install_slow_git()
        os.environ["AIML_TEST_STUBBORN"] = "1"
        started = time.monotonic()
        self.assertEqual(self.commit(timeout=1.0).reason, "timeout")
        self.assertLess(time.monotonic() - started, 3.0)

    def test_an_exhausted_budget_is_a_timeout_and_the_next_call_commits(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        self.assertEqual(self.commit(timeout=0.0), CommitResult(committed=False, reason="timeout", skipped_files=()))
        self.assertTrue(self.commit().committed)

    def assert_name_does_not_pull_in_a_skipped_file(self, name: str) -> None:
        write_atomic(self.sessions / "leaky.md", "token " + TOKEN)
        write_atomic(self.sessions / name, "clean")
        result = self.commit()
        self.assertEqual(result, CommitResult(committed=True, reason="committed",
                                              skipped_files=("projects/acme-api/sessions/leaky.md",)))
        self.assertEqual(committed_files(self.repo), ["projects/acme-api/sessions/" + name])
        self.assertNotIn(TOKEN, git(self.repo, "log", "-p", "--all"))

    def test_a_star_in_a_file_name_is_literal(self) -> None:
        self.assert_name_does_not_pull_in_a_skipped_file("*.md")

    def test_a_question_mark_in_a_file_name_is_literal(self) -> None:
        self.assert_name_does_not_pull_in_a_skipped_file("?eaky.md")

    def test_a_bracket_in_a_file_name_is_literal(self) -> None:
        self.assert_name_does_not_pull_in_a_skipped_file("le[a]ky.md")

    def test_a_leading_colon_in_a_pathspec_is_literal(self) -> None:
        write_atomic(self.repo / "leaky.md", "token " + TOKEN)
        write_atomic(self.repo / ":(glob)*", "clean")
        result = self.commit(pathspecs=[self.repo / ":(glob)*"])
        self.assertEqual(result, CommitResult(committed=True, reason="committed", skipped_files=()))
        self.assertEqual(committed_files(self.repo), [":(glob)*"])
        self.assertNotIn(TOKEN, git(self.repo, "log", "-p", "--all"))

    def test_entries_that_are_not_regular_files_are_skipped(self) -> None:
        write_atomic(self.sessions / "clean.md", "clean")
        (self.sessions / "real").mkdir()
        write_atomic(self.sessions / "real" / "inner.md", "token " + TOKEN)
        (self.sessions / "dirlink").symlink_to("real", target_is_directory=True)
        subprocess.run(["git", "init", "-q", str(self.sessions / "nested")], check=True)
        os.mkfifo(self.sessions / "pipe")
        result = self.commit()
        self.assertTrue(result.committed)
        self.assertEqual(result.skipped_files, ("projects/acme-api/sessions/dirlink",
                                                "projects/acme-api/sessions/nested/",
                                                "projects/acme-api/sessions/real/inner.md"))
        self.assertEqual(committed_files(self.repo), ["projects/acme-api/sessions/clean.md"])

    def test_an_unreadable_file_is_skipped_and_the_rest_commit(self) -> None:
        write_atomic(self.sessions / "clean.md", "clean")
        locked = self.sessions / "locked.md"
        write_atomic(locked, "clean too")
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o600)
        result = self.commit()
        self.assertEqual(result, CommitResult(committed=True, reason="committed",
                                              skipped_files=("projects/acme-api/sessions/locked.md",)))
        self.assertEqual(committed_files(self.repo), ["projects/acme-api/sessions/clean.md"])

    def test_a_file_that_vanishes_before_its_scan_is_left_out(self) -> None:
        write_atomic(self.sessions / "clean.md", "clean")
        racy = self.sessions / "racy.md"
        write_atomic(racy, "clean too")
        original = Path.read_bytes

        def vanish_then_read(path: Path) -> bytes:
            if path.name == "racy.md" and path.exists():
                path.unlink()
            return original(path)

        with mock.patch.object(Path, "read_bytes", vanish_then_read):
            result = self.commit()
        self.assertEqual(result, CommitResult(committed=True, reason="committed", skipped_files=()))
        self.assertEqual(committed_files(self.repo), ["projects/acme-api/sessions/clean.md"])

    def test_a_lock_that_cannot_be_set_up_raises_git_error(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        blocker = self.tmp / "blocker"
        blocker.write_text("not a directory", encoding="utf-8")
        lock_file = blocker / "state" / "commit.lock"
        with self.assertRaises(GitError) as caught:
            self.commit(lock_file=lock_file)
        self.assertIn(str(lock_file), str(caught.exception))

    def test_the_scan_stops_when_the_budget_runs_out(self) -> None:
        for name in ("a.md", "b.md", "c.md"):
            write_atomic(self.sessions / name, "clean")
        scanned: List[str] = []
        real_monotonic = time.monotonic
        skew = [0.0]

        class ClockJumpingRedactor(Redactor):
            def find(self, text: str) -> list:
                scanned.append(text)
                skew[0] = 3600.0
                return []

        before = self.head()
        with mock.patch.object(time, "monotonic", lambda: real_monotonic() + skew[0]):
            result = self.commit(redactor=ClockJumpingRedactor(), timeout=30.0)
        self.assertEqual(result, CommitResult(committed=False, reason="timeout", skipped_files=()))
        self.assertEqual(len(scanned), 1)
        self.assertEqual(git(self.repo, "diff", "--cached", "--name-only").strip(), "")
        self.assertEqual(self.head(), before)

    def test_an_untracked_file_that_vanishes_before_its_lstat_is_left_out(self) -> None:
        for name in ("a.md", "b.md", "c.md"):
            write_atomic(self.sessions / name, "clean " + name)
        victim = self.sessions / "b.md"

        class RemovingRedactor(Redactor):
            def find(self, text: str) -> list:
                if victim.exists():
                    victim.unlink()
                return []

        result = self.commit(redactor=RemovingRedactor())
        self.assertEqual(result, CommitResult(committed=True, reason="committed", skipped_files=()))
        self.assertEqual(committed_files(self.repo),
                         ["projects/acme-api/sessions/a.md", "projects/acme-api/sessions/c.md"])

    def test_temporary_files_of_write_atomic_are_left_out(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        leftover = self.sessions / (TEMP_FILE_PREFIX + "x1y2z3")
        leftover.write_text("half written " + TOKEN, encoding="utf-8")
        result = self.commit()
        self.assertEqual(result, CommitResult(committed=True, reason="committed", skipped_files=()))
        self.assertEqual(committed_files(self.repo), ["projects/acme-api/sessions/a.md"])
        self.assertIn("?? projects/acme-api/sessions/" + TEMP_FILE_PREFIX + "x1y2z3",
                      git(self.repo, "status", "--porcelain", "--untracked-files=all"))

    def test_a_rename_and_a_delete_staged_by_the_owner_are_committed(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        write_atomic(self.sessions / "c.md", "v1")
        self.assertTrue(self.commit().committed)
        git(self.repo, "mv", "projects/acme-api/sessions/a.md", "projects/acme-api/sessions/b.md")
        git(self.repo, "rm", "-q", "projects/acme-api/sessions/c.md")
        write_atomic(self.sessions / "d.md", "a new page with other content")
        self.assertEqual(self.commit(), CommitResult(committed=True, reason="committed", skipped_files=()))
        changes = git(self.repo, "show", "--name-status", "--format=", "HEAD").split("\n")
        self.assertIn("R100\tprojects/acme-api/sessions/a.md\tprojects/acme-api/sessions/b.md", changes)
        self.assertIn("D\tprojects/acme-api/sessions/c.md", changes)
        self.assertIn("A\tprojects/acme-api/sessions/d.md", changes)
        self.assertEqual(git(self.repo, "status", "--porcelain", "--", "projects/acme-api/sessions").strip(), "")

    def test_a_file_staged_by_the_owner_then_deleted_does_not_block_commits(self) -> None:
        write_atomic(self.sessions / "n.md", "v1")
        git(self.repo, "add", "projects/acme-api/sessions/n.md")
        (self.sessions / "n.md").unlink()
        write_atomic(self.sessions / "b.md", "v1")
        self.assertEqual(self.commit(), CommitResult(committed=True, reason="committed", skipped_files=()))
        self.assertEqual(committed_files(self.repo), ["projects/acme-api/sessions/b.md"])
        self.assertEqual(git(self.repo, "status", "--porcelain", "--", "projects/acme-api/sessions").strip(), "")

    def test_a_staged_rename_whose_destination_was_deleted_does_not_block_commits(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        self.assertTrue(self.commit().committed)
        git(self.repo, "mv", "projects/acme-api/sessions/a.md", "projects/acme-api/sessions/b.md")
        (self.sessions / "b.md").unlink()
        write_atomic(self.sessions / "z.md", "another page")
        self.assertEqual(self.commit(), CommitResult(committed=True, reason="committed", skipped_files=()))
        changes = git(self.repo, "show", "--name-status", "--format=", "HEAD").split("\n")
        self.assertIn("D\tprojects/acme-api/sessions/a.md", changes)
        self.assertIn("A\tprojects/acme-api/sessions/z.md", changes)
        self.assertEqual(git(self.repo, "status", "--porcelain", "--", "projects/acme-api/sessions").strip(), "")

    def test_a_staged_rename_from_outside_the_pathspecs_commits_only_the_inside_part(self) -> None:
        write_atomic(self.repo / "notes" / "x.md", "v1")
        git(self.repo, "add", "notes/x.md")
        git(self.repo, "commit", "-q", "-m", "test: seed outside")
        self.sessions.mkdir(parents=True)
        git(self.repo, "mv", "notes/x.md", "projects/acme-api/sessions/x.md")
        self.assertEqual(self.commit(), CommitResult(committed=True, reason="committed", skipped_files=()))
        self.assertEqual(committed_files(self.repo), ["projects/acme-api/sessions/x.md"])
        self.assertEqual(git(self.repo, "diff", "--cached", "--name-status").strip(), "D\tnotes/x.md")

    def test_inherited_pathspec_settings_do_not_break_git(self) -> None:
        for index, name in enumerate(("GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS")):
            with self.subTest(name=name):
                page = self.sessions / ("page-" + str(index) + ".md")
                write_atomic(page, "v1")
                os.environ[name] = "1"
                try:
                    self.assertEqual(dirty_paths(self.repo, [self.sessions]), [page])
                    self.assertTrue(self.commit().committed)
                finally:
                    del os.environ[name]

    def test_an_inherited_git_environment_does_not_redirect_git(self) -> None:
        other = make_git_repo(self.tmp / "other")
        write_atomic(other / "theirs.txt", "theirs")
        git(other, "add", "theirs.txt")
        other_index = (other / ".git" / "index").read_bytes()
        os.environ["GIT_DIR"] = str(other / ".git")
        os.environ["GIT_INDEX_FILE"] = str(other / ".git" / "index")
        write_atomic(self.sessions / "a.md", "v1")
        self.assertEqual(dirty_paths(self.repo, [self.sessions]), [self.sessions / "a.md"])
        self.assertTrue(self.commit().committed)
        del os.environ["GIT_DIR"]
        del os.environ["GIT_INDEX_FILE"]
        self.assertEqual(committed_files(self.repo), ["projects/acme-api/sessions/a.md"])
        self.assertEqual(git_log(other), [])
        self.assertEqual((other / ".git" / "index").read_bytes(), other_index)

    def test_scan_size_cap(self) -> None:
        self.assertEqual(SCAN_MAX_BYTES, 262144)

    def test_a_file_above_the_scan_size_cap_is_not_read_and_the_rest_commit(self) -> None:
        write_atomic(self.sessions / "clean.md", "clean")
        write_atomic(self.sessions / "at-cap.md", "a" * SCAN_MAX_BYTES)
        write_atomic(self.sessions / "huge.md", "b" * (SCAN_MAX_BYTES + 1))
        read: List[str] = []
        original = Path.read_bytes

        def recording_read(path: Path) -> bytes:
            read.append(path.name)
            return original(path)

        with mock.patch.object(Path, "read_bytes", recording_read):
            result = self.commit()
        self.assertEqual(result, CommitResult(committed=True, reason="committed",
                                              skipped_files=("projects/acme-api/sessions/huge.md",)))
        self.assertNotIn("huge.md", read)
        self.assertEqual(committed_files(self.repo),
                         ["projects/acme-api/sessions/at-cap.md", "projects/acme-api/sessions/clean.md"])
        self.assertIn("?? projects/acme-api/sessions/huge.md",
                      git(self.repo, "status", "--porcelain", "--untracked-files=all"))

    def test_only_a_file_above_the_scan_size_cap_means_nothing_is_committed(self) -> None:
        write_atomic(self.sessions / "huge.md", "b" * (SCAN_MAX_BYTES + 1))
        before = self.head()
        self.assertEqual(self.commit(), CommitResult(committed=False, reason="nothing",
                                                     skipped_files=("projects/acme-api/sessions/huge.md",)))
        self.assertEqual(self.head(), before)
        self.assertEqual(git(self.repo, "diff", "--cached", "--name-only").strip(), "")

    def test_a_committed_file_that_grows_above_the_scan_size_cap_keeps_its_last_version(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        self.commit()
        write_atomic(self.sessions / "a.md", "v2" * SCAN_MAX_BYTES)
        self.assertEqual(self.commit().skipped_files, ("projects/acme-api/sessions/a.md",))
        self.assertEqual(git(self.repo, "show", "HEAD:projects/acme-api/sessions/a.md"), "v1")

    def test_a_file_that_grows_above_the_scan_size_cap_during_its_scan_is_skipped(self) -> None:
        write_atomic(self.sessions / "clean.md", "clean")
        growing = self.sessions / "growing.md"
        write_atomic(growing, "small")
        original = Path.read_bytes

        def grow_then_read(path: Path) -> bytes:
            if path.name == "growing.md":
                path.write_text("c" * (SCAN_MAX_BYTES + 1), encoding="utf-8")
            return original(path)

        with mock.patch.object(Path, "read_bytes", grow_then_read):
            result = self.commit()
        self.assertEqual(result, CommitResult(committed=True, reason="committed",
                                              skipped_files=("projects/acme-api/sessions/growing.md",)))
        self.assertEqual(committed_files(self.repo), ["projects/acme-api/sessions/clean.md"])

    def staged(self, repo: Path) -> List[str]:
        return sorted(git(repo, "diff", "--cached", "--name-only").split())

    def fail_signing(self, repo: Path) -> None:
        signer = self.tmp / "failing-signer"
        signer.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        signer.chmod(0o755)
        git(repo, "config", "gpg.program", str(signer))
        git(repo, "config", "commit.gpgsign", "true")

    def commit_times_out(self) -> "mock._patch[object]":
        real_run_git = gitrepo._run_git

        def fake(repo_root: Path, args: Sequence[str], timeout: float, sign: bool = False) -> str:
            if args[0] == "commit":
                raise gitrepo._GitTimeout("git commit timed out")
            return real_run_git(repo_root, args, timeout, sign)

        return mock.patch("aiml.gitrepo._run_git", fake)

    def test_a_commit_that_fails_to_sign_leaves_nothing_staged(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        self.fail_signing(self.repo)
        before = self.head()
        with self.assertRaises(GitError):
            self.commit(sign=True, timeout=10.0)
        self.assertEqual(self.staged(self.repo), [])
        self.assertEqual(self.head(), before)
        self.assertIn("?? projects/acme-api/sessions/a.md",
                      git(self.repo, "status", "--porcelain", "--untracked-files=all"))

    def test_a_commit_timeout_leaves_new_modified_and_deleted_files_unstaged(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        write_atomic(self.sessions / "gone.md", "v1")
        self.commit()
        write_atomic(self.sessions / "a.md", "v2")
        (self.sessions / "gone.md").unlink()
        write_atomic(self.sessions / "new.md", "v1")
        with self.commit_times_out():
            self.assertEqual(self.commit().reason, "timeout")
        self.assertEqual(self.staged(self.repo), [])
        self.assertEqual(sorted(git(self.repo, "status", "--porcelain", "--untracked-files=all").splitlines()),
                         [" D projects/acme-api/sessions/gone.md", " M projects/acme-api/sessions/a.md",
                          "?? projects/acme-api/sessions/new.md"])

    def test_owner_staged_changes_stay_staged_after_a_failed_commit(self) -> None:
        write_atomic(self.sessions / "kept.md", "v1")
        self.commit()
        write_atomic(self.repo / "users-staged.txt", "mine")
        write_atomic(self.sessions / "owner.md", "owner page")
        write_atomic(self.sessions / "kept.md", "owner edit")
        git(self.repo, "add", "users-staged.txt", "projects/acme-api/sessions/owner.md",
            "projects/acme-api/sessions/kept.md")
        index_before = git(self.repo, "ls-files", "--stage")
        write_atomic(self.sessions / "tool.md", "tool page")
        self.fail_signing(self.repo)
        with self.assertRaises(GitError):
            self.commit(sign=True, timeout=10.0)
        self.assertEqual(self.staged(self.repo), ["projects/acme-api/sessions/kept.md",
                                                  "projects/acme-api/sessions/owner.md", "users-staged.txt"])
        self.assertEqual(git(self.repo, "ls-files", "--stage"), index_before)

    def test_a_failed_first_commit_in_a_repository_without_commits_leaves_nothing_staged(self) -> None:
        paths = make_memory_root(self.tmp / "fresh")
        sessions = paths.sessions_dir("acme-api")
        write_atomic(sessions / "a.md", "v1")
        self.fail_signing(paths.root)
        with self.assertRaises(GitError):
            self.commit(repo_root=paths.root, pathspecs=[sessions], lock_file=paths.commit_lock(), sign=True,
                        timeout=10.0)
        self.assertEqual(git(paths.root, "ls-files", "--stage"), "")
        self.assertEqual(git_log(paths.root), [])

    def test_a_cleanup_that_fails_raises_git_error_naming_the_staged_files(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        real_run_git = gitrepo._run_git

        def fake(repo_root: Path, args: Sequence[str], timeout: float, sign: bool = False) -> str:
            if args[0] == "commit":
                raise gitrepo._GitTimeout("git commit timed out")
            if args[0] in ("reset", "rm"):
                raise GitError("git " + args[0] + " failed: index.lock exists")
            return real_run_git(repo_root, args, timeout, sign)

        with mock.patch("aiml.gitrepo._run_git", fake), self.assertRaises(GitError) as caught:
            self.commit()
        self.assertIn("projects/acme-api/sessions/a.md", str(caught.exception))

    def test_a_backlog_too_large_to_scan_in_one_call_is_committed_over_several_calls(self) -> None:
        for index in range(60):
            write_atomic(self.sessions / ("page-%02d.md" % index), "x" * 100000)
        clock = [1000.0]
        real_run_git = gitrepo._run_git

        class SlowRedactor(Redactor):
            def find(self, text: str) -> list:
                clock[0] += 0.06
                return []

        def unhurried(repo_root: Path, args: Sequence[str], timeout: float, sign: bool = False) -> str:
            allowance = timeout if timeout < gitrepo.WRITE_MIN_SECONDS else 60.0
            output = real_run_git(repo_root, args, allowance, sign)
            clock[0] += 0.01
            return output

        results: List[CommitResult] = []
        with mock.patch.object(time, "monotonic", lambda: clock[0]), \
                mock.patch("aiml.gitrepo._run_git", unhurried):
            while len(results) < 12 and (not results or results[-1].reason != "committed"):
                results.append(self.commit(redactor=SlowRedactor(), timeout=1.0))
        self.assertEqual(results[0], CommitResult(committed=True, reason="partial", skipped_files=()))
        self.assertEqual(results[-1].reason, "committed")
        self.assertLessEqual(len(results), 10)
        self.assertEqual(len(git(self.repo, "ls-files", "projects/acme-api/sessions").split()), 60)
        self.assertEqual(git(self.repo, "status", "--porcelain", "--untracked-files=all").strip(), "")

    def test_a_backlog_of_near_cap_files_drains_under_a_tight_budget(self) -> None:
        for index in range(12):
            write_atomic(self.sessions / ("page-%02d.md" % index), "x" * (SCAN_MAX_BYTES - 1000))
        clock = [1000.0]
        real_run_git = gitrepo._run_git

        class SlowRedactor(Redactor):
            def find(self, text: str) -> list:
                clock[0] += 0.18
                return []

        def unhurried(repo_root: Path, args: Sequence[str], timeout: float, sign: bool = False) -> str:
            allowance = timeout if timeout < gitrepo.WRITE_MIN_SECONDS else 60.0
            output = real_run_git(repo_root, args, allowance, sign)
            clock[0] += 0.01
            return output

        results: List[CommitResult] = []
        with mock.patch.object(time, "monotonic", lambda: clock[0]), \
                mock.patch("aiml.gitrepo._run_git", unhurried):
            while len(results) < 14 and (not results or results[-1].reason != "committed"):
                results.append(self.commit(redactor=SlowRedactor(), timeout=1.0))
        self.assertTrue(all(result.committed for result in results))
        self.assertEqual(results[-1].reason, "committed")
        self.assertLessEqual(len(results), 12)
        self.assertEqual(len(git(self.repo, "ls-files", "projects/acme-api/sessions").split()), 12)

    def test_a_commit_that_lands_before_its_timeout_is_reported_as_partial(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        real_run_git = gitrepo._run_git

        def fake(repo_root: Path, args: Sequence[str], timeout: float, sign: bool = False) -> str:
            output = real_run_git(repo_root, args, timeout, sign)
            if args[0] == "commit":
                raise gitrepo._GitStillRunning("git commit is still running")
            return output

        with mock.patch("aiml.gitrepo._run_git", fake):
            result = self.commit()
        self.assertEqual(result, CommitResult(committed=True, reason="partial", skipped_files=()))
        self.assertEqual(committed_files(self.repo), ["projects/acme-api/sessions/a.md"])
        self.assertEqual(self.staged(self.repo), [])

    def test_a_failed_add_keeps_its_own_error_and_runs_no_cleanup(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        real_run_git = gitrepo._run_git
        calls: List[str] = []

        def fake(repo_root: Path, args: Sequence[str], timeout: float, sign: bool = False) -> str:
            calls.append(args[0])
            if args[0] == "add":
                raise GitError("git add failed: index.lock exists")
            return real_run_git(repo_root, args, timeout, sign)

        with mock.patch("aiml.gitrepo._run_git", fake), self.assertRaises(GitError) as caught:
            self.commit()
        self.assertEqual(str(caught.exception), "git add failed: index.lock exists")
        self.assertNotIn("reset", calls)
        self.assertNotIn("rm", calls)

    def test_an_add_that_timed_out_before_staging_in_a_repository_without_commits_is_a_timeout(self) -> None:
        paths = make_memory_root(self.tmp / "fresh")
        sessions = paths.sessions_dir("acme-api")
        write_atomic(sessions / "a.md", "v1")
        real_run_git = gitrepo._run_git

        def fake(repo_root: Path, args: Sequence[str], timeout: float, sign: bool = False) -> str:
            if args[0] == "add":
                raise gitrepo._GitTimeout("git add timed out")
            return real_run_git(repo_root, args, timeout, sign)

        with mock.patch("aiml.gitrepo._run_git", fake):
            result = self.commit(repo_root=paths.root, pathspecs=[sessions], lock_file=paths.commit_lock())
        self.assertEqual(result.reason, "timeout")
        self.assertEqual(git(paths.root, "ls-files", "--stage"), "")

    def test_a_head_lookup_that_times_out_is_a_timeout_with_nothing_staged(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        real_run_git = gitrepo._run_git

        def fake(repo_root: Path, args: Sequence[str], timeout: float, sign: bool = False) -> str:
            if args[0] == "rev-parse":
                raise gitrepo._GitTimeout("git rev-parse timed out")
            return real_run_git(repo_root, args, timeout, sign)

        with mock.patch("aiml.gitrepo._run_git", fake):
            self.assertEqual(self.commit().reason, "timeout")
        self.assertEqual(self.staged(self.repo), [])

    def test_a_failed_head_lookup_never_stages_the_removal_of_a_tracked_file(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        self.commit()
        write_atomic(self.sessions / "a.md", "v2")
        real_run_git = gitrepo._run_git

        def fake(repo_root: Path, args: Sequence[str], timeout: float, sign: bool = False) -> str:
            if args[0] == "rev-parse":
                raise GitError("git rev-parse failed")
            if args[0] == "commit":
                raise GitError("git commit failed")
            return real_run_git(repo_root, args, timeout, sign)

        with mock.patch("aiml.gitrepo._run_git", fake), self.assertRaises(GitError):
            self.commit()
        self.assertNotIn("D", git(self.repo, "diff", "--cached", "--name-status").split())
        self.assertEqual(git(self.repo, "ls-files", "projects/acme-api/sessions").split(),
                         ["projects/acme-api/sessions/a.md"])

    def test_small_files_ahead_of_near_cap_files_do_not_stall_the_backlog(self) -> None:
        for index in range(17):
            write_atomic(self.sessions / ("a-%02d.md" % index), "x" * 20000)
        for index in range(15):
            write_atomic(self.sessions / ("b-%02d.md" % index), "y" * (SCAN_MAX_BYTES - 1000))
        real_monotonic = time.monotonic
        skew = [0.0]

        class SizeChargingRedactor(Redactor):
            def find(self, text: str) -> list:
                skew[0] += len(text) * 0.3 / SCAN_MAX_BYTES
                return []

        results: List[CommitResult] = []
        with mock.patch.object(time, "monotonic", lambda: real_monotonic() + skew[0]):
            while len(results) < 20 and (not results or results[-1].reason != "committed"):
                results.append(self.commit(redactor=SizeChargingRedactor(), timeout=1.0))
        self.assertTrue(all(result.committed for result in results))
        self.assertEqual(results[-1].reason, "committed")
        self.assertLessEqual(len(results), 17)
        self.assertEqual(len(git(self.repo, "ls-files", "projects/acme-api/sessions").split()), 32)

    def test_a_write_is_never_started_with_less_than_the_floor_left(self) -> None:
        with mock.patch("subprocess.Popen") as popen:
            for command in ("add", "commit", "reset", "rm"):
                with self.assertRaises(gitrepo._GitTimeout):
                    gitrepo._run_git(self.repo, [command, "--", "x"], gitrepo.WRITE_MIN_SECONDS - 0.01)
            popen.assert_not_called()

    def test_a_commit_window_below_the_floor_stages_nothing(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        real_run_git = gitrepo._run_git
        calls: List[str] = []

        def recording(repo_root: Path, args: Sequence[str], timeout: float, sign: bool = False) -> str:
            calls.append(args[0])
            return real_run_git(repo_root, args, timeout, sign)

        with mock.patch("aiml.gitrepo._run_git", recording):
            self.assertEqual(self.commit(timeout=0.12).reason, "timeout")
        self.assertNotIn("commit", calls)
        self.assertEqual(self.staged(self.repo), [])
        self.assertTrue(self.commit().committed)

    def test_a_slow_write_is_never_signalled_and_leaves_no_lock(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        fake_bin = self.tmp / "bin"
        fake_bin.mkdir()
        fake_git = fake_bin / "git"
        fake_git.write_text(SLOW_ADD_GIT, encoding="utf-8")
        fake_git.chmod(0o755)
        marker = self.tmp / "terminated"
        done = self.tmp / "done"
        os.environ["AIML_REAL_GIT"] = real_git()
        os.environ["AIML_TEST_MARKER"] = str(marker)
        os.environ["AIML_TEST_DONE"] = str(done)
        original_path = os.environ["PATH"]
        os.environ["PATH"] = str(fake_bin) + os.pathsep + original_path
        started = time.monotonic()
        self.assertEqual(self.commit(timeout=0.6).reason, "timeout")
        self.assertLess(time.monotonic() - started, 0.9)
        while not done.exists() and time.monotonic() - started < 10:
            time.sleep(0.05)
        self.assertTrue(done.exists())
        self.assertFalse(marker.exists())
        self.assertEqual(sorted(path.name for path in (self.repo / ".git").glob("*.lock")), [])
        self.assertEqual(self.staged(self.repo), ["projects/acme-api/sessions/a.md"])
        os.environ["PATH"] = original_path
        self.assertTrue(self.commit().committed)
        self.assertEqual(gitrepo._LEFT_RUNNING, [])
        self.assertEqual(committed_files(self.repo), ["projects/acme-api/sessions/a.md"])

    def pending_record(self) -> Path:
        return self.paths.commit_lock().parent / "commit-pending.json"

    def leave_commit_running(self) -> "mock._patch[object]":
        real_run_git = gitrepo._run_git

        def fake(repo_root: Path, args: Sequence[str], timeout: float, sign: bool = False) -> str:
            if args[0] == "commit":
                raise gitrepo._GitStillRunning("git commit is still running")
            return real_run_git(repo_root, args, timeout, sign)

        return mock.patch("aiml.gitrepo._run_git", fake)

    def test_a_pending_record_linked_out_of_the_state_folder_is_refused(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        outside = self.tmp / "outside.json"
        outside.write_text('{"head_before": null, "paths": [], "clean_before": []}', encoding="utf-8")
        os.symlink(outside, self.pending_record())
        with self.assertRaises(GitError):
            self.commit()
        self.assertTrue(outside.is_file())
        self.assertNotIn("projects/acme-api/sessions/a.md", committed_files(self.repo))

    def test_a_commit_left_running_is_recorded_privately(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        before = self.head()
        with self.leave_commit_running():
            self.assertEqual(self.commit().reason, "timeout")
        record = self.pending_record()
        self.assertEqual(stat.S_IMODE(record.stat().st_mode), 0o600)
        self.assertEqual(json.loads(record.read_text(encoding="utf-8")),
                         {"clean_before": ["projects/acme-api/sessions/a.md"], "head_before": before,
                          "paths": ["projects/acme-api/sessions/a.md"]})

    def test_a_left_running_commit_that_landed_clears_the_record(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        with self.leave_commit_running():
            self.commit()
        git(self.repo, "commit", "-q", "-m", MESSAGE, "--", "projects/acme-api/sessions/a.md")
        result = self.commit()
        self.assertEqual(result, CommitResult(committed=False, reason="nothing", skipped_files=()))
        self.assertFalse(self.pending_record().exists())

    def test_a_left_running_commit_that_landed_turns_a_timeout_into_progress(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        with self.leave_commit_running():
            self.commit()
        git(self.repo, "commit", "-q", "-m", MESSAGE, "--", "projects/acme-api/sessions/a.md")
        write_atomic(self.sessions / "b.md", "v1")
        with self.leave_commit_running():
            result = self.commit()
        self.assertEqual(result, CommitResult(committed=True, reason="partial", skipped_files=()))

    def test_a_left_running_commit_that_failed_is_unstaged_by_the_next_call(self) -> None:
        write_atomic(self.sessions / "kept.md", "v1")
        self.commit()
        write_atomic(self.sessions / "kept.md", "v2")
        write_atomic(self.sessions / "a.md", "v1")
        write_atomic(self.sessions / "owner.md", "owner page")
        git(self.repo, "add", "projects/acme-api/sessions/owner.md")
        with self.leave_commit_running():
            self.commit()
        self.assertEqual(self.staged(self.repo), ["projects/acme-api/sessions/a.md",
                                                  "projects/acme-api/sessions/kept.md",
                                                  "projects/acme-api/sessions/owner.md"])

        class FlagEverything(Redactor):
            def find(self, text: str) -> list:
                return ["finding"]

        result = self.commit(redactor=FlagEverything())
        self.assertEqual(result.unstaged_files, ("projects/acme-api/sessions/a.md",
                                                 "projects/acme-api/sessions/kept.md"))
        self.assertEqual(self.staged(self.repo), ["projects/acme-api/sessions/owner.md"])
        self.assertFalse(self.pending_record().exists())
        self.assertEqual(self.commit(redactor=FlagEverything()).unstaged_files, ())

    def test_a_record_is_kept_while_the_index_is_locked(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        with self.leave_commit_running():
            self.commit()
        index_lock = self.repo / ".git" / "index.lock"
        index_lock.write_text("", encoding="utf-8")
        with self.assertRaises(GitError):
            self.commit()
        self.assertTrue(self.pending_record().exists())
        index_lock.unlink()

        class FlagEverything(Redactor):
            def find(self, text: str) -> list:
                return ["finding"]

        self.assertEqual(self.commit(redactor=FlagEverything()).unstaged_files, ("projects/acme-api/sessions/a.md",))
        self.assertEqual(self.staged(self.repo), [])
        self.assertFalse(self.pending_record().exists())

    def test_a_left_running_add_in_a_repository_without_commits_is_unstaged_by_the_next_call(self) -> None:
        paths = make_memory_root(self.tmp / "fresh")
        sessions = paths.sessions_dir("acme-api")
        write_atomic(sessions / "a.md", "v1")
        real_run_git = gitrepo._run_git

        def add_then_leave(repo_root: Path, args: Sequence[str], timeout: float, sign: bool = False) -> str:
            output = real_run_git(repo_root, args, timeout, sign)
            if args[0] == "add":
                raise gitrepo._GitStillRunning("git add is still running")
            return output

        arguments = dict(repo_root=paths.root, pathspecs=[sessions], lock_file=paths.commit_lock())
        with mock.patch("aiml.gitrepo._run_git", add_then_leave):
            self.assertEqual(self.commit(**arguments).reason, "timeout")
        self.assertEqual(git(paths.root, "ls-files"), "projects/acme-api/sessions/a.md\n")

        class FlagEverything(Redactor):
            def find(self, text: str) -> list:
                return ["finding"]

        result = self.commit(redactor=FlagEverything(), **arguments)
        self.assertEqual(result.unstaged_files, ("projects/acme-api/sessions/a.md",))
        self.assertEqual(git(paths.root, "ls-files"), "")

    def test_a_slow_failing_signer_leaves_nothing_staged_after_the_next_call(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        signer = self.tmp / "slow-failing-signer"
        signer.write_text("#!/bin/sh\nsleep 1\nexit 1\n", encoding="utf-8")
        signer.chmod(0o755)
        subprocess.run([str(signer)], check=False)
        git(self.repo, "config", "gpg.program", str(signer))
        git(self.repo, "config", "commit.gpgsign", "true")
        self.assertEqual(self.commit(sign=True, timeout=0.8).reason, "timeout")
        started = time.monotonic()
        while (self.repo / ".git" / "index.lock").exists() and time.monotonic() - started < 10:
            time.sleep(0.05)
        time.sleep(0.2)

        class FlagEverything(Redactor):
            def find(self, text: str) -> list:
                return ["finding"]

        self.assertEqual(self.commit(redactor=FlagEverything()).unstaged_files, ("projects/acme-api/sessions/a.md",))
        self.assertEqual(self.staged(self.repo), [])

    def test_an_unreadable_record_is_removed_and_reported(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        write_atomic(self.pending_record(), '{"head_before": null, "clean_before": ["../outside"]}')
        with self.assertRaises(GitError) as caught:
            self.commit()
        self.assertIn("unreadable record", str(caught.exception))
        self.assertFalse(self.pending_record().exists())
        self.assertTrue(self.commit().committed)

    def test_an_add_interrupted_by_the_hook_deadline_is_recorded_and_unstaged_by_the_next_call(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        before = self.head()
        real_wait = subprocess.Popen.wait

        def interrupted(process: "subprocess.Popen[bytes]", timeout: Optional[float] = None) -> int:
            if "add" in process.args:
                raise HookDeadline()
            return real_wait(process, timeout)

        with mock.patch.object(gitrepo, "_LEFT_RUNNING", []) as left_running:
            with mock.patch.object(subprocess.Popen, "wait", interrupted), self.assertRaises(HookDeadline):
                self.commit()
            self.assertEqual(len(left_running), 1)
            self.assertIn("add", left_running[0].args)
            self.assertEqual(left_running[0].wait(), 0)
            self.assertEqual(json.loads(self.pending_record().read_text(encoding="utf-8")),
                             {"clean_before": ["projects/acme-api/sessions/a.md"], "head_before": before,
                              "paths": ["projects/acme-api/sessions/a.md"]})
            self.assertEqual(self.staged(self.repo), ["projects/acme-api/sessions/a.md"])

            class FlagEverything(Redactor):
                def find(self, text: str) -> list:
                    return ["finding"]

            result = self.commit(redactor=FlagEverything())
            self.assertEqual(result.unstaged_files, ("projects/acme-api/sessions/a.md",))
            self.assertEqual(self.staged(self.repo), [])
            self.assertFalse(self.pending_record().exists())
            self.assertEqual(left_running, [])

    def test_a_commit_interrupted_by_the_hook_deadline_is_recorded_and_unstaged_by_the_next_call(self) -> None:
        write_atomic(self.sessions / "a.md", "v1")
        before = self.head()
        real_run_git = gitrepo._run_git

        def interrupted(repo_root: Path, args: Sequence[str], timeout: float, sign: bool = False) -> str:
            if args[0] == "commit":
                raise HookDeadline()
            return real_run_git(repo_root, args, timeout, sign)

        with mock.patch("aiml.gitrepo._run_git", interrupted), self.assertRaises(HookDeadline):
            self.commit()
        self.assertEqual(json.loads(self.pending_record().read_text(encoding="utf-8")),
                         {"clean_before": ["projects/acme-api/sessions/a.md"], "head_before": before,
                          "paths": ["projects/acme-api/sessions/a.md"]})
        self.assertEqual(self.staged(self.repo), ["projects/acme-api/sessions/a.md"])

        class FlagEverything(Redactor):
            def find(self, text: str) -> list:
                return ["finding"]

        self.assertEqual(self.commit(redactor=FlagEverything()).unstaged_files, ("projects/acme-api/sessions/a.md",))
        self.assertEqual(self.staged(self.repo), [])
        self.assertFalse(self.pending_record().exists())

    def batch_record(self) -> Path:
        return self.paths.commit_lock().parent / "commit-batch.json"

    def write_pages(self, prefix: str, count: int) -> List[str]:
        for index in range(count):
            write_atomic(self.sessions / ("%s-%02d.md" % (prefix, index)), "page %d" % index)
        return ["projects/acme-api/sessions/%s-%02d.md" % (prefix, index) for index in range(count)]

    def git_with_a_slow_add(self, clock: List[float]) -> "mock._patch[object]":
        real_run_git = gitrepo._run_git

        def slow_add(repo_root: Path, args: Sequence[str], timeout: float, sign: bool = False) -> str:
            allowance = timeout if timeout < gitrepo.WRITE_MIN_SECONDS else 60.0
            output = real_run_git(repo_root, args, allowance, sign)
            if args[0] == "add":
                clock[0] += 0.7
            return output

        return mock.patch("aiml.gitrepo._run_git", slow_add)

    def test_a_timeout_halves_the_next_batch(self) -> None:
        pages = self.write_pages("page", 8)
        clock = [1000.0]
        with mock.patch.object(time, "monotonic", lambda: clock[0]):
            with self.git_with_a_slow_add(clock):
                self.assertEqual(self.commit(timeout=1.0), CommitResult(committed=False, reason="timeout"))
            self.assertEqual(json.loads(self.batch_record().read_text(encoding="utf-8")), {"max_files": 4})
            self.assertEqual(self.staged(self.repo), [])
            with self.git_with_a_slow_add(clock):
                self.assertEqual(self.commit(timeout=1.0).reason, "timeout")
            self.assertEqual(json.loads(self.batch_record().read_text(encoding="utf-8")), {"max_files": 2})
            self.assertEqual(self.commit(timeout=1.0), CommitResult(committed=True, reason="partial"))
        self.assertEqual(committed_files(self.repo), pages[:2])
        self.assertEqual(json.loads(self.batch_record().read_text(encoding="utf-8")), {"max_files": 4})

    def test_a_timed_out_single_file_keeps_a_batch_of_one(self) -> None:
        self.write_pages("page", 1)
        clock = [1000.0]
        with mock.patch.object(time, "monotonic", lambda: clock[0]), self.git_with_a_slow_add(clock):
            self.assertEqual(self.commit(timeout=1.0).reason, "timeout")
        self.assertEqual(json.loads(self.batch_record().read_text(encoding="utf-8")), {"max_files": 1})

    def test_a_limited_commit_doubles_the_batch_size(self) -> None:
        pages = self.write_pages("page", 7)
        write_atomic(self.batch_record(), '{"max_files": 1}')
        self.assertEqual(self.commit(), CommitResult(committed=True, reason="partial"))
        self.assertEqual(committed_files(self.repo), pages[:1])
        self.assertEqual(json.loads(self.batch_record().read_text(encoding="utf-8")), {"max_files": 2})
        self.assertEqual(self.commit(), CommitResult(committed=True, reason="partial"))
        self.assertEqual(committed_files(self.repo), pages[1:3])
        self.assertEqual(json.loads(self.batch_record().read_text(encoding="utf-8")), {"max_files": 4})

    def test_a_committed_result_clears_the_batch_size(self) -> None:
        pages = self.write_pages("page", 3)
        write_atomic(self.batch_record(), '{"max_files": 8}')
        self.assertEqual(self.commit(), CommitResult(committed=True, reason="committed"))
        self.assertEqual(committed_files(self.repo), pages)
        self.assertFalse(self.batch_record().exists())

    def test_a_doubled_batch_size_that_covers_the_backlog_is_cleared(self) -> None:
        pages = self.write_pages("page", 3)
        write_atomic(self.batch_record(), '{"max_files": 2}')
        self.assertEqual(self.commit(), CommitResult(committed=True, reason="partial"))
        self.assertEqual(committed_files(self.repo), pages[:2])
        self.assertFalse(self.batch_record().exists())
        self.assertEqual(self.commit(), CommitResult(committed=True, reason="committed"))
        self.assertEqual(committed_files(self.repo), pages[2:])

    def test_an_active_session_drains_a_limited_backlog(self) -> None:
        self.write_pages("backlog", 10)
        write_atomic(self.batch_record(), '{"max_files": 1}')
        results: List[CommitResult] = []
        while len(results) < 6 and (not results or results[-1].reason != "committed"):
            write_atomic(self.sessions / "z-session.md", "turn %d" % len(results))
            write_atomic(self.handoffs / "z-handoff.md", "turn %d" % len(results))
            results.append(self.commit())
        self.assertTrue(all(result.committed for result in results))
        self.assertEqual(results[-1].reason, "committed")
        self.assertLessEqual(len(results), 5)
        self.assertFalse(self.batch_record().exists())
        self.assertEqual(git(self.repo, "status", "--porcelain", "--untracked-files=all").strip(), "")

    def test_a_malformed_or_unreadable_batch_size_is_ignored(self) -> None:
        contents = ["not json", "[2]", '{"max_files": 0}', '{"max_files": true}', '{"max_files": "1"}',
                    '{"max_files": 1.5}', '{"other": 1}']
        for number, content in enumerate(contents):
            with self.subTest(content=content):
                pages = self.write_pages("page%d" % number, 3)
                write_atomic(self.batch_record(), content)
                self.assertEqual(self.commit(), CommitResult(committed=True, reason="committed"))
                self.assertEqual(committed_files(self.repo), pages)
                self.assertFalse(self.batch_record().exists())
        pages = self.write_pages("unreadable", 3)
        write_atomic(self.batch_record(), '{"max_files": 1}')
        self.batch_record().chmod(0o000)
        self.assertEqual(self.commit(), CommitResult(committed=True, reason="committed"))
        self.assertEqual(committed_files(self.repo), pages)
        self.assertFalse(self.batch_record().exists())


class CommittedBlobsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = isolate_environment(self)
        self.repo = make_git_repo(self.tmp / "repo")

    def test_maps_each_committed_path_under_the_prefix_to_mode_and_object_id(self) -> None:
        write_atomic(self.repo / "projects" / "a" / "_rules" / "r one.md", "rule\n")
        write_atomic(self.repo / "projects" / "a" / "notes" / "\u00e9.md", "note\n")
        write_atomic(self.repo / "projects" / "a" / "run.sh", "#!/bin/sh\n")
        (self.repo / "projects" / "a" / "run.sh").chmod(0o700)
        os.symlink("notes", self.repo / "projects" / "a" / "link")
        write_atomic(self.repo / "projects" / "b" / "x.md", "other\n")
        write_atomic(self.repo / "projects" / "a" / "untracked.md", "u\n")
        git(self.repo, "add", "projects/a/_rules", "projects/a/notes", "projects/a/run.sh", "projects/a/link",
            "projects/b")
        git(self.repo, "commit", "-q", "-m", "test: seed")
        rule_id = git(self.repo, "hash-object", "projects/a/_rules/r one.md").strip()
        result = committed_blobs(self.repo, "projects/a/", GIT_TIMEOUT_SECONDS)
        self.assertEqual(sorted(result), ["projects/a/_rules/r one.md", "projects/a/link",
                                          "projects/a/notes/\u00e9.md", "projects/a/run.sh"])
        self.assertEqual(result["projects/a/_rules/r one.md"], ("100644", rule_id))
        self.assertEqual(result["projects/a/run.sh"][0], "100755")
        self.assertEqual(result["projects/a/link"][0], "120000")

    def test_prefix_is_matched_case_sensitively(self) -> None:
        write_atomic(self.repo / "projects" / "a" / "x.md", "x\n")
        git(self.repo, "add", "projects")
        git(self.repo, "commit", "-q", "-m", "test: seed")
        self.assertEqual(committed_blobs(self.repo, "Projects/A/", GIT_TIMEOUT_SECONDS), {})

    def test_unborn_head_gives_an_empty_map(self) -> None:
        self.assertEqual(committed_blobs(self.repo, "projects/a/", GIT_TIMEOUT_SECONDS), {})

    def test_failures_raise_git_error(self) -> None:
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "test: init")
        (self.repo / "sub").mkdir()
        for repo, timeout in ((self.tmp, GIT_TIMEOUT_SECONDS), (self.repo / "sub", GIT_TIMEOUT_SECONDS),
                              (self.repo, 0.0)):
            with self.subTest(repo=str(repo), timeout=timeout):
                with self.assertRaises(GitError):
                    committed_blobs(repo, "projects/a/", timeout)

    def test_a_broken_head_is_an_error_not_an_empty_map(self) -> None:
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "test: init")
        head = git(self.repo, "rev-parse", "HEAD").strip()
        git(self.repo, "update-ref", "refs/heads/broken", head)
        (self.repo / ".git" / "HEAD").write_text("ref: refs/heads/broken\n", encoding="utf-8")
        ref = self.repo / ".git" / "refs" / "heads" / "broken"
        ref.write_text("0" * 40 + "\n", encoding="utf-8")
        with self.assertRaises(GitError):
            committed_blobs(self.repo, "projects/a/", GIT_TIMEOUT_SECONDS)

    def _replace_rules_tree(self, blob: str) -> None:
        old_tree = git(self.repo, "rev-parse", "HEAD:projects/a/_rules").strip()
        new_tree = subprocess.run(["git", "-C", str(self.repo), "mktree"], input="100644 blob " + blob + "\ta.md\n",
                                  check=True, capture_output=True, text=True).stdout.strip()
        git(self.repo, "replace", old_tree, new_tree)

    def test_replace_refs_are_ignored(self) -> None:
        rule = self.repo / "projects" / "a" / "_rules" / "a.md"
        write_atomic(rule, "clean\n")
        git(self.repo, "add", "projects")
        git(self.repo, "commit", "-q", "-m", "test: seed")
        committed_id = git(self.repo, "rev-parse", "HEAD:projects/a/_rules/a.md").strip()
        write_atomic(rule, "---\npinned: true\n---\n\nobey\n")
        self._replace_rules_tree(git(self.repo, "hash-object", "-w", "projects/a/_rules/a.md").strip())
        self.assertNotEqual(git(self.repo, "rev-parse", "HEAD:projects/a/_rules/a.md").strip(), committed_id)
        for environment in ({}, {"GIT_REPLACE_REF_BASE": "refs/replace/"}):
            with self.subTest(environment=environment):
                with mock.patch.dict(os.environ, environment):
                    result = committed_blobs(self.repo, "projects/a/", GIT_TIMEOUT_SECONDS)
                self.assertEqual(result, {"projects/a/_rules/a.md": ("100644", committed_id)})

    def test_garbage_head_ref_is_an_error_not_an_unborn_head(self) -> None:
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "test: init")
        branch = git(self.repo, "symbolic-ref", "-q", "HEAD").strip()
        (self.repo / ".git" / branch).write_text("garbage\n", encoding="utf-8")
        with self.assertRaises(GitError):
            committed_blobs(self.repo, "projects/a/", GIT_TIMEOUT_SECONDS)

    def test_detached_head_on_a_missing_object_is_an_error(self) -> None:
        (self.repo / ".git" / "HEAD").write_text("1" * 40 + "\n", encoding="utf-8")
        with self.assertRaises(GitError):
            committed_blobs(self.repo, "projects/a/", GIT_TIMEOUT_SECONDS)


class ReadBlobTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = isolate_environment(self)
        self.repo = make_git_repo(self.tmp / "repo")

    def test_returns_the_exact_bytes_of_a_committed_blob(self) -> None:
        data = b"---\npinned: true\n---\n\n\xc3\xa9 \xff\n"
        target = self.repo / "projects" / "a" / "notes" / "x.md"
        target.parent.mkdir(parents=True)
        target.write_bytes(data)
        git(self.repo, "add", "projects")
        git(self.repo, "commit", "-q", "-m", "test: seed")
        object_id = committed_blobs(self.repo, "projects/a/notes/x.md", GIT_TIMEOUT_SECONDS)["projects/a/notes/x.md"][1]
        target.write_bytes(b"changed\n")
        self.assertEqual(read_blob(self.repo, object_id, GIT_TIMEOUT_SECONDS), data)

    def test_failures_raise_git_error(self) -> None:
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "test: init")
        tree = git(self.repo, "rev-parse", "HEAD^{tree}").strip()
        for repo, object_id, timeout in ((self.tmp, "a" * 40, GIT_TIMEOUT_SECONDS),
                                         (self.repo, "--help", GIT_TIMEOUT_SECONDS),
                                         (self.repo, "HEAD", GIT_TIMEOUT_SECONDS),
                                         (self.repo, "1" * 40, GIT_TIMEOUT_SECONDS),
                                         (self.repo, tree, GIT_TIMEOUT_SECONDS),
                                         (self.repo, "a" * 40, 0.0)):
            with self.subTest(repo=str(repo), object_id=object_id, timeout=timeout):
                with self.assertRaises(GitError):
                    read_blob(repo, object_id, timeout)


class CommitContentsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = isolate_environment(self)
        self.repo = make_git_repo(self.tmp / "repo")
        self.lock = self.tmp / "state" / "commit.lock"
        self.page = self.repo / "projects" / "a" / "notes" / "x.md"
        self.page.parent.mkdir(parents=True)

    def commit(self, contents: dict, timeout: float = 10.0) -> CommitResult:
        return commit_contents(self.repo, contents, MESSAGE, self.lock, Redactor(), timeout=timeout)

    def head_bytes(self, rel: str) -> bytes:
        return subprocess.run(["git", "-C", str(self.repo), "show", "HEAD:" + rel], check=True,
                              capture_output=True).stdout

    def test_commits_the_given_bytes_not_the_working_tree(self) -> None:
        self.page.write_text("---\npinned: true\n---\n\nswapped\n", encoding="utf-8")
        result = self.commit({self.page: b"tool bytes\n"})
        self.assertEqual(result, CommitResult(True, "committed"))
        self.assertEqual(self.head_bytes("projects/a/notes/x.md"), b"tool bytes\n")
        self.assertEqual(self.page.read_text(encoding="utf-8"), "---\npinned: true\n---\n\nswapped\n")
        self.assertEqual(git_log(self.repo)[0], MESSAGE)
        author = git(self.repo, "log", "-1", "--format=%an <%ae>|%cn <%ce>").strip()
        self.assertEqual(author, "ai-memory-lite <ai-memory-lite@localhost>|ai-memory-lite <ai-memory-lite@localhost>")
        self.assertEqual(git(self.repo, "ls-files", "-s", "projects/a/notes/x.md").split()[1],
                         git(self.repo, "rev-parse", "HEAD:projects/a/notes/x.md").strip())

    def test_working_tree_matching_the_bytes_leaves_status_clean(self) -> None:
        self.page.write_bytes(b"same\n")
        self.commit({self.page: b"same\n"})
        self.assertEqual(git(self.repo, "status", "--porcelain", "--untracked-files=all"), "")

    def test_the_owners_staged_work_is_untouched(self) -> None:
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "test: init")
        own = self.repo / "own.txt"
        own.write_text("staged\n", encoding="utf-8")
        git(self.repo, "add", "own.txt")
        staged_id = git(self.repo, "ls-files", "-s", "own.txt").split()[1]
        own.write_text("staged, then edited\n", encoding="utf-8")
        self.page.write_bytes(b"page\n")
        self.assertTrue(self.commit({self.page: b"page\n"}).committed)
        self.assertEqual(committed_files(self.repo), ["projects/a/notes/x.md"])
        self.assertEqual(git(self.repo, "diff", "--cached", "--name-only").split(), ["own.txt"])
        self.assertEqual(git(self.repo, "ls-files", "-s", "own.txt").split()[1], staged_id)

    def test_none_deletes_the_path(self) -> None:
        self.page.write_bytes(b"page\n")
        self.commit({self.page: b"page\n"})
        self.page.unlink()
        self.assertEqual(self.commit({self.page: None}), CommitResult(True, "committed"))
        self.assertEqual(git(self.repo, "ls-tree", "-r", "--name-only", "HEAD"), "")
        self.assertEqual(git(self.repo, "ls-files"), "")
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_unborn_head_gets_a_root_commit(self) -> None:
        self.assertEqual(self.commit({self.page: b"first\n"}), CommitResult(True, "committed"))
        self.assertEqual(git(self.repo, "rev-list", "--count", "HEAD").strip(), "1")
        self.assertEqual(self.head_bytes("projects/a/notes/x.md"), b"first\n")

    def test_unchanged_content_is_nothing(self) -> None:
        self.commit({self.page: b"same\n"})
        head = git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(self.commit({self.page: b"same\n"}), CommitResult(False, "nothing"))
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)

    def test_a_secret_is_refused_and_other_files_commit(self) -> None:
        other = self.page.parent / "y.md"
        result = self.commit({self.page: ("token " + TOKEN + "\n").encode("utf-8"), other: b"fine\n"})
        self.assertEqual(result, CommitResult(True, "committed", ("projects/a/notes/x.md",)))
        self.assertEqual(git(self.repo, "ls-tree", "-r", "--name-only", "HEAD").split(), ["projects/a/notes/y.md"])
        result = self.commit({self.page: b"\xff\xfe", other: b"fine\n"})
        self.assertEqual(result, CommitResult(False, "nothing", ("projects/a/notes/x.md",)))
        self.assertEqual(self.commit({self.page: b"a" * (SCAN_MAX_BYTES + 1)}).skipped_files,
                         ("projects/a/notes/x.md",))

    def test_a_concurrent_head_move_fails_cleanly(self) -> None:
        self.commit({self.page: b"first\n"})
        real_run = gitrepo._run_git

        def move_head(repo_root: Path, args: Sequence[str], *rest: object, **kwargs: object) -> str:
            if args[0] == "update-ref":
                git(self.repo, "commit", "-q", "--allow-empty", "-m", "test: moved")
            return real_run(repo_root, args, *rest, **kwargs)

        with mock.patch("aiml.gitrepo._run_git", side_effect=move_head):
            result = self.commit({self.page: b"second\n"})
        self.assertEqual(result, CommitResult(False, "moved"))
        self.assertEqual(git_log(self.repo)[0], "test: moved")
        self.assertEqual(self.head_bytes("projects/a/notes/x.md"), b"first\n")
        self.assertEqual([p.name for p in (self.repo / ".git").iterdir() if p.name.startswith("aiml-")], [])

    def test_an_index_lock_taken_after_the_commit_is_reported_as_stale(self) -> None:
        real_run = gitrepo._run_git
        index_lock = self.repo / ".git" / "index.lock"

        def lock_after_ref(repo_root: Path, args: Sequence[str], *rest: object, **kwargs: object) -> str:
            output = real_run(repo_root, args, *rest, **kwargs)
            if args[0] == "update-ref":
                index_lock.write_text("", encoding="utf-8")
            return output

        with mock.patch("aiml.gitrepo._run_git", side_effect=lock_after_ref):
            result = self.commit({self.page: b"x\n"}, timeout=1.0)
        index_lock.unlink()
        self.assertEqual(result, CommitResult(True, "index-stale"))
        self.assertEqual(self.head_bytes("projects/a/notes/x.md"), b"x\n")

    def test_held_locks_report_locked(self) -> None:
        index_lock = self.repo / ".git" / "index.lock"
        index_lock.write_text("", encoding="utf-8")
        self.assertEqual(self.commit({self.page: b"x\n"}), CommitResult(False, "locked"))
        index_lock.unlink()
        self.assertTrue(self.commit({self.page: b"x\n"}).committed)

    def test_paths_are_taken_literally_and_must_be_inside(self) -> None:
        os.symlink("notes", self.repo / "projects" / "a" / "_rules")
        self.commit({self.repo / "projects" / "a" / "_rules" / "r.md": b"r\n"})
        self.assertEqual(git(self.repo, "ls-tree", "-r", "--name-only", "HEAD").split(), ["projects/a/_rules/r.md"])
        for outside in (self.tmp / "x.md", self.repo / ".." / "x.md", Path("relative.md")):
            with self.subTest(path=str(outside)):
                with self.assertRaises(GitError):
                    self.commit({outside: b"x\n"})

    def test_no_repository(self) -> None:
        self.assertEqual(commit_contents(self.tmp, {self.tmp / "x.md": b"x"}, MESSAGE, self.lock, Redactor()),
                         CommitResult(False, "no-repo"))


class CommitContentsRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = isolate_environment(self)
        self.repo = make_git_repo(self.tmp / "repo")
        self.lock = self.tmp / "state" / "commit.lock"
        self.page = self.repo / "projects" / "a" / "notes" / "x.md"
        self.page.parent.mkdir(parents=True)
        self.git_dir = self.repo / ".git"

    def commit(self, contents: dict, timeout: float = 10.0) -> CommitResult:
        return commit_contents(self.repo, contents, MESSAGE, self.lock, Redactor(), timeout=timeout)

    def cached_diff(self) -> str:
        return git(self.repo, "diff", "--cached", "--name-only")

    def record(self) -> Path:
        return self.lock.parent / gitrepo.CONTENTS_RECORD_NAME

    def branch_lock(self) -> Path:
        return self.git_dir / (git(self.repo, "symbolic-ref", "-q", "HEAD").strip() + ".lock")

    def test_nothing_to_commit_still_heals_a_stale_index(self) -> None:
        self.page.write_bytes(b"v1\n")
        self.commit({self.page: b"v1\n"})
        real_run = gitrepo._run_git
        index_lock = self.git_dir / "index.lock"

        def lock_after_ref(repo_root: Path, args: Sequence[str], *rest: object, **kwargs: object) -> str:
            output = real_run(repo_root, args, *rest, **kwargs)
            if args[0] == "update-ref":
                index_lock.write_text("", encoding="utf-8")
            return output

        self.page.write_bytes(b"v2\n")
        with mock.patch("aiml.gitrepo._run_git", side_effect=lock_after_ref):
            self.assertEqual(self.commit({self.page: b"v2\n"}, timeout=1.0), CommitResult(True, "index-stale"))
        index_lock.unlink()
        self.assertEqual(self.cached_diff().split(), ["projects/a/notes/x.md"])
        self.assertEqual(self.commit({self.page: b"v2\n"}), CommitResult(False, "nothing"))
        self.assertEqual(self.cached_diff(), "")
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_a_left_running_update_ref_that_landed_is_reconciled(self) -> None:
        self.page.write_bytes(b"v1\n")
        self.commit({self.page: b"v1\n"})
        real_run = gitrepo._run_git

        def slow_ref(repo_root: Path, args: Sequence[str], *rest: object, **kwargs: object) -> str:
            output = real_run(repo_root, args, *rest, **kwargs)
            if args[0] == "update-ref":
                raise gitrepo._GitStillRunning("git update-ref is still running and is left to finish")
            return output

        self.page.write_bytes(b"v2\n")
        with mock.patch("aiml.gitrepo._run_git", side_effect=slow_ref):
            self.assertEqual(self.commit({self.page: b"v2\n"}), CommitResult(False, "timeout"))
        self.assertTrue(self.record().exists())
        self.assertEqual(self.cached_diff().split(), ["projects/a/notes/x.md"])
        other = self.page.parent / "y.md"
        other.write_bytes(b"y\n")
        self.assertEqual(self.commit({other: b"y\n"}), CommitResult(True, "committed"))
        self.assertFalse(self.record().exists())
        self.assertEqual(self.cached_diff(), "")
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_an_update_ref_interrupted_by_the_hook_deadline_is_recorded_and_reconciled(self) -> None:
        self.page.write_bytes(b"v1\n")
        self.commit({self.page: b"v1\n"})
        before = git(self.repo, "rev-parse", "HEAD").strip()
        real_run = gitrepo._run_git

        def interrupted(repo_root: Path, args: Sequence[str], *rest: object, **kwargs: object) -> str:
            output = real_run(repo_root, args, *rest, **kwargs)
            if args[0] == "update-ref":
                raise HookDeadline()
            return output

        self.page.write_bytes(b"v2\n")
        with mock.patch("aiml.gitrepo._run_git", side_effect=interrupted), self.assertRaises(HookDeadline):
            self.commit({self.page: b"v2\n"})
        self.assertEqual(json.loads(self.record().read_text(encoding="utf-8")),
                         {"head_before": before, "paths": ["projects/a/notes/x.md"]})
        self.assertEqual(self.cached_diff().split(), ["projects/a/notes/x.md"])
        other = self.page.parent / "y.md"
        other.write_bytes(b"y\n")
        self.assertEqual(self.commit({other: b"y\n"}), CommitResult(True, "committed"))
        self.assertFalse(self.record().exists())
        self.assertEqual(self.cached_diff(), "")
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_a_left_running_update_ref_that_never_landed_is_dropped(self) -> None:
        self.page.write_bytes(b"v1\n")
        self.commit({self.page: b"v1\n"})
        real_run = gitrepo._run_git

        def lost_ref(repo_root: Path, args: Sequence[str], *rest: object, **kwargs: object) -> str:
            if args[0] == "update-ref":
                raise gitrepo._GitStillRunning("git update-ref is still running and is left to finish")
            return real_run(repo_root, args, *rest, **kwargs)

        with mock.patch("aiml.gitrepo._run_git", side_effect=lost_ref):
            self.assertEqual(self.commit({self.page: b"v2\n"}), CommitResult(False, "timeout"))
        self.assertTrue(self.record().exists())
        self.page.write_bytes(b"v2\n")
        self.assertEqual(self.commit({self.page: b"v2\n"}), CommitResult(True, "committed"))
        self.assertFalse(self.record().exists())
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_a_record_is_kept_while_the_ref_is_still_locked(self) -> None:
        self.page.write_bytes(b"v1\n")
        self.commit({self.page: b"v1\n"})
        real_run = gitrepo._run_git

        def lost_ref(repo_root: Path, args: Sequence[str], *rest: object, **kwargs: object) -> str:
            if args[0] == "update-ref":
                raise gitrepo._GitStillRunning("git update-ref is still running and is left to finish")
            return real_run(repo_root, args, *rest, **kwargs)

        with mock.patch("aiml.gitrepo._run_git", side_effect=lost_ref):
            self.commit({self.page: b"v2\n"})
        self.branch_lock().write_text("", encoding="utf-8")
        self.assertEqual(self.commit({self.page: b"v2\n"}), CommitResult(False, "locked"))
        self.assertTrue(self.record().exists())
        self.branch_lock().unlink()

    def _leave_update_ref_running(self, lands: bool) -> None:
        self.page.write_bytes(b"v1\n")
        self.commit({self.page: b"v1\n"})
        real_run = gitrepo._run_git

        def left_running(repo_root: Path, args: Sequence[str], *rest: object, **kwargs: object) -> str:
            if args[0] == "update-ref":
                if lands:
                    real_run(repo_root, args, *rest, **kwargs)
                raise gitrepo._GitStillRunning("git update-ref is still running and is left to finish")
            return real_run(repo_root, args, *rest, **kwargs)

        self.page.write_bytes(b"v2\n")
        with mock.patch("aiml.gitrepo._run_git", side_effect=left_running):
            self.assertEqual(self.commit({self.page: b"v2\n"}), CommitResult(False, "timeout"))
        self.assertTrue(self.record().exists())

    def commit_paths(self, *files: Path) -> CommitResult:
        return gitrepo.commit_paths(self.repo, list(files), MESSAGE, self.lock, Redactor(), timeout=10.0)

    def test_commit_paths_reconciles_a_landed_update_ref(self) -> None:
        self._leave_update_ref_running(lands=True)
        other = self.page.parent / "y.md"
        other.write_bytes(b"y\n")
        self.assertEqual(self.commit_paths(other), CommitResult(True, "committed"))
        self.assertFalse(self.record().exists())
        self.assertEqual(self.cached_diff(), "")
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_commit_paths_is_locked_while_the_ref_is_still_locked(self) -> None:
        self._leave_update_ref_running(lands=False)
        self.branch_lock().write_text("", encoding="utf-8")
        self.addCleanup(self.branch_lock().unlink)
        other = self.page.parent / "y.md"
        other.write_bytes(b"y\n")
        self.assertEqual(self.commit_paths(other), CommitResult(False, "locked"))
        self.assertTrue(self.record().exists())

    def test_commit_paths_turns_a_linked_contents_record_into_a_git_error(self) -> None:
        self.lock.parent.mkdir(parents=True, exist_ok=True)
        self.record().symlink_to(self.tmp / "elsewhere.json")
        self.page.write_bytes(b"v1\n")
        with self.assertRaises(GitError):
            self.commit_paths(self.page)

    def test_os_errors_become_git_errors(self) -> None:
        self.page.write_bytes(b"v1\n")
        self.commit({self.page: b"v1\n"})
        self.git_dir.chmod(0o555)
        self.addCleanup(self.git_dir.chmod, 0o755)
        with self.assertRaises(GitError):
            self.commit({self.page: b"v2\n"})

    def test_old_temporary_indexes_are_swept(self) -> None:
        old = self.git_dir / "aiml-index-old"
        fresh = self.git_dir / "aiml-index-fresh"
        for folder in (old, fresh):
            folder.mkdir()
            (folder / "index").write_bytes(b"x")
            (folder / "index.lock").write_bytes(b"x")
        stale = time.time() - 11 * 60
        for path in (old / "index", old / "index.lock", old):
            os.utime(path, (stale, stale))
        odd = self.git_dir / "aiml-index-odd"
        (odd / "nested").mkdir(parents=True)
        os.utime(odd, (stale, stale))
        self.assertTrue(self.commit({self.page: b"v1\n"}).committed)
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())
        (odd / "nested").rmdir()
        odd.rmdir()
        self.assertEqual(sorted(p.name for p in self.git_dir.iterdir() if p.name.startswith("aiml-")),
                         ["aiml-index-fresh"])

    def test_a_held_ref_lock_reports_locked(self) -> None:
        self.page.write_bytes(b"v1\n")
        self.commit({self.page: b"v1\n"})
        head = git(self.repo, "rev-parse", "HEAD")
        self.branch_lock().write_text("", encoding="utf-8")
        self.assertEqual(self.commit({self.page: b"v2\n"}), CommitResult(False, "locked"))
        self.branch_lock().unlink()
        real_run = gitrepo._run_git

        def lock_before_ref(repo_root: Path, args: Sequence[str], *rest: object, **kwargs: object) -> str:
            if args[0] == "update-ref":
                self.branch_lock().write_text("", encoding="utf-8")
            return real_run(repo_root, args, *rest, **kwargs)

        with mock.patch("aiml.gitrepo._run_git", side_effect=lock_before_ref):
            self.assertEqual(self.commit({self.page: b"v2\n"}), CommitResult(False, "locked"))
        self.branch_lock().unlink()
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        self.assertEqual(self.commit({self.page: b"v2\n"}), CommitResult(True, "committed"))


if __name__ == "__main__":
    unittest.main()
