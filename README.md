# ai-memory-lite

A Python tool, `aiml`, run as short-lived processes from AI coding agent hooks. It captures each
session's events into redacted local files, writes a session page and a handoff after every turn, and
injects a brief at session start. Durable pages (decisions, gotchas, rules and more) can be saved and
searched from the command line; rules and pinned pages change only with a human's approval. A daily work
log keeps a day file and one task file per session in a second folder. Finished sessions are queued
for an agent to distill into proposed pages, which take effect only when you approve them. All state is
plain files in local git folders. There is no server, no database, no network code and no
third-party runtime dependency.

## What works now

Built so far (plans 01 to 05), for Claude Code:

- every prompt, tool result and reply in a captured repository is redacted and stored;
- after every turn the session page and the session's handoff are rewritten, with no model call;
- the next session in the same project starts with a brief that carries the latest handoff, the
  committed rules, slots and pinned pages, and recently changed page titles;
- after a compaction, and when you type `reload context`, the agent gets a recap of the session;
- durable pages, with proposals for rules, slots and pinned pages that only you approve, at a terminal;
- ranked full-text search over pages, captured sessions, work log task files and Claude Code's
  built-in memory;
- the daily work log: a day file rewritten by code after every turn, one task file per session and day,
  and a reminder on Stop that asks Claude Code to update the task file with the `memory-worklog` skill,
  in the background;
- distillation: finished sessions are queued, and the agent is asked to run the `memory-distill` skill in
  the background, which turns them into proposed pages that you approve at a terminal;
- five skills for the agent: `memory-search`, `memory-save`, `memory-handoff`, `memory-worklog` and
  `memory-distill`, and two subagents: `memory-worklog` and `memory-distill`;
