# Security notes for reviewers

This document describes what ai-memory-lite reads, writes and runs, what reaches the AI agent, which
properties the test suite enforces, and which risks remain. Every statement describes the code in this
repository as it is now. Where a property is enforced by a test, the test is named in full as
`tests/<file>::<Class>::<test>`; `tests/test_docs.py` fails if any test named here does not exist.

## 1. Scope

ai-memory-lite (`aiml`) is a Python program that Claude Code runs as a short-lived process from its
hooks. It records each session's prompts, replies and tool results into redacted local files, writes a
session page and a handoff note after every turn, and at the start of the next session injects a short
brief built from those files. All state is plain files in a local folder that is also a git repository;
there is no server, no database, no network code and no third-party dependency.

The project is built in five plans. This document covers plan 01 (configuration, storage, redaction,
project identity, capture, git access) and plan 02 (session pages, handoffs, the brief, the recap after a
compaction, health reporting, the Claude Code hook adapter, the installer and the `status`, `handoff`,
`install` and `uninstall` commands). Later plans (pages and search, the daily work log, distillation)
will add rows to each section below.

## 2. What it reads

| Source | When | Why |
|---|---|---|
| Hook JSON on standard input | Every hook call | The event to record. The whole payload is read; the fields used are `session_id`, `cwd`, `prompt`, `last_assistant_message`, `stop_hook_active`, `tool_name`, `tool_input.file_path`, `tool_response`, `error`, `source`, `trigger`, `reason`, `agent_id` and `agent_type`. `transcript_path` is never opened. |
| `~/.config/ai-memory-lite/config.json`, or the file named by the `AIML_CONFIG` environment variable | Every hook call and every command | Configuration. Unknown keys and invalid values are refused. |
| `<repo>/.ai-memory-lite.json` (the marker) and the `.git` entry of the working repository: the `.git` folder or file, the `gitdir:` line of a `.git` file, the `commondir` file of a linked worktree, and the repository's `config` file | First event of a session, and on later events to honour a marker that turns capture off | To find the repository root and the project name (from the marker or the `upstream` or `origin` remote URL, with any credentials in the URL dropped). These are read as files; no git command is run for this. |
| The marker and `.git` entry of the repository that holds a tool result's `file_path` | Every tool-result event that names a file | A marker with `"capture": false` in that repository makes the event be dropped. The file itself is not opened. |
| The `.git` entry and `config` file of the repository holding `worklog_root`, if set | Session start and `aiml status` | To say in a health line and in the status whether the work log repository has a remote. Read as files; no git command is run. |
| Its own files under the memory root | Every hook call and every command | Raw events, session state, handoffs, health state, the error log. |
| `~/.claude/settings.json`, `~/.claude/ai-memory-lite/install.json` (manifest), `~/.claude/ai-memory-lite/settings.backup.json` and any file the installer would overwrite or delete | `install` and `uninstall` only | To plan the change and to check that nothing changed between planning and applying. |
| The names and modification times of `~/.claude/projects/<folder>/*.jsonl`, only for folders whose name matches a capture root | Session start (for the coverage health line) and `aiml status` | To count recent Claude Code sessions in captured folders that left no captured events. The contents of these transcript files are never opened. |
| Managed policy files: `/Library/Application Support/ClaudeCode/managed-settings.json`, `/etc/claude-code/managed-settings.json` and `*.json` in a `managed-settings.d` folder next to each | `aiml status` only | To report whether a policy blocks hooks, skills or agents (and, in `--json` output, permission rules). |
| `~/.claude/settings.local.json` | `aiml status` only | To warn about hook commands of a memory system in that file, which `install` does not manage. |
| Templates in its own checkout: `skills/claude-code/*/SKILL.md.tmpl` and `agents/claude-code/*.md.tmpl` | `install` only | Skills and subagent definitions to install. Plans 01 and 02 ship no templates, so `install` currently installs none. |
| A handoff text file named with `--file` (only at a terminal), or standard input | `aiml handoff create` only | The text of a manual handoff, at most 65,536 bytes of UTF-8; at most one byte more is read. |

It does not read source files of the working repository. What it stores about a tool call is the
excerpt of the tool result (or error) that Claude Code passes to the hook in `tool_response` or `error`.

## 3. What it writes

The memory root (`memory_root` in the config) has this layout:

