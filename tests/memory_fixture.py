from __future__ import annotations

import unittest
from pathlib import Path
from typing import Dict, List, Tuple

from aiml import gitrepo
from aiml.config import RedactPattern
from aiml.redact import Redactor
from tests import support

TEST_SECRET = "hunter2-ABCDEF"
TEST_MARKER = "[REDACTED:test_secret]"


class MemoryFixture:
    key = "shop-api"

    def __init__(self, test: unittest.TestCase, with_git: bool = False) -> None:
        self.home = support.isolate_environment(test)
        self.work = self.home / "work" / self.key
        self.work.mkdir(parents=True)
        if with_git:
            support.make_git_repo(self.home / "memory")
        self.paths = support.make_memory_root(self.home / "memory", git=False)
        self.root = self.paths.root
        self.config = support.make_config(
            self.root,
            capture_roots=(self.home / "work",),
            redact_extra_patterns=(RedactPattern("test_secret", r"hunter2-[A-Z]+"),),
        )
        self.config_path = support.write_config_file(self.home / "config.json", self.config)
        self.redactor = Redactor(self.config.redact_extra_patterns, self.config.redact_allowlist)

    def project_dir(self) -> Path:
        return self.paths.project_dir(self.key)

    def put(self, rel: str, text: str) -> Path:
        target = self.project_dir() / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return target

    def commit(self, *rels: str) -> None:
        targets = [self.project_dir() / rel for rel in rels]
        result = gitrepo.commit_paths(self.root, targets, "test: seed", self.paths.commit_lock(), self.redactor,
                                      timeout=10.0)
        if not result.committed:
            raise AssertionError("seed commit failed: " + result.reason)

    def dirty(self) -> List[Path]:
        return gitrepo.dirty_paths(self.root, [self.project_dir()])

    def git(self, *args: str) -> str:
        return support._git(self.root, *args)

    def committed(self) -> Dict[str, Tuple[str, str]]:
        prefix = self.project_dir().relative_to(self.root).as_posix() + "/"
        blobs = gitrepo.committed_blobs(self.root, prefix, 10.0)
        return {path[len(prefix):]: entry for path, entry in blobs.items()}

    def last_subject(self) -> str:
        return support.git_log(self.root)[0]
