from __future__ import annotations

import ast
import unittest
from pathlib import Path
from typing import List, Set

REPO_ROOT = Path(__file__).resolve().parent.parent
PACKAGE_DIR = REPO_ROOT / "aiml"
ENTRY_POINT = REPO_ROOT / "aiml.py"

FORBIDDEN_IMPORTS = frozenset(
    {
        "socket", "ssl", "http", "ftplib", "smtplib", "asyncio", "pickle", "marshal", "shelve", "ctypes",
        "importlib", "multiprocessing", "socketserver", "xmlrpc", "telnetlib", "poplib", "imaplib", "nntplib",
        "webbrowser", "pty", "platform", "uuid", "code", "runpy", "pdb",
    }
)
ALLOWED_IMPORT_ROOTS = frozenset(
    {
        "__future__", "aiml", "argparse", "configparser", "dataclasses", "datetime", "difflib", "enum", "fcntl",
        "fnmatch", "hashlib", "json", "math", "os", "pathlib", "posixpath", "re", "shlex", "signal", "stat",
        "subprocess", "sys", "tempfile", "time", "typing", "unicodedata", "urllib", "zoneinfo",
    }
)
TEST_IMPORT_ROOTS = ALLOWED_IMPORT_ROOTS | {"ast", "contextlib", "io", "multiprocessing", "tests", "unittest"}
FORBIDDEN_CALLS = frozenset({"eval", "exec", "compile", "__import__"})
FORBIDDEN_OS_NAMES = frozenset({"system", "popen", "fork", "forkpty", "startfile"})
FORBIDDEN_OS_PREFIXES = ("exec", "spawn", "posix_spawn")
SUBPROCESS_MODULE = "aiml/gitrepo.py"
STATUSLINE_COMMAND_MODULE = "aiml/statusline_command.py"
SUBPROCESS_MODULES = frozenset({SUBPROCESS_MODULE, STATUSLINE_COMMAND_MODULE})


def is_forbidden_os_name(name: str) -> bool:
    return name in FORBIDDEN_OS_NAMES or name.startswith(FORBIDDEN_OS_PREFIXES)


def import_violation(module: str, names: List[str], relative_path: str, is_from: bool = False) -> str:
    root = module.split(".")[0]
    if root in FORBIDDEN_IMPORTS:
        return "forbidden import " + module
    if root not in ALLOWED_IMPORT_ROOTS:
        return "import outside the standard library allowlist " + module
    if root == "subprocess" and relative_path not in SUBPROCESS_MODULES:
        return "subprocess imported outside " + " and ".join(sorted(SUBPROCESS_MODULES))
    if root == "subprocess" and is_from:
        return "names imported from subprocess hide the call site"
    if root == "urllib" and module != "urllib.parse" and not (module == "urllib" and names == ["parse"]):
        return "forbidden import " + module
    if module == "os" and any(is_forbidden_os_name(name) for name in names):
        return "forbidden import from os"
    return ""


def module_aliases(tree: ast.AST, module: str) -> Set[str]:
    aliases = {module}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            aliases.update(alias.asname for alias in node.names if alias.name == module and alias.asname)
    return aliases


def import_roots(tree: ast.AST) -> Set[str]:
    roots: Set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".")[0])
    return roots


def subprocess_calls(tree: ast.AST) -> List[ast.Call]:
    aliases = module_aliases(tree, "subprocess")
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id in aliases
    ]
    return sorted(calls, key=lambda call: (call.lineno, call.col_offset))


def os_getattr_violation(node: ast.Call, os_names: Set[str]) -> str:
    if not (isinstance(node.func, ast.Name) and node.func.id == "getattr" and node.args):
        return ""
    if not (isinstance(node.args[0], ast.Name) and node.args[0].id in os_names):
        return ""
    if len(node.args) < 2 or not isinstance(node.args[1], ast.Constant) or not isinstance(node.args[1].value, str):
        return "dynamic getattr on os"
    if is_forbidden_os_name(node.args[1].value):
        return "forbidden getattr os." + node.args[1].value
    return ""


