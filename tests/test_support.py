from __future__ import annotations

import os
import subprocess
import unittest
from pathlib import Path

from tests.support import git_log, isolate_environment, make_git_repo, run_cli


class IsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = isolate_environment(self)

    def test_home_is_the_returned_temporary_directory(self) -> None:
        self.assertEqual(self.tmp, self.tmp.resolve())
        self.assertEqual(Path.home(), self.tmp)
        self.assertEqual(Path("~/x").expanduser(), self.tmp / "x")

    def test_config_variable_points_into_the_temporary_directory(self) -> None:
        self.assertEqual(os.environ["AIML_CONFIG"], str(self.tmp / "config.json"))
        self.assertFalse((self.tmp / "config.json").exists())

    def test_real_git_config_is_not_visible(self) -> None:
        self.assertEqual(os.environ["GIT_CONFIG_NOSYSTEM"], "1")
        self.assertEqual(Path(os.environ["GIT_CONFIG_GLOBAL"]).parent, self.tmp)
        done = subprocess.run(["git", "config", "--global", "--get", "user.name"], capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stdout), (1, ""))

    def test_environment_is_restored_after_the_test(self) -> None:
        class Probe(unittest.TestCase):
            def runTest(self) -> None:
                isolate_environment(self)
                os.environ["AIML_TEST_LEAK"] = "1"

        before = dict(os.environ)
        result = Probe().run()
        self.assertTrue(result is not None and result.wasSuccessful())
        self.assertEqual(dict(os.environ), before)


class GitBuilderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = isolate_environment(self)

    def test_make_git_repo_creates_parents_and_a_local_identity(self) -> None:
        repo = make_git_repo(self.tmp / "work" / "api", remote_url="git@github.com:acme/api.git")
        self.assertEqual(repo, (self.tmp / "work" / "api").resolve())
        config = (repo / ".git" / "config").read_text(encoding="utf-8")
        self.assertIn("name = Test User", config)
        self.assertIn("email = test@example.invalid", config)
        self.assertIn("url = git@github.com:acme/api.git", config)

    def test_git_log_lists_subjects_newest_first(self) -> None:
        repo = make_git_repo(self.tmp / "repo")
        self.assertEqual(git_log(repo), [])
        for subject in ("test: first", "test: second"):
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", subject], check=True)
        self.assertEqual(git_log(repo), ["test: second", "test: first"])


class EntryPointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = isolate_environment(self)

    def test_run_cli_prints_usage_and_returns_one(self) -> None:
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.tmp)
        for args in ([], ["status"], ["--help"]):
            with self.subTest(args=args):
                done = run_cli(args)
                self.assertEqual((done.returncode, done.stdout), (1, ""))
                self.assertTrue(done.stderr.startswith("usage: aiml "))

    def test_run_cli_passes_stdin_and_extra_environment(self) -> None:
        done = run_cli([], stdin="ignored\n", env={"AIML_TEST_EXTRA": "1"})
        self.assertEqual(done.returncode, 1)


if __name__ == "__main__":
    unittest.main()
