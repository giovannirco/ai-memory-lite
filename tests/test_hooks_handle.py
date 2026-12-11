from __future__ import annotations

import dataclasses
import json
import os
from pathlib import Path
from typing import Any, List
from unittest import mock

from aiml import capture, health, hooks
from aiml.adapters.base import apply_changes
from aiml.adapters.claude_code import ClaudeCodeAdapter
from aiml.brief import UNTRUSTED_CLOSE, UNTRUSTED_OPEN, BriefInputs, compose_brief
from aiml.config import ProjectSettings, RedactPattern
from aiml.event import EventKind, parse_ts
from aiml.handoff import Handoff, HandoffError, list_open, write_open
from aiml.hooks import HookResult, handle_event
from aiml.storage import ensure_memory_root, update_json
from tests import support
from tests.builders import SID, MemoryCase, ev

PAGE = "projects/api/sessions/2026-12-10-sess-000.md"
TOOL_DIR = Path(__file__).resolve().parent.parent
OUTDATED_LINE = ("ai-memory-lite: the install is older than this version of the tool. "
                 "Run aiml install --agent claude-code again.")


def waiting(session_id: str = "earlier", updated: str = "2026-12-10T13:00:00Z", summary: str = "") -> Handoff:
    return Handoff(id="auto-" + session_id, project_key="api", session_id=session_id, agent="claude-code",
                   kind="auto", created="2026-12-10T12:00:00Z", updated=updated,
                   summary=summary or "Session focused on: fix the login timeout", open_questions=(),
                   next_steps=(), files_touched=())