def find_violations(source: str, relative_path: str) -> List[str]:
    found: List[str] = []
    tree = ast.parse(source, filename=relative_path)
    os_names = module_aliases(tree, "os")
    for node in ast.walk(tree):
        problem = ""
        if isinstance(node, ast.Import):
            problems = [import_violation(alias.name, [], relative_path) for alias in node.names]
            problem = next((item for item in problems if item), "")
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            problem = import_violation(node.module, [alias.name for alias in node.names], relative_path, is_from=True)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in FORBIDDEN_CALLS:
            problem = "forbidden call " + node.func.id
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in os_names
            and is_forbidden_os_name(node.func.attr)
        ):
            problem = "forbidden call os." + node.func.attr
        elif isinstance(node, ast.Call):
            problem = os_getattr_violation(node, os_names)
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

    def test_flags_calls_through_an_alias_or_getattr(self) -> None:
        for source in (
            "import os as o\no.system('ls')",
            "import os as o\no.execv('/bin/ls', ['ls'])",
            "import os\ngetattr(os, 'system')('ls')",
            "import os as o\ngetattr(o, 'popen')('ls')",
            "import os\nname = 'system'\ngetattr(os, name)('ls')",
        ):
            with self.subTest(source=source):
                self.assertEqual(len(find_violations(source, "aiml/storage.py")), 1)

    def test_flags_modules_that_start_processes_or_run_code(self) -> None:
        for module in ("platform", "uuid", "code", "runpy", "pdb", "multiprocessing"):
            with self.subTest(module=module):
                self.assertEqual(len(find_violations("import " + module, "aiml/storage.py")), 1)
                self.assertEqual(len(find_violations("from " + module + " import x", "aiml/storage.py")), 1)

    def test_flags_imports_outside_the_standard_library_allowlist(self) -> None:
        for source in ("import requests", "from yaml import safe_load", "import numpy as np", "import zlib"):
            with self.subTest(source=source):
                self.assertEqual(len(find_violations(source, "aiml/storage.py")), 1)

    def test_gitrepo_may_not_import_names_from_subprocess(self) -> None:
        for source in ("from subprocess import Popen", "from subprocess import run as go"):
            with self.subTest(source=source):
                self.assertEqual(len(find_violations(source, SUBPROCESS_MODULE)), 1)
        self.assertEqual(find_violations("import subprocess as sp", SUBPROCESS_MODULE), [])

    def test_subprocess_is_allowed_only_in_gitrepo(self) -> None:
        self.assertEqual(find_violations("import subprocess", SUBPROCESS_MODULE), [])
        self.assertEqual(find_violations("import subprocess", STATUSLINE_COMMAND_MODULE), [])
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
        self.assertLessEqual(set(importers), SUBPROCESS_MODULES)

    def test_tests_import_only_the_standard_library_and_the_project(self) -> None:
        outside: List[str] = []
        for path in sorted((REPO_ROOT / "tests").rglob("*.py")):
            relative = path.relative_to(REPO_ROOT).as_posix()
            for root in import_roots(ast.parse(path.read_text(encoding="utf-8"))):
                if root not in TEST_IMPORT_ROOTS:
                    outside.append(relative + ": " + root)
        self.assertEqual(outside, [])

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

    def test_calls_through_a_subprocess_alias_are_counted(self) -> None:
        tree = ast.parse("import subprocess as sp\nsp.run(['git'])\nsp.Popen(['git'])\n")
        self.assertEqual([call.func.attr for call in subprocess_calls(tree)], ["run", "Popen"])

    def test_the_status_line_command_has_one_call_site_without_a_shell(self) -> None:
        tree = ast.parse((REPO_ROOT / STATUSLINE_COMMAND_MODULE).read_text(encoding="utf-8"))
        calls = subprocess_calls(tree)
        self.assertEqual([call.func.attr for call in calls], ["Popen"])
        command = calls[0].args[0]
        self.assertIsInstance(command, ast.List)
        self.assertEqual(len(command.elts), 1)
        keywords = {keyword.arg: ast.literal_eval(keyword.value) for keyword in calls[0].keywords
                    if keyword.arg in ("shell", "start_new_session")}
        self.assertEqual(keywords, {"shell": False, "start_new_session": True})

    def test_gitrepo_has_one_call_site_counting_aliases(self) -> None:
        tree = ast.parse((PACKAGE_DIR / "gitrepo.py").read_text(encoding="utf-8"))
        self.assertEqual([call.func.attr for call in subprocess_calls(tree)], ["Popen"])


if __name__ == "__main__":
    unittest.main()