| Path under the memory root | Content | In git |
|---|---|---|
| `.gitignore` | The line `local/` | Written by the tool, never committed by it |
| `projects/<key>/_meta.md` | Project title, how the project was identified, creation time | Committed |
| `projects/<key>/sessions/<date>-<id8>.md` | Rule-based session page: frontmatter (title, session id, agent, start, last activity, end) and sections for prompts, files touched, tool counts and the last reply | Committed |
| `projects/<key>/handoffs/open/*.md`, `projects/<key>/handoffs/claimed/*.md` | Handoff notes, open and already delivered | Committed |
| `local/raw/<key>/<session-id>.jsonl` | One redacted JSON line per event | Ignored (`local/`), never committed |
| `local/state/sessions/<session-id>.json` and `.json.lock` | Per-session state: project key, repository root, last commit time, whether the brief was shown | Ignored |
| `local/state/errors.log` | One line per error: UTC time, where, error type, message capped at 300 characters and redacted with the built-in patterns only (the config's `redact_extra_patterns` and `redact_allowlist` are not applied here) | Ignored |
| `local/state/health.json` and `.json.lock`, `skipped-sessions.txt` | Errors already shown, coverage baseline, capture commits missed in a row, sessions excluded by a marker | Ignored |
| `local/state/commit.lock`, `commit-pending.json` | Commit lock; record of a git write left running after a timeout | Ignored |

The tool creates files with mode 0600 and directories with mode 0700. Directories that already exist,
such as the memory root you create yourself, keep their mode. These paths pass through
`storage.confine`, which resolves symbolic links and refuses anything outside the root: paths built
from a project key, a session id or a handoff id (everything under `projects/`, `local/raw/` and
`local/state/sessions/`), the folders `projects/`, `local/`, `local/raw/` and `local/state/`, and the
fixed files `.gitignore`, `local/state/errors.log`, `health.json` and its lock, `skipped-sessions.txt`,
`commit.lock` and `commit-pending.json`. Keys and ids must be single path components. If `local` or `local/state` is a symbolic link out of the root, hooks write nothing
there and still exit 0, and `aiml status` reports `state_folder_unsafe: yes`. Project folders that are
symbolic links are not listed, and pruning old raw files never follows a linked folder in `local/raw/`.

Git itself writes inside the repository's `.git` folder (objects, index, refs) when the tool commits.
Those files are created by git, not by the tool, so their modes follow the user's umask (typically 0644
for the index and 0444 for objects) and `git init`'s defaults (0755 folders). What keeps other local
users out of them is the mode of the memory root itself: create it with mode 0700 (the README does).
The brief and `aiml status` warn when the memory root grants any permission to the group or to other
users, and, when the repository's top level lies above the memory root, when that repository's git
folder does. The brief's line names no path; `aiml status` prints it.
For each git write command the tool also opens an anonymous temporary file in the system temporary
directory to collect git's error output; it is closed and removed when the command ends.

On `install` and `uninstall` only, after the changes are printed and confirmed: `~/.claude/settings.json`,
`~/.claude/ai-memory-lite/install.json`, `~/.claude/ai-memory-lite/settings.backup.json`, and
`~/.claude/skills/<name>/SKILL.md` and `~/.claude/agents/<name>.md` for each template in the checkout
(none in plans 01 and 02). A file is deleted only on `uninstall` or when a newer install no longer ships
it; an empty parent folder left by a deletion is removed.

Deletes and renames under the memory root: when `raw_retention_days` is above 0, a session start
deletes raw event files in `local/raw/` older than that many days; `handoff cancel` deletes an open
handoff; delivering a handoff (in the brief or with `handoff claim`) renames it from `handoffs/open/` to
`handoffs/claimed/`. `aiml status` also writes `local/state/health.json` on its first run, to set the
coverage baseline. When the memory root does not exist, `aiml status` reports `memory_root_exists: no`
and creates nothing.

On standard output: one line of JSON per hook call (`{}` when there is nothing to inject), and the
output of the commands. On standard error: command errors, and hook errors when there is no valid
config to tell the tool where its error log is.

Nothing else is written by the tool. Git can write elsewhere when the environment tells it to: the tool
does not remove inherited `GIT_TRACE*` variables, which make git write trace output to the file they
name (see section 9).

## 4. What it runs

The only external program is `git`, found through `PATH`, and the only module that may start a process
is `aiml/gitrepo.py`. It has one call site, `subprocess.Popen(["git", "-C", <repo>, ...], shell=False)`,
with an argument list and no shell, standard input from `/dev/null`, and:

- `-c core.hooksPath=/dev/null` and `-c core.fsmonitor=false` on every call, so repository hooks and the
  file system monitor never run;
- `-c commit.gpgsign=false` unless `git_sign_commits` is `true` in the config;
- on `commit`, the fixed identity `ai-memory-lite <ai-memory-lite@localhost>` as user, author and
  committer, whatever the environment or git config says, so its commits are easy to tell apart and no
  git identity needs to be configured;
- the environment variables `GIT_TERMINAL_PROMPT=0`, `GIT_OPTIONAL_LOCKS=0` and
  `GIT_LITERAL_PATHSPECS=1`, with inherited `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`,
  `GIT_OBJECT_DIRECTORY`, `GIT_COMMON_DIR`, `GIT_NAMESPACE`, the pathspec variables, the author and
  committer variables and `GIT_CONFIG_PARAMETERS`, `GIT_CONFIG_COUNT`, `GIT_CONFIG_KEY_*` and
  `GIT_CONFIG_VALUE_*` removed;
- a time budget. A hook has 2 seconds in total; a commit gets what is left minus a 0.7 second margin and
  is skipped when less than 0.6 seconds would remain. Commands from the command line get 1.5 seconds.
  Commits that time out or are skipped this way are counted per memory root, across sessions, in
  `local/state/health.json`; the third in a row logs one error, and a commit, or a commit with nothing
  to do, resets the count.

The git subcommands it runs are:

