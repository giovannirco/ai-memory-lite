from __future__ import annotations

import json
import os
import subprocess
import unittest
from pathlib import Path
from typing import Any, Optional

from aiml.config import ProjectSettings
from aiml.identity import (
    MARKER_FILENAME,
    Marker,
    MarkerError,
    ProjectIdentity,
    find_repo_root,
    normalize_remote_url,
    read_marker,
    read_remote_url,
    resolve_project,
    slugify_key,
    unmatched_project_roots,
)
from tests.support import isolate_environment, make_git_repo

NORMALIZED = (
    ("git@github.com:Acme/API.git", "github.com/acme/api"),
    ("git@github.com:acme/api", "github.com/acme/api"),
    ("https://github.com/acme/api", "github.com/acme/api"),
    ("https://github.com/acme/api/", "github.com/acme/api"),
    ("https://github.com/acme/api.git", "github.com/acme/api"),
    ("https://github.com/Acme/API.git/", "github.com/acme/api"),
    ("https://user@github.com/acme/api", "github.com/acme/api"),
    ("https://user:secret@github.com/acme/api", "github.com/acme/api"),
    ("https://user:tok@github.com/acme/api.git", "github.com/acme/api"),
    ("https://user:p@ss@github.com/acme/api", "github.com/acme/api"),
    ("https://user@github.com:443/Acme/API", "github.com/acme/api"),
    ("ssh://git@github.com:22/Acme/API.git", "github.com/acme/api"),
    ("ssh://git@github.com/acme/api.git", "github.com/acme/api"),
    ("git://github.com/acme/api", "github.com/acme/api"),
    ("  https://github.com/acme/api  ", "github.com/acme/api"),
    ("https://github.com//acme//api", "github.com/acme/api"),
    ("://github.com/acme/api", "github.com/acme/api"),
    ("git@git.internal.acme.dev:platform/tools/api.git", "git.internal.acme.dev/platform/tools/api"),
    ("https://gitlab.com/acme/group/subgroup/api.git", "gitlab.com/acme/group/subgroup/api"),
    ("ssh://git@ssh.dev.azure.com:22/v3/acme/proj/api", "ssh.dev.azure.com/v3/acme/proj/api"),
    ("https://github.com/acme/api.git.git", "github.com/acme/api.git"),
    ("/srv/git/api.git", None),
    ("../sibling", None),
    ("./api", None),
    ("file:///srv/git/api.git", None),
    ("file://localhost/srv/git/api.git", None),
    ("C:\\repos\\api", None),
    ("c:\\repos\\api", None),
    ("~/repos/api", None),
    ("https://github.com", None),
    ("https://github.com/", None),
    ("", None),
    ("   ", None),
)

SLUGS = (
    ("acme/api", "acme-api"),
    ("Acme/API", "acme-api"),
    ("billing-api", "billing-api"),
    ("acme/group/sub group/api", "acme-group-sub-group-api"),
    ("v2.name_x", "v2.name_x"),
    ("../../etc/passwd", "etc-passwd"),
    ("..", "unnamed"),
    (".hidden", "hidden"),
    ("--x", "x"),
    ("", "unnamed"),
    ("///", "unnamed"),
    ("ação", "a-o"),
    ("a" * 200, "a" * 80),
)


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)
    return done.stdout


def make_repo_with_commit(path: Path, remote_url: Optional[str] = None) -> Path:
    repo = make_git_repo(path, remote_url=remote_url)
    git(repo, "commit", "-q", "--allow-empty", "-m", "test: init")
    return repo


class PureFunctionTests(unittest.TestCase):
    def test_normalize_remote_url(self) -> None:
        for url, expected in NORMALIZED:
            with self.subTest(url=url):
                self.assertEqual(normalize_remote_url(url), expected)

    def test_slugify_key(self) -> None:
        for value, expected in SLUGS:
            with self.subTest(value=value):
                self.assertEqual(slugify_key(value), expected)

    def test_slug_is_always_one_safe_path_component(self) -> None:
        for value, _ in SLUGS:
            with self.subTest(value=value):
                slug = slugify_key(value)
                self.assertRegex(slug, r"^[a-z0-9_][a-z0-9._-]{0,79}$")


class RepoRootTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = isolate_environment(self)

    def test_plain_repository_root_is_found_from_a_subdirectory(self) -> None:
        repo = make_repo_with_commit(self.tmp / "repo")
        (repo / "src" / "deep").mkdir(parents=True)
        self.assertEqual(find_repo_root(repo / "src" / "deep"), repo)
        self.assertEqual(find_repo_root(repo), repo)

    def test_outside_a_repository_there_is_no_root(self) -> None:
        self.assertIsNone(find_repo_root(self.tmp))

    def test_worktree_resolves_to_the_main_repository(self) -> None:
        repo = make_repo_with_commit(self.tmp / "repo")
        worktree = self.tmp / "wt" / "alpha"
        git(repo, "worktree", "add", "-q", "-b", "alpha", str(worktree))
        (worktree / "src").mkdir()
        self.assertTrue((worktree / ".git").is_file())
        self.assertEqual(find_repo_root(worktree / "src"), repo)

    def test_worktree_of_a_bare_repository_resolves_to_the_bare_directory(self) -> None:
        source = make_repo_with_commit(self.tmp / "repo")
        bare = self.tmp / "api.git"
        git(self.tmp, "clone", "-q", "--bare", str(source), str(bare))
        worktree = self.tmp / "checkout"
        git(bare, "worktree", "add", "-q", "-b", "work", str(worktree))
        self.assertEqual(find_repo_root(worktree), bare)

    def test_a_dot_git_file_without_commondir_is_its_own_root(self) -> None:
        module = self.tmp / "parent" / "module"
        gitdir = self.tmp / "parent" / ".git" / "modules" / "module"
        module.mkdir(parents=True)
        gitdir.mkdir(parents=True)
        (module / ".git").write_text("gitdir: ../.git/modules/module\n", encoding="utf-8")
        (gitdir / "config").write_text('[remote "origin"]\n\turl = git@github.com:acme/module.git\n', encoding="utf-8")
        self.assertEqual(find_repo_root(module), module)
        self.assertEqual(read_remote_url(module), "git@github.com:acme/module.git")

    def test_an_unreadable_dot_git_file_is_its_own_root(self) -> None:
        odd = self.tmp / "odd"
        odd.mkdir()
        (odd / ".git").write_text("not a gitdir line\n", encoding="utf-8")
        self.assertEqual(find_repo_root(odd), odd)
        self.assertIsNone(read_remote_url(odd))


class MarkerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = isolate_environment(self)

    def write_marker(self, data: Any) -> None:
        text = data if isinstance(data, str) else json.dumps(data)
        (self.tmp / MARKER_FILENAME).write_text(text, encoding="utf-8")

    def test_filename(self) -> None:
        self.assertEqual(MARKER_FILENAME, ".ai-memory-lite.json")

    def test_missing_marker_is_none(self) -> None:
        self.assertIsNone(read_marker(self.tmp))

    def test_full_marker(self) -> None:
        self.write_marker({"project": "billing-api", "capture": True, "ignore_paths": ["secrets/**", "*.pem"]})
        expected = Marker(project="billing-api", capture=True, ignore_paths=("secrets/**", "*.pem"))
        self.assertEqual(read_marker(self.tmp), expected)

    def test_empty_marker_and_blank_project(self) -> None:
        self.write_marker({})
        self.assertEqual(read_marker(self.tmp), Marker(project=None, capture=None, ignore_paths=()))
        self.write_marker({"project": "  ", "capture": False})
        self.assertEqual(read_marker(self.tmp), Marker(project=None, capture=False, ignore_paths=()))

    def test_malformed_marker_raises(self) -> None:
        for data in ("{not json", "[]", {"capture": "false"}, {"project": 5}, {"ignore_paths": "*.pem"},
                     {"ignore_paths": [""]}, {"ignore_paths": [1]}, {"capture": False, "ignore_path": ["x"]}):
            with self.subTest(data=data):
                self.write_marker(data)
                with self.assertRaises(MarkerError):
                    read_marker(self.tmp)

    def test_a_deeply_nested_marker_raises_marker_error(self) -> None:
        self.write_marker("[" * 100000 + "]" * 100000)
        with self.assertRaises(MarkerError):
            read_marker(self.tmp)

    def test_a_dangling_marker_symlink_raises_marker_error(self) -> None:
        os.symlink(self.tmp / "missing.json", self.tmp / MARKER_FILENAME)
        with self.assertRaises(MarkerError):
            read_marker(self.tmp)


class RemoteUrlTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = isolate_environment(self)

    def test_origin_is_read_from_a_real_git_config(self) -> None:
        repo = make_repo_with_commit(self.tmp / "repo", remote_url="https://user:tok@github.com/acme/api.git")
        git(repo, "config", "--add", "remote.origin.fetch", "+refs/pull/*:refs/remotes/pr/*")
        git(repo, "config", "branch.main.remote", "origin")
        self.assertEqual(read_remote_url(repo), "https://user:tok@github.com/acme/api.git")

    def test_upstream_wins_over_origin(self) -> None:
        repo = make_repo_with_commit(self.tmp / "repo", remote_url="git@github.com:contributor/api-fork.git")
        git(repo, "remote", "add", "upstream", "git@github.com:acme/api.git")
        git(repo, "remote", "add", "mine", "git@github.com:someone/else.git")
        self.assertEqual(read_remote_url(repo), "git@github.com:acme/api.git")

    def test_other_remote_names_are_not_used(self) -> None:
        repo = make_repo_with_commit(self.tmp / "repo")
        git(repo, "remote", "add", "mine", "git@github.com:someone/else.git")
        self.assertIsNone(read_remote_url(repo))

    def test_no_repository_or_unparsable_config_is_no_remote(self) -> None:
        self.assertIsNone(read_remote_url(self.tmp))
        repo = make_repo_with_commit(self.tmp / "repo", remote_url="git@github.com:acme/api.git")
        (repo / ".git" / "config").write_text("url = orphan line before any section\n[broken\n", encoding="utf-8")
        self.assertIsNone(read_remote_url(repo))


class ResolveProjectTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = isolate_environment(self)

    def test_remote_gives_host_less_name_and_slug_key(self) -> None:
        repo = make_repo_with_commit(self.tmp / "repo", remote_url="https://user:tok@github.com/Acme/API.git")
        (repo / "src").mkdir()
        self.assertEqual(
            resolve_project(repo / "src"),
            ProjectIdentity(key="acme-api", name="acme/api", source="remote", repo_root=repo, marker=None),
        )

    def test_marker_project_wins_over_the_remote(self) -> None:
        repo = make_repo_with_commit(self.tmp / "repo", remote_url="git@github.com:acme/api.git")
        (repo / MARKER_FILENAME).write_text('{"project": "Billing API", "ignore_paths": ["*.pem"]}', encoding="utf-8")
        identity = resolve_project(repo)
        self.assertEqual((identity.key, identity.name, identity.source), ("billing-api", "Billing API", "marker"))
        self.assertEqual(identity.marker, Marker(project="Billing API", capture=None, ignore_paths=("*.pem",)))

    def test_marker_without_project_falls_through_but_is_kept(self) -> None:
        repo = make_repo_with_commit(self.tmp / "repo", remote_url="git@github.com:acme/api.git")
        (repo / MARKER_FILENAME).write_text('{"capture": false}', encoding="utf-8")
        identity = resolve_project(repo)
        self.assertEqual((identity.key, identity.source), ("acme-api", "remote"))
        self.assertEqual(identity.marker, Marker(project=None, capture=False, ignore_paths=()))

    def test_local_path_remote_falls_back_to_the_folder_name(self) -> None:
        repo = make_repo_with_commit(self.tmp / "My Service", remote_url="/srv/git/api.git")
        identity = resolve_project(repo)
        self.assertEqual((identity.key, identity.name, identity.source), ("my-service", "My Service", "folder"))

    def test_outside_a_repository_the_folder_is_the_project(self) -> None:
        folder = self.tmp / "notes"
        folder.mkdir()
        self.assertEqual(
            resolve_project(folder),
            ProjectIdentity(key="notes", name="notes", source="folder", repo_root=folder, marker=None),
        )

    def test_worktree_and_main_checkout_share_one_identity(self) -> None:
        repo = make_repo_with_commit(self.tmp / "api", remote_url="git@github.com:acme/api.git")
        worktree = self.tmp / "elsewhere" / "feature-x"
        git(repo, "worktree", "add", "-q", "-b", "feature-x", str(worktree))
        self.assertEqual(resolve_project(worktree), resolve_project(repo))
        self.assertEqual(resolve_project(worktree).repo_root, repo)

    def test_worktree_without_remote_uses_the_main_folder_name(self) -> None:
        repo = make_repo_with_commit(self.tmp / "api")
        worktree = self.tmp / "elsewhere" / "feature-x"
        git(repo, "worktree", "add", "-q", "-b", "feature-x", str(worktree))
        self.assertEqual(resolve_project(worktree).key, "api")

    def test_config_project_wins_over_the_marker_and_the_remote(self) -> None:
        repo = make_repo_with_commit(self.tmp / "repo", remote_url="git@github.com:acme/api.git")
        (repo / MARKER_FILENAME).write_text('{"project": "Billing API"}', encoding="utf-8")
        projects = {repo: ProjectSettings(project="Payments", capture=None, ignore_paths=())}
        identity = resolve_project(repo / ".git" / "..", projects)
        self.assertEqual((identity.key, identity.name, identity.source), ("payments", "Payments", "config"))

    def test_config_entry_without_project_falls_through_to_the_marker(self) -> None:
        repo = make_repo_with_commit(self.tmp / "repo", remote_url="git@github.com:acme/api.git")
        (repo / MARKER_FILENAME).write_text('{"project": "Billing API"}', encoding="utf-8")
        projects = {repo: ProjectSettings(project=None, capture=False, ignore_paths=())}
        identity = resolve_project(repo, projects)
        self.assertEqual((identity.key, identity.source), ("billing-api", "marker"))

    def test_config_settings_merge_with_the_marker(self) -> None:
        repo = make_repo_with_commit(self.tmp / "repo")
        (repo / MARKER_FILENAME).write_text('{"capture": true, "ignore_paths": ["*.pem", "secrets/**"]}',
                                            encoding="utf-8")
        projects = {repo: ProjectSettings(project=None, capture=False, ignore_paths=("*.key", "*.pem"))}
        identity = resolve_project(repo, projects)
        self.assertEqual(identity.marker, Marker(project=None, capture=False,
                                                 ignore_paths=("*.key", "*.pem", "secrets/**")))
        marker_off = {repo: ProjectSettings(project=None, capture=True, ignore_paths=())}
        (repo / MARKER_FILENAME).write_text('{"capture": false}', encoding="utf-8")
        self.assertIs(resolve_project(repo, marker_off).marker.capture, False)

    def test_config_settings_apply_without_a_marker(self) -> None:
        repo = make_repo_with_commit(self.tmp / "repo", remote_url="git@github.com:acme/api.git")
        projects = {repo: ProjectSettings(project=None, capture=False, ignore_paths=("*.pem",))}
        identity = resolve_project(repo / ".git", projects)
        self.assertEqual((identity.key, identity.source), ("acme-api", "remote"))
        self.assertEqual(identity.marker, Marker(project=None, capture=False, ignore_paths=("*.pem",)))

    def test_config_entry_for_another_root_does_not_apply(self) -> None:
        repo = make_repo_with_commit(self.tmp / "repo")
        (repo / "sub").mkdir()
        projects = {repo / "sub": ProjectSettings(project="Sub", capture=False, ignore_paths=()),
                    self.tmp: ProjectSettings(project="Parent", capture=False, ignore_paths=())}
        self.assertEqual(resolve_project(repo / "sub", projects),
                         ProjectIdentity(key="repo", name="repo", source="folder", repo_root=repo, marker=None))

    def test_config_entry_names_a_worktree_by_its_main_repository(self) -> None:
        repo = make_repo_with_commit(self.tmp / "api")
        worktree = self.tmp / "elsewhere" / "feature-x"
        git(repo, "worktree", "add", "-q", "-b", "feature-x", str(worktree))
        projects = {repo: ProjectSettings(project="Payments", capture=None, ignore_paths=())}
        self.assertEqual(resolve_project(worktree, projects).source, "config")
        worktree_only = {worktree: ProjectSettings(project="Payments", capture=None, ignore_paths=())}
        self.assertEqual(resolve_project(worktree, worktree_only).source, "folder")

    def test_config_entry_applies_to_a_folder_outside_any_repository(self) -> None:
        folder = self.tmp / "notes"
        folder.mkdir()
        projects = {folder: ProjectSettings(project="Journal", capture=None, ignore_paths=())}
        self.assertEqual(resolve_project(folder, projects).key, "journal")

    def test_config_entry_matches_a_root_spelled_in_another_letter_case(self) -> None:
        repo = make_repo_with_commit(self.tmp / "api")
        if not (self.tmp / "API").exists():
            self.skipTest("the file system tells letter cases apart")
        projects = {self.tmp / "API": ProjectSettings(project="Payments", capture=False, ignore_paths=())}
        identity = resolve_project(repo, projects)
        self.assertEqual((identity.key, identity.source), ("payments", "config"))
        self.assertIs(identity.marker.capture, False)

    def test_config_entry_for_a_missing_folder_never_matches_by_file_identity(self) -> None:
        repo = make_repo_with_commit(self.tmp / "api")
        projects = {self.tmp / "gone": ProjectSettings(project="Gone", capture=False, ignore_paths=())}
        self.assertEqual(resolve_project(repo, projects).source, "folder")

    def test_entries_that_name_no_repository_root_are_unmatched(self) -> None:
        repo = make_repo_with_commit(self.tmp / "api")
        (repo / "src").mkdir()
        worktree = self.tmp / "elsewhere" / "feature-x"
        git(repo, "worktree", "add", "-q", "-b", "feature-x", str(worktree))
        plain = self.tmp / "notes"
        plain.mkdir()
        (self.tmp / "file.txt").write_text("x", encoding="utf-8")
        settings = ProjectSettings(project=None, capture=False, ignore_paths=())
        roots = [repo, repo / "src", worktree, plain, self.tmp / "missing", self.tmp / "file.txt"]
        self.assertEqual(unmatched_project_roots({root: settings for root in roots}), roots[1:])
        self.assertEqual(unmatched_project_roots({}), [])

    def test_a_root_in_another_letter_case_is_matched(self) -> None:
        make_repo_with_commit(self.tmp / "api")
        if not (self.tmp / "API").exists():
            self.skipTest("the file system tells letter cases apart")
        settings = ProjectSettings(project=None, capture=False, ignore_paths=())
        self.assertEqual(unmatched_project_roots({self.tmp / "API": settings}), [])

    def test_malformed_marker_stops_resolution(self) -> None:
        repo = make_repo_with_commit(self.tmp / "repo")
        (repo / MARKER_FILENAME).write_text('{"capture": false,}', encoding="utf-8")
        with self.assertRaises(MarkerError):
            resolve_project(repo)


if __name__ == "__main__":
    unittest.main()
