from __future__ import annotations

import ast
import dataclasses
import os
import unittest
from pathlib import Path

from aiml import native_memory
from tests.memory_fixture import MemoryFixture

REPO = Path("/Users/x/git/app")


class NativeMemoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = MemoryFixture(self)
        self.memory = self.fx.home / ".claude" / "projects" / "-Users-x-git-app" / "memory"

    def test_encode_project_dir(self) -> None:
        self.assertEqual(native_memory.encode_project_dir(REPO), "-Users-x-git-app")
        self.assertEqual(native_memory.encode_project_dir(Path("/Users/x/my.app_v2")), "-Users-x-my-app-v2")

    def test_found_through_the_encoded_folder_name(self) -> None:
        self.assertIsNone(native_memory.find_native_memory_dir(REPO, self.fx.config, home=self.fx.home))
        self.memory.mkdir(parents=True)
        self.assertEqual(native_memory.find_native_memory_dir(REPO, self.fx.config, home=self.fx.home), self.memory)

    def test_config_override_wins(self) -> None:
        self.memory.mkdir(parents=True)
        other = self.fx.home / "elsewhere"
        config = dataclasses.replace(self.fx.config, native_memory_dir=other)
        self.assertIsNone(native_memory.find_native_memory_dir(REPO, config, home=self.fx.home))
        other.mkdir()
        self.assertEqual(native_memory.find_native_memory_dir(REPO, config, home=self.fx.home), other)

    def test_read_entries(self) -> None:
        (self.memory / "topics").mkdir(parents=True)
        (self.memory / "MEMORY.md").write_text("# Project memory\n\n- uses pnpm\n", encoding="utf-8")
        (self.memory / "topics" / "build.md").write_text("no heading\n", encoding="utf-8")
        (self.memory / "notes.txt").write_text("not markdown\n", encoding="utf-8")
        (self.memory / "binary.md").write_bytes(b"\xff\xfe\x00")
        (self.memory / "huge.md").write_text("x" * (native_memory.NATIVE_MAX_FILE_BYTES + 1), encoding="utf-8")
        outside = self.fx.home / "outside.md"
        outside.write_text("# Outside\n", encoding="utf-8")
        os.symlink(outside, self.memory / "link.md")
        self.assertEqual(
            native_memory.read_native_entries(self.memory),
            [
                (str(self.memory / "MEMORY.md"), "Project memory", "# Project memory\n\n- uses pnpm\n"),
                (str(self.memory / "topics" / "build.md"), "build", "no heading\n"),
            ],
        )

    def test_a_byte_order_mark_does_not_hide_the_heading(self) -> None:
        self.memory.mkdir(parents=True)
        (self.memory / "MEMORY.md").write_text("\ufeff# Project memory\n\n- uses pnpm\n", encoding="utf-8")
        entries = native_memory.read_native_entries(self.memory)
        self.assertEqual([title for _path, title, _text in entries], ["Project memory"])

    def test_module_source_has_no_way_to_write(self) -> None:
        tree = ast.parse(Path(native_memory.__file__).read_text(encoding="utf-8"))
        used = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
        used |= {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {alias.name.split(".")[0] for alias in node.names}
            if isinstance(node, ast.ImportFrom):
                imported.add((node.module or "").split(".")[0])
        forbidden = {"open", "write_text", "write_bytes", "unlink", "mkdir", "rename", "touch", "rmdir", "chmod",
                     "write_atomic", "append_line", "write_json_atomic", "ensure_dir"}
        self.assertEqual(used & forbidden, set())
        self.assertEqual(imported & {"os", "shutil", "tempfile", "subprocess"}, set())