- `status --porcelain -z --untracked-files=all -- <paths>` (read only);
- `rev-parse -q --verify HEAD` (read only);
- `ls-tree -r -z HEAD -- <project folder>/` (read only), with `symbolic-ref -q HEAD` and
  `show-ref --exists <ref>` (read only) to tell a repository with no commit yet; the session-start hook
  runs it before it prints the brief, with a 0.8 second limit, to check which pages are committed and
  unmodified. When it fails or overruns, the brief goes out without pages and the error is logged;
- `add -- <files>`;
- `commit -q -m <message> -- <files>`;
- `reset -q -- <files>` and `rm --cached --ignore-unmatch -q -- <files>`, only to unstage the tool's
  own files after a failed or timed-out commit.

`aiml/gitrepo.py` also contains `init -q` (in `init_repo`), but no command or hook calls it in plans 01
and 02; you run `git init` yourself. The tool never runs `fetch`, `push`, `pull`, `clone` or
`remote add`. It detects a remote by reading the repository's `config` file as text, not by running git:
it looks for a `[remote "` section there. A remote defined in a file pulled in through `include.path` or
`includeIf` is not seen, and an unreadable config file counts as no remote.

Read-only git calls that overrun the budget are stopped with SIGTERM and, after 0.5 seconds, SIGKILL.
Git write commands (`add`, `commit`, `reset`, `rm`) are never signalled, because a killed git can leave
a stale `.git/index.lock`; they are left to finish. The tool keeps a record of a write left running in
`local/state/commit-pending.json`; the next commit reads it and, if `HEAD` did not move, unstages the
tool's files that were clean before.

Before each commit the tool reads every file it is about to commit and runs the redaction patterns over
it. A file with a finding, a file that is not UTF-8, a file larger than 262,144 bytes, a symbolic link or
any other non-regular file is left out of the commit and the omission is written to the error log. Only
the named files are staged and committed; files the owner has staged elsewhere in the repository are left
staged and are not committed.

Hooks commit `projects/<key>/sessions`, `projects/<key>/handoffs` and `projects/<key>/_meta.md`, on
session start, on session end and on a turn's end at most once every `commit_interval_minutes` (default
10). The `handoff create`, `claim` and `cancel` commands commit `projects/<key>/handoffs`.

When `git_sign_commits` is `true`, `git commit` starts the signing program configured in git.

## 5. What it never does

- No network code. No module imports `socket`, `ssl`, `http`, `urllib.request`, `ftplib`, `smtplib` or
  `asyncio`; `urllib.parse` is the only part of `urllib` allowed.
- No server, no listening port and no background process of its own. Each hook call is a process that
  exits. The one exception is a git write command that overruns its time budget: it is left to finish
  after the hook exits (section 4).
- No model call. Session pages, handoffs, the brief and the recap are produced by fixed rules.
- No dynamic code: no `eval`, `exec`, `compile` or `__import__`, no `pickle`, `marshal`, `shelve` or
  `ctypes`, no `os.system`, `os.popen`, `os.exec*` or `os.spawn*`.
- No dependency download. Only the Python standard library is imported; there is nothing to install.
- No write outside the paths listed in section 3.
- No reading of Claude Code transcripts. `transcript_path` in a hook payload is ignored, and the coverage
  check looks only at file names and modification times.
- No approval of its own proposals. Plans 01 and 02 create no proposals; from plan 03, only a person at a
  terminal can approve one.

## 6. What reaches the agent

Two things are injected into the agent's context: the brief, as `additionalContext` of the
`SessionStart` hook, and the recap, at a `SessionStart` that follows a compaction and when a prompt
starts with `reload context`. Nothing is injected on any other event.

- Lines written by the tool itself (a notice that the block below is stored history and not
  instructions, and the health lines) sit outside the markers. Health lines are fixed strings with only
  numbers filled in; no text from the error log, a file name or a path appears in them.
- Stored text (handoff summaries, prompts, replies) sits inside one block between
  `<ai-memory-lite:untrusted-history>` and `</ai-memory-lite:untrusted-history>`.
- Any form of the marker name inside stored text, including forms split by invisible, combining or
  bidirectional characters, is replaced with `[ai-memory-lite marker removed]` before it is injected, so
  stored text cannot close the block.
- The injected text is capped at 9,500 characters (the brief at `brief_max_chars`, default 4,000, at most
  9,500). The adapter refuses to emit anything longer and the hook then prints `{}`.
- The brief considers only the current project's handoffs. A handoff is never delivered to the session
  that wrote it, and it is marked delivered only if it actually appeared in the brief.
- `handoff create --file`, and any `handoff` command whose `--project` is not the project of the current
  folder, refuse to run unless standard input is a terminal; they exit 2 with
  `aiml: handoff --file and other projects need a terminal` and read nothing. Text piped on standard
  input into the current project's handoff needs no terminal. That text is read up to 65,536 bytes plus
  one; anything longer is refused.
- The `handoff list` and `handoff claim` commands print stored text inside the same markers.

## 7. Properties and the tests that enforce them

