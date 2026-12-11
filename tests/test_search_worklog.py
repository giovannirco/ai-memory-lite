from __future__ import annotations

import os
import unittest
from datetime import date

from aiml import worklog
from aiml.event import EventKind
from aiml.search import engine
from aiml.search.engine import search
from tests import support
from tests.worklog_fixtures import add_events, make_event, make_paths, make_worklog_config

NOW = "2026-03-10T15:00:00Z"


class WorklogSearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = support.isolate_environment(self)
        self.config = make_worklog_config(self.base)
        self.paths = make_paths(self.config)
        add_events(self.paths, "api", [make_event(EventKind.USER_PROMPT, "2026-03-10T14:00:00Z", text="Tune the pool")])
        add_events(self.paths, "web", [make_event(EventKind.USER_PROMPT, "2026-03-10T14:30:00Z", session_id="s2",
                                                  cwd="/w/web", text="Fix the footer")])
        worklog.write_task(self.paths, self.config, "api", "s1", "pgbouncer-pool",
                           "# Tune pgbouncer pool\nStatus: done\n\n## Summary\nRaised the pgbouncer pool size to 40.\n",
                           NOW)
        worklog.write_task(self.paths, self.config, "web", "s2", "footer",
                           "# Footer\nStatus: done\n\n## Summary\nThe footer links to the pgbouncer page.\n", NOW)
        worklog.write_day_file(self.paths, self.config, date(2026, 3, 10))
        day_folder = self.base / "worklog" / "2026" / "03" / "10"
        (day_folder / "hand-written.md").write_text("# Mine\npgbouncer notes\n", encoding="utf-8")
        (day_folder / "broken.md").write_text("---\nproject: api\n# pgbouncer, never closed\n", encoding="utf-8")

    def test_entries_are_this_projects_task_files_only(self) -> None:
        entries = worklog.read_task_entries(self.config, "api")
        self.assertEqual([(path, title) for path, title, _ in entries],
                         [("2026/03/10/pgbouncer-pool.md", "Tune pgbouncer pool")])
        self.assertIn("Raised the pgbouncer pool size to 40.", entries[0][2])
        self.assertNotIn("sessions:", entries[0][2])

    def test_unconfigured_has_no_entries(self) -> None:
        unconfigured = make_worklog_config(self.base, worklog_root=None)
        self.assertEqual(worklog.read_task_entries(unconfigured, "api"), [])
        self.assertEqual(engine._worklog_documents(unconfigured, "api"), [])

    def test_seam_returns_the_entries(self) -> None:
        self.assertEqual(engine._worklog_documents(self.config, "api"), worklog.read_task_entries(self.config, "api"))

    def test_search_returns_the_task_file(self) -> None:
        hits = [hit for hit in search(self.paths, self.config, "api", "pgbouncer") if hit.source == "worklog"]
        self.assertEqual([(hit.path, hit.title, hit.kind) for hit in hits],
                         [("2026/03/10/pgbouncer-pool.md", "Tune pgbouncer pool", "worklog")])
        self.assertIn("pgbouncer", hits[0].snippet.lower())

    def test_kind_filter(self) -> None:
        only = search(self.paths, self.config, "api", "pgbouncer", kinds=["worklog"])
        self.assertEqual([hit.source for hit in only], ["worklog"])
        none = search(self.paths, self.config, "api", "pgbouncer", kinds=["decision"])
        self.assertEqual([hit for hit in none if hit.source == "worklog"], [])

    def test_search_without_worklog_root_still_works(self) -> None:
        config = make_worklog_config(self.base, worklog_root=None)
        self.assertEqual([hit for hit in search(self.paths, config, "api", "pgbouncer") if hit.source == "worklog"], [])

    def test_symlinked_day_folder_is_skipped(self) -> None:
        outside = self.base / "outside" / "11"
        outside.mkdir(parents=True)
        (outside / "linked.md").write_text("---\nproject: api\n---\n# Linked\npgbouncer elsewhere\n", encoding="utf-8")
        os.symlink(str(outside), str(self.base / "worklog" / "2026" / "03" / "11"))
        self.assertEqual([path for path, _, _ in worklog.read_task_entries(self.config, "api")],
                         ["2026/03/10/pgbouncer-pool.md"])

    def test_symlinked_and_non_regular_task_files_are_skipped(self) -> None:
        outside = self.base / "outside.md"
        outside.write_text("---\nproject: api\n---\n# Outside\npgbouncer elsewhere\n", encoding="utf-8")
        day_folder = self.base / "worklog" / "2026" / "03" / "10"
        os.symlink(str(outside), str(day_folder / "linked.md"))
        os.mkfifo(str(day_folder / "pipe.md"))
        self.assertEqual([path for path, _, _ in worklog.read_task_entries(self.config, "api")],
                         ["2026/03/10/pgbouncer-pool.md"])


if __name__ == "__main__":
    unittest.main()
