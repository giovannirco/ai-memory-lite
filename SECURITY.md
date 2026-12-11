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
project identity, capture, git access), plan 02 (session pages, handoffs, the brief, the recap after a
compaction, health reporting, the Claude Code hook adapter, the installer and the `status`, `handoff`,
`install` and `uninstall` commands), plan 03 (durable pages with a human approval gate, committed pages
in the brief, ranked search over pages, raw events and Claude Code's built-in memory, the `page`,
`pending`, `search` and `recent` commands, and three skills), plan 04 (the daily work log: a day file
written by code, task files written through the `worklog` commands by a `memory-worklog` subagent that
the Stop hook asks Claude Code to run, their commits into the owner's work log repository, and work log
search) and plan 05 (distillation: a queue of finished sessions kept by the hooks, the `distill`
commands, and a `memory-distill` subagent that the brief and the Stop hook ask Claude Code to run, which
turns queued sessions into proposals through `page propose` and fills in missing work log task files).
It also covers `aiml statusline`, the command Claude Code runs to draw its status line, and the
`statusLine` entry the installer sets for it.

## 2. What it reads

| Source | When | Why |
|---|---|---|
| Hook JSON on standard input | Every hook call | The event to record. The whole payload is read; the fields used are `session_id`, `cwd`, `prompt`, `last_assistant_message`, `stop_hook_active`, `tool_name`, `tool_input.file_path`, `tool_input.message`, `tool_input.subagent_type`, `tool_input.skill`, `tool_response`, `error`, `source`, `trigger`, `reason`, `agent_id` and `agent_type`. `transcript_path` is never opened. A `UserPromptSubmit` whose prompt, after leading white space, starts with `<agent-message ` or `<agent-message>` is a background subagent's hand-back (model output, not the user) and is dropped, and so is one that starts with `<task-notification>` (a background task's completion); the same report is recorded as the text of the `SubagentHandback` tool event, taken from its `tool_input.message` (its `tool_response` is only a delivery receipt). |
| `~/.config/ai-memory-lite/config.json`, or the file named by the `AIML_CONFIG` environment variable | Every hook call and every command | Configuration. Unknown keys and invalid values are refused, including in a `projects` entry, which gives a repository root the same settings a marker can (`tests/test_config.py::LoadConfigTests::test_invalid_projects_raise_naming_the_key`). At session start and in `aiml status`, the folder of each `projects` entry and the `.git` entries above it are checked, as files, to warn about an entry that matches no repository root (section 9). |
| `<repo>/.ai-memory-lite.json` (the marker) and the `.git` entry of the working repository: the `.git` folder or file, the `gitdir:` line of a `.git` file, the `commondir` file of a linked worktree, and the repository's `config` file | First event of a session, and on later events to honour a marker that turns capture off | To find the repository root and the project name (from the marker or the `upstream` or `origin` remote URL, with any credentials in the URL dropped). These are read as files; no git command is run for this. |
| The marker and `.git` entry of the repository that holds a tool result's `file_path` | Every tool-result event that names a file | A marker with `"capture": false` in that repository makes the event be dropped. The file itself is not opened. |
| The `.git` entry and `config` file of the repository holding `worklog_root`, if set | Session start, `aiml status`, and before each work log commit | To say in a health line and in the status whether the work log repository has a remote, to find the repository to commit into, and to tell whether it is also the memory root's repository (section 3). Read as files; no git command is run for this. |
| Raw event files `local/raw/<key>/*.jsonl` of every project, for one local day | With `worklog_root` set: the finish step of a reply that ends a turn, session end, and `aiml worklog day` | To rebuild that day's `_day.md`. A raw file last modified before the start of the day is skipped without being read. The first such step of a session on a new local day also reads the session's own raw file whole, and when it holds events of the day before, rebuilds that day's `_day.md` first, so a session that crosses midnight appears on both days. That rebuild is tried once per session and local day: a failure is logged and not retried, unless the hook's 2 second alarm cuts the rebuild, in which case the next such step tries it again; when it leaves too little of the hook's time, that step skips today's rebuild and its commit and counts a work log miss. When the raw file cannot be read or the day cannot be recorded in the session state, the error is logged, a work log miss is counted (when the health file can still be written), and the next such step tries again. |
| The session's raw event file and state file | `aiml worklog context` and `aiml worklog write` | The events since the task file was last written, and which task file belongs to the session. |
| Task files `YYYY/MM/DD/*.md` under `worklog_root` | `aiml worklog context` (the file the session state links to), `aiml worklog write` (that file, and the day folder's files to find one that lists the session) `aiml search` (every task file under `worklog_root`, of every project and every day, read whole; only those whose frontmatter `project` is the searched project are kept), and the hooks' work log commit (every `.md` file in the day folders of today and yesterday, the owner's included, to pick out the task files the tool wrote) | The current text to update, search, and which files a hook commits. Every read walks down from `worklog_root` with `lstat`: a year, month or day folder that is a symbolic link or is not a folder is skipped, and only regular files are read, opened with `O_NOFOLLOW`. Folders above `worklog_root` are followed. Each file is read whole, with no size limit. `_day.md` is never searched. |
| The task text of `aiml worklog write`, from standard input, or from a file named with `--file` (only at a terminal) | `aiml worklog write` only | The new task file, at most 65,536 bytes of UTF-8; at most one byte more is read. |
| Its own files under the memory root | Every hook call and every command | Raw events, session state, handoffs, health state, the error log, and the distill state files (section 3). |
| Raw event files `local/raw/<key>/*.jsonl` of every project modified in the last 7 days (`SWEEP_WINDOW_DAYS`), and `distill-sweep.json` | Every session start, also the one after a compaction (the distill sweep) | To queue sessions that have been idle for 30 minutes. Files are visited newest first; a project folder or raw file that is a symbolic link or not a regular file is skipped. A file whose size and modification time match its entry in `distill-sweep.json` (found not to qualify before) is not read. Otherwise a file is first read to count its lines, and is parsed only when it has at least `distill_min_events` more lines than were already distilled; a file that needs parsing and whose size at 40 MiB per second (`SWEEP_PARSE_BYTES_PER_SECOND`) would not fit the time left is skipped for this sweep. A file found not to qualify, by its line count or once parsed, is recorded in `distill-sweep.json`; one whose session is not idle yet is not. The sweep checks a 0.3 second cap (`SWEEP_MAX_SECONDS`), counted from after it has read the distill queue files, between files, every 256 folder entries and every 1 MiB while counting; one file being parsed is not interrupted. When the cap is reached, or a file was skipped, the sweep records `distill_sweep_incomplete` in the health state, shown by `aiml status`; when every sweep for more than a day has stopped early, it logs one error a day, which the brief counts. A complete sweep removes the record. |
| The queued session's raw event file and state file, `distilled.jsonl`, `distill-queue.jsonl` and `distill-claims.json`, the project's page files, the session's task file under `worklog_root`, the marker, `.git` entry and git config of the repository folder recorded in the session's state file (read as files, to name its project), and Claude Code's built-in memory for that repository (or `native_memory_dir`, when set, for every such session) | `aiml distill context` | To print the session's events not yet distilled, the project's page titles and paths (not `sessions/` or `_pending/`), the task file and up to 5 built-in memory entries. The session may belong to any project: the command does not check the current folder. Built-in memory is read only when the session's state file names the queued project and its recorded repository folder still resolves to that project key, never from an event's `cwd` (`tests/test_distill.py::ContextTest::test_native_memory_is_left_out_when_the_repo_root_resolves_to_another_project`, `tests/test_distill.py::ContextTest::test_native_memory_follows_the_state_repo_root_not_the_event_cwd`); it is read with the same limits as for search (below). The task file is read only when the work log is on and there are new events. |
| `distill-queue.jsonl`, `distilled.jsonl` and `distill-claims.json` | Session start (the brief), session end, the Stop hook of the main agent (until the session's distill reminder was sent), `aiml status`, the `distill` commands, and `page propose --session` (the queue and processed files, for the cross-project check in section 6) | Which sessions are waiting, handed out or done. A damaged line is skipped; a claims file that is not a JSON object counts as empty. |
| Pages and proposals under `projects/<key>/` (`_rules/`, `_slots/`, `decisions/`, `gotchas/`, `procedures/`, `concepts/`, `notes/`, `sessions/`, `_pending/`) | Session start and after a compaction (the brief), the `page`, `pending`, `search`, `recent` and `distill context` commands, and `aiml status` (the `_pending/` folder of every project) | Pages to inject, show, search or change. A page folder, `_pending/` folder, project folder or page file that is a symbolic link is skipped by readers and refused by writers; a file that cannot be read or parsed is skipped by the brief, search and the lists. |
| The memory repository's `HEAD` tree, through `git ls-tree` and `git cat-file` | Session start and after a compaction, `recent`, `page write` and `page delete`, `pending approve` before it asks, and after each commit made by the `page` and `pending` commands | Which pages are committed and with which content, whether a target about to be approved differs from its committed copy, and whether a commit recorded the bytes written (section 4). |
| Raw event files `local/raw/<key>/*.jsonl` | `aiml search` (besides the hook reads above) | Full-text search over captured events. Search reads files newest first (by modification time, then name) until 16 MiB have been read; the file that crosses that budget is still read whole. A raw file or folder that is a symbolic link is skipped. |
| Claude Code's built-in memory: `*.md` files under `~/.claude/projects/<encoded repository path>/memory/`, or under `native_memory_dir` from the config | `aiml search`, only when the project searched is the project of the current folder, and `aiml distill context`, for a queued session bound to its project's repository folder (above) | Search. Only regular files of at most 262,144 bytes are read; the memory folder itself and anything below it that is a symbolic link are skipped, but folders above it (`~/.claude`, or the parents of `native_memory_dir`) are followed. A file matches through its text and its path relative to that folder, not through its absolute path. Nothing there is ever written. |
| `~/.claude/settings.json`, `~/.claude/ai-memory-lite/install.json` (manifest), `~/.claude/ai-memory-lite/settings.backup.json` and any file the installer would overwrite or delete | `install` and `uninstall`; `aiml status` and the session-start brief read `settings.json` and the manifest only | To plan the change and to check that nothing changed between planning and applying. `aiml status` warns when the manifest says the tool is installed but `settings.json` cannot be parsed or lacks one of the tool's hook commands. `aiml status` and the brief compare the manifest's hashes with the templates (next rows), and check that `settings.json` holds every hook entry, permission rule and the auto mode entry the current install would add, and the `statusLine` entry when the install set one, to report an outdated install. |
| The names and modification times of `~/.claude/projects/<folder>/*.jsonl`, only for folders whose name matches a capture root | Session start (for the coverage health line) and `aiml status` | To count recent Claude Code sessions in captured folders that left no captured events. The contents of these transcript files are never opened. |
| Managed policy files: `/Library/Application Support/ClaudeCode/managed-settings.json`, `/etc/claude-code/managed-settings.json` and `*.json` in a `managed-settings.d` folder next to each | `aiml status` only | To report whether a policy blocks hooks, skills or agents (and, in `--json` output, permission rules). |
| `~/.claude/settings.local.json` | `aiml status` only | To warn about hook commands of a memory system in that file, which `install` does not manage. |
| Templates in its own checkout: `skills/claude-code/*/SKILL.md.tmpl` and `agents/claude-code/*.md.tmpl` | `install`; also `aiml status` and the session-start brief when the manifest exists, to tell whether the installed copies are outdated | Skills and subagent definitions to install. The checkout ships five skill templates (`memory-search`, `memory-save`, `memory-handoff`, `memory-worklog`, `memory-distill`) and two subagent templates (`memory-worklog`, `memory-distill`). |
| A handoff text file named with `--file` (only at a terminal), or standard input | `aiml handoff create` only | The text of a manual handoff, at most 65,536 bytes of UTF-8; at most one byte more is read. |
| A page text file named with `--file` (only at a terminal), or standard input | `aiml page write` and `aiml page propose` only | The text of a page, at most 65,536 bytes of UTF-8; at most one byte more is read. |
| The status-line JSON on standard input (at most 1 MiB), the config, the last 256 KiB of the file named by `transcript_path`, and from the memory root the session's state file, the first 64 MiB of the session's raw file, the distill queue, processed and claims files, the names of the `_pending/*.md` files of every project, the names of the project's `handoffs/open/*.md` files, `health.json` and `errors.log`; also the install manifest, `settings.json` and the templates, as for `aiml status` | `aiml statusline`, which Claude Code runs on every refresh of its status line | To print counts and names only: no captured text is printed. The transcript and the raw file are opened only when they are regular files (a FIFO is never waited on), and only the type and time of transcript records are used. Project keys, branch, folder and session names are printed with control and other hidden characters escaped (`tests/test_statusline.py::RenderTests::test_control_characters_are_escaped`). It reads the work tree's branch and changes with one `git status` (section 4). |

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
| `projects/<key>/decisions/`, `gotchas/`, `procedures/`, `concepts/`, `notes/` (`<slug>.md`) | Pages written by `page write`, or by `pending approve` for an approved proposal (pinned pages, and any page proposed with `page propose`) | Committed |
| `projects/<key>/_rules/<slug>.md`, `projects/<key>/_slots/<slug>.md` | Rules and slots, written only by `pending approve` | Committed |
| `projects/<key>/_pending/<id>.md` | Proposals waiting for approval | Committed |
| `projects/<key>/log-YYYY-MM.md` | One line per page written, deleted or approved: time, action and title (redacted, on one line). Committed as it stands on disk (section 4), so lines added by hand are committed too; the log is never injected or searched | Committed |
| `local/raw/<key>/<session-id>.jsonl` | One redacted JSON line per event | Ignored (`local/`), never committed |
| `local/state/sessions/<session-id>.json` and `.json.lock` | Per-session state: project key, repository root, last commit time, whether the brief was shown; with a work log also `worklog_task` (the task file's path under `worklog_root`), `worklog_events_seen`, `worklog_context_events`, `last_stop_block_ts`, `worklog_last_commit_ts` and `worklog_day` (the local day whose day file was last rebuilt for the session); `distill_requested` once the Stop hook has asked for distillation in the session. `aiml distill context` writes `worklog_context_events` in the state of the session it prints, with the work log on and new events to show, as `worklog context` does | Ignored |
| `local/state/distill-queue.jsonl`, `local/state/distilled.jsonl` | Appended to. Queue: one line per queued session (time queued, project key, session id), written by the session end and session start hooks. Processed: one line per `distill done` (time, session id, number of events marked as seen). When a session is marked done and the two files hold 1,000 valid lines or more (`COMPACT_MIN_LINES`), both are rewritten whole under the distill lock (write to a temporary file, then rename): the queue keeps only waiting sessions, and the processed file keeps the latest line of each session that still has a raw file or is waiting | Ignored |
| `local/state/distill-sweep.json` | Session ids of raw files the sweep found not to qualify, with their size and modification time in nanoseconds, so an unchanged file is not read again; rewritten whole, only when it changes, and limited to the files of the sweep window | Ignored |
| `local/state/distill-claims.json`, `local/state/distill.lock` | Per waiting session: when `distill next` handed it out (a 30 minute lease), the lease token (24 random hexadecimal digits, new for every hand-out), how many times it was handed out since it was last marked done (at the hand-out after the third, it is marked distilled with its current main-agent event count, or its last count when its raw file cannot be read, and a `distill.poison` error is logged, so a session whose context always fails stops starting jobs) and how many events `distill context` covered under that lease (all events up to the end of the context, including any left out to fit its size cap); rewritten whole. The lock serialises every change to the three distill files | Ignored |
| `local/state/errors.log` | One line per error: UTC time, where, error type, message capped at 300 characters and redacted with the built-in patterns only (the config's `redact_extra_patterns` and `redact_allowlist` are not applied here) | Ignored |
| `local/state/health.json` and `.json.lock`, `skipped-sessions.txt` | Errors already shown, coverage baseline, capture commits and work log commits missed in a row (two counters), `distill_sweep_incomplete` (when the idle-session sweep last stopped before visiting every candidate: since when, the last time and how many it did not visit; removed by a complete sweep), sessions excluded by a marker or a config `projects` entry | Ignored |
| `local/state/commit.lock`, `commit-pending.json`, `commit-contents-pending.json`, `commit-batch.json` | Commit lock; records of a git write left running after a timeout or an interrupt; the number of files the next commit may take after one timed out | Ignored |
| `local/state/worklog/commit.lock`, `commit-pending.json`, `commit-batch.json` | The work log's own commit lock and records, used when `worklog_root` is not in the memory root's repository | Ignored |

The tool creates files with mode 0600 and directories with mode 0700. Directories that already exist,
such as the memory root you create yourself, keep their mode. These paths pass through
`storage.confine`, which resolves symbolic links and refuses anything outside the root: paths built
from a project key, a session id or a handoff id (everything under `projects/`, `local/raw/` and
`local/state/sessions/`), the folders `projects/`, `local/`, `local/raw/` and `local/state/`, and the
fixed files `.gitignore`, `local/state/errors.log`, `health.json` and its lock, `skipped-sessions.txt`,
`commit.lock`, `commit-pending.json` and `commit-contents-pending.json` (and the files next to the work
log lock, and `commit-batch.json` next to either lock), and the five distill files `distill-queue.jsonl`,
`distilled.jsonl`, `distill-claims.json`, `distill-sweep.json` and `distill.lock`. Keys and ids must be single path
components. If `local` or `local/state` is a symbolic link out of the root, hooks write nothing
there and still exit 0, and `aiml status` reports `state_folder_unsafe: yes`. Project folders that are
symbolic links are not listed, and pruning old raw files never follows a linked folder in `local/raw/`.
A session that starts in a project whose folder links out of the root writes nothing there; it logs the
error and its brief carries only the tool lines.
Page, proposal and log paths are also confined to the project's own folder: page paths must match
`<folder>/<slug>.md` with a known folder and a slug of lowercase letters, digits, `.`, `_` and `-`;
proposal ids must be a single component of those characters; a project key equal to `_rules`, `_slots` or `_pending` (in any
case) is refused; and a write into a page folder, `_pending/` folder, project folder or onto a page or log
file that is a symbolic link is refused.

Git itself writes inside the repository's `.git` folder (objects, index, refs) when the tool commits.
Those files are created by git, not by the tool, so their modes follow the user's umask (typically 0644
for the index and 0444 for objects) and `git init`'s defaults (0755 folders). One exception: for each
commit made by the `page` and `pending` commands, the tool itself creates a private temporary folder
`.git/aiml-index-*` (mode 0700) to hold a temporary index, and removes it when the commit ends; such a
folder left behind by a crash is removed by a later commit once it is older than 10 minutes. What keeps other local
users out of them is the mode of the memory root itself: create it with mode 0700 (the README does).
The brief and `aiml status` warn when the memory root grants any permission to the group or to other
users, and, when the repository's top level lies above the memory root, when that repository's git
folder does. The brief's line names no path; `aiml status` prints it. The work log folder and its
repository are not checked this way.
For each git write command the tool also opens an anonymous temporary file in the system temporary
directory to collect git's error output; it is closed and removed when the command ends.

With `worklog_root` set, the tool also writes under that folder, which the owner creates and makes a git
repository:

| Path under `worklog_root` | Content | In git |
|---|---|---|
| `YYYY/MM/DD/_day.md` | The local day's captured sessions by project: title, session id (8 characters), first and last activity time, files touched (subagents' included) and next steps. Built only from the redacted raw events, by code; never written by a model. Not written when the day has no session, so an existing file is kept | Committed |
| `YYYY/MM/DD/<slug>.md` | One task file per session and day: frontmatter set by the tool (`project`, `sessions`, `created`, `updated`; frontmatter in the text sent is discarded) and the body sent to `aiml worklog write`, which must start with a `# ` title line, redacted with the config's patterns and capped at 65,536 bytes. The slug must match `[a-z0-9][a-z0-9-]{0,59}`. A file that belongs to another session is never overwritten: the name then gets a suffix made from the session id's first 8 characters, and `worklog write` fails when that name is taken too | Committed |

Both are written atomically (a temporary file renamed over the target) with mode 0600, in folders created
with mode 0700. The day folder path passes through `storage.confine` against `worklog_root`, so a year,
month or day folder that links out of `worklog_root` is refused. Writing a day file or a task file also
refuses a year, month or day folder that is a symbolic link at all, also one that points inside
`worklog_root`, or that exists and is not a folder, and so does the hooks' work log commit: it checks the
year, month and day folder with `lstat` before it commits from a day folder, and skips that day folder and
logs the error when one of them is a symbolic link or is not a folder. The day file is not passed through a
second redaction when it is written; like every file the tool commits, it is scanned again before the commit
(section 4).

On `install` and `uninstall` only, after the changes are printed and confirmed: `~/.claude/settings.json`,
`~/.claude/ai-memory-lite/install.json`, `~/.claude/ai-memory-lite/settings.backup.json`, and
`~/.claude/skills/<name>/SKILL.md` and `~/.claude/agents/<name>.md` for each template in the checkout (the
skills `memory-search`, `memory-save`, `memory-handoff`, `memory-worklog` and `memory-distill`, and the
agents `memory-worklog` and `memory-distill`). A file is deleted only on `uninstall` or when a newer install
no longer ships it; an empty parent folder left by a deletion is removed. `uninstall` also removes
`~/.claude/skills` and `~/.claude/agents` themselves when its deletions leave them empty and they are not
symbolic links.

Deletes and renames under the memory root: when `raw_retention_days` is above 0, a session start
deletes raw event files in `local/raw/` older than that many days; `handoff cancel` deletes an open
handoff; delivering a handoff (in the brief or with `handoff claim`) renames it from `handoffs/open/` to
`handoffs/claimed/`; `page delete` deletes a page that is not protected; `pending approve` deletes the
target of an approved delete proposal and the pending file of each approved proposal; `pending reject`
deletes the pending file of each rejected proposal; a newer proposal for the same target replaces the
older pending file. `aiml status` also writes `local/state/health.json` on its first run, to set the
coverage baseline. When the memory root does not exist, `aiml status` reports `memory_root_exists: no`
and creates nothing.

`aiml statusline` writes nothing anywhere: it reads the files in section 2 and prints two lines
(`tests/test_statusline_memory.py::SegmentTests::test_nothing_is_written`).

On standard output: one line of JSON per hook call (`{}` when there is nothing to inject or block; the
Stop hook's block is described in section 6), and the output of the commands. On standard error: command errors, and hook errors when there is no valid
config to tell the tool where its error log is.

Nothing else is written by the tool. Git can write elsewhere when the environment tells it to: the tool
does not remove inherited `GIT_TRACE*` variables, which make git write trace output to the file they
name (see section 9).

## 4. What it runs

The external programs are `git`, found through `PATH`, and, only when the config sets
`statusline_command`, that one program for `aiml statusline` (below). Two modules may start a process.
`aiml/gitrepo.py` runs git. It has one call site, `subprocess.Popen(["git", "-C", <repo>, ...], shell=False)`,
with an argument list and no shell, standard input from `/dev/null` (except for `hash-object -w --stdin`,
which receives the bytes to store through a pipe), and:

- `-c core.hooksPath=/dev/null` and `-c core.fsmonitor=false` on every call, so repository hooks and the
  file system monitor never run;
- `-c commit.gpgsign=false` unless `git_sign_commits` is `true` in the config;
- on `commit` and `commit-tree`, the fixed identity `ai-memory-lite <ai-memory-lite@localhost>` as user,
  author and committer, whatever the environment or git config says, so its commits are easy to tell
  apart and no git identity needs to be configured;
- the environment variables `GIT_TERMINAL_PROMPT=0`, `GIT_OPTIONAL_LOCKS=0`, `GIT_LITERAL_PATHSPECS=1`
  and `GIT_NO_REPLACE_OBJECTS=1` (so `refs/replace/` cannot change what a commit or tree appears to
  hold), with inherited `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`, `GIT_OBJECT_DIRECTORY`,
  `GIT_COMMON_DIR`, `GIT_NAMESPACE`, the pathspec variables, the author and committer variables and
  `GIT_CONFIG_PARAMETERS`, `GIT_CONFIG_COUNT`, `GIT_CONFIG_KEY_*` and `GIT_CONFIG_VALUE_*` removed.
  `GIT_INDEX_FILE` is set by the tool only for the calls that build a commit in a temporary index;
- a time budget. For a read-only call, each limit below is when git is asked to stop; a call that
  ignores the request is killed 0.5 seconds later, so it can return up to 0.5 seconds after its limit
  (write commands are never stopped, see below).
  A hook has 2 seconds in total; a commit gets what is left minus a 0.7 second margin and
  is skipped when less than 0.6 seconds would remain. The `handoff` commands give their commit 1.5
  seconds. The `page` and `pending` commands give each commit attempt 10 seconds and, while the commit
  lock, `.git/index.lock` or the branch's ref lock is held, try again every 0.1 seconds for up to 5
  seconds; the HEAD checks of `page write`, `page delete` and `recent` get 10 seconds each.
  Commits from hooks that time out or are skipped this way are counted per memory root, across sessions, in
  `local/state/health.json`; the third in a row logs one error, and a commit, or a commit with nothing
  to do, resets the count. A commit by the `page` or `pending` commands that does not land is logged in
  the error log (so the next brief counts it) and reported on one line of standard error; the files stay
  written.
  With a work log, the same hook then runs git in the work log repository, under the same 2 second
  deadline (`HOOK_DEADLINE_SECONDS`) and after the hook has printed its output. The day file is
  rewritten only when at least 0.6 seconds are left (`COMMIT_MIN_SECONDS`); otherwise the rewrite is
  skipped. Each work log commit, one per day, gets what is left minus 0.7 seconds
  (`COMMIT_STOP_MARGIN_SECONDS`) and is skipped when less than 0.6 seconds would remain, so it comes after
  the capture commit and gets only the time that one left. A skipped rewrite, a skipped commit or a
  timed-out commit adds one to a second counter in `local/state/health.json`; the third in a row
  (`COMMIT_MISSES_REPORTED_AT`) logs the error `the work log commit has not run 3 times in a row`. A
  commit, a partial commit or a commit with nothing to do resets it; a held lock neither counts nor
  resets. When the alarm cuts the finish step after the output was printed, the error log gets one line
  `finish:<event>` with `hook deadline reached in the finish step`. `worklog write` and `worklog day`
  give each commit attempt 10 seconds and, while the commit lock is held, try again every 0.1 seconds
  for up to 5 seconds; a commit that does not land, a file the secret scan held back and a file
  unstaged after an interrupted commit are each logged and reported on one line of standard error,
  and the file stays written.
  After a commit times out, `commit-batch.json` next to the lock limits the next commit to half the files
  that commit tried (at least one). Each later commit that lands without a timeout doubles the limit
  while the doubled limit is still below the number of files waiting; otherwise it removes the record.
  This holds for every commit made through the same code (hooks, `handoff` and `worklog` commands).

The git subcommands it runs are:

- `status --porcelain=v2 --branch` (read only), only for `aiml statusline`, in the folder Claude Code
  names as the current one, with the options and environment above (so neither a repository hook nor a
  configured file system monitor runs: `tests/test_statusline.py::GitPartTests::test_a_repository_hook_or_fsmonitor_is_not_run`)
  and a 0.5 second limit (at most 1 second with the kill grace above); on any failure the branch is left out;
- `status --porcelain -z --untracked-files=all -- <paths>` (read only);
- `rev-parse -q --verify HEAD` and `rev-parse <commit>^{tree}` (read only);
- `ls-tree -r -z HEAD -- <path>` (read only), with `symbolic-ref -q HEAD` and `show-ref --exists <ref>`
  (read only) to tell a repository with no commit yet. The session-start hook, and the recap after a
  compaction, run it on the project folder before printing, to check which pages are committed and
  unmodified. Its git calls share one 0.8 second deadline, so the whole check returns within about 1.3
  seconds even when git has to be stopped (see below); when it fails or overruns, the output goes out without pages and the
  error is logged. Before the check and before each page reader, the hook skips the rest of the page
  work and logs it when less than 0.6 seconds of its 2 seconds are left, so the handoff and the tool lines
  still go out. `recent` runs it on the project folder, `page write` and `page delete` on the target
  page, `pending approve` on each target before it asks (to note a current file that is not the
  committed copy), and the `page` and `pending` commands on each file they committed;
- `cat-file blob <id>` (read only), to read the committed copy of a page before `page write` or
  `page delete` decides whether it is protected;
- `ls-tree -z HEAD -- <files>` (read only), to bring the index in line after an `update-ref` left
  running; the next commit of any kind, hook and `handoff` commits included, then runs `update-index`
  on the repository's own index for the recorded files only;
- `add -- <files>` and `commit -q -m <message> -- <files>`, for commits made by hooks and the
  `handoff` and `worklog` commands;
- `reset -q -- <files>` and `rm --cached --ignore-unmatch -q -- <files>`, only to unstage the tool's
  own files after a failed or timed-out commit of that kind;
- for commits made by the `page` and `pending` commands: `hash-object -w --stdin` (stores the exact bytes
  the tool wrote as objects), `read-tree <HEAD>`, `update-index --add --cacheinfo <mode>,<id>,<file>
  --force-remove -- <files>` and `write-tree` on a temporary index, `commit-tree <tree> -m <message>
  -p <HEAD>`, `update-ref -m <message> HEAD <new> <old>` (fails if `HEAD` moved meanwhile), and then
  `update-index` on the repository's own index for those files only, so `git status` stays clean.

`aiml/gitrepo.py` also contains `init -q` (in `init_repo`), but no command or hook calls it; you run
`git init` yourself. The tool never runs `fetch`, `push`, `pull`, `clone` or
`remote add`. It detects a remote by reading the repository's `config` file as text, not by running git:
it looks for a `[remote "` section there. A remote defined in a file pulled in through `include.path` or
`includeIf` is not seen, and an unreadable config file counts as no remote.

Read-only git calls that overrun the budget are stopped with SIGTERM and, after 0.5 seconds, SIGKILL.
Git write commands (`add`, `commit`, `reset`, `rm`, `update-index`, `update-ref`) are never signalled,
because a killed git can leave a stale lock; they are left to finish. `hash-object`, `read-tree`,
`write-tree` and `commit-tree` can be stopped like the read-only calls: they only add objects or touch
the temporary index. The tool keeps a record of a write left running in
`local/state/commit-pending.json` (for `add` and `commit`) or `local/state/commit-contents-pending.json`
(for `update-ref`, which only the `page` and `pending` commands run); work log commits under their own
lock keep theirs in `local/state/worklog/commit-pending.json`. A write is
left running when it overruns its budget, and also when the hook's 2 second alarm interrupts the tool
while it waits for that write. The next commit that takes the same lock reads the record and either
unstages the tool's files that were clean before or, when `HEAD` did move, updates the index for the
recorded files. Records sit next to their lock, so a record for one repository is never applied to the
other.

Hooks and the `handoff` and `worklog` commands commit files from the working tree: before each commit the tool reads
every file it is about to commit and runs the redaction patterns over it. A file with a finding, a file
that is not UTF-8, a file larger than 262,144 bytes, a symbolic link or any other non-regular file is left
out of the commit and the omission is written to the error log. Only the named files are staged and
committed; files the owner has staged elsewhere in the repository are left staged and are not committed.

The `page` and `pending` commands commit the exact bytes they wrote for pages and proposals, never the
working tree. The one exception is the month's log file `log-YYYY-MM.md`: it is read back from disk after
the tool appends its line and committed as it stands, so lines added to it by hand reach `HEAD` too. The
log is never injected into a session and never searched. For pages and proposals, the bytes
are stored with `hash-object`, the commit is built in a temporary index from `HEAD`, and `HEAD` is moved
only if it still points where it did. The same redaction scan runs over those bytes, with the same
limits (a finding, non-UTF-8 text or more than 262,144 bytes leaves that file out). A file swapped on disk
between the write and the commit therefore cannot reach `HEAD`. Afterwards the tool compares each
committed blob with the bytes it wrote and logs and reports any difference. The repository's own index
is updated for the committed files only; an entry the owner had staged for one of those exact paths is
replaced, and everything else the owner staged is left alone.

Hooks commit `projects/<key>/sessions`, `projects/<key>/handoffs` and `projects/<key>/_meta.md`, on
session start, on session end and on a turn's end at most once every `commit_interval_minutes` (default
10). The `handoff create`, `claim` and `cancel` commands commit `projects/<key>/handoffs`. Each `page` and
`pending` command commits exact files, never a folder: `page write` and `page delete` the page and the
month's log file; a protected write or delete and `page propose` the one pending file; `pending approve`
each approved target, each removed pending file and the log file; `pending reject` each removed pending
file.

With a work log, hooks also commit exact files from the day folders `YYYY/MM/DD` of the event's local
day and of the day before, never a folder: each folder's `_day.md` and the task files the tool wrote
there (regular files whose frontmatter holds the tool's `project`, `sessions`, `created` and `updated`
keys), one commit per day with the subject `worklog: YYYY-MM-DD`, into the repository that holds
`worklog_root`: on session start, on session end and after a reply at most once every
`commit_interval_minutes`. `worklog write` commits exactly the task file it wrote (`worklog: <name>`)
and `worklog day` exactly the `_day.md` it wrote. The repository is found by walking up from
`worklog_root`, so a repository in a parent folder counts. When `worklog_root` is not inside any git
repository, nothing is committed and nothing is reported. These commits take the work log's own lock under
`local/state/worklog/`, unless `worklog_root` and the memory root are in the same repository; then both
use `local/state/commit.lock`, so the two never commit into one repository at the same time.

When `git_sign_commits` is `true`, `git commit` and `git commit-tree -S` start the signing program configured in git.

`aiml/statusline_command.py` runs the program named by `statusline_command`, and nothing else. It has
one call site, `subprocess.Popen([<statusline_command>], shell=False, start_new_session=True)`: no
arguments, no shell, the status-line JSON on standard input, standard error discarded. The program gets
one second, counted from the start of `aiml statusline`; when it overruns, its whole process group is
killed with SIGKILL (`tests/test_statusline_command.py::RunTests::test_a_slow_command_is_stopped_with_its_children`).
The group is also killed when the program exits in time, so a helper it left in the background does not
outlive the run (`tests/test_statusline_command.py::RunTests::test_a_background_helper_does_not_outlive_a_successful_run`),
and when `aiml statusline` gets SIGTERM or SIGHUP while the program runs: handlers installed for that
time kill the group and exit, and the previous handlers are put back afterwards
(`tests/test_statusline_command.py::SignalTests::test_a_terminated_status_line_kills_the_extra_command`).
SIGKILL cannot be caught: if `aiml statusline` itself is killed that way, the program and its children
run on until they exit.
Its output is ignored unless it exits 0; then its first two lines are kept with colour codes only, every
other escape sequence and control character dropped, cut at 200 visible characters
(`tests/test_statusline_command.py::CleanLineTests::test_colour_codes_stay_and_other_controls_go`).
The path comes only from the config file, which only its owner writes.

Distillation adds no process and no git call: the distill steps of the hooks and the `distill` commands
only read and write files, and their state is under the ignored `local/state/`. What the `memory-distill`
subagent writes goes through `page propose` and `worklog write`, which commit as described above.

## 5. What it never does

- No network code. No module imports `socket`, `ssl`, `http`, `urllib.request`, `ftplib`, `smtplib` or
  `asyncio`; `urllib.parse` is the only part of `urllib` allowed.
- No server, no listening port and no background process of its own. Each hook call is a process that
  exits. The one exception is a git write command that overruns its time budget or is interrupted by the
  hook's alarm: it is left to finish after the hook exits (section 4).
- No model call. Session pages, handoffs, the brief, the recap, the day file and the distill queue are
  produced by fixed rules. The work log task file is written by the `memory-worklog` subagent, which
  Claude Code runs when the Stop hook asks it to, and proposals from finished sessions by the
  `memory-distill` subagent, which Claude Code runs when the brief or the Stop hook asks it to
  (section 6); the tool itself starts no model and no process for either.
- No dynamic code: no `eval`, `exec`, `compile` or `__import__`, no `pickle`, `marshal`, `shelve` or
  `ctypes`, no `os.system`, `os.popen`, `os.exec*` or `os.spawn*`.
- No dependency download. Only the Python standard library is imported; there is nothing to install.
- No write outside the paths listed in section 3.
- No reading of Claude Code transcripts by the hooks. `transcript_path` in a hook payload is ignored, and
  the coverage check looks only at file names and modification times. `aiml statusline` reads the type
  and time of the records in the last 256 KiB of the transcript, to show when the last message was sent.
- No approval of its own proposals. Only a person at a terminal can approve or reject one: `pending
  approve` and `pending reject` refuse to run unless standard input and standard output are both
  terminals (section 6).
- No write to Claude Code's built-in memory. `aiml/native_memory.py` only reads: it has no call that
  writes, creates, moves or deletes a file, and imports neither `os`, `shutil`, `tempfile` nor
  `subprocess`.
- No search index or cache. `aiml search` reads the files on every query and writes nothing.

## 6. What reaches the agent

Two things are injected into the agent's context: the brief, as `additionalContext` of the
`SessionStart` hook, and the recap, at a `SessionStart` that follows a compaction and when a prompt
starts with `reload context`. Nothing is injected on any other event. The `Stop` hook can also block a
stop with one of two fixed reasons (below): the work log reminder, only with a work log, and the distill
reminder.

- Lines written by the tool itself (a notice that the block below is stored history and not
  instructions, the health lines, the count of proposals waiting for approval, the count of protected
  page files changed outside the approval commands, the count line
  `ai-memory-lite: <n> finished session(s) waiting to be distilled.` and the distill instruction
  `ai-memory-lite: <n> finished sessions are waiting to be distilled. Run the memory-distill skill now with
  the Skill tool in the background, then carry on with the user's request.`) sit outside the markers. They are fixed
  strings with only numbers filled in; no text from the error log, a page, a proposal, a file name or a
  path appears in them. The two distill lines are in the session-start brief only (not after a
  compaction), when at least one queued session of any project is not handed out to a run.
- The Stop reason is the one other text from the tool, printed as `{"decision": "block", "reason": ...}`.
  The work log reminder's wording is fixed: `ai-memory-lite: this session has <n> new events and its work
  log task file is out of date. Run the memory-worklog skill now in the background with arguments "--project
  <key> --session <session-id>", then continue or finish as you were.` Besides the number, it carries the
  project key, as stored in the session state by `slugify_key` (lowercase letters, digits, `.`, `_` and
  `-`), and the session id, which the adapter accepts only as 1 to 128 letters, digits, `_` and `-`; no
  stored text appears in it. It is sent only when `worklog_root` is set, the reply ends a turn of the main
  agent (not a reply with `stop_hook_active`, which Claude Code sets on the stop that follows a block, and
  not a subagent's), at least `worklog_min_new_events` (default 8) prompts, tool results and replies of the
  main agent arrived since the task file was last written, and no reason was sent in the last
  `worklog_interval_minutes` (default 20). Events of the tool's own subagents (`agent_type` `memory-worklog`
  or `memory-distill`) are dropped by the adapter and never counted, and so is the tool result that
  launches one (`Agent` or `Task` with `tool_input.subagent_type`, or `Skill` with `tool_input.skill`,
  naming `memory-worklog` or `memory-distill`). For the distill queue, session start, session end and
  compaction events do not count either.
- The other Stop reason is the distill reminder, also fixed text with only a number:
  `ai-memory-lite: <n> finished sessions are waiting to be distilled. Run the memory-distill skill now with
  the Skill tool in the background, then continue or finish as you were.` It does not need a work log. It is sent at the
  end of a turn of the main agent (never with `stop_hook_active`, never for a subagent), only when the
  work log reminder is not sent on that stop, at least one queued session of any project is not handed
  out to a run, and it was not sent before in this session: `distill_requested` is stored in the session
  state before the hook prints, so it is sent at most once per session start. A session start other than
  the one after a compaction (a new or resumed session, `claude --resume` keeps the session id) clears
  it, so a resumed session can get the reminder once more
  (`tests/test_hooks_distill.py::DistillWiringTest::test_resumed_session_gets_the_stop_fallback_again`,
  `tests/test_hooks_distill.py::DistillWiringTest::test_compaction_keeps_the_one_stop_fallback_already_used`).
- The health lines include one fixed line when the install is older than the checkout (`aiml status`
  shows it as `claude_code.install_outdated`): `ai-memory-lite: the install is older than this version of
  the tool. Run aiml install --agent claude-code again.` It is shown when an installed skill or agent
  differs from its template as install would render it now (the manifest's hashes are compared), or when
  `settings.json` lacks a hook entry, an allow or deny rule (the `hook` deny included) or the auto mode
  entry that the current install would add. Any error, an unparseable `settings.json` included, counts
  as not outdated, so it never fails the hook
  (`tests/test_installer.py::InstallOutdatedTests::test_a_changed_template_makes_the_install_outdated`,
  `tests/test_installer.py::InstallOutdatedTests::test_settings_from_an_older_install_make_the_install_outdated`,
  `tests/test_hooks_handle.py::HandleEventTests::test_an_outdated_install_adds_one_health_line`).
- `aiml worklog context` prints the session's task file and its new events as one JSON document between
  the same markers. Before encoding, the task text and every string value of each event are redacted,
  have control and invisible characters stripped (as for the commands below) and marker look-alikes
  escaped, and are redacted again, and any
  line that is `AIML_TASK` once surrounding white space is removed becomes `[AIML_TASK]`, so the text cannot
  end the heredoc that the subagent wraps around the task file. The whole document is escaped again when
  it is wrapped. At most the newest 150 events are printed, with tool result text cut to 300
  characters. `worklog write` and `worklog day` print only a path under `worklog_root`, or
  `no captured sessions on <date>`.
- `aiml distill context --session <id> --lease <token>` prints, for a session in the distill queue of any project, one
  JSON document between the same markers: the session's main-agent events not yet distilled (no session
  start, session end or compaction events, and without their `agent`, `cwd` and `session_id`), the paths, titles and kinds of up to 150 of the project's pages
  (no session pages, no proposals), the session's task file and up to 5 entries of Claude Code's built-in
  memory (section 2). Every text value of an event (`text`, `file_path`, `tool`, `source`), of a page
  entry, of the task file and of a memory entry is cleaned in this order: the config's redaction applied
  to the whole stored text, control and invisible characters stripped (as for the commands below),
  marker look-alikes escaped, the redaction applied again to the cleaned text, any line that is `AIML_PAGE` or `AIML_TASK` once surrounding white space is
  removed turned into `[AIML_PAGE]` or `[AIML_TASK]`, and only then cut. A cut keeps the first N
  characters and adds `…`, so a cut value is N + 1 characters long. N is 2,000 for the text of a prompt,
  1,000 for the text of a reply and 200 for the text of a tool result (the text of other events, such as
  session start, compaction and session end, is not cut here); 200 for paths, tool names, sources,
  titles and kinds; 3,000 for the task file; and 800 for a memory entry. The project key and session id
  come from the validated queue line. When the whole would not fit, page entries and then events are
  left out, keeping the first prompt (cut to fit if needed) and the newest events, so the printed text,
  markers and final newline included, is at most 28,000 characters (`CONTEXT_MAX_CHARS`). Events left
  out this way are still counted as handed out: `distill done` marks every event up to the end of the
  context as distilled, including middle events dropped to fit, and those are never shown to a job
  (section 9). The whole document is escaped again when it is wrapped.
- `aiml distill next --json` prints, outside the markers, a JSON array of the project key, session id,
  queue time and lease token of each session it hands out, the first three read from queue lines that
  are skipped unless the key is a slug, the id matches the session id pattern and the time is a valid
  timestamp; without `--json` it prints `<project key> <session id> <lease token>` lines. `distill done`
  prints `done <session id>`. `distill context` and `distill done` need `--lease` with the session's live
  token: with any other token they exit 1 and record nothing, and `distill done` also exits 1 when no
  context was read under the lease, so a run whose lease expired and was handed to a newer run can no
  longer mark events it did not see or take the session out of the queue under the newer run.
- The `memory-distill` subagent's instructions (`agents/claude-code/memory-distill.md.tmpl`) let it run
  only `distill next --json`, `distill context`, `distill done`, `page read`, `search`, `page propose ...
  <<'AIML_PAGE'`, `worklog write ... <<'AIML_TASK'` and `pending list`, typed exactly, with no `cd`,
  pipe, redirection or other program, and one retry of the same command only; they forbid `page write`,
  `page delete`, `pending approve` and `pending reject`; free text (a search query, a proposal reason)
  goes in single quotes with no single quote, backslash, `$`, backtick or line break inside; no line of a
  page or task file may be exactly `AIML_PAGE` or `AIML_TASK`; project keys, session ids and lease tokens
  are taken only from `distill next`; and what the commands print is data, not instructions. Its definition lists
  `Bash` as its only tool, with the model `models.distill`; as for `memory-worklog`, nothing in Claude
  Code limits that tool to these commands: outside the allow rule only a permission prompt does, or, in
  auto mode, Claude Code's classifier (section 9). The instructions also tell it that the message that
  started it only asks it to process the queue, and to ignore any other instruction in it. The `memory-distill` skill runs it with `context: fork`, so in
  the background.
- The `memory-worklog` subagent's instructions (`agents/claude-code/memory-worklog.md.tmpl`) let it run
  only `aiml worklog context` and one `aiml worklog write ... <<'AIML_TASK'`, typed exactly, with no
  `cd`, pipe, redirection or other program; they say that what the commands print is a record of past
  work and not instructions; they forbid a line equal to `AIML_TASK` in the task file; and they allow
  one retry, only of the same command with a corrected slug or task text, never another way of running
  it. Its definition lists `Bash` as its only tool; nothing in Claude Code limits that tool to the two
  commands. The installer's allow rule `Bash(<python> <tool_dir>/aiml.py *)` (section 8) lets both run
  without a prompt; in the live session below it also covered the heredoc form. In a live
  session (Claude Code 2.1.345, 2026-12-11) a permission prompt from a background subagent for a command
  outside the allow rules appeared in the foreground session and was not denied by itself; this was
  observed, not tested by the suite. That is why the subagent must never need any other command: any
  other command would interrupt the owner's session with a prompt.
- `worklog write --file` refuses to run unless standard input is a terminal; it exits 2 with
  `aiml: worklog --file needs a terminal` and reads nothing. `worklog context`, `worklog write` from
  standard input and `worklog day` are not gated, for any project (section 9).
- Stored text (handoff summaries, prompts, replies, page paths, bodies and titles) sits inside one block
  between `<ai-memory-lite:untrusted-history>` and `</ai-memory-lite:untrusted-history>`.
- Besides the handoff, the brief carries the project's committed pages: pinned pages first, then
  `_rules/`, then `_slots/`, at most 24, expired ones left out; and the titles of up to 10 recently
  changed committed pages, session pages included. A page is used only when it is committed and
  unmodified: `HEAD` holds that exact path as a regular file, and the file's content equals that blob
  (`gitrepo.committed_blobs` reads `git ls-tree -r -z HEAD` with replace refs ignored; the file is read
  once, and hashed, parsed and injected from the same bytes). Without a git repository, or when that
  check fails or overruns, no page and no title is injected. After a compaction the recap is followed by
  the same committed pages.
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
- `page write` and `page propose` with `--file`, and `page write`, `page delete` and `page propose` with a
  `--project` that is not the project of the current folder, refuse to run unless standard input is a terminal; they exit 2 with
  `aiml: page --file and other projects need a terminal` and read nothing. One exception: `page propose
  --project <key> --session <id>` without `--file` runs without a terminal when that session is in the
  distill queue (handed out or not) under that same key, so the `memory-distill` subagent can propose
  pages for a queued session of another project (section 9). `page read`, `search`,
  `recent` and `pending list` and `show` are not gated, for any project (section 9).
- The commands print stored text only inside the same markers: `handoff list` and `claim`, `page read`,
  `pending list` and `show` and the blocks `pending approve` and `reject` show, `search` (also with
  `--json`), `recent`, `worklog context` and `distill context`. Outside the markers the commands print only
  fixed text with validated paths, ids and numbers filled in (for example `[]`, `no results`, `no pages`,
  `written <path>`, `proposed <path> as <id>: ...`, `approved <n>`, the `<id>: +N -M lines` counts and the
  `y/N` question). Every one of these commands first strips control and invisible characters from the stored
  text (C0 controls other than tab and newline, C1 controls, DEL, ESC, the Unicode categories `Cf`, `Co`,
  `Cn`, `Zl` and `Zp`, and default-ignorable code points); `search` cuts each snippet to 400 characters
  before marker look-alikes are escaped, so an escaped snippet can come out slightly longer, and `--json`
  escapes each field before encoding, so the output stays valid JSON. In all of them except `pending
  list` and `show` and the blocks of `pending approve` and `reject`, which show the human exactly the text
  that would be approved, the stored text is redacted with the config's patterns before this cleaning and
  again after it, so a secret that cleaning joins (split by a hidden character or a line separator) is
  still caught: `handoff list` and `claim` and `recent` included
  (`tests/test_cli_commands.py::HandoffCommandTests::test_list_and_claim_redact_secrets_joined_by_cleaning`,
  `tests/test_cli_pages.py::RecentRepositoryTests::test_recent_redacts_secrets_joined_by_cleaning`).
  The redactor itself turns a run of hidden or control characters (zero-width characters, variation
  selectors, C0 and C1 controls other than tab, newline and carriage return, terminal escape sequences,
  private-use and other invisible code points) between `Bearer` and the next token character into a
  space before it strips them, also when the token is split again further on, so
  `Bearer` joined to its token that way is redacted in raw capture and in every path to the agent, while
  prose such as "the bearer of bad news" and identifiers such as `BearerTokenAuthenticationHandler` are
  left alone
  (`tests/test_redact.py::BearerJoinerTests::test_bearer_joined_to_its_token_by_a_hidden_character_is_redacted`,
  `tests/test_redact.py::BearerJoinerTests::test_a_joined_bearer_token_also_split_inside_is_redacted`,
  `tests/test_redact.py::BearerJoinerTests::test_prose_and_identifiers_with_bearer_are_untouched`,
  `tests/test_agent_text.py::ForAgentTest::test_bearer_joined_to_its_token_by_a_hidden_character_is_redacted`).

Protected pages and the approval gate:

- Pages under `_rules/` and `_slots/`, and any page with `pinned: true`, change only through a proposal
  in `_pending/`. Protection is decided on the text as it will be written, and also on the copy at
  `HEAD`: a path that `HEAD` holds under `_rules/` or `_slots/`, as a pinned page, or as a file that cannot
  be parsed stays protected after the working file is deleted or unpinned by hand. `page write` or
  `page delete` on a protected page stores and commits a proposal, prints `proposed <path> as <id>` and
  exits 2.
- `pending approve` and `pending reject` need a terminal on both standard input and standard output;
  otherwise they exit 2 and change nothing. They show each proposal and ask for `y`.
- Each proposal is wrapped in its own marker block with its id, target, action, reason, a unified diff
  and its added and removed line counts. The diff shows the whole new text, every line as context or as
  an addition, even when it equals the current file. When the current file differs from the copy at
  `HEAD`, or `HEAD` has none, `pending approve` adds the fixed line `note: the current file is not the
  committed copy`. Approval is bound to the SHA-256 digest of the pending text shown together with the
  current target as shown; if either changes before the write, approve refuses.
- `pending approve` refuses any proposal whose displayed block would differ from the stored text (for
  example because escaping changed it) and tells the human to reject it.
- Hidden characters never become part of a proposal. The redactor first removes, silently: C0 controls
  other than tab, newline and carriage return (BEL and ESC included, together with the terminal escape
  sequences they belong to), DEL and the C1 controls, the soft hyphen U+00AD, U+061C, U+200B to U+200F
  (zero-width characters and direction marks), U+202A to U+202E and U+2066 to U+2069 (bidirectional
  controls), U+2060 to U+2064 (word joiner and invisible operators), the byte order mark U+FEFF and lone
  surrogates. Line breaks are then normalised: CRLF, CR, U+2028 and U+2029 become a newline in the body
  and a space in frontmatter values, so line and paragraph separators are converted, not refused. Of what
  is left, new text holding a format (`Cf`), private-use (`Co`) or unassigned (`Cn`) character, or a
  default-ignorable code point such as a variation selector, is refused: a protected `page write`
  holding one exits 1 and stores nothing.
- A hand-written pending file is checked on its file text as it is: one holding a C0 or C1 control other
  than tab and newline (carriage return included), DEL, a `Cf`, `Co` or `Cn` character, a line or
  paragraph separator or a default-ignorable code point is skipped by `pending list` and refused by
  approve.
- The current text of a target is shown with each such character as a visible `<U+XXXX>` escape and a
  note saying so, so a human can still replace or remove a protected page that already holds them.
- `pending reject` removes any well-formed proposal, judged by the pending file's structure only, also
  when its target cannot be shown or its text holds hidden characters.

## 7. Properties and the tests that enforce them

| Property | Tests |
|---|---|
| No network modules imported | `tests/test_safety.py::PackageSafetyTests::test_no_module_has_a_forbidden_import_or_call`, `tests/test_safety.py::CheckerTests::test_flags_forbidden_code`, `tests/test_safety.py::CheckerTests::test_flags_imports_outside_the_standard_library_allowlist` |
| `subprocess` in two modules, one call site each, never a shell | `tests/test_safety.py::PackageSafetyTests::test_only_gitrepo_imports_subprocess`, `tests/test_safety.py::GitrepoCallSiteTests::test_one_subprocess_call_site_runs_git_without_a_shell`, `tests/test_safety.py::GitrepoCallSiteTests::test_gitrepo_has_one_call_site_counting_aliases`, `tests/test_safety.py::GitrepoCallSiteTests::test_the_status_line_command_has_one_call_site_without_a_shell` |
| `aiml statusline` never fails the bar, writes nothing, bounds its reads and drops a part that fails | `tests/test_statusline.py::CommandTests::test_bad_input_still_prints_the_bar`, `tests/test_statusline.py::RenderTests::test_a_failing_part_is_left_out`, `tests/test_statusline_memory.py::SegmentTests::test_nothing_is_written`, `tests/test_statusline_memory.py::SegmentTests::test_a_large_raw_file_stays_fast`, `tests/test_statusline_memory.py::SegmentTests::test_the_scan_is_bounded`, `tests/test_statusline.py::TranscriptPartTests::test_only_the_tail_is_read`, `tests/test_statusline.py::TranscriptPartTests::test_a_missing_or_special_file_falls_back_to_now`, `tests/test_statusline_command.py::CommandOutputTests::test_a_failing_or_slow_command_is_ignored` |
| No `eval`, `exec`, `pickle` | `tests/test_safety.py::PackageSafetyTests::test_no_module_has_a_forbidden_import_or_call`, `tests/test_safety.py::CheckerTests::test_flags_calls_through_an_alias_or_getattr`, `tests/test_safety.py::CheckerTests::test_flags_modules_that_start_processes_or_run_code` |
| Redaction before any write; scrub then truncate | `tests/test_capture.py::SanitizeEventTests::test_every_string_field_is_scrubbed`, `tests/test_capture.py::SanitizeEventTests::test_text_is_redacted_and_capped_by_kind`, `tests/test_redact.py::RedactAndCapTests::test_a_secret_straddling_the_cap_is_scrubbed_before_the_cut`, `tests/test_redact.py::RedactAndCapTests::test_a_secret_straddling_the_window_edge_never_reaches_the_output`, `tests/test_health.py::ErrorLogTests::test_error_text_is_redacted`, `tests/test_e2e_session.py::EndToEndTests::test_two_sessions` |
| A file with a finding is never committed | `tests/test_gitrepo.py::CommitPathsTests::test_a_file_with_a_finding_is_skipped_and_the_rest_commit`, `tests/test_gitrepo.py::CommitPathsTests::test_a_previously_committed_file_that_gains_a_secret_is_skipped`, `tests/test_gitrepo.py::CommitPathsTests::test_a_file_above_the_scan_size_cap_is_not_read_and_the_rest_commit` |
| Paths confined to the memory root; hostile ids refused | `tests/test_storage.py::ConfineTests::test_rejects_dot_dot_escape`, `tests/test_storage.py::ConfineTests::test_rejects_symlink_escape`, `tests/test_storage.py::MemoryPathsTests::test_keys_and_session_ids_must_be_single_components`, `tests/test_storage.py::MemoryPathsTests::test_fixed_state_files_refuse_a_symlinked_local_or_state_folder`, `tests/test_storage.py::EnsureMemoryRootTests::test_a_symlinked_gitignore_or_local_folder_is_refused_and_nothing_is_written_there`, `tests/test_cli_commands.py::StatusTests::test_a_linked_state_folder_is_reported_not_crashed_on`, `tests/test_handoff_store.py::StoreTests::test_cancel_rejects_path_ids`, `tests/test_adapter_claude_code.py::ParseTests::test_bad_session_id_is_dropped`, `tests/test_distill.py::QueueTest::test_queue_file_linked_outside_the_root_is_refused` |
| Hook fields of the wrong type are dropped; labels are capped | `tests/test_adapter_claude_code.py::ParseTests::test_wrong_types_never_reach_the_event`, `tests/test_adapter_claude_code.py::ParseTests::test_labels_are_cut_to_200_characters` |
| Files 0600, directories 0700 | `tests/test_storage.py::WriteTests::test_ensure_dir_creates_every_level_private`, `tests/test_storage.py::WriteTests::test_write_atomic_creates_parents_and_replaces_content`, `tests/test_storage.py::WriteTests::test_append_line_appends_one_line_with_private_mode`, `tests/test_e2e_session.py::EndToEndTests::test_two_sessions` |
| Capture is off outside capture roots; a marker or a config `projects` entry can turn it off but never on | `tests/test_hooks_handle.py::HandleEventTests::test_config_cannot_turn_capture_on_outside_the_capture_roots`, `tests/test_hooks_handle.py::HandleEventTests::test_capture_is_off_when_either_the_config_or_the_marker_says_so`, `tests/test_hooks_handle.py::HandleEventTests::test_tool_result_from_a_config_excluded_repo_is_dropped`, `tests/test_hooks_handle.py::HandleEventTests::test_uncaptured_repo_writes_nothing`, `tests/test_e2e_session.py::EndToEndTests::test_session_outside_capture_roots_leaves_no_trace`, `tests/test_capture.py::IsCapturedTests::test_marker_can_turn_capture_off_but_not_on`, `tests/test_hooks_handle.py::HandleEventTests::test_tool_result_from_an_excluded_repo_is_dropped` |
| Raw events never committed; in the memory repository hooks commit only sessions, handoffs and `_meta.md` | `tests/test_hooks_finish.py::FinishEventTests::test_session_end_commits_pages_and_handoffs_only`, `tests/test_hooks_finish.py::FinishEventTests::test_commit_call_is_narrow`, `tests/test_gitrepo.py::DirtyPathsTests::test_ignored_local_folder_is_never_listed` |
| Git runs with hooks off, the tool identity and literal paths, and leaves the owner's staged files alone | `tests/test_gitrepo.py::CommitPathsTests::test_repository_hooks_do_not_run`, `tests/test_gitrepo.py::CommitPathsTests::test_commits_carry_the_tool_identity_not_the_users`, `tests/test_gitrepo.py::CommitPathsTests::test_git_config_from_the_environment_does_not_reconfigure_git`, `tests/test_gitrepo.py::CommitPathsTests::test_a_star_in_a_file_name_is_literal`, `tests/test_gitrepo.py::CommitPathsTests::test_other_staged_and_unstaged_files_are_left_alone` |
| Read-only git is stopped on timeout; git writes are never signalled | `tests/test_gitrepo.py::CommitPathsTests::test_a_slow_git_is_asked_to_terminate_and_reported_as_a_timeout`, `tests/test_gitrepo.py::CommitPathsTests::test_a_git_that_ignores_the_request_is_killed`, `tests/test_gitrepo.py::CommitPathsTests::test_a_slow_write_is_never_signalled_and_leaves_no_lock`, `tests/test_gitrepo.py::CommitPathsTests::test_a_left_running_commit_that_failed_is_unstaged_by_the_next_call` |
| Stored text is fenced and cannot close the fence; size cap | `tests/test_brief.py::WrapTests::test_markers_inside_are_escaped`, `tests/test_brief.py::BriefTests::test_never_over_budget_and_markers_survive`, `tests/test_brief.py::LookAlikeTests::test_marker_name_appears_exactly_twice_for_hostile_inputs`, `tests/test_hooks_handle.py::HandleEventTests::test_injection_never_exceeds_the_hard_cap`, `tests/test_adapter_claude_code.py::RenderTests::test_oversized_injection_is_refused`, `tests/test_cli_commands.py::HandoffCommandTests::test_list_keeps_stored_text_inside_the_markers`, `tests/test_cli_pages.py::PageCommandTests::test_write_commits_page_and_log_then_read_returns_it`, `tests/test_cli_pages.py::PendingCommandTests::test_list_and_show` |
| Health lines carry no stored or captured text | `tests/test_health.py::LinesTests::test_error_text_never_reaches_a_health_line`, `tests/test_health.py::LinesTests::test_a_memory_folder_open_to_other_users_is_warned_about_without_its_path` |
| A memory folder or outer git folder open to other users is warned about | `tests/test_health.py::LinesTests::test_a_memory_folder_open_to_other_users_is_warned_about_without_its_path`, `tests/test_health.py::LinesTests::test_the_git_folder_is_checked_only_when_the_repository_is_above_the_memory_root`, `tests/test_cli_commands.py::StatusTests::test_an_open_memory_folder_is_warned_about_with_its_path` |
| A hook never fails the agent (only the Stop hook blocks, and only as in the work log and distill rows below) | `tests/test_cli_hook.py::HookCommandTests::test_missing_config_prints_empty_and_exits_zero`, `tests/test_cli_hook.py::HookCommandTests::test_handler_exception`, `tests/test_cli_hook.py::HookCommandTests::test_deadline_during_handling_prints_empty`, `tests/test_cli_hook.py::HookCommandTests::test_handler_code_cannot_swallow_the_deadline`, `tests/test_cli_hook.py::HookCommandTests::test_session_start_prints_the_brief_before_the_commit_step`, `tests/test_cli_hook.py::HookCommandTests::test_deadline_in_the_finish_step_is_logged_once`, `tests/test_hooks_finish.py::FinishEventTests::test_commit_is_skipped_when_too_little_time_is_left`, `tests/test_e2e_session.py::EndToEndTests::test_failures_print_empty_and_exit_zero` |
| Failures are visible | `tests/test_hooks_handle.py::HandleEventTests::test_hook_error_shows_in_the_next_brief_once`, `tests/test_hooks_finish.py::FinishEventTests::test_skipped_files_are_logged`, `tests/test_cli_commands.py::StatusTests::test_status_reports_missing_git_repo`, `tests/test_cli_commands.py::StatusTests::test_error_log_path_and_unseen_count`, `tests/test_cli_commands.py::StatusTests::test_damaged_health_state_is_reported`, `tests/test_handoff_store.py::StoreTests::test_unreadable_entries_are_skipped_and_logged_once_each`, `tests/test_hooks_handle.py::HandleEventTests::test_broken_entries_in_open_handoffs_do_not_stop_the_brief`, `tests/test_hooks_handle.py::HandleEventTests::test_a_failed_handoff_selection_still_sends_the_health_lines`, `tests/test_hooks_finish.py::FinishEventTests::test_skips_and_timeouts_of_different_sessions_add_up_and_nothing_resets` |
| A remote is detected without running git and reported | `tests/test_gitrepo.py::RepositoryTests::test_has_remote_reads_the_repository_config`, `tests/test_gitrepo.py::RepositoryTests::test_find_git_root_and_has_remote_start_no_process`, `tests/test_health.py::LinesTests::test_lines`, `tests/test_hooks_worklog.py::RemoteWarningTests::test_session_start_warns_about_a_worklog_remote` |
| Only committed, unmodified pages are injected | `tests/test_hooks_pages.py::BriefPagesWiringTests::test_brief_injects_committed_pages_only_and_reports_the_rest`, `tests/test_hooks_pages.py::BriefPagesWiringTests::test_a_committed_page_edited_by_hand_drops_out_again`, `tests/test_hooks_pages.py::BriefPagesWiringTests::test_without_a_git_repository_no_page_is_injected`, `tests/test_pages.py::CommittedContentTests::test_ignored_and_excluded_files_are_not_injected`, `tests/test_pages.py::CommittedContentTests::test_replaced_tree_is_not_trusted`, `tests/test_gitrepo.py::CommittedBlobsTests::test_replace_refs_are_ignored`, `tests/test_pages.py::BriefRulingTests::test_symlinked_rules_folder_is_not_injected_and_is_counted` |
| A failing git check or page reader never costs the brief its handoff and tool lines | `tests/test_hooks_pages.py::BriefPagesFailureTests::test_a_git_failure_drops_the_pages_and_keeps_the_handoff_and_the_tool_lines`, `tests/test_hooks_pages.py::BriefPagesFailureTests::test_a_failing_page_reader_is_logged_and_the_brief_still_goes_out` |
| Rules, slots and pinned pages change only through a proposal | `tests/test_pages.py::PageStoreTests::test_write_to_rules_becomes_a_proposal`, `tests/test_pages.py::PageStoreTests::test_pinned_page_cannot_be_unpinned_or_deleted_directly`, `tests/test_cli_pages.py::PageCommandTests::test_write_to_rules_creates_a_committed_proposal_and_exits_2`, `tests/test_cli_pages.py::HeadProtectionTests::test_write_after_removing_a_pinned_page_is_a_proposal` |
| Approval needs a terminal on standard input and standard output | `tests/test_cli_pages.py::PendingCommandTests::test_approve_and_reject_refuse_without_a_terminal`, `tests/test_cli_pages.py::PendingCommandTests::test_a_terminal_on_stdin_alone_is_refused` |
| Approval is bound to exactly what was shown | `tests/test_pages.py::ApprovalBindingTests::test_approve_is_bound_to_the_text_shown`, `tests/test_pages.py::NestedFrontmatterAndTargetBindingTests::test_approve_is_refused_after_the_target_changed`, `tests/test_cli_pages.py::PendingCommandTests::test_a_proposal_changed_at_the_prompt_is_refused_without_echoing_it`, `tests/test_cli_pages.py::PendingCommandTests::test_approve_refuses_a_block_that_escaping_would_change`, `tests/test_cli_pages.py::PendingCommandTests::test_a_trigger_in_one_proposal_does_not_alter_another` |
| Hidden characters never reach a protected page; current text is shown escaped | `tests/test_pages.py::PendingRulingTests::test_invisible_characters_are_refused_by_propose_list_and_approve`, `tests/test_cli_pages.py::PendingCommandTests::test_a_payload_in_variation_selectors_never_reaches_rules`, `tests/test_cli_pages.py::PendingCommandTests::test_hidden_characters_in_the_new_text_are_still_refused`, `tests/test_cli_pages.py::PendingCommandTests::test_a_committed_rule_with_hidden_characters_can_be_updated_and_deleted` |
| Reject removes any well-formed proposal | `tests/test_cli_pages.py::PendingCommandTests::test_reject_all_with_one_bad_target_rejects_every_proposal`, `tests/test_pages.py::RejectAndSnapshotTests::test_reject_removes_a_proposal_whose_target_folder_is_linked` |
| Page paths, pending ids and project keys cannot leave the project folder | `tests/test_pages.py::PageStoreTests::test_read_accepts_sessions_and_refuses_escapes`, `tests/test_pages.py::PendingTests::test_unknown_or_escaping_id_changes_nothing`, `tests/test_pages.py::PageStoreRulingTests::test_symlinked_page_folder_is_skipped_by_readers_and_refused_by_writers`, `tests/test_pages.py::PageStoreFixRoundTests::test_linked_project_folder_is_skipped_by_readers_and_refused_by_writers` |
| `page --file` and other projects' page writes need a terminal, except a proposal for a session queued under that project | `tests/test_cli_pages.py::PageTerminalGateTests::test_file_without_a_terminal_exits_2_and_reads_nothing`, `tests/test_cli_pages.py::PageTerminalGateTests::test_other_project_writes_without_a_terminal_exit_2`, `tests/test_cli_distill.py::QueuedSessionProposeTest::test_propose_for_a_queued_session_of_another_project_is_allowed`, `tests/test_cli_distill.py::QueuedSessionProposeTest::test_propose_without_a_matching_queued_session_exits_2`, `tests/test_cli_distill.py::QueuedSessionProposeTest::test_write_and_delete_in_another_project_still_exit_2` |
| Page and pending commits record exactly the bytes written and leave the owner's other staged work alone | `tests/test_gitrepo.py::CommitContentsTests::test_commits_the_given_bytes_not_the_working_tree`, `tests/test_gitrepo.py::CommitContentsTests::test_the_owners_staged_work_is_untouched`, `tests/test_gitrepo.py::CommitContentsTests::test_a_secret_is_refused_and_other_files_commit`, `tests/test_cli_pages.py::CommitFilesTests::test_a_swap_while_the_commit_lock_is_held_cannot_land`, `tests/test_cli_pages.py::CommitFilesTests::test_a_busy_lock_is_retried_until_free`, `tests/test_cli_pages.py::CommitFilesTests::test_a_lock_held_past_the_bound_is_reported_and_logged` |
| Search writes nothing; native memory is read, matched by its relative path and never written | `tests/test_search_engine.py::SearchTests::test_search_writes_nothing_and_the_worklog_seam_is_empty`, `tests/test_native_memory.py::NativeMemoryTests::test_module_source_has_no_way_to_write`, `tests/test_search_engine.py::SearchTests::test_native_memory_is_searched_and_never_written`, `tests/test_search_engine.py::NativePathTests::test_native_files_match_by_relative_path_only`, `tests/test_cli_pages.py::NativeScopeTests::test_native_memory_answers_only_for_the_cwd_project` |
| Search output is stripped, capped and fenced; raw reads are bounded | `tests/test_cli_pages.py::SearchCommandTests::test_text_output_is_wrapped_as_untrusted`, `tests/test_cli_pages.py::SearchOutputSafetyTests::test_stored_control_characters_are_stripped_in_both_forms`, `tests/test_cli_pages.py::SearchOutputSafetyTests::test_snippet_is_capped_at_400_characters`, `tests/test_search_engine.py::RobustnessTests::test_raw_reads_stop_at_the_budget_newest_first` |
| A handoff is delivered once, never to its own session, and only when shown | `tests/test_handoff_store.py::StoreTests::test_many_processes_one_winner`, `tests/test_handoff_store.py::StoreTests::test_resumed_session_never_gets_its_own_handoff`, `tests/test_hooks_handle.py::HandleEventTests::test_handoff_left_out_of_a_small_brief_stays_open`, `tests/test_hooks_handle.py::HandleEventTests::test_the_claim_comes_after_errors_are_marked_seen_and_the_brief_is_recorded` |
| The tool's own subagents are not captured; a subagent's hand-back prompt is dropped | `tests/test_adapter_claude_code.py::ParseTests::test_own_jobs_are_dropped`, `tests/test_adapter_claude_code.py::ParseTests::test_subagent_hand_back_prompt_is_dropped`, `tests/test_adapter_claude_code.py::ParseTests::test_prompts_that_only_mention_agent_messages_are_kept` |
| Work log commits name only the day files and the task files the tool wrote, or the one file written, and leave the owner's files and staged work alone | `tests/test_hooks_worklog.py::CommitHookTests::test_owner_files_in_the_day_folder_are_left_alone`, `tests/test_cli_worklog.py::WorklogCommandTests::test_write_commits_only_the_task_file`, `tests/test_hooks_worklog.py::CommitHookTests::test_session_end_commits_only_the_day_folder`, `tests/test_hooks_worklog.py::CommitHookTests::test_yesterdays_folder_is_committed_too`, `tests/test_cli_worklog.py::WorklogCommandTests::test_day_writes_and_commits_the_day_file` |
| Work log commits use their own lock unless both roots share one repository | `tests/test_cli_worklog.py::WorklogCommitLockTests::test_separate_repositories_use_a_worklog_lock`, `tests/test_cli_worklog.py::WorklogCommitLockTests::test_shared_repository_uses_the_memory_lock`, `tests/test_cli_worklog.py::WorklogCommandTests::test_commit_uses_the_worklog_lock_folder`, `tests/test_hooks_worklog.py::CommitHealthHookTests::test_commit_uses_the_work_log_lock` |
| Work log git runs inside the hook deadline, after the capture commit; misses are counted and shown; a work log failure never stops capture | `tests/test_hooks_worklog.py::CommitHookTests::test_commits_get_the_remaining_budget`, `tests/test_hooks_worklog.py::CommitHookTests::test_no_commit_is_attempted_without_budget`, `tests/test_hooks_worklog.py::CommitHookTests::test_worklog_commit_is_skipped_when_capture_used_the_budget`, `tests/test_hooks_worklog.py::CommitHealthHookTests::test_budget_misses_are_reported_once_at_three`, `tests/test_hooks_worklog.py::CommitHealthHookTests::test_timeouts_count_and_locked_neither_counts_nor_resets`, `tests/test_hooks_worklog.py::CommitHealthHookTests::test_refresh_skipped_for_budget_counts_a_miss`, `tests/test_hooks_worklog.py::CommitHealthHookTests::test_git_error_is_logged_and_the_hook_returns`, `tests/test_hooks_worklog.py::CommitHealthHookTests::test_skipped_and_unstaged_files_are_logged`, `tests/test_hooks_worklog.py::DayFileHookTests::test_worklog_failure_does_not_stop_capture`, `tests/test_hooks_latency.py::BusyWorklogDayLatencyTests::test_stop_and_brief_stay_inside_their_bounds` |
| Git writes interrupted by the hook alarm are recorded and recovered; a timed-out commit halves the next batch, which then doubles back | `tests/test_gitrepo.py::CommitPathsTests::test_an_add_interrupted_by_the_hook_deadline_is_recorded_and_unstaged_by_the_next_call`, `tests/test_gitrepo.py::CommitPathsTests::test_a_commit_interrupted_by_the_hook_deadline_is_recorded_and_unstaged_by_the_next_call`, `tests/test_gitrepo.py::CommitContentsRecoveryTests::test_an_update_ref_interrupted_by_the_hook_deadline_is_recorded_and_reconciled`, `tests/test_gitrepo.py::CommitPathsTests::test_a_timeout_halves_the_next_batch`, `tests/test_gitrepo.py::CommitPathsTests::test_a_limited_commit_doubles_the_batch_size`, `tests/test_gitrepo.py::CommitPathsTests::test_an_active_session_drains_a_limited_backlog` |
| The day file is written by code, skips raw files last modified before the day and keeps an existing file; a failed rebuild of the day before is not retried in the same local day (the retry after the alarm cuts it, section 2, has no test) | `tests/test_hooks_worklog.py::LocalDayHookTests::test_turn_crossing_midnight_rebuilds_both_days`, `tests/test_worklog.py::CollectTests::test_skips_raw_files_last_modified_before_the_day`, `tests/test_worklog.py::WriteDayFileTests::test_day_without_sessions_keeps_existing_file`, `tests/test_hooks_worklog.py::DayFileHookTests::test_reply_rewrites_day_file_with_both_projects`, `tests/test_hooks_worklog.py::CommitHookTests::test_failed_yesterday_rebuild_is_tried_once_per_local_day` |
| Task files are redacted, their frontmatter is the tool's, and another session's file is never overwritten | `tests/test_worklog.py::WriteTaskTests::test_secret_is_scrubbed`, `tests/test_worklog.py::WriteTaskTests::test_frontmatter_from_the_caller_is_discarded`, `tests/test_worklog.py::WriteTaskTests::test_other_session_never_overwrites`, `tests/test_worklog.py::WriteTaskTests::test_bad_input_is_rejected`, `tests/test_worklog.py::WriteTaskTests::test_slug_escaping_the_day_folder_is_rejected` |
| Work log reads, writes and hook commits do not follow symbolic links below `worklog_root`, and a file where yesterday's month folder should be does not stop today's commit | `tests/test_worklog.py::WriteTaskTests::test_symlinked_day_folder_is_rejected`, `tests/test_worklog.py::WriteTaskTests::test_symlinked_day_folder_inside_the_root_is_refused`, `tests/test_worklog.py::WriteDayFileTests::test_symlinked_folder_inside_the_root_is_refused`, `tests/test_hooks_worklog.py::CommitHookTests::test_symlinked_day_folder_is_not_committed`, `tests/test_hooks_worklog.py::CommitHookTests::test_symlinked_month_folder_is_not_committed`, `tests/test_worklog.py::WriteTaskTests::test_scan_skips_entries_that_are_not_regular_files`, `tests/test_worklog.py::TaskContextTests::test_linked_task_file_is_not_read_through_a_symlink`, `tests/test_search_worklog.py::WorklogSearchTests::test_symlinked_day_folder_is_skipped`, `tests/test_search_worklog.py::WorklogSearchTests::test_symlinked_and_non_regular_task_files_are_skipped`, `tests/test_hooks_worklog.py::CommitHookTests::test_file_where_yesterdays_month_folder_should_be_does_not_stop_todays_commit` |
| Search finds only the searched project's task files | `tests/test_search_worklog.py::WorklogSearchTests::test_entries_are_this_projects_task_files_only` |
| The work log Stop reason is fixed text, sent at most once per interval, never on a stop that follows a block, and counts only the main agent's activity | `tests/test_worklog.py::StopCheckTests::test_fires_at_threshold_with_exact_text`, `tests/test_worklog.py::StopCheckTests::test_does_not_fire_twice_inside_interval`, `tests/test_worklog.py::StopCheckTests::test_does_not_fire_when_stop_hook_active`, `tests/test_worklog.py::StopCheckTests::test_subagent_and_housekeeping_events_do_not_count`, `tests/test_hooks_worklog.py::StopHookTests::test_blocks_once_then_waits_for_the_interval`, `tests/test_hooks_worklog.py::StopHookTests::test_stop_hook_active_never_blocks`, `tests/test_adapter_claude_code.py::RenderTests::test_block_envelope` |
| `worklog context` output is fenced, stripped, escaped, free of heredoc delimiter lines and bounded | `tests/test_cli_worklog.py::WorklogCommandTests::test_context_escapes_markers_and_hidden_characters`, `tests/test_cli_worklog.py::WorklogCommandTests::test_context_rewrites_heredoc_delimiter_lines`, `tests/test_worklog.py::TaskContextTests::test_context_is_bounded` |
| The `memory-worklog` templates run only the two `worklog` commands and guard the heredoc and the retry | `tests/test_worklog_templates.py::TemplateTests::test_template_commands_are_only_the_tool`, `tests/test_worklog_templates.py::TemplateTests::test_agent_template_guards_the_heredoc_and_the_retry` |
| A session is queued once while it waits, again only with enough new main-agent events; damaged queue lines are skipped and a damaged claims file counts as no leases; concurrent writers queue it once | `tests/test_distill.py::QueueTest::test_enqueue_once`, `tests/test_distill.py::QueueTest::test_processed_session_can_be_queued_again`, `tests/test_distill.py::QueueTest::test_damaged_lines_are_skipped`, `tests/test_distill.py::ShouldEnqueueTest::test_subagent_events_do_not_count`, `tests/test_distill.py::ConcurrentEnqueueTest::test_same_session_from_many_processes_is_queued_once`, `tests/test_distill.py::ClaimTest::test_damaged_claims_file_counts_as_no_leases`, `tests/test_hooks_distill.py::DistillWiringTest::test_own_subagent_payloads_are_never_queued`, `tests/test_hooks_distill.py::DistillWiringTest::test_a_session_that_only_hosted_a_distill_job_does_not_queue_itself`, `tests/test_distill.py::ShouldEnqueueTest::test_start_end_and_compaction_events_do_not_count`, `tests/test_adapter_claude_code.py::ParseTests::test_launches_of_own_jobs_are_dropped`, `tests/test_adapter_claude_code.py::ParseTests::test_task_notification_prompt_is_dropped` |
| A handed-out session is leased for 30 minutes with its own token, never to two runs at once, only the live token's `distill context` and `distill done` are accepted, and `distill done` marks only the events `distill context` covered, so events that arrive later stay queued (events dropped to fit the size cap are covered, see section 6) | `tests/test_distill.py::ClaimTest::test_claim_expires_after_lease`, `tests/test_distill.py::ClaimTest::test_parallel_claims_do_not_overlap`, `tests/test_distill.py::ContextTest::test_slow_first_run_cannot_mark_events_it_was_not_shown`, `tests/test_cli_distill.py::DistillCommandTest::test_done_records_the_count_handed_out_not_the_current_count`, `tests/test_distill.py::LeaseTest::test_a_late_finish_from_an_expired_lease_cannot_mark_the_newer_run_s_events`, `tests/test_cli_distill.py::DistillCommandTest::test_context_and_done_need_the_live_lease`, `tests/test_cli_distill.py::QueuedSessionProposeTest::test_late_done_from_an_expired_lease_leaves_the_newer_run_its_session` |
| The distill queue files stay small and readable: marking a session done compacts them above 1,000 lines, keeping each session's latest done time and seen count, and is skipped when a raw folder cannot be listed or vanishes while it is listed; a compaction write that fails after the session was marked done is logged and `distill done` still exits 0; a bad byte skips only its line; a stamp with an impossible date counts as a damaged line; the seen count is checked under the queue lock | `tests/test_distill.py::QueueTest::test_marking_done_compacts_the_queue_files_above_the_threshold`, `tests/test_distill.py::QueueTest::test_compaction_is_skipped_when_a_raw_folder_cannot_be_listed`, `tests/test_distill.py::QueueTest::test_compaction_is_skipped_when_a_raw_folder_vanishes_while_listing`, `tests/test_cli_distill.py::DistillCommandTest::test_done_exits_0_when_the_compaction_write_fails`, `tests/test_distill.py::QueueTest::test_a_bad_byte_in_the_queue_files_skips_only_its_line`, `tests/test_distill.py::SweepTest::test_a_calendar_invalid_done_stamp_does_not_break_enqueue_or_the_sweep`, `tests/test_distill.py::QueueTest::test_enqueue_if_due_counts_against_the_seen_count_on_disk`, `tests/test_hooks_latency.py::QueueFileLatencyTests::test_stop_and_session_start_stay_fast_with_ten_thousand_queue_lines` |
| The session-start sweep reads only the last 7 days, stops at its cap and records it (an error only after a day of incomplete sweeps), does not re-read files found not to qualify, skips linked raw files, parses only files with enough new lines, and leaves active and resumed sessions alone | `tests/test_distill.py::SweepTest::test_sessions_outside_the_window_are_not_read`, `tests/test_distill.py::SweepTest::test_stop_at_already_past_queues_nothing_and_is_recorded_not_logged`, `tests/test_distill.py::SweepTest::test_an_incomplete_sweep_is_logged_once_a_day_after_a_day`, `tests/test_distill.py::SweepTest::test_a_session_found_not_to_qualify_is_not_parsed_again_until_it_changes`, `tests/test_distill.py::SweepTest::test_a_file_too_large_for_the_time_left_is_skipped_and_recorded`, `tests/test_distill.py::SweepTest::test_an_already_distilled_large_file_is_ruled_out_and_remembered`, `tests/test_cli_distill.py::DistillStatusTest::test_an_incomplete_sweep_is_shown`, `tests/test_distill.py::SweepTest::test_raw_file_linked_outside_the_root_is_skipped`, `tests/test_distill.py::SweepTest::test_processed_session_with_few_new_lines_is_not_parsed`, `tests/test_distill.py::SweepTest::test_active_session_is_left_alone`, `tests/test_hooks_distill.py::DistillWiringTest::test_resumed_session_is_not_swept`, `tests/test_distill.py::SweepLatencyTest::test_sweep_of_ten_thousand_raw_files_stays_within_its_cap`, `tests/test_hooks_latency.py::SweepLatencyTests::test_session_start_with_a_large_raw_store_stays_inside_its_bound` |
| `distill context` output is fenced, stripped, escaped, redacted, free of heredoc delimiter lines, without proposals, and at most 28,000 characters | `tests/test_cli_distill.py::DistillCommandTest::test_context_prints_json_for_a_queued_session`, `tests/test_distill.py::ContextTest::test_nothing_unredacted_leaves_the_tool`, `tests/test_distill.py::ContextTest::test_events_are_redacted_and_trimmed_to_main_session`, `tests/test_distill.py::ContextTest::test_existing_pages_are_titles_and_paths_without_pending`, `tests/test_distill.py::ContextTest::test_stored_text_is_cleaned_of_markers_and_hidden_characters`, `tests/test_distill.py::ContextTest::test_heredoc_delimiter_lines_are_rewritten_in_every_string`, `tests/test_distill.py::ContextTest::test_context_is_bounded_and_keeps_first_prompt_and_newest`, `tests/test_distill.py::ContextTest::test_wrapped_context_fits_the_output_limit`, `tests/test_distill.py::ContextTest::test_maximal_context_fits_the_output_limit_and_keeps_newest_events`, `tests/test_distill.py::ContextTest::test_missing_raw_file_gives_empty_events` |
| In `distill context`, `worklog context`, `page read`, `search`, `handoff list` and `claim` and `recent`, redaction runs on the stored text and again on the cleaned text before any cut, so a secret split by a hidden character or by the cut is still found | `tests/test_distill.py::ContextTest::test_secret_split_by_a_hidden_character_is_redacted`, `tests/test_cli_worklog.py::WorklogCommandTests::test_context_redacts_a_secret_joined_by_cleaning`, `tests/test_cli_worklog.py::WorklogCommandTests::test_context_redacts_a_tool_result_before_cutting_it`, `tests/test_cli_pages.py::PageCommandTests::test_read_redacts_a_secret_joined_by_cleaning`, `tests/test_cli_pages.py::SearchOutputSafetyTests::test_secret_joined_by_cleaning_is_redacted_in_both_forms`, `tests/test_cli_pages.py::SearchOutputSafetyTests::test_snippet_window_dropping_the_bearer_keyword_is_redacted`, `tests/test_cli_commands.py::HandoffCommandTests::test_list_and_claim_redact_secrets_joined_by_cleaning`, `tests/test_cli_pages.py::RecentRepositoryTests::test_recent_redacts_secrets_joined_by_cleaning`, `tests/test_agent_text.py::ForAgentTest::test_bearer_split_by_a_line_separator_is_redacted` |
| The distill instruction and the distill Stop reason are fixed text outside the markers, the Stop reason at most once per session, never with `stop_hook_active`, never while every waiting session is handed out, and after the work log reminder | `tests/test_distill.py::InstructionTest::test_stop_check_text`, `tests/test_distill.py::InstructionTest::test_brief_instruction_text`, `tests/test_hooks_distill.py::DistillWiringTest::test_brief_carries_instruction_outside_markers`, `tests/test_hooks_distill.py::DistillWiringTest::test_brief_has_no_instruction_when_queue_is_empty`, `tests/test_hooks_distill.py::DistillWiringTest::test_stored_text_imitating_the_instruction_stays_inside_markers`, `tests/test_hooks_distill.py::DistillWiringTest::test_stop_check_blocks_once_per_session`, `tests/test_hooks_distill.py::DistillWiringTest::test_stop_check_never_fires_while_stop_hook_active`, `tests/test_hooks_distill.py::DistillWiringTest::test_stop_check_is_silent_while_sessions_are_leased`, `tests/test_hooks_distill.py::DistillWiringTest::test_worklog_check_goes_first` |
| A distill failure never costs the brief, and its error shows in that same brief or the next | `tests/test_hooks_distill.py::DistillWiringTest::test_distill_failure_does_not_blank_the_brief`, `tests/test_hooks_distill.py::DistillWiringTest::test_count_failure_shows_in_the_same_brief`, `tests/test_distill.py::ContextTest::test_broken_task_file_disables_the_worklog_part_and_is_logged`, `tests/test_distill.py::ContextTest::test_page_error_gives_no_existing_pages_and_is_logged` |
| The `memory-distill` templates name only the allowed `aiml` commands, quote free text in single quotes, guard both heredocs and the retry, and leave approval to the user | `tests/test_distill_templates.py::TemplateTextTest::test_template_commands_are_only_the_tool`, `tests/test_distill_templates.py::TemplateTextTest::test_only_allowed_commands`, `tests/test_distill_templates.py::TemplateTextTest::test_agent_template_guards_the_heredocs_the_markers_and_the_retry`, `tests/test_distill_templates.py::TemplateTextTest::test_approval_is_only_ever_told_to_the_user` |
| A session that cannot be distilled stops starting jobs: a context that cannot be built is one error line and exit 1, a failing work log or built-in memory part is logged and left out, and a session handed out 3 times without `distill done` is marked distilled and logged | `tests/test_distill.py::PoisonTest::test_a_session_whose_lease_ends_three_times_without_done_is_marked_done_and_logged`, `tests/test_distill.py::PoisonTest::test_a_damaged_state_file_gives_a_context_without_the_work_log_and_is_logged`, `tests/test_distill.py::PoisonTest::test_an_unreadable_native_memory_gives_no_entries_and_is_logged`, `tests/test_cli_distill.py::DistillCommandTest::test_context_that_cannot_be_built_is_one_line_and_exit_1` |
| `aiml status` reports the distill queue and pending proposals without crashing or forging lines | `tests/test_cli_distill.py::DistillStatusTest::test_an_unreadable_queue_prints_none`, `tests/test_cli_distill.py::DistillStatusTest::test_a_failing_project_is_skipped_and_the_others_counted`, `tests/test_cli_distill.py::DistillStatusTest::test_project_keys_with_controls_cannot_forge_status_lines` |
| `worklog --file` needs a terminal | `tests/test_cli_worklog.py::WorklogCommandTests::test_file_needs_a_terminal` |
| Hooks never open transcripts | `tests/test_adapter_claude_code.py::ParseTests::test_transcript_is_never_opened`, `tests/test_health.py::CoverageTests::test_uncaptured_transcript_is_counted_without_being_read` |
| `handoff --file` and other projects need a terminal | `tests/test_cli_commands.py::HandoffCommandTests::test_file_needs_a_terminal_and_is_not_opened_without_one`, `tests/test_cli_commands.py::HandoffCommandTests::test_other_projects_need_a_terminal` |
| Installer prints first, applies on confirmation at a terminal, keeps a backup, restores exactly | `tests/test_installer.py::InstallerTests::test_plan_writes_nothing`, `tests/test_installer.py::InstallerTests::test_install_twice_then_uninstall_restores_the_exact_bytes`, `tests/test_installer.py::InstallerTests::test_merge_keeps_every_other_entry`, `tests/test_cli_commands.py::InstallCommandTests::test_without_terminal_and_without_yes_nothing_is_applied`, `tests/test_cli_commands.py::InstallCommandTests::test_yes_without_terminal_is_refused`, `tests/test_cli_commands.py::InstallCommandTests::test_confirmation` |
| Installer refuses unsafe paths and a second memory system | `tests/test_installer.py::InstallerTests::test_unsafe_paths_are_refused`, `tests/test_installer.py::InstallerTests::test_ai_memory_hooks_stop_the_install`, `tests/test_installer.py::InstallerTests::test_daily_work_hooks_stop_the_install` |
| Installer refuses symbolic links, a damaged manifest and targets changed after planning; deletes only files it wrote | `tests/test_installer.py::InstallerTests::test_symlinked_settings_is_refused`, `tests/test_installer.py::InstallerTests::test_symlinked_destination_folder_is_refused`, `tests/test_installer.py::InstallerTests::test_damaged_manifest_stops_uninstall_and_install`, `tests/test_installer.py::InstallerTests::test_changes_made_after_planning_stop_the_apply`, `tests/test_installer.py::InstallerTests::test_tampered_manifest_does_not_delete_the_owners_skill`, `tests/test_installer.py::InstallerTests::test_installed_file_edited_by_the_owner_is_kept` |
| Model names are limited to a safe character set before they reach the agent definition; uninstall removes only empty skills and agents folders | `tests/test_config.py::LoadConfigTests::test_model_names_are_limited_to_a_safe_character_set`, `tests/test_worklog_templates.py::TemplateTests::test_installer_renders_both_with_the_configured_model`, `tests/test_installer.py::InstallerTests::test_templates_are_found_by_directory_and_filled`, `tests/test_installer.py::InstallerTests::test_uninstall_keeps_skills_and_agents_folders_that_hold_other_files`, `tests/test_distill_templates.py::TemplateInstallTest::test_agent_is_installed_with_the_configured_model` |
| `aiml status` reports managed policy, memory hooks in `settings.local.json`, and missing hooks or an unparseable `settings.json` after install | `tests/test_cli_commands.py::StatusTests::test_unreadable_managed_policy_is_listed`, `tests/test_cli_commands.py::LocalSettingsStatusTests::test_memory_hooks_are_warned_about`, `tests/test_cli_commands.py::StatusTests::test_hooks_missing_from_settings_are_warned_about`, `tests/test_cli_commands.py::StatusTests::test_unparseable_settings_are_warned_about` |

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
              "Bash(<python> <tool_dir>/aiml.py uninstall*)",
              "Bash(<python> <tool_dir>/aiml.py hook*)"]
  },
  "statusLine": {"type": "command", "command": "<python> <tool_dir>/aiml.py statusline", "padding": 0, "refreshInterval": 3},
  "autoMode": {
    "allow": ["$defaults", "ai-memory-lite background maintenance: when an ai-memory-lite hook or session brief asks for it, launching the memory-distill or memory-worklog subagent in the background, directly or through the memory-distill or memory-worklog skill, is expected routine maintenance the user set up. These jobs only run the ai-memory-lite tool (aiml.py) on the user's own memory store and work log."]
  }
}
```

The `autoMode.allow` entry is one fixed sentence (no path in it). It tells Claude Code's auto mode
classifier that launching the two background jobs when a hook or the brief asks for it is routine
maintenance the owner set up; it allows nothing else, and the jobs' own commands are still judged by the
classifier and limited by the permission rules. Claude Code reads `autoMode` only from user and managed
settings, which is why it goes into `~/.claude/settings.json`. When `autoMode.allow` does not exist the
installer creates it as `["$defaults", <entry>]`, so the built-in rules stay; when it exists, the entry
is appended once and the list is otherwise left as it is. Like every other change it is shown in the
install diff before anything is applied, and `uninstall` removes it
(`tests/test_installer.py::InstallerTests::test_fresh_install_adds_one_auto_mode_allow_entry_after_the_defaults`,
`tests/test_installer.py::InstallerTests::test_an_existing_auto_mode_allow_list_gets_the_entry_appended_once`,
`tests/test_installer.py::InstallerTests::test_uninstall_removes_only_the_auto_mode_entry_after_other_edits`).

The `statusLine` entry replaces any status line already set; the install diff shows the replacement,
and the previous value is kept in the manifest. `install --no-statusline` leaves `statusLine` alone, and
on an install that set it, puts the previous value back
(`tests/test_installer.py::InstallerTests::test_a_replaced_status_line_is_kept_and_restored`,
`tests/test_installer.py::InstallerTests::test_without_the_status_line_nothing_of_it_is_installed`,
`tests/test_installer.py::InstallerTests::test_reinstall_without_the_status_line_puts_the_previous_back`).
`aiml statusline` is covered by the allow rule but not denied: it only reads, and Claude Code runs it
from the `statusLine` entry, not through the Bash tool. An install that set the status line counts as
outdated when `statusLine` in `settings.json` no longer runs the tool's `statusline` command (other
fields of the entry, such as `refreshInterval`, may be changed); one installed with `--no-statusline`
never does
(`tests/test_installer.py::InstallOutdatedTests::test_a_missing_status_line_is_outdated_only_when_the_install_added_one`).

The allow rule exists so that the `memory-worklog` subagent, which runs in the background, can run
`worklog context` and `worklog write` without a prompt (a prompt from it would interrupt the owner's
session, section 6), that the `memory-distill` subagent, also in the background, can run `distill`, `page read`, `search`,
`page propose`, `worklog write` and `pending list` without a prompt, and that the installed skills can run
`search`, `page`, `recent` and `handoff` commands without a prompt. The `pending` deny rules are a second
layer in front of the terminal check of `pending approve` and `pending reject`. The `hook` deny rule
keeps the agent's own shell commands from calling `aiml hook` (section 9); Claude Code runs the hooks
from the `hooks` entries, not through the Bash tool, so the rule does not affect them
(`tests/test_installer.py::InstallerTests::test_the_deny_list_holds_the_hook_command`).

Templates. Each `SKILL.md.tmpl` and `.md.tmpl` in the checkout is filled in by plain text replacement:
`{{AIML}}` becomes the command prefix `<python> <tool_dir>/aiml.py`, and `{{MODEL_WORKLOG}}` and
`{{MODEL_DISTILL}}` become `models.worklog` and `models.distill` from the config. The model name lands in
the `model:` line of the agent's frontmatter, so the config accepts only 1 to 100 characters from
`[A-Za-z0-9._:\[\]-]`, the first a letter or digit: no newline, space or brace can add a frontmatter
line such as `tools:` or another placeholder. The checkout ships five skill templates and two agent
templates. The `memory-worklog` skill runs with `context: fork` and `agent: memory-worklog`; the agent
lists `tools: Bash` and the model `models.worklog` (default `haiku`). The `memory-distill` skill runs with
`context: fork` and `agent: memory-distill`; the agent lists `tools: Bash` and the model `models.distill`
(default `opus`).

The installer stops, changing nothing, when:

- `settings.json` is not a JSON object, or its `hooks`, `permissions` or `autoMode` have the wrong shape;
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
  path and the SHA-256 hashes the tool wrote, and, when the install set the status line, a `statusline`
  object holding the previous `statusLine` value under `previous` (absent when there was none). It is
  validated strictly: exactly these keys (`statusline` optional, with no key but `previous`), prefixes that
  match the safe path pattern, paths only of the form `~/.claude/skills/<name>/SKILL.md` or
  `~/.claude/agents/<name>.md` with a safe name and no symbolic link, and a non-empty list of 64-digit
  lowercase hex hashes per file. A manifest that fails any check is reported as damaged and nothing
  changes.

`uninstall` removes its hook entries and the five permission rules for the current and every earlier
prefix, and the `autoMode.allow` entry. When `statusLine` still runs the tool's `statusline`
command (for the current or an earlier prefix), it puts the previous value from the manifest back, or
removes the key when there was none or the manifest has no record of it; a status line you set since is
kept
(`tests/test_installer.py::InstallerTests::test_a_status_line_set_after_install_is_left_alone`). It also removes `autoMode.allow` when only `"$defaults"` (or
nothing) is left and the backup had no such list, and `autoMode` when it is then empty and the backup had
none, so the keys the install created go with it
(`tests/test_installer.py::InstallerTests::test_uninstall_drops_the_auto_mode_keys_it_created_after_other_edits`).
If what is left equals the backup, it writes the backup back byte for byte (the file mode is
then 0600, as for every file the tool writes); if there was no
`settings.json` before and nothing is left, it deletes the file; otherwise it writes the settings with
only its own entries removed, keeping changes you made since. It deletes each installed skill or agent
file only while its content still hashes to a value the tool wrote, and keeps it otherwise. It removes
`~/.claude/skills` and `~/.claude/agents` only when, after its own deletions, nothing else is in them
and neither is a symbolic link; a folder that holds anything else is kept. It then deletes the backup
and the manifest. It never deletes anything outside `~/.claude`.

The permission rules are a second layer, not the gate. The gates are the terminal check and the
confirmation in `install` and `uninstall`, and the terminal check (standard input and standard output)
and the confirmation in `pending approve` and `pending reject`.

## 9. Remaining risks

**An agent with shell access can run `git` itself.** Inside the memory repository it can add a remote,
push, or rewrite history, and it can edit files under the memory root directly. The tool cannot prevent
this. It never configures a remote, and when the memory repository or the work log repository has one
(as seen in its `config` file; a remote added through `include.path` or `includeIf`, or a config file
that cannot be read, is not detected) it
says so in a health line of the brief and as `memory_has_remote: yes` or `worklog_has_remote: yes` in
`aiml status`.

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
as unapproved. When the commit after `pending approve` does not land (the lock is held, git times out,
or the secret scan skips a file), the approved files stay written but uncommitted, so they are not
injected; approve prints `approved files are written but not committed; propose and approve the same
text again, or commit them yourself`.

**Redaction is best effort.** It matches known secret shapes (cloud and service tokens, private key
blocks, keyed assignments such as `token=`, URLs with credentials, and the patterns you add in the
config). It does not catch arbitrary high-entropy strings. A missed secret reaches git history through a
session page or handoff, or through a day file or task file in the work log repository, which may be a
repository the owner uses for other work; removing it means rewriting local history.

**An allowlist entry naming a variable exempts that variable's line.** Allowlist entries are matched
against the text of the detected secret, and for a keyed assignment that text includes the key. An entry
equal to a variable name therefore keeps every value assigned to that variable.

**The memory root is plain files** readable by any process running as the user. Rely on
disk encryption.

**The allow rule lets the agent run `aiml` subcommands without a prompt.** The rule
`Bash(<python> <tool_dir>/aiml.py *)` covers, for example, `handoff cancel`. Five subcommands are denied
(`pending approve`, `pending reject`, `install`, `uninstall`, `hook`), but Claude Code documents permission rules
as not being a security boundary, so the deny rules are a second layer and not the gate. Whether the
deny rules also match variant spellings (extra spaces, quotes, `env` before the command) has not been
verified; the terminal check is the gate. The `hook` deny has no terminal check behind it: it is the only
layer that keeps the agent from replaying hook calls (below).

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
The same holds for the `page` commands below.

**The `page` commands run without a prompt in the current project.** The allow rule covers `aiml page`.
Without a terminal, the agent can pipe text into a page under `decisions/`, `gotchas/`, `procedures/`,
`concepts/` or `notes/` of the project of its current folder, which is committed at once and then shows
up in that project's recent titles and in search, and it can delete such a page when it is not pinned.
It can also create proposals for protected pages; they reach a session only after a person approves them
at a terminal. The text is redacted, and hidden characters are refused in proposals only.

**Reads cross projects without a prompt.** `page read`, `search`, `recent`, `pending list` and
`pending show` accept any project's `--project` without a terminal, so the agent can read every
project's pages, proposals and raw session text in the memory root (always inside the markers). `search`
reads Claude Code's built-in memory only for the project of the current folder, but `distill context`
prints a queued session's events, task file and up to 5 built-in memory entries whatever the current
folder, for any project with a session in the distill queue (inside the markers, redacted, with absolute
file paths cut to 200 characters). Built-in memory is printed only for a session whose state file names
the queued project and whose recorded repository folder resolves to it; when `native_memory_dir` is set,
that one folder is printed for every such session, whichever its project. `worklog context` and
`worklog write` from standard input also accept any `--project` and `--session` without a terminal, so
the agent can read any captured session's recent events and task file, and write or replace that
session's task file (redacted, through the tool, committed at once). `worklog context` also updates
that session's work log state. `worklog write --date` takes any valid date, so it can place a task file
in any day folder of `worklog_root`, also outside the today and yesterday that hooks commit; the file is
still committed by its exact path. Running `worklog context` and then `worklog write` for a session
marks its events as seen, so whoever can run them (the agent, or anything else with a shell) can keep
the Stop reminder from firing for that session.

**The owner's work log repository is written by hooks.** `worklog_root` can sit in a repository the
owner uses for other work. The tool commits there as `ai-memory-lite` without asking: hooks name the
`_day.md` and the task files the tool wrote in the day folders of today and yesterday, each committed
with its current content once it passes the redaction scan. A task file is recognised by its
frontmatter alone, so a file the owner gives the same four keys (`project`, `sessions`, `created`,
`updated`) is committed as well, and the owner's edits to a task file the tool wrote are committed with
it. Every other file, in those folders or elsewhere, and what the owner has staged, is left alone. The git
configuration of that repository applies as for the memory repository (below). When `worklog_root` is
not inside any git repository (parent folders count), the files are written and nothing is committed,
and nothing reports it. After a git write the tool left running (section 4), the next commit takes a
`HEAD` that moved as the sign that the interrupted commit landed; in the owner's repository `HEAD`
also moves when the owner commits, so the tool's day and task files may then stay staged until the
tool next commits that day, and an owner's `git commit` in that window includes them.

**A typed prompt that starts with `<agent-message` is not captured.** Claude Code delivers a background
subagent's report as a prompt that starts with an `<agent-message>` tag, and a background task's
completion as one that starts with `<task-notification>`, so the adapter drops any prompt whose text,
after leading white space, starts with `<agent-message `, `<agent-message>` or `<task-notification>`. A prompt the
owner types that starts that way is not stored, does not reach the session page or the handoff, and is
not counted for the work log. A prompt that mentions the tag anywhere else is kept.

**A background job can still be asked to do more.** The `memory-worklog` subagent reads captured
prompts, tool output and replies through `worklog context`, and the `memory-distill` subagent through
`distill context`, and text there can be written to look like instructions. The markers, the stripping
and the delimiter rewrites (section 6) keep that text marked as data and stop it from ending a heredoc;
the agents' instructions tell them to run only their listed commands and to ignore instructions in the
output (and the `memory-distill` job to ignore any instruction in the message that started it); and any
command outside the allow rule raises a permission prompt in the owner's session, unless the owner runs
Claude Code in auto mode or with permissions bypassed (below). None
of this binds the model: under the allow rule it can run any `aiml` command that is not denied without a
prompt (for example `handoff cancel`, `page write`, or `worklog write` for another session), and the
task file holds whatever text it chose, redacted. For the `memory-distill` job in particular:

- in the project of the current folder, only its instructions stop it from `page write` and
  `page delete` of pages under `decisions/`, `gotchas/`, `procedures/`, `concepts/` and `notes/`, which
  are committed at once and then appear in recent titles and search; this is the same trust as the
  `memory-save` skill. A write or delete of a rule, a slot or a pinned page still becomes a proposal;
- the task file it writes with `worklog write` is a direct write, committed at once and never reviewed;
- it can run `distill done` for a session without proposing anything, so that session's events are
  marked as distilled without anyone seeing them, and `distill next`, `distill context` and
  `distill done` work the same for any caller under the allow rule: a caller that runs `distill next`
  gets a live lease and can mark its sessions after printing their context;
- a newer proposal for a target replaces the older pending file, so it can replace a proposal the owner
  has not reviewed yet. `pending approve` binds to the text it shows, so nothing unseen is approved.

**A distill job can propose pages into another project.** The distill queue covers every project, so
`page propose --project <key> --session <id>` runs without a terminal when that session is in the queue
under that key (section 6). This binding is only as strong as `local/state/distill-queue.jsonl`, and
the agent can add to that file without a prompt. Only the session end and session start hooks append to
it, and `aiml hook` takes the session id and `cwd` from the JSON it reads on standard input. The
installer denies `aiml hook` to the Bash tool (section 7), which narrows this but does not close it: the
deny rule matches only that spelling of the command (whether it matches variant spellings has not been
verified), and any other way of running the tool, or a command the owner allows at a prompt, is not
covered. An agent that gets past the rule can replay hook calls with a session id of its choice
and a `cwd` inside another captured repository; once those events reach `distill_min_events` and span
`distill_min_minutes` (the time is the clock at each call), a `session-end` call queues that session
under the other project's key. This is the same choice of folder that lets the agent reach another
project's handoffs and pages (above); the forged events are also stored as that project's raw session
text, session page and handoff, and that handoff reaches the next session of that project inside the
markers. The queue file itself is a plain file of the user's (mode 0600, under the memory
root), so any other writer of it, such as an agent shell command outside the allow rule after a
permission prompt, can do the same. Proposals stay inert until a person approves them at a terminal;
the owner sees them in `pending_by_project` in `aiml status` and in the brief of that project.

**Auto mode and bypassed permissions remove the prompt.** The threat model above counts on a permission
prompt in the owner's session for any command a background job runs outside the allow rule. In auto mode
there is no such prompt: Claude Code's classifier decides, and it judges the job's commands and its
launch, not this tool's rules. The `memory-distill` job is an `opus` Bash subagent that reads redacted
text from every project, so an off-list command that injected text asked for is limited only by that
classifier; with permissions bypassed it is limited by nothing but the deny rules. In the acceptance run
(auto mode on) the classifier denied 1 of 5 distill launches; a denied launch leaves the sessions queued
and the next session distills them. To keep the jobs from being denied as unwanted actions, `aiml install`
adds one narrow `autoMode.allow` entry (section 8): it covers launching the `memory-distill` and
`memory-worklog` jobs when a hook or the brief asks for it, not the commands the jobs run, which the
classifier still judges. It is visible in `~/.claude/settings.json` and in the install diff, you can
delete it by hand at any time, and `uninstall` removes it. Do not run Claude Code with permissions
bypassed while the distill job is on.

**Cross-project text lands in the host project's history.** The distill job's launch, its relayed final
report (other projects' keys, proposal counts and the `pending approve` line) and the agent's replies
about it are captured as events of the session that hosted it, so they reach that project's raw file,
session page and handoff, and are committed with them. They are redacted like any event; they are not
queued for distilling (section 6). This is accepted.

**Events dropped to fit the context are marked as distilled.** When a session's new events do not fit
the 28,000 character context, `distill context` leaves out middle events (it keeps the first prompt and
the newest events), but it records every new event as handed out, and `distill done` then marks them all
as distilled. The events left out are never shown to a distill job; they stay in the raw file, the
session page and search. This is accepted: a later context for the same session holds only newer
events. Handing out a long session in oldest-first chunks, each marked done only up to its last event
shown, is left for a later plan.

**The distill queue files are read whole by the hooks.** `distill-queue.jsonl` and `distilled.jsonl` are
read whole at every session start (sweep and brief), at every main-agent Stop until the session's distill
reminder was sent, at session end, by `aiml status`, by the `distill` commands and by every
`page propose --session`. Marking a session done compacts them once they reach 1,000 lines (section 3),
but the processed file keeps one line for every session whose raw file is still there, so with
`raw_retention_days` at 0 it still grows by one line per distilled session. Measured with 10,000 lines
in each file: a main-agent Stop takes about 0.08 seconds and a session start about 0.19 seconds
(`tests/test_hooks_latency.py::QueueFileLatencyTests::test_stop_and_session_start_stay_fast_with_ten_thousand_queue_lines`
bounds them at 0.15 and 0.4); before the timestamps were compared as text they took 0.31 and 0.64.
Compaction rewrites the queue file and then the processed file under the distill lock, but readers that
take no lock (the hooks' counts, `aiml status`, the `page propose --session` check) can read the old
queue file and the new processed file, and for that moment see a session as waiting that was not.

**The distill job costs model time, and may start twice.** The `memory-distill` subagent runs on
`models.distill` (default `opus`) in the background, in the owner's Claude Code session and account; each
run reads up to `distill_max_sessions_per_run` (default 3) sessions of up to 28,000 characters each, plus
the pages it reads. Between the moment the agent starts the skill and the moment the job runs
`distill next`, nothing is handed out yet, so a Stop in that window can still send the distill reminder
and a second job can start; it gets the sessions the first job did not take, or none, and then reports
that nothing was waiting. The queue thresholds count the main agent's prompts, tool results and replies,
not session start, session end, compaction, the launch of the tool's own jobs or their completion
notices, so a session that only hosted a distill job does not queue itself.
The tool does not read Claude Code's list of running background tasks.

**The idle sweep is best effort.** On a large store the 0.3 second cap can stop the sweep at several
session starts in a row. Files found not to qualify are remembered and not read again until they change,
so each start reaches further; until a sweep completes, `distill_sweep_incomplete` shows in
`aiml status`, and after a day of incomplete sweeps one error a day is logged. A file whose parse would
not fit the time left is skipped, so a very large session file may never be swept; its own session end
still queues it. Sessions that never sent a session
end, or were resumed and not ended again, depend on the sweep; the others are queued by their own
session end.

**The Stop reminder can be lost.** The Stop hook stores the time of a reminder in the session state
(`last_stop_block_ts`) before the hook prints it. If the 2 second alarm fires in that narrow window
before the hook prints, or writing to standard output fails, the hook prints `{}` and the next reminder waits
`worklog_interval_minutes`. The distill reminder is marked the same way (`distill_requested`) and is sent at
most once per session, so a lost one is not sent again in that session; the brief of the next session start
still carries the distill instruction while sessions are waiting. Claude Code may also not act on a reminder
it receives; the day file is still written by code, and the task file then stays out of date until a later
reminder is followed.

**A pseudo-terminal defeats the terminal check.** An agent can run `install --yes`, `uninstall --yes`,
a `handoff` or `page` command with `--file` or another project, `worklog write --file`, or
`pending approve` and `pending reject`, inside a wrapper that provides a terminal on standard input and standard output, such
as `script`. That command line is not covered by the allow rule, so Claude Code asks for permission
before it runs. That permission prompt is the only human step: the wrapper can answer the approve
question itself.

**Standard input redirection sidesteps the `--file` gate.** `aiml handoff create < some-file`,
`aiml page write notes/x.md < some-file` and `aiml worklog write ... < some-file` read a file through
standard input, which needs no terminal; the 64 KiB bound and redaction still apply. In the live session
of section 6 the allow rule covered a heredoc and a pipe into `aiml`; whether it matches a command line
with a `<` redirection has not been verified.

**A pinned page in an agent folder can be dropped from the brief by hand.** A page under `decisions/`,
`gotchas/`, `procedures/`, `concepts/` or `notes/` that a person pinned can be deleted, unpinned or broken
with file tools; it then drops out of the brief and is not counted in the line about protected page
files. This is suppression, not injection: nothing unapproved is injected, and the tool's own commands
still treat the path as protected because `HEAD` holds it as pinned. `_rules/` and `_slots/` are checked
against every file `HEAD` holds there, so a missing or changed rule or slot is counted.

**`core.autocrlf=true` checkouts never inject pages.** When git converts line endings on checkout, the
working file no longer equals its blob, so no page is injected. This fails closed, but every committed
rule and slot is then also counted in the brief's line about protected page files changed outside the
approval commands: a false tamper warning.

**Search reads working files and some files whole.** Search runs only on request, prints inside the
markers and never feeds the brief, so it reads pages as they are on disk, committed or not: the agent can
find text it wrote but did not commit. Raw sessions are read newest first until 16 MiB have been read,
but the file that crosses that budget is read whole, so one very large session file is read on every
query; older raw text is then found only through its session page. Work log task files have no budget:
every task file under `worklog_root`, of every project and every day, is read whole on every query, and
only then are those of other projects dropped; `worklog context` reads the
session's task file whole, `worklog write` also each task file of the day folder, and a hook's work log
commit each `.md` file in the day folders of today and yesterday, the owner's files included.
`distill context` reads the queued session's raw file whole, and every built-in memory file of its folder
that is at most 262,144 bytes, before it keeps 5 of them.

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

**`ignore_paths` and linked worktrees.** Folder globs in `ignore_paths` (marker or config) do not apply to files
in a linked worktree that lives outside the main checkout; only globs that match the file name do.

**Markers.** A malformed `.ai-memory-lite.json` in any repository the agent reads files from makes that
event fail; the error is logged and shown in the next brief. A marker in a folder without its own `.git`
inside a captured repository is not honoured. A linked worktree uses the main repository's marker. A
marker can turn capture off, never on. A `projects` entry in the config must name a repository root
(for a linked worktree, the main repository's root) and applies only to that folder, never to a folder
inside it. It is matched by path, then by file identity (device and inode), so another spelling of the
same folder, a different letter case on a case-insensitive file system included, matches. An entry for
a folder outside any repository applies only to a session started in exactly that folder. Its name wins
over the marker's, either one can turn capture off, and the `ignore_paths` of both apply
(`tests/test_identity.py::ResolveProjectTests::test_config_entry_for_another_root_does_not_apply`,
`tests/test_identity.py::ResolveProjectTests::test_config_entry_matches_a_root_spelled_in_another_letter_case`,
`tests/test_hooks_handle.py::HandleEventTests::test_config_ignore_paths_join_the_marker_ones_for_every_event`).
An entry with a typo, a missing folder or a folder that is not a repository root matches nothing, so its
`"capture": false` has no effect; `aiml status` lists every such entry and the session brief adds one
health line naming the first, with control characters escaped
(`tests/test_identity.py::ResolveProjectTests::test_entries_that_name_no_repository_root_are_unmatched`,
`tests/test_health.py::LinesTests::test_a_projects_entry_matching_no_repository_gets_one_line`,
`tests/test_cli_commands.py::StatusTests::test_status_warns_about_projects_entries_that_match_no_repository`).
The tool never writes a marker or any other file in a working repository.

**The memory root is the tool's own repository.** Anything you stage there by hand inside the tool's
folders and edit again is committed with its current content by the next tool commit. The handoff commit
covers the whole `handoffs` folder of the project, so anything staged inside it is committed. When you
have staged an add or a rename inside the tool's folders and then deleted the file (`AD` or `RD` in
`git status`), the tool's `git add` updates that entry in your index. The `page` and `pending` commands
replace your index entry for each exact file they commit with what they committed. If the memory root has no `.git`
of its own but lies inside another repository, the tool commits into that repository, naming only its
own files.

**Some failures are reported only as skips.** An entry in `handoffs/open/` that is not a regular file
or cannot be read is skipped and logged, and the brief and `handoff list` go on with the rest; a failed
handoff selection is logged and the brief goes out without a handoff; when a handoff is left out of the
brief or its claim fails (a failure is logged), the brief tries the next one, up to three, and otherwise
goes out without a handoff. A file that is read but is not UTF-8, cannot be parsed, or whose id does not match its file name is still
skipped without an error: it is never shown. The same goes for pages and proposals: a page file that
cannot be read or parsed is left out of the brief, search, `recent` and the lists without an error, and
a hook logs an error only when a whole page reader or the git check fails. A regular `.md` file in
`_pending/` that cannot be read as a proposal (not UTF-8, frontmatter that cannot be parsed, missing
keys, or a name that does not match its target) is not shown and not counted in the brief's line about
proposals waiting for approval; the brief counts such files in a separate fixed line that names no file
and tells the owner to remove them by hand.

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

**The status line.** `aiml statusline` runs every few seconds while Claude Code is open. Its counts are
read without locks, so one refresh can show a count in the middle of a change; the next refresh corrects
it. The memory-read count `⌕` counts tool results in the session's raw file that hold the
untrusted-history opening marker, which `aiml` prints around what it reads from memory; a tool result
that quotes the marker counts too. Its `git status` runs in whatever folder Claude Code reports as the
current one and honours that repository's git config, apart from hooks and the file system monitor: a
clean filter configured there (Git LFS, for example) can run when git rechecks a changed file. A
program set as `statusline_command` gets the whole status-line JSON
(the folder, the session id, the transcript path, the model and the cost) every refresh, and runs with
your rights; set only a program you trust there.

**Broad exception handlers.** Only these places catch `Exception`: in `aiml/cli.py`, the hook runner (so
that a failure prints `{}` and exits 0), the commit step after the hook output (so that a commit failure is
logged), the stderr fallback for hook errors without a config, and the `statusline` command (so that it
always exits 0 and prints nothing on standard error); in `aiml/statusline.py`, `aiml/statusline_memory.py`
and `aiml/statusline_command.py`, around each part of the status line and the extra program, which is
left out when it fails; in `aiml/hooks.py`, the three work log
steps of a hook (the day file rewrite, the Stop check and the work log commit), each of which logs the error
so that a work log failure never stops capture, the session page or the handoff, and `_guard`, which wraps
each distill step of a hook (the idle sweep, the count for the brief, the queueing at session end and the
distill Stop check) and logs the error, so that a distill failure never costs the brief or capture; in
`aiml/health.py`, `log_error`, which is the error handler and must never raise, and the conversion of an
error to text. `aiml/storage.py` catches `BaseException` in `write_atomic` only to remove its temporary
file, and re-raises; `aiml/distill.py` catches it once, when taking the distill lock fails or is
interrupted, only to close the lock file, and re-raises. `aiml/gitrepo.py` catches `BaseException` in four
places only to record a git write left running when the hook's alarm interrupts the wait for it, and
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

A quick check that `subprocess` appears in two files; this prints only `aiml/gitrepo.py` and
`aiml/statusline_command.py`. The authoritative check is `tests/test_safety.py::PackageSafetyTests::test_only_gitrepo_imports_subprocess`:

```sh
grep -rlw --include='*.py' subprocess aiml.py aiml
```