| Property | Tests |
|---|---|
| No network modules imported | `tests/test_safety.py::PackageSafetyTests::test_no_module_has_a_forbidden_import_or_call`, `tests/test_safety.py::CheckerTests::test_flags_forbidden_code`, `tests/test_safety.py::CheckerTests::test_flags_imports_outside_the_standard_library_allowlist` |
| `subprocess` in one module, one call site, never a shell | `tests/test_safety.py::PackageSafetyTests::test_only_gitrepo_imports_subprocess`, `tests/test_safety.py::GitrepoCallSiteTests::test_one_subprocess_call_site_runs_git_without_a_shell`, `tests/test_safety.py::GitrepoCallSiteTests::test_gitrepo_has_one_call_site_counting_aliases` |
| No `eval`, `exec`, `pickle` | `tests/test_safety.py::PackageSafetyTests::test_no_module_has_a_forbidden_import_or_call`, `tests/test_safety.py::CheckerTests::test_flags_calls_through_an_alias_or_getattr`, `tests/test_safety.py::CheckerTests::test_flags_modules_that_start_processes_or_run_code` |
| Redaction before any write; scrub then truncate | `tests/test_capture.py::SanitizeEventTests::test_every_string_field_is_scrubbed`, `tests/test_capture.py::SanitizeEventTests::test_text_is_redacted_and_capped_by_kind`, `tests/test_redact.py::RedactAndCapTests::test_a_secret_straddling_the_cap_is_scrubbed_before_the_cut`, `tests/test_redact.py::RedactAndCapTests::test_a_secret_straddling_the_window_edge_never_reaches_the_output`, `tests/test_health.py::ErrorLogTests::test_error_text_is_redacted`, `tests/test_e2e_session.py::EndToEndTests::test_two_sessions` |
| A file with a finding is never committed | `tests/test_gitrepo.py::CommitPathsTests::test_a_file_with_a_finding_is_skipped_and_the_rest_commit`, `tests/test_gitrepo.py::CommitPathsTests::test_a_previously_committed_file_that_gains_a_secret_is_skipped`, `tests/test_gitrepo.py::CommitPathsTests::test_a_file_above_the_scan_size_cap_is_not_read_and_the_rest_commit` |
| Paths confined to the memory root; hostile ids refused | `tests/test_storage.py::ConfineTests::test_rejects_dot_dot_escape`, `tests/test_storage.py::ConfineTests::test_rejects_symlink_escape`, `tests/test_storage.py::MemoryPathsTests::test_keys_and_session_ids_must_be_single_components`, `tests/test_storage.py::MemoryPathsTests::test_fixed_state_files_refuse_a_symlinked_local_or_state_folder`, `tests/test_storage.py::EnsureMemoryRootTests::test_a_symlinked_gitignore_or_local_folder_is_refused_and_nothing_is_written_there`, `tests/test_cli_commands.py::StatusTests::test_a_linked_state_folder_is_reported_not_crashed_on`, `tests/test_handoff_store.py::StoreTests::test_cancel_rejects_path_ids`, `tests/test_adapter_claude_code.py::ParseTests::test_bad_session_id_is_dropped` |
| Hook fields of the wrong type are dropped; labels are capped | `tests/test_adapter_claude_code.py::ParseTests::test_wrong_types_never_reach_the_event`, `tests/test_adapter_claude_code.py::ParseTests::test_labels_are_cut_to_200_characters` |
| Files 0600, directories 0700 | `tests/test_storage.py::WriteTests::test_ensure_dir_creates_every_level_private`, `tests/test_storage.py::WriteTests::test_write_atomic_creates_parents_and_replaces_content`, `tests/test_storage.py::WriteTests::test_append_line_appends_one_line_with_private_mode`, `tests/test_e2e_session.py::EndToEndTests::test_two_sessions` |
| Capture is off outside capture roots; a marker can turn it off but never on | `tests/test_hooks_handle.py::HandleEventTests::test_uncaptured_repo_writes_nothing`, `tests/test_e2e_session.py::EndToEndTests::test_session_outside_capture_roots_leaves_no_trace`, `tests/test_capture.py::IsCapturedTests::test_marker_can_turn_capture_off_but_not_on`, `tests/test_hooks_handle.py::HandleEventTests::test_tool_result_from_an_excluded_repo_is_dropped` |
| Raw events never committed; hooks commit only sessions, handoffs and `_meta.md` | `tests/test_hooks_finish.py::FinishEventTests::test_session_end_commits_pages_and_handoffs_only`, `tests/test_hooks_finish.py::FinishEventTests::test_commit_call_is_narrow`, `tests/test_gitrepo.py::DirtyPathsTests::test_ignored_local_folder_is_never_listed` |
| Git runs with hooks off, the tool identity and literal paths, and leaves the owner's staged files alone | `tests/test_gitrepo.py::CommitPathsTests::test_repository_hooks_do_not_run`, `tests/test_gitrepo.py::CommitPathsTests::test_commits_carry_the_tool_identity_not_the_users`, `tests/test_gitrepo.py::CommitPathsTests::test_git_config_from_the_environment_does_not_reconfigure_git`, `tests/test_gitrepo.py::CommitPathsTests::test_a_star_in_a_file_name_is_literal`, `tests/test_gitrepo.py::CommitPathsTests::test_other_staged_and_unstaged_files_are_left_alone` |
| Read-only git is stopped on timeout; git writes are never signalled | `tests/test_gitrepo.py::CommitPathsTests::test_a_slow_git_is_asked_to_terminate_and_reported_as_a_timeout`, `tests/test_gitrepo.py::CommitPathsTests::test_a_git_that_ignores_the_request_is_killed`, `tests/test_gitrepo.py::CommitPathsTests::test_a_slow_write_is_never_signalled_and_leaves_no_lock`, `tests/test_gitrepo.py::CommitPathsTests::test_a_left_running_commit_that_failed_is_unstaged_by_the_next_call` |
| Stored text is fenced and cannot close the fence; size cap | `tests/test_brief.py::WrapTests::test_markers_inside_are_escaped`, `tests/test_brief.py::BriefTests::test_never_over_budget_and_markers_survive`, `tests/test_brief.py::LookAlikeTests::test_marker_name_appears_exactly_twice_for_hostile_inputs`, `tests/test_hooks_handle.py::HandleEventTests::test_injection_never_exceeds_the_hard_cap`, `tests/test_adapter_claude_code.py::RenderTests::test_oversized_injection_is_refused`, `tests/test_cli_commands.py::HandoffCommandTests::test_list_keeps_stored_text_inside_the_markers` |
| Health lines carry no stored or captured text | `tests/test_health.py::LinesTests::test_error_text_never_reaches_a_health_line`, `tests/test_health.py::LinesTests::test_a_memory_folder_open_to_other_users_is_warned_about_without_its_path` |
| A memory folder or outer git folder open to other users is warned about | `tests/test_health.py::LinesTests::test_a_memory_folder_open_to_other_users_is_warned_about_without_its_path`, `tests/test_health.py::LinesTests::test_the_git_folder_is_checked_only_when_the_repository_is_above_the_memory_root`, `tests/test_cli_commands.py::StatusTests::test_an_open_memory_folder_is_warned_about_with_its_path` |
| A hook never blocks or fails the agent | `tests/test_cli_hook.py::HookCommandTests::test_missing_config_prints_empty_and_exits_zero`, `tests/test_cli_hook.py::HookCommandTests::test_handler_exception`, `tests/test_cli_hook.py::HookCommandTests::test_deadline_during_handling_prints_empty`, `tests/test_cli_hook.py::HookCommandTests::test_handler_code_cannot_swallow_the_deadline`, `tests/test_cli_hook.py::HookCommandTests::test_session_start_prints_the_brief_before_the_commit_step`, `tests/test_hooks_finish.py::FinishEventTests::test_commit_is_skipped_when_too_little_time_is_left`, `tests/test_e2e_session.py::EndToEndTests::test_failures_print_empty_and_exit_zero` |
| Failures are visible | `tests/test_hooks_handle.py::HandleEventTests::test_hook_error_shows_in_the_next_brief_once`, `tests/test_hooks_finish.py::FinishEventTests::test_skipped_files_are_logged`, `tests/test_cli_commands.py::StatusTests::test_status_reports_missing_git_repo`, `tests/test_cli_commands.py::StatusTests::test_error_log_path_and_unseen_count`, `tests/test_cli_commands.py::StatusTests::test_damaged_health_state_is_reported`, `tests/test_handoff_store.py::StoreTests::test_unreadable_entries_are_skipped_and_logged_once_each`, `tests/test_hooks_handle.py::HandleEventTests::test_broken_entries_in_open_handoffs_do_not_stop_the_brief`, `tests/test_hooks_handle.py::HandleEventTests::test_a_failed_handoff_selection_still_sends_the_health_lines`, `tests/test_hooks_finish.py::FinishEventTests::test_skips_and_timeouts_of_different_sessions_add_up_and_nothing_resets` |
| A remote is detected without running git and reported | `tests/test_gitrepo.py::RepositoryTests::test_has_remote_reads_the_repository_config`, `tests/test_gitrepo.py::RepositoryTests::test_find_git_root_and_has_remote_start_no_process`, `tests/test_health.py::LinesTests::test_lines` |
| Only committed, unmodified pages are injected | `tests/test_hooks_pages.py::BriefPagesWiringTests::test_brief_injects_committed_pages_only_and_reports_the_rest`, `tests/test_hooks_pages.py::BriefPagesWiringTests::test_a_committed_page_edited_by_hand_drops_out_again`, `tests/test_hooks_pages.py::BriefPagesWiringTests::test_without_a_git_repository_no_page_is_injected` |
| A handoff is delivered once, never to its own session, and only when shown | `tests/test_handoff_store.py::StoreTests::test_many_processes_one_winner`, `tests/test_handoff_store.py::StoreTests::test_resumed_session_never_gets_its_own_handoff`, `tests/test_hooks_handle.py::HandleEventTests::test_handoff_left_out_of_a_small_brief_stays_open`, `tests/test_hooks_handle.py::HandleEventTests::test_the_claim_comes_after_errors_are_marked_seen_and_the_brief_is_recorded` |
| The tool's own subagents are not captured | `tests/test_adapter_claude_code.py::ParseTests::test_own_jobs_are_dropped` |
| Transcripts are never opened | `tests/test_adapter_claude_code.py::ParseTests::test_transcript_is_never_opened`, `tests/test_health.py::CoverageTests::test_uncaptured_transcript_is_counted_without_being_read` |
| `handoff --file` and other projects need a terminal | `tests/test_cli_commands.py::HandoffCommandTests::test_file_needs_a_terminal_and_is_not_opened_without_one`, `tests/test_cli_commands.py::HandoffCommandTests::test_other_projects_need_a_terminal` |
| Installer prints first, applies on confirmation at a terminal, keeps a backup, restores exactly | `tests/test_installer.py::InstallerTests::test_plan_writes_nothing`, `tests/test_installer.py::InstallerTests::test_install_twice_then_uninstall_restores_the_exact_bytes`, `tests/test_installer.py::InstallerTests::test_merge_keeps_every_other_entry`, `tests/test_cli_commands.py::InstallCommandTests::test_without_terminal_and_without_yes_nothing_is_applied`, `tests/test_cli_commands.py::InstallCommandTests::test_yes_without_terminal_is_refused`, `tests/test_cli_commands.py::InstallCommandTests::test_confirmation` |
| Installer refuses unsafe paths and a second memory system | `tests/test_installer.py::InstallerTests::test_unsafe_paths_are_refused`, `tests/test_installer.py::InstallerTests::test_ai_memory_hooks_stop_the_install`, `tests/test_installer.py::InstallerTests::test_daily_work_hooks_stop_the_install` |
| Installer refuses symbolic links, a damaged manifest and targets changed after planning; deletes only files it wrote | `tests/test_installer.py::InstallerTests::test_symlinked_settings_is_refused`, `tests/test_installer.py::InstallerTests::test_symlinked_destination_folder_is_refused`, `tests/test_installer.py::InstallerTests::test_damaged_manifest_stops_uninstall_and_install`, `tests/test_installer.py::InstallerTests::test_changes_made_after_planning_stop_the_apply`, `tests/test_installer.py::InstallerTests::test_tampered_manifest_does_not_delete_the_owners_skill`, `tests/test_installer.py::InstallerTests::test_installed_file_edited_by_the_owner_is_kept` |
| `aiml status` reports managed policy and memory hooks in `settings.local.json` | `tests/test_cli_commands.py::StatusTests::test_unreadable_managed_policy_is_listed`, `tests/test_cli_commands.py::LocalSettingsStatusTests::test_memory_hooks_are_warned_about` |