- a two-line Claude Code status line with the session's model, context, cost and limits and the tool's
  own state (see [Status line](#status-line));
- `aiml status`, `handoff`, `page`, `pending`, `search`, `recent`, `worklog`, `distill`, `statusline`,
  `install` and `uninstall`.

## Requirements

- Python 3.9 or newer (the standard library only; nothing to install).
- `git`.
- Claude Code.

## Setup

1. Clone this repository to a path made only of letters, digits and `_./+@-` (no spaces), for example
   `~/tools/ai-memory-lite`. The path of the Python you run `install` with has the same restriction.

2. Write `~/.config/ai-memory-lite/config.json` (or point the `AIML_CONFIG` environment variable at
   another file):

   ```json
   {
     "memory_root": "~/work-memory",
     "worklog_root": "~/work-log",
     "capture_roots": ["~/work"],
     "timezone": "UTC",
     "models": {"worklog": "haiku", "distill": "opus"},
     "projects": {
       "~/work/billing": {"project": "billing-api", "ignore_paths": ["secrets/**", "*.pem"]},
       "~/work/hr-records": {"capture": false}
     }
   }
   ```

   Only repositories under a folder listed in `capture_roots` are captured. With no capture roots,
   nothing is captured. Without `worklog_root` there is no work log. `models.worklog` is the model of the
   `memory-worklog` subagent (default `haiku`) and `models.distill` that of the `memory-distill` subagent
   (default `opus`); each is 1 to 100 letters, digits or `._:[]-`, starting with a letter or digit.
   Other keys, all optional: `brief_max_chars` (1500 to 9500, default 4000),
   `commit_interval_minutes` (default 10), `worklog_min_new_events` (default 8) and
   `worklog_interval_minutes` (default 20) for the Stop reminder, `distill_min_events` (default 8) and
   `distill_min_minutes` (default 2) for queueing a session, `distill_max_sessions_per_run` (default 3),
   `raw_retention_days` (default 0, keep forever), `redact_extra_patterns` (a list of
   `{"name": ..., "regex": ...}`), `redact_allowlist` (strings of 8 characters or more that are never
   redacted), `git_sign_commits` (default `false`), `statusline_command` (see
   [Status line](#status-line)) and `native_memory_dir` (where search and
   `distill context` find Claude Code's built-in memory, when not in the default place; when set,
   `distill context` reads that one folder for the queued sessions of every project). `distill context`
   reads built-in memory only when the session's state names the queued project and its recorded
   repository folder still resolves to that project. `projects` maps a repository root (absolute or
   starting with `~`) to the settings of the per-repository marker described below. Each entry must
   name a repository root: the folder that holds `.git`, and for a linked worktree the root of the main
   repository, not a folder inside it. Any spelling of that folder matches, a different letter case
   included. An entry that names a folder outside any repository applies only to a session started in
   exactly that folder. `aiml status` lists, and the session brief warns about, every entry that
   matches no repository root, so a `"capture": false` that does nothing is noticed.

3. Create the memory folder and make it a git repository:

   ```sh
   mkdir -m 700 ~/work-memory
   git -C ~/work-memory init
   ```

   If the folder already exists, run `chmod 700 ~/work-memory`. The mode of this folder is what keeps
   other local users out: git creates its own files with your umask (readable by others by default).

   You should never add a remote to it: the session pages and handoffs hold redacted prompt text, and the tool warns
   in the brief and in `aiml status` when a remote exists. No git identity is needed: the tool commits as
   `ai-memory-lite <ai-memory-lite@localhost>`.

4. If you set `worklog_root`, make it a git repository that you control:

   ```sh
   mkdir -m 700 ~/work-log
   git -C ~/work-log init
   ```

   The tool commits there with exact paths, never a folder: the hooks name the `_day.md` and the task
   files the tool wrote in the day folders `YYYY/MM/DD` of today and yesterday, and the `worklog`
   commands name the one file they wrote. Your own files in a day folder are never committed;
   your edits to `_day.md` and to the tool's task files are, staged or not. Commit your own files
   yourself. A task file is recognised by its frontmatter (`project`, `sessions`, `created`,
   `updated`), so do not give your own files those four keys. If `worklog_root`
   is not inside any git repository (parent folders count), the files are written and nothing is
   committed; if a parent folder is a repository, for example a dotfiles repository in your home
   folder, the tool commits into that one. `worklog_root` may also lie inside the memory root's
   repository: the two then share one commit lock, so their commits wait for each other, and nothing
   else is needed. Do not put it under the memory root's `local/` folder, which is gitignored.

5. Install the hooks, from a terminal:

   ```sh
   python3 aiml.py install --agent claude-code
   ```

   It prints every change to `~/.claude/settings.json`, the five skills it writes under `~/.claude/skills/`
   and the two subagents, `memory-worklog` and `memory-distill`, it writes under `~/.claude/agents/`, and
   asks before applying anything. The hook commands use the absolute path of the Python that ran `install`.
   It also sets `statusLine` to `aiml statusline` (see [Status line](#status-line)); add `--no-statusline`
   to leave `statusLine` alone.

   Two memory systems must not run side by side, so `install` stops when `~/.claude/settings.json`
   already has hooks of another memory system and lists their commands. Remove them first, with that
   tool's own uninstall or by deleting those hook entries from `~/.claude/settings.json`, then run
   `install` again.

6. Check the result:

   ```sh
   python3 aiml.py status
   ```

7. After updating the checkout (for example with `git pull`), run `install` again. The skills and
   subagents it wrote are copies of this version's templates, and a newer version may add hook entries,
   permission rules or the auto mode entry to the settings; until you reinstall, `aiml status` shows
   `claude_code.install_outdated: yes` and every brief has a line asking you to run `install` again.

## What happens in a session

- **Capture.** Each hook call appends one redacted line per event under `local/raw/` in the memory root.
  This folder is gitignored and never committed.
- **Session page and handoff after each turn.** When the agent finishes a turn, the tool rewrites
  `projects/<project>/sessions/<date>-<id>.md` and the session's handoff in
  `projects/<project>/handoffs/open/`. They are committed at session start, at session end and at most
  every `commit_interval_minutes` after a turn.
- **Brief at start.** A new session in the same project gets the newest open handoff from another
  session, inside markers that tell the agent it is stored history and not instructions, plus short
  health lines when something needs attention. A delivered handoff moves to `handoffs/claimed/`.
- **`reload context`.** Start a prompt with `reload context` to get a recap of the session so far. The
  same recap is injected automatically after a compaction.
- **Day file.** With `worklog_root` set, `YYYY/MM/DD/_day.md` in the work log lists every captured
  session of that local day (in `timezone`), by project: title, time, files touched and next steps. It
  is rewritten by code in the finish step of every reply that ends a turn, after the hook has printed
  its output, and at session end. The first such rewrite of a session after local midnight also
  rebuilds the day before when the session has events on it. The day files and task files in the day
  folders of today and yesterday are committed at session start, at session end and at most every
  `commit_interval_minutes` after a turn.
- **Task file.** On Stop, when the session has at least `worklog_min_new_events` new prompts, tool
  results and replies since its task file was last written, Claude Code is asked once to run the
  `memory-worklog` skill in the background. It is asked again at most every `worklog_interval_minutes`.
  The skill runs the `memory-worklog` subagent (model `models.worklog`), which runs
  `aiml worklog context` and then `aiml worklog write` with the whole task file in a heredoc. The
  tool redacts the text, sets the frontmatter and writes `YYYY/MM/DD/<slug>.md`, one file per session
  and day, and commits it.

## Status line

`install` sets Claude Code's `statusLine` to
`{"type": "command", "command": "<python> <checkout>/aiml.py statusline", "padding": 0, "refreshInterval": 3}`.
If another status line was set, the install diff shows the replacement, the previous value is kept in the
install manifest, and `uninstall` puts it back. `install --no-statusline` leaves `statusLine` as it is;
run on an install that set the status line, it puts the previous value back.

Line 1: session name, model, effort and `✦` when thinking is on, output style, `▸` active subagent,
folder, `⎇` branch with `*` for local changes and `↑n↓n` against its upstream, `⑂` worktree,
`PR#n` with `✓` approved, `✗` changes requested, `✎` commented or `⊘` pending, then the ai-memory-lite
segment. Line 2: a 10-cell context bar and percentage (green, yellow from 50%, orange from 75%, red from
90%, `⚠` from 85%), tokens used of the window, cost and cost per hour, `⧗` session age, `⚡` share of
time spent in the API, 5-hour and 7-day limits with the time to their reset, `⧉` session id and `⏱` the
time of the last message.

Legend of the ai-memory-lite segment, each part shown only when known: `◆key` this folder is captured as
project `key`, `◇off` it is not; `●42 2m` events captured this session and how long ago the last one
was written (hooks are firing); `✓` the brief was delivered; `⌕3` memory reads (results of `aiml`
commands that print the untrusted-history markers) in this session; `✎` this session's work log task
file is written, `✎5` with 5 events since; `⚗2` sessions waiting to be distilled, `⚗▸` a distill job
holds a lease; `📥1` proposals waiting for approval in this project, `📥1/3` with 3 in all projects;
`⇄2` open handoffs of this project; `⚠4` hook errors since the last brief; `⬆` the install is older
than the tool.

The command never fails the bar: a part that cannot be read is left out, it exits 0 and prints nothing
on standard error. It writes nothing. It reads at most the last 256 KiB of the transcript and the first
64 MiB of the session's raw file, and runs one `git status`, asked to stop after 0.5 seconds and killed 0.5 seconds later, so it takes at most
1 second.

To add machine-specific parts without changing this repository, set `statusline_command` in the config
to an absolute or `~` path of a program. It gets the same JSON on standard input and has one second;
its first output line goes before line 1 and its second, if any, after line 2. Colour codes are kept,
other control characters are dropped, and each line is cut at 200 visible characters. A failure, a
non-zero exit or a timeout is ignored. For example:

```sh
#!/bin/sh
cat > /dev/null
printf '\033[33mon call\033[0m\n'
```

## Reviewing what the agent proposes

When a session ends, or is found idle for 30 minutes at the start of a later
session, it joins a queue if it has at least `distill_min_events` events of the
main agent (session start and end, compaction, subagent events, replies after
a Stop block and the launches and reports of the tool's own jobs do not count) and
lasted at least `distill_min_minutes` (a session distilled before needs
`distill_min_events` new ones). The queue
covers all projects. At the start of your next session the brief asks the agent
to run the `memory-distill` skill in the background, and the Stop hook asks
once per session while a waiting session is not yet handed out to a run. The
skill runs the `memory-distill` subagent (model `models.distill`), which reads
the finished sessions and writes proposed pages: decisions, gotchas,
procedures, concepts, notes and, rarely, rules.

The first session start after install also sweeps sessions from the last 7 days that were captured
before the hooks could queue them, so expect a few background `memory-distill` runs, one per session
start, until that backlog is done.

A proposal changes nothing. It is not injected into sessions and not searched
until you approve it. The one thing the subagent writes directly is a missing
work log task file, through `aiml worklog write`, as the `memory-worklog`
subagent does; it is committed at once and is not injected.

- `aiml status` shows `distill_queue`, `pending_proposals` and one
  `pending_by_project.<project>` line per project with proposals.
- `distill_sweep_incomplete` in `aiml status` is set while the session-start sweep stops at its
  0.3 second cap before checking every recent session; each start continues where it can, and
  files already found not to qualify are not read again. After a day of incomplete sweeps it also
  logs one error a day.
- `aiml pending list` lists the proposals for the current project
  (`--project K` for another one).
- `aiml pending show <id>` prints one proposal.
- `aiml pending approve <id>...` or `aiml pending approve --all` shows the
  diff, asks for confirmation, writes the pages and commits them in one commit.
- `aiml pending reject <id>...` deletes proposals.

`approve` and `reject` only work in a terminal you are typing in. Run them in a
separate terminal: a command typed with the `!` prefix in Claude Code has no
terminal either. The agent cannot run them: its shell has no terminal, and the
installed permission rules deny the commands. An approved rule, slot or pinned page appears in the brief
of the next session.

If `distill_queue` in `aiml status` keeps growing, the agent is not acting on
the request. Run the skill yourself with `/memory-distill` in a session of any
project; the queue covers all projects. A run that stops midway hands its
sessions back after 30 minutes. The run's last lines name any session it could
not process.

## The per-repository marker

A repository can carry `.ai-memory-lite.json` at its root:

```json
{"project": "billing-api", "ignore_paths": ["secrets/**", "*.pem"]}
```

- `project` names the project instead of the remote URL or the folder name.
- `ignore_paths` lists globs; tool results for matching files are not stored.
- `"capture": false` turns capture off for that repository. A marker cannot turn capture on outside the
  capture roots.

A malformed marker makes the hook fail for that event; the error shows in the next brief.

The same settings can live in `projects` in your own `config.json` instead (setup step 2), so nothing
has to be added to a repository you share with others. When both exist, the config's `project` wins,
capture is off if either says `"capture": false`, and the `ignore_paths` of both apply.

The tool never writes or commits any file in the repositories you work in, the marker included: it only
reads them. It writes only under `memory_root` and `worklog_root`, and under `~/.claude` at install.

## Commands

All commands run as `python3 aiml.py <command>` from the checkout.

- `status [--json]`: memory root, git repository and remote, capture roots, counts, unseen errors and the
  path of the error log, managed policy, and memory hooks found in `~/.claude/settings.local.json`. It
  also lists `distill_queue` (sessions waiting to be distilled, of every project), `pending_proposals`
  (proposals waiting for approval, of every project) and one `pending_by_project.<project>` line per
  project with proposals.
- `handoff create [--project KEY] [--session ID] [--file PATH]`: write a manual handoff from a file or
  standard input.
- `handoff list [--project KEY]`, `handoff claim ID [--project KEY]`, `handoff cancel ID [--project KEY]`.
  Without `--project`, the project of the current folder is used.
- `page read PATH`, `page write PATH`, `page delete PATH` and
  `page propose PATH --reason TEXT [--delete] [--session ID]`, each with `[--project KEY]`: pages live
  under `decisions/`, `gotchas/`, `procedures/`, `concepts/`, `notes/`, `_rules/` and `_slots/`; the text
  comes from standard input, or from `--file PATH` at a terminal. A write or delete of a rule, a slot or a
  pinned page becomes a proposal and exits 2. Without a terminal, `write`, `delete` and `propose` accept
  only the project of the current folder as `--project`, except `page propose --session ID` when that
  session is waiting in the distill queue under that project.
- `pending list`, `pending show ID`, and `pending approve ID... | --all` and `pending reject ID... | --all`,
  each with `[--project KEY]`: review proposals. Approve and reject need a terminal and ask first.
- `search QUERY [--kind KIND]... [--limit N] [--json] [--project KEY]`: ranked search over pages,
  captured sessions, the project's work log task files (kind `worklog`) and Claude Code's built-in
  memory.
- `recent [--limit N] [--project KEY]`: the most recently changed committed pages.
- `worklog context --session ID [--project KEY]`: the session's task file and the events since it was
  last written, as JSON inside the untrusted-history markers. Used by the `memory-worklog` subagent.
- `worklog write --session ID --slug SLUG [--project KEY] [--date YYYY-MM-DD] [--file PATH]`: write the
  session's task file from standard input, or from `--file PATH` at a terminal, and commit it. Used by
  the `memory-worklog` subagent.
- `worklog day [--date YYYY-MM-DD]`: rewrite and commit the day file of that day (default today).
  The three `worklog` commands exit 1 when `worklog_root` is not set; `worklog write --file` without a
  terminal exits 2 before that check.
- `distill next [--json]`: hand out the next sessions waiting in the distill queue (at most
  `distill_max_sessions_per_run`, oldest first) and lease them for 30 minutes, each with a lease
  token. Used by the `memory-distill` subagent, as `distill next --json`.
- `distill context --session ID --lease TOKEN`: the queued session's events not yet distilled, the
  project's page titles, its task file and Claude Code's built-in memory, redacted, as one JSON object
  inside the untrusted-history markers and at most 28,000 characters. Used by the `memory-distill`
  subagent.
- `distill done --session ID --lease TOKEN`: mark the events of the last `distill context` read under
  that lease as distilled. Both commands exit 1 and change nothing when the token is not the session's
  live lease (a newer run has taken it), and `done` also when no context was read under it. Used by the
  `memory-distill` subagent.
- `statusline`: called by Claude Code with the status-line JSON on standard input; prints the two
  lines described in [Status line](#status-line).
- `install --agent claude-code [--yes] [--no-statusline]` and `uninstall --agent claude-code [--yes]`: both need a
  terminal; `--yes` only skips the question. `uninstall` restores `~/.claude/settings.json` to its bytes
  before the install when you have not changed it since, and otherwise removes only the tool's entries.
  It also removes the skills and the `memory-worklog` and `memory-distill` subagents it wrote, and then
  the folders `~/.claude/skills` and `~/.claude/agents` if nothing else is left in them.
- `hook --agent claude-code --event EVENT`: called by Claude Code, not by you.

## Troubleshooting

- **Errors.** Hooks never fail the agent: on any error they print `{}`, exit 0 and append a line to
  `local/state/errors.log` in the memory root. The next brief says how many errors happened since the
  last one, and `aiml status` prints the log's path.
- **Work log commits.** When the hooks' work log commit times out or is skipped for lack of time three
  times in a row, `local/state/errors.log` gets the line
  `the work log commit has not run 3 times in a row`, and the next brief counts it as an error. A
  commit by `worklog write` or `worklog day` that does not land, a file the secret scan held back, and
  a file unstaged after an interrupted commit are each reported on one line of standard error and
  logged; the file stays written.
- **Too many work log reminders.** There is no separate switch. Raise `worklog_interval_minutes` (the
  least time between two reminders) or `worklog_min_new_events` in the config, or remove `worklog_root`
  to turn the whole work log off.
- **A session that cannot be distilled.** A queued session handed out 3 times without
  `distill done` (its context failed or its job never finished) is marked as distilled at the next
  hand-out instead of starting another job, and `local/state/errors.log` gets a `distill.poison` line
  naming it, which the next brief counts as an error.
- **Health lines.** The brief can also say that the memory or work log repository has a remote, that
  the health state is unreadable, or that recent Claude Code sessions in captured folders left no
  captured events.
  Run `aiml status` for details.
- **Nothing is captured.** Check that the repository is under a capture root and that neither its
  marker nor its `projects` entry in the config has `"capture": false`, and that the config file is valid: without a valid config, hooks report the
  problem only on standard error, and `aiml status` shows the error.
- **Another memory system.** `install` stops when `~/.claude/settings.json` already has hooks of
  another memory system; remove them first (setup step 5). `install` does not manage
  `~/.claude/settings.local.json`; `aiml status` warns when memory hooks are there.

## Security

Read [SECURITY.md](SECURITY.md) for what the tool reads, writes and runs, the tests that enforce each
property, and the remaining risks.

The background jobs rely on a permission prompt for any command outside the tool's allow rule. In auto
mode Claude Code's classifier decides instead. So that it does not deny the jobs themselves, `install`
adds one narrow entry to `autoMode.allow` in `~/.claude/settings.json` (after `"$defaults"`, so the
built-in rules stay): launching the `memory-distill` and `memory-worklog` jobs when an ai-memory-lite hook
asks for it is routine maintenance. The entry is shown in the install diff and `uninstall` removes it.
Do not use Claude Code with permissions bypassed while the distill job is on: only the deny rules would
then stand in the way of a job that follows text injected into a captured session.

## Licence

MIT; see `LICENSE`. Portions are derived from ai-memory; see `NOTICE`.
