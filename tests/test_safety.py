from __future__ import annotations

import ast
import unittest
from pathlib import Path
from typing import List

REPO_ROOT = Path(__file__).resolve().parent.parent
PACKAGE_DIR = REPO_ROOT / "aiml"
ENTRY_POINT = REPO_ROOT / "aiml.py"

FORBIDDEN_IMPORTS = frozenset(
    {
        "socket", "ssl", "http", "ftplib", "smtplib", "asyncio", "pickle", "marshal", "shelve", "ctypes",
        "importlib", "multiprocessing", "socketserver", "xmlrpc", "telnetlib", "poplib", "imaplib", "nntplib",
        "webbrowser", "pty",
    }
)
FORBIDDEN_CALLS = frozenset({"eval", "exec", "compile", "__import__"})
FORBIDDEN_OS_NAMES = frozenset({"system", "popen", "fork", "forkpty", "startfile"})
FORBIDDEN_OS_PREFIXES = ("exec", "spawn", "posix_spawn")
SUBPROCESS_MODULE = "aiml/gitrepo.py"


def is_forbidden_os_name(name: str) -> bool:
    return name in FORBIDDEN_OS_NAMES or name.startswith(FORBIDDEN_OS_PREFIXES)


def import_violation(module: str, names: List[str], relative_path: str) -> str:
    root = module.split(".")[0]
    if root in FORBIDDEN_IMPORTS:
        return "forbidden import " + module
    if root == "subprocess" and relative_path != SUBPROCESS_MODULE:
        return "subprocess imported outside " + SUBPROCESS_MODULE
    if root == "urllib" and module != "urllib.parse" and not (module == "urllib" and names == ["parse"]):
        return "forbidden import " + module
    if module == "os" and any(is_forbidden_os_name(name) for name in names):
        return "forbidden import from os"
    return ""


def find_violations(source: str, relative_path: str) -> List[str]:
    found: List[str] = []
    for node in ast.walk(ast.parse(source, filename=relative_path)):
        problem = ""
        if isinstance(node, ast.Import):
            problems = [import_violation(alias.name, [], relative_path) for alias in node.names]
            problem = next((item for item in problems if item), "")
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            problem = import_violation(node.module, [alias.name for alias in node.names], relative_path)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in FORBIDDEN_CALLS:
            problem = "forbidden call " + node.func.id
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "os"
            and is_forbidden_os_name(node.func.attr)
        ):
            problem = "forbidden call os." + node.func.attr
        if problem:
            found.append(relative_path + ":" + str(node.lineno) + ": " + problem)
    return found


def module_paths() -> List[Path]:
    return [ENTRY_POINT] + sorted(PACKAGE_DIR.rglob("*.py"))


class CheckerTests(unittest.TestCase):
    def test_flags_forbidden_code(self) -> None:
        for source in (
            "import socket",
            "import ssl",
            "import http.client",
            "from http import server",
            "import urllib",
            "import urllib.request",
            "from urllib import request",
            "from urllib.request import urlopen",
            "import ftplib",
            "import smtplib",
            "import asyncio",
            "import pickle",
            "import marshal",
            "import shelve",
            "from ctypes import cdll",
            "import importlib",
            "import subprocess",
            "from subprocess import run",
            "from os import system",
            "from os import execv",
            "eval('1')",
            "exec('x = 1')",
            "compile('1', 'x', 'eval')",
            "__import__('socket')",
            "import os\nos.system('ls')",
            "import os\nos.popen('ls')",
            "import os\nos.execv('/bin/ls', ['ls'])",
            "import os\nos.spawnlp(os.P_WAIT, 'ls', 'ls')",
            "import os\nos.posix_spawn('/bin/ls', ['ls'], {})",
            "def f():\n    import socket\n",
        ):
            with self.subTest(source=source):
                self.assertEqual(len(find_violations(source, "aiml/storage.py")), 1)

    def test_accepts_allowed_code(self) -> None:
        for source in (
            "import urllib.parse",
            "from urllib.parse import urlparse",
            "from urllib import parse",
            "import re\nre.compile('a')",
            "import os\nos.replace('a', 'b')\nos.open('a', os.O_RDONLY)",
            "from . import storage",
            "from aiml.storage import confine",
            "import json, fcntl, signal, zoneinfo, configparser",
        ):
            with self.subTest(source=source):
                self.assertEqual(find_violations(source, "aiml/storage.py"), [])

    def test_subprocess_is_allowed_only_in_gitrepo(self) -> None:
        self.assertEqual(find_violations("import subprocess", SUBPROCESS_MODULE), [])
        self.assertEqual(len(find_violations("import subprocess", "aiml/hooks.py")), 1)
        self.assertEqual(len(find_violations("import subprocess", "aiml.py")), 1)

    def test_violation_names_file_and_line(self) -> None:
        self.assertEqual(
            find_violations("import os\nimport socket\n", "aiml/x.py"), ["aiml/x.py:2: forbidden import socket"]
        )


class PackageSafetyTests(unittest.TestCase):
    def test_walk_covers_the_entry_point_and_the_package(self) -> None:
        names = [path.relative_to(REPO_ROOT).as_posix() for path in module_paths()]
        self.assertIn("aiml.py", names)
        self.assertIn("aiml/__init__.py", names)

    def test_no_module_has_a_forbidden_import_or_call(self) -> None:
        violations: List[str] = []
        for path in module_paths():
            relative = path.relative_to(REPO_ROOT).as_posix()
            violations.extend(find_violations(path.read_text(encoding="utf-8"), relative))
        self.assertEqual(violations, [])

    def test_only_gitrepo_imports_subprocess(self) -> None:
        importers = []
        for path in module_paths():
            tree = ast.parse(path.read_text(encoding="utf-8"))
            names = [alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names]
            names += [node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
            if any(name.split(".")[0] == "subprocess" for name in names):
                importers.append(path.relative_to(REPO_ROOT).as_posix())
        self.assertLessEqual(set(importers), {SUBPROCESS_MODULE})

    def test_every_module_starts_with_the_future_import(self) -> None:
        for path in module_paths():
            with self.subTest(path=path.name):
                first = path.read_text(encoding="utf-8").lstrip().splitlines()[0]
                self.assertEqual(first, "from __future__ import annotations")


class GitrepoCallSiteTests(unittest.TestCase):
    def test_one_subprocess_call_site_runs_git_without_a_shell(self) -> None:
        tree = ast.parse((PACKAGE_DIR / "gitrepo.py").read_text(encoding="utf-8"))
        calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "subprocess"
        ]
        self.assertEqual([call.func.attr for call in calls], ["Popen"])
        command = calls[0].args[0]
        self.assertIsInstance(command, ast.List)
        self.assertEqual(ast.literal_eval(command.elts[0]), "git")
        shell = [keyword.value for keyword in calls[0].keywords if keyword.arg == "shell"]
        self.assertEqual([ast.literal_eval(value) for value in shell], [False])


if __name__ == "__main__":
    unittest.main()