## 8. The installer

`python3 aiml.py install --agent claude-code` computes the full change first, prints each file it will
write or delete with a unified diff of `~/.claude/settings.json`, and applies nothing until you answer
`y`. `--yes` skips the question. Both `install` and `uninstall` refuse to run at all unless standard
input is a terminal, with or without `--yes`; the agent's Bash tool has no terminal, so an agent cannot
run them directly through that tool (see the pseudo-terminal risk in section 9). The interpreter path and the tool folder must be absolute and contain only
letters, digits and `_./+@-`; the hook command uses the absolute path of the interpreter that ran
`install`.

It merges into existing settings without touching other entries. With `<python>` and `<tool_dir>` the
paths chosen at install time, it adds one hook group per event:

```json
{
  "hooks": {
    "SessionStart":       [{"hooks": [{"type": "command", "command": "<python> <tool_dir>/aiml.py hook --agent claude-code --event session-start"}]}],
    "UserPromptSubmit":   [{"hooks": [{"type": "command", "command": "<python> <tool_dir>/aiml.py hook --agent claude-code --event user-prompt-submit"}]}],
    "PostToolUse":        [{"hooks": [{"type": "command", "command": "<python> <tool_dir>/aiml.py hook --agent claude-code --event post-tool-use"}]}],
    "PostToolUseFailure": [{"hooks": [{"type": "command", "command": "<python> <tool_dir>/aiml.py hook --agent claude-code --event post-tool-use-failure"}]}],
    "Stop":               [{"hooks": [{"type": "command", "command": "<python> <tool_dir>/aiml.py hook --agent claude-code --event stop"}]}],
    "PreCompact":         [{"hooks": [{"type": "command", "command": "<python> <tool_dir>/aiml.py hook --agent claude-code --event pre-compact"}]}],
    "SessionEnd":         [{"hooks": [{"type": "command", "command": "<python> <tool_dir>/aiml.py hook --agent claude-code --event session-end", "timeout": 5}]}]
  },
  "permissions": {
    "allow": ["Bash(<python> <tool_dir>/aiml.py *)"],
    "deny":  ["Bash(<python> <tool_dir>/aiml.py pending approve*)",
              "Bash(<python> <tool_dir>/aiml.py pending reject*)",
              "Bash(<python> <tool_dir>/aiml.py install*)",
              "Bash(<python> <tool_dir>/aiml.py uninstall*)"]
  }
}
```