class HandleEventTests(MemoryCase):
    def send(self, kind: EventKind, ts: str = "2026-12-10T14:00:00Z", cwd: Any = None, session_id: str = SID,
             **fields: Any) -> HookResult:
        return handle_event(ev(kind, ts, session_id=session_id, cwd=str(cwd or self.repo), **fields), self.config)

    def events(self) -> List[Any]:
        return capture.read_events(self.paths, "api", SID)

    def page(self) -> str:
        return (self.root / PAGE).read_text(encoding="utf-8")

    def tree(self) -> List[str]:
        return sorted(str(path) for path in self.root.rglob("*"))

    def test_uncaptured_repo_writes_nothing(self) -> None:
        self.config = self.make_config(capture_roots=())
        self.assertEqual(self.send(EventKind.SESSION_START, source="startup"), HookResult())
        self.assertEqual(self.send(EventKind.USER_PROMPT, text="hello"), HookResult())
        self.assertEqual(self.tree(), [])

    def test_marker_excluded_session_is_only_noted(self) -> None:
        private = self.make_repo("private", {"capture": False})
        self.assertEqual(self.send(EventKind.SESSION_START, cwd=private, source="startup"), HookResult())
        self.send(EventKind.USER_PROMPT, cwd=private, text="hello")
        self.assertEqual((self.paths.state_dir() / "skipped-sessions.txt").read_text(encoding="utf-8"), SID + "\n")
        self.assertEqual(capture.list_project_keys(self.paths), [])
        self.assertFalse(self.paths.session_state_file(SID).exists())

    def test_first_event_need_not_be_session_start(self) -> None:
        self.config = self.make_config(redact_extra_patterns=(RedactPattern("ticket", r"TICKET-\d+"),))
        self.assertEqual(self.send(EventKind.USER_PROMPT, text="see TICKET-4411"), HookResult())
        raw = self.paths.raw_file("api", SID).read_text(encoding="utf-8")
        self.assertIn("[REDACTED:ticket]", raw)
        self.assertNotIn("TICKET-4411", raw)
        state = json.loads(self.paths.session_state_file(SID).read_text(encoding="utf-8"))
        self.assertEqual((state["project_key"], state["repo_root"]), ("api", str(self.repo)))
        self.assertIn("local/", (self.root / ".gitignore").read_text(encoding="utf-8"))

    def test_first_event_writes_project_meta_once(self) -> None:
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="hello")
        meta = self.root / "projects" / "api" / "_meta.md"
        self.assertEqual(meta.read_text(encoding="utf-8"),
                         "---\ntitle: api\nidentity_source: folder\ncreated: 2026-12-10T14:01:00Z\n---\n")
        self.send(EventKind.USER_PROMPT, "2026-12-11T09:00:00Z", session_id="sess-0002", text="next day")
        self.assertIn("created: 2026-12-10T14:01:00Z", meta.read_text(encoding="utf-8"))

    def test_state_written_by_another_process_is_not_overwritten(self) -> None:
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="hello")
        state_file = self.paths.session_state_file(SID)

        def interfere(*args: Any, **kwargs: Any) -> str:
            update_json(state_file, {"worklog_task": "2026/12/10/fix-login.md"})
            return ""

        with mock.patch("aiml.hooks.compose_brief", side_effect=interfere):
            self.send(EventKind.SESSION_START, "2026-12-10T14:02:00Z", source="resume")
        state = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertEqual((state["project_key"], state["worklog_task"], state["brief_shown"]),
                         ("api", "2026/12/10/fix-login.md", True))

    def test_stop_writes_page_and_handoff(self) -> None:
        self.send(EventKind.SESSION_START, "2026-12-10T14:00:00Z", source="startup")
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="fix the login timeout")
        self.send(EventKind.TOOL_RESULT, "2026-12-10T14:02:00Z", tool="Edit", tool_ok=True,
                  file_path=str(self.repo / "src" / "login.py"))
        result = self.send(EventKind.ASSISTANT_TEXT, "2026-12-10T14:04:00Z", text="Done.")
        self.assertEqual(result, HookResult())
        for part in ("title: fix the login timeout", "- src/login.py", "## Last reply\nDone."):
            self.assertIn(part, self.page())
        handoff = list_open(self.paths, "api")[0]
        self.assertEqual((handoff.id, handoff.updated), ("auto-sess-0001", "2026-12-10T14:04:00Z"))

    def test_stop_without_text_still_rewrites_page(self) -> None:
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="hello")
        self.send(EventKind.ASSISTANT_TEXT, "2026-12-10T14:02:00Z")
        self.assertIn("1. hello", self.page())
        self.assertNotIn("## Last reply", self.page())

    def test_housekeeping_reply_is_kept_out_of_page_and_handoff(self) -> None:
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="fix it")
        self.send(EventKind.ASSISTANT_TEXT, "2026-12-10T14:02:00Z", text="Real answer.")
        result = self.send(EventKind.ASSISTANT_TEXT, "2026-12-10T14:03:00Z", text="Work log updated.",
                           stop_hook_active=True)
        self.assertIsNone(result.block_stop_reason)
        self.assertEqual(len(self.events()), 3)
        self.assertIn("## Last reply\nReal answer.", self.page())
        self.assertNotIn("Work log updated.", self.page())
        self.assertTrue(list_open(self.paths, "api")[0].summary.endswith("Latest assistant response: Real answer."))

    def test_subagent_events_are_stored_but_do_not_shape_the_page(self) -> None:
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="outer")
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:02:00Z", text="inner", subagent_id="agent-1")
        self.send(EventKind.ASSISTANT_TEXT, "2026-12-10T14:03:00Z", text="Done.")
        self.assertEqual(len(self.events()), 3)
        self.assertNotIn("inner", self.page())

    def test_session_stays_in_its_project_when_cwd_changes(self) -> None:
        web = self.make_repo("web")
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="start in api")
        self.send(EventKind.TOOL_RESULT, "2026-12-10T14:02:00Z", cwd=web, tool="Bash", tool_ok=True)
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:03:00Z", cwd=self.tmp, text="now outside every root")
        self.send(EventKind.ASSISTANT_TEXT, "2026-12-10T14:04:00Z", cwd=web, text="Done.")
        self.assertEqual(capture.list_project_keys(self.paths), ["api"])
        self.assertEqual(len(self.events()), 4)
        self.assertFalse((self.root / "projects" / "web").exists())

    def test_ignored_path_is_dropped(self) -> None:
        vault = self.make_repo("vault", {"ignore_paths": ["secrets/**"]})
        self.send(EventKind.TOOL_RESULT, cwd=vault, tool="Read", tool_ok=True, text="KEY",
                  file_path=str(vault / "secrets" / "key.pem"))
        self.send(EventKind.TOOL_RESULT, cwd=vault, tool="Read", tool_ok=True, file_path=str(vault / "src" / "a.py"))
        stored = capture.read_events(self.paths, "vault", SID)
        self.assertEqual([event.file_path.endswith("a.py") for event in stored], [True])

    def test_session_start_claims_a_handoff_and_injects_the_brief(self) -> None:
        write_open(self.paths, waiting())
        result = self.send(EventKind.SESSION_START, source="startup")
        self.assertIn("Session focused on: fix the login timeout", result.inject)
        self.assertEqual((result.inject.count(UNTRUSTED_OPEN), result.inject.count(UNTRUSTED_CLOSE)), (1, 1))
        self.assertEqual(list_open(self.paths, "api"), [])
        self.assertTrue((self.paths.handoffs_claimed_dir("api") / "auto-earlier.md").is_file())
        self.assertTrue(json.loads(self.paths.session_state_file(SID).read_text(encoding="utf-8"))["brief_shown"])

    def test_resumed_session_does_not_claim_its_own_handoff(self) -> None:
        write_open(self.paths, waiting(session_id=SID))
        for source in ("resume", "fork"):
            self.assertIsNone(self.send(EventKind.SESSION_START, source=source).inject)
        self.assertEqual(len(list_open(self.paths, "api")), 1)

    def test_parallel_session_is_not_robbed(self) -> None:
        write_open(self.paths, waiting(updated="2026-12-10T13:55:00Z"))
        self.assertIsNone(self.send(EventKind.SESSION_START, "2026-12-10T14:00:00Z", source="startup").inject)
        self.assertEqual(len(list_open(self.paths, "api")), 1)

    def test_handoff_stays_open_when_brief_fails(self) -> None:
        write_open(self.paths, waiting())
        with mock.patch("aiml.hooks.compose_brief", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.send(EventKind.SESSION_START, source="startup")
        self.assertEqual(len(list_open(self.paths, "api")), 1)

    def test_a_failed_handoff_selection_still_sends_the_health_lines(self) -> None:
        ensure_memory_root(self.paths)
        health.log_error(self.paths, "hook:stop", ValueError("boom"))
        with mock.patch("aiml.hooks.select_for_session", side_effect=PermissionError("open/ is unreadable")):
            result = self.send(EventKind.SESSION_START, source="startup")
        self.assertIn("ai-memory-lite: 2 hook error(s) since the last brief.", result.inject)
        self.assertIn("open/ is unreadable", self.paths.errors_log().read_text(encoding="utf-8"))

    def test_an_outdated_install_adds_one_health_line(self) -> None:
        adapter = ClaudeCodeAdapter(home=self.home, policy_files=[])
        apply_changes(adapter.plan_install(TOOL_DIR, Path("/usr/bin/python3"), self.config))
        self.assertNotIn(OUTDATED_LINE, self.send(EventKind.SESSION_START, source="startup").inject or "")
        manifest = json.loads(adapter.manifest_path.read_text(encoding="utf-8"))
        manifest["files"][0]["sha256"] = ["0" * 64]
        adapter.manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        result = self.send(EventKind.SESSION_START, "2026-12-10T15:00:00Z", source="startup")
        self.assertEqual((result.inject or "").count(OUTDATED_LINE), 1)

    def test_broken_entries_in_open_handoffs_do_not_stop_the_brief(self) -> None:
        write_open(self.paths, waiting())
        open_dir = self.paths.handoffs_open_dir("api")
        (open_dir / "zz-broken.md").mkdir()
        locked = open_dir / "auto-locked.md"
        locked.write_text("x", encoding="utf-8")
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o600)
        result = self.send(EventKind.SESSION_START, source="startup")
        self.assertIn("Session focused on: fix the login timeout", result.inject)
        self.assertIn("ai-memory-lite: 2 hook error(s) since the last brief.", result.inject)

    def test_the_claim_comes_after_errors_are_marked_seen_and_the_brief_is_recorded(self) -> None:
        ensure_memory_root(self.paths)
        health.log_error(self.paths, "hook:stop", ValueError("boom"))
        write_open(self.paths, waiting())
        seen: List[Any] = []

        def record(paths: Any, handoff: Handoff) -> bool:
            state = json.loads(self.paths.session_state_file(SID).read_text(encoding="utf-8"))
            seen.append((health.read_new_errors(self.paths), state.get("brief_shown")))
            return True

        with mock.patch("aiml.hooks.claim", side_effect=record):
            result = self.send(EventKind.SESSION_START, source="startup")
        self.assertEqual(seen, [(0, True)])
        self.assertIn("Session focused on: fix the login timeout", result.inject)

    def test_a_failed_claim_is_logged_and_the_brief_goes_out_without_the_handoff(self) -> None:
        write_open(self.paths, waiting())
        with mock.patch("aiml.hooks.claim", side_effect=PermissionError("claimed/ is read-only")):
            result = self.send(EventKind.SESSION_START, source="startup")
        self.assertIsNone(result.inject)
        self.assertIn("claimed/ is read-only", self.paths.errors_log().read_text(encoding="utf-8"))
        self.assertEqual(len(list_open(self.paths, "api")), 1)

    def test_a_lost_claim_falls_through_to_the_next_handoff(self) -> None:
        write_open(self.paths, waiting("newer", "2026-12-10T13:30:00Z", "Session focused on: the newer one"))
        write_open(self.paths, waiting("older", "2026-12-10T13:00:00Z", "Session focused on: the older one"))
        real_claim = hooks.claim

        def lose_the_newer(paths: Any, handoff: Handoff) -> bool:
            return False if handoff.id == "auto-newer" else real_claim(paths, handoff)

        with mock.patch("aiml.hooks.claim", side_effect=lose_the_newer):
            result = self.send(EventKind.SESSION_START, source="startup")
        self.assertIn("the older one", result.inject)
        self.assertNotIn("the newer one", result.inject)
        self.assertEqual([handoff.id for handoff in list_open(self.paths, "api")], ["auto-newer"])

    def test_the_fall_through_tries_a_bounded_number_of_handoffs(self) -> None:
        for number in range(hooks.HANDOFF_ATTEMPTS + 2):
            write_open(self.paths, waiting(f"other{number}", f"2026-12-10T13:{number:02d}:00Z"))
        with mock.patch("aiml.hooks.claim", return_value=False) as claim:
            self.assertIsNone(self.send(EventKind.SESSION_START, source="startup").inject)
        self.assertEqual(claim.call_count, hooks.HANDOFF_ATTEMPTS)

    def test_lost_claim_injects_no_handoff(self) -> None:
        write_open(self.paths, waiting())
        with mock.patch("aiml.hooks.claim", return_value=False):
            self.assertIsNone(self.send(EventKind.SESSION_START, source="startup").inject)

    def test_compact_start_injects_the_recap_and_claims_nothing(self) -> None:
        write_open(self.paths, waiting())
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="prompt A")
        self.send(EventKind.ASSISTANT_TEXT, "2026-12-10T14:02:00Z", text="reply A")
        self.send(EventKind.PRE_COMPACT, "2026-12-10T14:30:00Z", source="auto")
        result = self.send(EventKind.SESSION_START, "2026-12-10T14:30:05Z", source="compact")
        self.assertTrue(result.inject.startswith("ai-memory-lite: recap of session sess-000"))
        self.assertIn("prompt A", result.inject)
        self.assertEqual(sorted(handoff.id for handoff in list_open(self.paths, "api")),
                         ["auto-earlier", "auto-sess-0001"])

    def test_reload_context_prompt_gets_the_recap(self) -> None:
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="hello there")
        self.send(EventKind.ASSISTANT_TEXT, "2026-12-10T14:02:00Z", text="hi")
        result = self.send(EventKind.USER_PROMPT, "2026-12-10T14:03:00Z", text="  Reload Context, then continue")
        self.assertIn("hello there", result.inject)
        self.assertNotIn("Reload Context", result.inject)
        for other in ("can you reload context later?", "reload contexts"):
            self.assertIsNone(self.send(EventKind.USER_PROMPT, "2026-12-10T14:04:00Z", text=other).inject)

    def test_ordinary_prompts_never_read_the_raw_file(self) -> None:
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="hello there")
        with mock.patch("aiml.hooks.capture.read_events", side_effect=AssertionError("read")):
            self.assertIsNone(self.send(EventKind.USER_PROMPT, "2026-12-10T14:02:00Z", text="carry on").inject)
        self.assertEqual([event.text for event in self.events()], ["hello there", "carry on"])

    def test_the_recap_leaves_out_the_reload_prompt_itself(self) -> None:
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="hello there")
        result = self.send(EventKind.USER_PROMPT, "2026-12-10T14:03:00Z", text="reload context")
        self.assertIn("hello there", result.inject)
        self.assertNotIn("reload context", result.inject.lower().replace("ai-memory-lite: recap", ""))

    def test_hook_error_shows_in_the_next_brief_once(self) -> None:
        ensure_memory_root(self.paths)
        health.log_error(self.paths, "hook:stop", ValueError("boom"))
        first = self.send(EventKind.SESSION_START, source="startup")
        self.assertIn("ai-memory-lite: 1 hook error(s) since the last brief.", first.inject)
        self.assertNotIn(UNTRUSTED_OPEN, first.inject)
        self.assertIsNone(self.send(EventKind.SESSION_START, session_id="sess-0002", source="startup").inject)

    def test_injection_never_exceeds_the_hard_cap(self) -> None:
        self.config = self.make_config(brief_max_chars=9500)
        write_open(self.paths, waiting(summary="s" * 50000))
        result = self.send(EventKind.SESSION_START, source="startup")
        self.assertLessEqual(len(result.inject), 9500)
        self.assertTrue(result.inject.endswith(UNTRUSTED_CLOSE))

    def test_raw_files_are_pruned_only_when_configured(self) -> None:
        with mock.patch("aiml.hooks.capture.prune_raw", return_value=0) as prune:
            self.send(EventKind.SESSION_START, source="startup")
            prune.assert_not_called()
            self.config = self.make_config(raw_retention_days=30)
            self.send(EventKind.SESSION_START, session_id="sess-0002", source="startup")
            prune.assert_called_once()

    def test_project_is_resolved_before_the_cwd_is_redacted(self) -> None:
        self.config = self.make_config(redact_extra_patterns=(RedactPattern("ticket", r"TICKET-\d+"),))
        ticket = self.make_repo("TICKET-4411")
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", cwd=ticket, text="hello")
        self.send(EventKind.ASSISTANT_TEXT, "2026-12-10T14:02:00Z", cwd=ticket, text="Done.")
        self.assertEqual(capture.list_project_keys(self.paths), ["ticket-4411"])
        stored = capture.read_events(self.paths, "ticket-4411", SID)
        self.assertEqual(len(stored), 2)
        self.assertTrue(all("[REDACTED:ticket]" in event.cwd for event in stored))
        self.assertNotIn("TICKET-4411", self.paths.raw_file("ticket-4411", SID).read_text(encoding="utf-8"))

    def test_handoff_left_out_of_a_small_brief_stays_open(self) -> None:
        self.config = self.make_config(brief_max_chars=1500)
        steps = tuple("step %d of the long plan" % number + " x" * 40 for number in range(20))
        write_open(self.paths, dataclasses.replace(waiting(), next_steps=steps))

        def brief_without_handoff(inputs: BriefInputs, max_chars: int) -> str:
            return compose_brief(dataclasses.replace(inputs, handoff=None), max_chars)

        with mock.patch("aiml.hooks.compose_brief", side_effect=brief_without_handoff):
            result = self.send(EventKind.SESSION_START, source="startup")
        self.assertIsNone(result.inject)
        self.assertEqual([handoff.id for handoff in list_open(self.paths, "api")], ["auto-earlier"])
        self.assertFalse((self.paths.handoffs_claimed_dir("api") / "auto-earlier.md").exists())
        self.assertTrue(json.loads(self.paths.session_state_file(SID).read_text(encoding="utf-8"))["brief_shown"])

    def test_refused_handoff_is_logged_and_the_event_still_captured(self) -> None:
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="fix it")
        with mock.patch("aiml.hooks.write_open", side_effect=HandoffError("invalid handoff id")):
            result = self.send(EventKind.ASSISTANT_TEXT, "2026-12-10T14:02:00Z", text="Done.")
        self.assertEqual(result, HookResult())
        self.assertEqual(len(self.events()), 2)
        self.assertIn("## Last reply\nDone.", self.page())
        brief = self.send(EventKind.SESSION_START, session_id="sess-0002", source="startup")
        self.assertIn("ai-memory-lite: 1 hook error(s) since the last brief.", brief.inject)

    def test_marker_excluded_session_stays_excluded_after_moving(self) -> None:
        private = self.make_repo("private", {"capture": False})
        self.send(EventKind.SESSION_START, "2026-12-10T14:00:00Z", cwd=private, source="startup")
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", cwd=private, text="private work")
        self.assertEqual(self.send(EventKind.USER_PROMPT, "2026-12-10T14:02:00Z", text="moved"), HookResult())
        self.send(EventKind.ASSISTANT_TEXT, "2026-12-10T14:03:00Z", text="Done.")
        self.assertEqual(capture.list_project_keys(self.paths), [])
        self.assertFalse(self.paths.session_state_file(SID).exists())

    def test_marker_excluded_session_without_start_stays_excluded(self) -> None:
        private = self.make_repo("private", {"capture": False})
        self.assertEqual(self.send(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", cwd=private, text="private"),
                         HookResult())
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:02:00Z", text="moved")
        self.assertEqual(capture.list_project_keys(self.paths), [])
        self.assertFalse(self.paths.session_state_file(SID).exists())

    def test_session_moving_into_a_captured_repo_is_captured_from_there(self) -> None:
        self.send(EventKind.SESSION_START, "2026-12-10T14:00:00Z", cwd=self.tmp, source="startup")
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", cwd=self.tmp, text="outside")
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:02:00Z", text="inside")
        self.assertEqual(capture.list_project_keys(self.paths), ["api"])
        self.assertEqual([event.text for event in self.events()], ["inside"])

    def test_failed_prune_still_captures_and_briefs(self) -> None:
        self.config = self.make_config(raw_retention_days=30)
        write_open(self.paths, waiting())
        for number, error in enumerate((FileNotFoundError("gone"), PermissionError("denied"))):
            session_id = "sess-000%d" % (number + 1)
            with mock.patch("aiml.hooks.capture.prune_raw", side_effect=error):
                write_open(self.paths, waiting(session_id="earlier%d" % number))
                result = self.send(EventKind.SESSION_START, session_id=session_id, source="startup")
            self.assertIn("Session focused on: fix the login timeout", result.inject)
            self.assertEqual(len(capture.read_events(self.paths, "api", session_id)), 1)
        self.assertIn(" hook:prune PermissionError: denied", self.paths.errors_log().read_text(encoding="utf-8"))

    def test_prune_never_removes_the_current_session(self) -> None:
        self.config = self.make_config(raw_retention_days=30)
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="long ago")
        raw = self.paths.raw_file("api", SID)
        stamp = parse_ts("2026-12-10T14:00:00Z").timestamp() - 60 * 86400
        os.utime(raw, (stamp, stamp))
        self.send(EventKind.SESSION_START, "2026-12-10T14:05:00Z", source="resume")
        self.assertEqual(len(self.events()), 2)

    def test_subagent_reply_never_reaches_the_turn_check(self) -> None:
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="fix it")
        with mock.patch("aiml.hooks._after_turn", return_value="blocked") as after_turn:
            result = self.send(EventKind.ASSISTANT_TEXT, "2026-12-10T14:02:00Z", text="inner", subagent_id="agent-1")
            self.assertIsNone(result.block_stop_reason)
            after_turn.assert_not_called()
            result = self.send(EventKind.ASSISTANT_TEXT, "2026-12-10T14:03:00Z", text="Done.")
            self.assertEqual(result.block_stop_reason, "blocked")

    def test_concurrent_first_event_uses_the_project_already_stored(self) -> None:
        web = self.make_repo("web")
        state_file = self.paths.session_state_file(SID)
        real_ensure = ensure_memory_root

        def interfere(paths: Any) -> None:
            real_ensure(paths)
            update_json(state_file, {"project_key": "web", "repo_root": str(web)})

        with mock.patch("aiml.hooks.ensure_memory_root", side_effect=interfere):
            self.send(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="hello")
        state = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertEqual((state["project_key"], state["repo_root"]), ("web", str(web)))
        self.assertEqual(len(capture.read_events(self.paths, "web", SID)), 1)
        self.assertFalse(self.paths.raw_file("api", SID).exists())

    def test_moving_into_an_excluded_repo_captures_nothing_there(self) -> None:
        private = self.make_repo("private", {"capture": False})
        write_open(self.paths, waiting())
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="before")
        for kind, fields in ((EventKind.SESSION_START, {"source": "resume"}),
                             (EventKind.USER_PROMPT, {"text": "private prompt"}),
                             (EventKind.TOOL_RESULT, {"tool": "Read", "tool_ok": True}),
                             (EventKind.ASSISTANT_TEXT, {"text": "private reply"}),
                             (EventKind.SESSION_END, {})):
            self.assertEqual(self.send(kind, "2026-12-10T14:02:00Z", cwd=private, **fields), HookResult())
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:03:00Z", text="after")
        self.send(EventKind.ASSISTANT_TEXT, "2026-12-10T14:04:00Z", text="Done.")
        self.assertEqual([event.text for event in self.events()], ["before", "after", "Done."])
        self.assertNotIn("private", self.page())
        self.assertEqual(capture.list_project_keys(self.paths), ["api"])
        self.assertEqual([handoff.id for handoff in list_open(self.paths, "api")], ["auto-earlier", "auto-sess-0001"])

    def test_excluded_repo_nested_in_a_captured_one_captures_nothing(self) -> None:
        nested = support.make_git_repo(self.repo / "vendor" / "inner")
        (nested / ".ai-memory-lite.json").write_text(json.dumps({"capture": False}), encoding="utf-8")
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="outer")
        self.assertEqual(self.send(EventKind.USER_PROMPT, "2026-12-10T14:02:00Z", cwd=nested, text="inner"),
                         HookResult())
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:03:00Z", cwd=self.repo / "vendor", text="vendor")
        self.assertEqual([event.text for event in self.events()], ["outer", "vendor"])

    def make_private(self, path: Any) -> Any:
        private = support.make_git_repo(path)
        (private / ".ai-memory-lite.json").write_text(json.dumps({"capture": False}), encoding="utf-8")
        (private / "notes.md").write_text("PRIVATE CONTENT", encoding="utf-8")
        return private

    def test_tool_result_from_an_excluded_repo_is_dropped(self) -> None:
        private = self.make_private(self.work / "private")
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="look around")
        result = self.send(EventKind.TOOL_RESULT, "2026-12-10T14:02:00Z", tool="Read", tool_ok=True,
                           text="PRIVATE CONTENT", file_path=str(private / "notes.md"))
        self.assertEqual(result, HookResult())
        self.send(EventKind.ASSISTANT_TEXT, "2026-12-10T14:03:00Z", text="Done.")
        self.assertEqual([event.kind for event in self.events()], [EventKind.USER_PROMPT, EventKind.ASSISTANT_TEXT])
        self.assertNotIn("PRIVATE CONTENT", self.paths.raw_file("api", SID).read_text(encoding="utf-8"))
        self.assertNotIn("notes.md", self.page())

    def test_relative_path_into_a_nested_excluded_repo_is_dropped(self) -> None:
        self.make_private(self.repo / "vendor" / "inner")
        self.send(EventKind.TOOL_RESULT, "2026-12-10T14:02:00Z", tool="Read", tool_ok=True,
                  text="PRIVATE CONTENT", file_path="vendor/inner/notes.md")
        self.assertEqual(self.events(), [])

    def test_path_through_a_symlink_into_an_excluded_repo_is_dropped(self) -> None:
        private = self.make_private(self.tmp / "elsewhere" / "private")
        (self.repo / "link").symlink_to(private)
        self.send(EventKind.TOOL_RESULT, "2026-12-10T14:02:00Z", tool="Read", tool_ok=True,
                  text="PRIVATE CONTENT", file_path=str(self.repo / "link" / "notes.md"))
        self.assertEqual(self.events(), [])

    def test_tool_result_in_the_captured_repo_is_kept(self) -> None:
        (self.repo / "src").mkdir()
        (self.repo / "src" / "a.py").write_text("x = 1", encoding="utf-8")
        for file_path in (str(self.repo / "src" / "a.py"), "src/a.py", str(self.tmp / "missing" / "b.py")):
            self.send(EventKind.TOOL_RESULT, "2026-12-10T14:02:00Z", tool="Read", tool_ok=True, file_path=file_path)
        self.assertEqual(len(self.events()), 3)

    def test_session_outside_the_roots_never_reads_the_skipped_list(self) -> None:
        ensure_memory_root(self.paths)
        (self.paths.state_dir() / "skipped-sessions.txt").mkdir()
        with mock.patch("aiml.hooks.health.is_skipped_session", wraps=health.is_skipped_session) as is_skipped:
            for number in range(3):
                self.send(EventKind.USER_PROMPT, "2026-12-10T14:0%d:00Z" % number, cwd=self.tmp, text="outside")
            is_skipped.assert_not_called()
        self.assertEqual(health.read_new_errors(self.paths), 0)

    def test_dot_dot_through_a_missing_folder_into_an_excluded_repo_is_dropped(self) -> None:
        self.make_private(self.repo / "vendor" / "inner")
        self.send(EventKind.TOOL_RESULT, "2026-12-10T14:02:00Z", tool="Read", tool_ok=True,
                  text="PRIVATE CONTENT", file_path="vendor/x/../inner/notes.md")
        self.assertEqual(self.events(), [])

    def test_deleted_file_in_an_excluded_repo_is_dropped(self) -> None:
        private = self.make_private(self.work / "private")
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="look around")
        self.send(EventKind.TOOL_RESULT, "2026-12-10T14:02:00Z", tool="Read", tool_ok=True,
                  text="PRIVATE CONTENT", file_path=str(private / "gone" / "deleted.md"))
        self.assertEqual([event.kind for event in self.events()], [EventKind.USER_PROMPT])

    def with_projects(self, entries: Any) -> None:
        self.config = self.make_config(projects=entries)

    def test_config_excluded_session_is_only_noted_and_stays_excluded(self) -> None:
        private = self.make_repo("private")
        self.with_projects({private: ProjectSettings(project=None, capture=False, ignore_paths=())})
        self.assertEqual(self.send(EventKind.SESSION_START, cwd=private, source="startup"), HookResult())
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", cwd=private, text="private work")
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:02:00Z", text="moved")
        self.assertEqual((self.paths.state_dir() / "skipped-sessions.txt").read_text(encoding="utf-8"), SID + "\n")
        self.assertEqual(capture.list_project_keys(self.paths), [])

    def test_capture_is_off_when_either_the_config_or_the_marker_says_so(self) -> None:
        by_marker = self.make_repo("by-marker", {"capture": False})
        by_config = self.make_repo("by-config", {"capture": True})
        self.with_projects({by_marker: ProjectSettings(project=None, capture=True, ignore_paths=()),
                            by_config: ProjectSettings(project=None, capture=False, ignore_paths=())})
        for number, repo in enumerate((by_marker, by_config)):
            self.send(EventKind.USER_PROMPT, cwd=repo, session_id="sess-%04d" % (number + 10), text="private")
        self.assertEqual(capture.list_project_keys(self.paths), [])

    def test_config_cannot_turn_capture_on_outside_the_capture_roots(self) -> None:
        outside = support.make_git_repo(self.tmp / "outside")
        self.with_projects({outside: ProjectSettings(project="Outside", capture=True, ignore_paths=())})
        self.assertEqual(self.send(EventKind.USER_PROMPT, cwd=outside, text="hello"), HookResult())
        self.assertEqual(self.tree(), [])

    def test_config_names_the_captured_project(self) -> None:
        self.with_projects({self.repo: ProjectSettings(project="Payments", capture=None, ignore_paths=())})
        self.send(EventKind.USER_PROMPT, text="hello")
        self.assertEqual(capture.list_project_keys(self.paths), ["payments"])

    def test_moving_into_a_config_excluded_repo_captures_nothing_there(self) -> None:
        private = self.make_repo("private")
        self.with_projects({private: ProjectSettings(project=None, capture=False, ignore_paths=())})
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="before")
        self.assertEqual(self.send(EventKind.USER_PROMPT, "2026-12-10T14:02:00Z", cwd=private, text="private"),
                         HookResult())
        self.assertEqual([event.text for event in self.events()], ["before"])

    def test_config_ignore_paths_join_the_marker_ones_for_every_event(self) -> None:
        vault = self.make_repo("vault", {"ignore_paths": ["secrets/**"]})
        self.with_projects({vault: ProjectSettings(project=None, capture=None, ignore_paths=("*.pem",))})
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", cwd=vault, text="look")
        for name in ("secrets/a.txt", "certs/b.pem", "src/c.py"):
            self.send(EventKind.TOOL_RESULT, "2026-12-10T14:02:00Z", cwd=self.tmp, tool="Read", tool_ok=True,
                      file_path=str(vault / name))
        stored = capture.read_events(self.paths, "vault", SID)
        self.assertEqual([event.file_path for event in stored if event.file_path], [str(vault / "src" / "c.py")])

    def test_tool_result_from_a_config_excluded_repo_is_dropped(self) -> None:
        private = support.make_git_repo(self.work / "private")
        (private / "notes.md").write_text("PRIVATE CONTENT", encoding="utf-8")
        self.with_projects({private: ProjectSettings(project=None, capture=False, ignore_paths=())})
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="look around")
        result = self.send(EventKind.TOOL_RESULT, "2026-12-10T14:02:00Z", tool="Read", tool_ok=True,
                           text="PRIVATE CONTENT", file_path=str(private / "notes.md"))
        self.assertEqual(result, HookResult())
        self.assertEqual([event.kind for event in self.events()], [EventKind.USER_PROMPT])
        self.assertNotIn("PRIVATE CONTENT", self.paths.raw_file("api", SID).read_text(encoding="utf-8"))

    def test_first_tool_result_from_a_config_excluded_repo_starts_nothing(self) -> None:
        private = support.make_git_repo(self.work / "private")
        self.with_projects({private: ProjectSettings(project=None, capture=False, ignore_paths=())})
        self.send(EventKind.TOOL_RESULT, tool="Read", tool_ok=True, text="PRIVATE CONTENT",
                  file_path=str(private / "notes.md"))
        self.assertEqual(capture.list_project_keys(self.paths), [])

    def test_config_capture_off_applies_to_a_root_spelled_in_another_letter_case(self) -> None:
        private = support.make_git_repo(self.work / "private")
        if not (self.work / "PRIVATE").exists():
            self.skipTest("the file system tells letter cases apart")
        self.with_projects({self.work / "PRIVATE": ProjectSettings(project=None, capture=False, ignore_paths=())})
        self.send(EventKind.USER_PROMPT, "2026-12-10T14:01:00Z", text="look around")
        self.send(EventKind.TOOL_RESULT, "2026-12-10T14:02:00Z", tool="Read", tool_ok=True,
                  text="PRIVATE CONTENT", file_path=str(private / "notes.md"))
        self.assertEqual(self.send(EventKind.USER_PROMPT, "2026-12-10T14:03:00Z", cwd=private, text="private"),
                         HookResult())
        self.assertEqual([event.text for event in self.events()], ["look around"])

    def test_non_string_file_path_is_not_an_exclusion(self) -> None:
        event = ev(EventKind.TOOL_RESULT, cwd=str(self.repo), tool="Read", tool_ok=True, file_path=123)
        self.assertFalse(hooks._file_excluded_by_marker(event))