The allow rule exists because background subagents of later plans cannot answer a permission prompt.
The `pending` deny rules are installed now although the `pending` command arrives in plan 03.

The installer stops, changing nothing, when:

- `settings.json` is not a JSON object, or its `hooks` or `permissions` have the wrong shape;
- the settings already contain hooks of another memory system (the `ai-memory` hook command or the
  `daily-work` engine hooks);
- `settings.json`, the backup, the manifest or any file it would write is a symbolic link or lies below
  a symbolic link inside `~/.claude`, or is not a regular file;
- the manifest is damaged (see below);
- an existing skill or agent file it would overwrite was not written by it, or changed since;
- any target file changed between planning and applying.

Where things live:

- the backup of the settings as they were before the first install:
  `~/.claude/ai-memory-lite/settings.backup.json` (written only if `settings.json` existed);
- the manifest: `~/.claude/ai-memory-lite/install.json`. It holds the command prefix, earlier prefixes
  still present in the settings, whether `settings.json` existed before, and for each installed file its
  path and the SHA-256 hashes the tool wrote. It is validated strictly: exactly these keys, prefixes that
  match the safe path pattern, paths only of the form `~/.claude/skills/<name>/SKILL.md` or
  `~/.claude/agents/<name>.md` with a safe name and no symbolic link, and a non-empty list of 64-digit
  lowercase hex hashes per file. A manifest that fails any check is reported as damaged and nothing
  changes.

`uninstall` removes its hook entries and the five permission rules for the current and every earlier
prefix. If what is left equals the backup, it writes the backup back byte for byte (the file mode is
then 0600, as for every file the tool writes); if there was no
`settings.json` before and nothing is left, it deletes the file; otherwise it writes the settings with
only its own entries removed, keeping changes you made since. It deletes each installed skill or agent
file only while its content still hashes to a value the tool wrote, and keeps it otherwise. It then
deletes the backup and the manifest. It never deletes anything outside `~/.claude`.

The permission rules are a second layer, not the gate. The gates are the terminal check and the
confirmation in `install` and `uninstall` and, from plan 03, the terminal check in `pending approve` and
`pending reject`.

## 9. Remaining risks

**An agent with shell access can run `git` itself.** Inside the memory repository it can add a remote,
push, or rewrite history, and it can edit files under the memory root directly. The tool cannot prevent
this. It never configures a remote, and when the memory repository or the work log repository has one
(as seen in its `config` file; a remote added through `include.path` or `includeIf`, or a config file
that cannot be read, is not detected) it
says so in a health line of the brief and as `memory_has_remote: yes` in `aiml status`.

**"Committed" is what the session brief treats as approved.** A page counts as committed and unmodified
when `HEAD` holds that exact path as a regular file and the file's content equals that blob. The page
commands and the terminal check stop the agent from approving a rule through `aiml`, and a rule file
that is written but not committed, or changed after its commit, is never injected and is reported in the
brief. But an agent with shell access can run `git add` and `git commit` inside the memory repository
itself after writing a file under `_rules/` or `_slots/`; that page is then injected into later
sessions. The tool cannot prevent this. The permission deny rules are a second layer and not a security
boundary. Mitigation: commits made by the tool carry the author `ai-memory-lite` and the subjects
`pending(<project>): approve <n>` or `page(<project>): …`; review
`git log -- 'projects/*/_rules' 'projects/*/_slots'` in the memory folder and treat any other commit there
as unapproved.

**Redaction is best effort.** It matches known secret shapes (cloud and service tokens, private key
blocks, keyed assignments such as `token=`, URLs with credentials, and the patterns you add in the
config). It does not catch arbitrary high-entropy strings. A missed secret reaches git history through a
session page or handoff; removing it means rewriting local history.

**An allowlist entry naming a variable exempts that variable's line.** Allowlist entries are matched
against the text of the detected secret, and for a keyed assignment that text includes the key. An entry
equal to a variable name therefore keeps every value assigned to that variable.

**The memory root is plain files** readable by any process running as the user. Rely on
disk encryption.

**The allow rule lets the agent run `aiml` subcommands without a prompt.** The rule
`Bash(<python> <tool_dir>/aiml.py *)` covers, for example, `handoff cancel`. Four subcommands are denied
(`pending approve`, `pending reject`, `install`, `uninstall`), but Claude Code documents permission rules
as not being a security boundary, so the deny rules are a second layer and not the gate. Whether the
deny rules also match variant spellings (extra spaces, quotes) has not been verified; the terminal check
is the gate.

**The `handoff` commands run without a prompt in the current project.** The allow rule covers
`aiml handoff`. Without a terminal, the agent can still pipe text into an open handoff of the project of
its current folder, and list, claim or cancel that project's handoffs; the text is redacted, but nothing
else is filtered, and the next session start in that project injects it inside the untrusted-history
markers. `--file` and another project's `--project` need a terminal, so the agent's Bash tool cannot use
them; like `install`, they can be reached through a wrapper that provides a pseudo-terminal (below).
The check compares `--project` with the project of the current folder, and the agent chooses that
folder: by changing into another repository, or into a folder whose name or `.ai-memory-lite.json`
marker gives the other project's key, it can still pipe text into, list, claim or cancel that project's
handoffs without a terminal. The terminal check stops `--file` reads; it does not keep projects apart.

**A pseudo-terminal defeats the terminal check.** An agent can run `install --yes`, `uninstall --yes`
or a `handoff` command with `--file` or another project inside a wrapper that provides a terminal, such
as `script`. That command line is not covered by the allow rule, so Claude Code asks for permission
before it runs.

**Fencing lowers the risk of prompt injection; it does not remove it.** Marking stored text as history
lowers the chance that the agent follows instructions hidden in old prompts or tool output. It does not
remove it.

**Git configuration can make `git` run programs.** Settings in the memory repository's `.git/config`, or
in the user's global and system git configuration, such as a filter driver, can make `git` start a
program. The tool switches off hooks and `core.fsmonitor` only. Only someone who can already write those
files can set them. The tool also does not remove the inherited environment variables
`GIT_CONFIG_GLOBAL` and `GIT_CONFIG_SYSTEM` (which point git at other config files), `GIT_TRACE*` (which
make git write trace output, including to a file they name) or `GIT_ALTERNATE_OBJECT_DIRECTORIES`; whoever
sets the environment the agent runs in can use them. When `git_sign_commits` is `true`, a signing program that hangs holds the memory
repository's index lock while it runs, because git writes are never killed.

**A secret longer than 8,192 characters can leave a fragment.** `redact_and_cap` scrubs a bounded window
of a very large tool result before cutting it, so a single secret longer than 8,192 characters that
straddles the window edge could leave a fragment in the stored text.

**`ignore_paths` and linked worktrees.** Folder globs in a marker's `ignore_paths` do not apply to files
in a linked worktree that lives outside the main checkout; only globs that match the file name do.

**Markers.** A malformed `.ai-memory-lite.json` in any repository the agent reads files from makes that
event fail; the error is logged and shown in the next brief. A marker in a folder without its own `.git`
inside a captured repository is not honoured. A linked worktree uses the main repository's marker. A
marker can turn capture off, never on.

**The memory root is the tool's own repository.** Anything you stage there by hand inside the tool's
folders and edit again is committed with its current content by the next tool commit. The handoff commit
covers the whole `handoffs` folder of the project, so anything staged inside it is committed. When you
have staged an add or a rename inside the tool's folders and then deleted the file (`AD` or `RD` in
`git status`), the tool's `git add` updates that entry in your index. If the memory root has no `.git`
of its own but lies inside another repository, the tool commits into that repository, naming only its
own files.

**Some failures are reported only as skips.** An entry in `handoffs/open/` that is not a regular file
or cannot be read is skipped and logged, and the brief and `handoff list` go on with the rest; a failed
handoff selection or claim in the brief is logged and the brief goes out without the handoff. A file
that is read but is not UTF-8, cannot be parsed, or whose id does not match its file name is still
skipped without an error: it is never shown.

**Config errors are quiet in hooks.** If the config file is missing or invalid, hooks do nothing, print
`{}`, and say so only on standard error, because there is no memory root to log to. `aiml status` then
fails with the config error.

**The coverage line is a heuristic.** It compares the names of Claude Code transcript files modified
between 10 minutes and 7 days ago (and not before the first check) with the captured sessions. It looks
only at folders whose name matches a capture root as written in the config, after replacing every
character other than a letter or digit with `-`, so a session started through a different spelling of the
same path is missed, and an unrelated folder whose encoded name starts the same way is counted.

**Managed policy.** `aiml status` reads only the managed policy files listed in section 2. A policy
delivered by an MDM profile is not visible to it. Files in `managed-settings.d` are assumed to combine
with the main file, a blocking flag in any file counting as blocking.

**`~/.claude` and the manifest.** If `~/.claude` itself is a symbolic link, it is followed; only links
below it are refused. The manifest lives under `~/.claude`, which the agent can write. A manifest edited
to list one of your own skills together with the correct hash of its current content can make
`uninstall` delete that skill.

**Broad exception handlers.** Only these places catch `Exception`: in `aiml/cli.py`, the hook runner
(so that a failure prints `{}` and exits 0), the commit step after the hook output (so that a commit
failure is logged), and the stderr fallback for hook errors without a config; in `aiml/health.py`,
`log_error`, which is the error handler and must never raise, and the conversion of an error to text.
`aiml/storage.py` catches `BaseException` in `write_atomic` only to remove its temporary file, and
re-raises.

## 10. How to check these claims

Run the whole test suite with the system Python 3.9 from the repository root:

```sh
/usr/bin/python3 -m unittest discover -s tests -t . -v
```

A quick check that no forbidden module is imported; this prints nothing. It does not see every import
form (for example `import os, socket` on one line); the authoritative check is the AST-based
`tests/test_safety.py::PackageSafetyTests::test_no_module_has_a_forbidden_import_or_call`, run by the suite
above:

```sh
grep -rnE --include='*.py' "^\s*(import|from)\s+(socket|ssl|http|urllib\.request|ftplib|smtplib|asyncio|pickle|marshal|shelve|ctypes)\b" aiml.py aiml
```

A quick check that `subprocess` appears in one file; this prints only `aiml/gitrepo.py`. The
authoritative check is `tests/test_safety.py::PackageSafetyTests::test_only_gitrepo_imports_subprocess`:

```sh
grep -rlw --include='*.py' subprocess aiml.py aiml
```
