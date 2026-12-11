# ai-memory-lite

A Python tool, `aiml`, run as short-lived processes from AI coding agent hooks. It captures each
session's events into redacted local files, writes a session page and a handoff after every turn, and
injects a brief at session start. Durable pages (decisions, gotchas, rules and more) can be saved and
searched from the command line; rules and pinned pages change only with a human's approval. Later plans
add a daily work log and a queue of finished sessions for an agent to distill into proposed pages. All state is
plain files in local git folders. There is no server, no database, no network code and no
third-party runtime dependency.

## What works now and what comes later

Built so far (plans 01 to 03), for Claude Code:

- every prompt, tool result and reply in a captured repository is redacted and stored;
- after every turn the session page and the session's handoff are rewritten, with no model call;
- the next session in the same project starts with a brief that carries the latest handoff, the
  committed rules, slots and pinned pages, and recently changed page titles;
- after a compaction, and when you type `reload context`, the agent gets a recap of the session;
- durable pages, with proposals for rules, slots and pinned pages that only you approve, at a terminal;
- ranked full-text search over pages, captured sessions and Claude Code's built-in memory;
- three skills for the agent: `memory-search`, `memory-save` and `memory-handoff`;
- `aiml status`, `handoff`, `page`, `pending`, `search`, `recent`, `install` and `uninstall`.

Later plans add the daily work log (plan 04) and distillation of finished sessions into proposed pages
that you approve (plan 05).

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
     "models": {"worklog": "haiku", "distill": "opus"}
   }
   ```

   Only repositories under a folder listed in `capture_roots` are captured. With no capture roots,
   nothing is captured. `worklog_root` and `models` are used from plan 04 on. Other keys, all optional:
   `brief_max_chars` (1500 to 9500, default 4000), `commit_interval_minutes` (default 10),
   `raw_retention_days` (default 0, keep forever), `redact_extra_patterns` (a list of
   `{"name": ..., "regex": ...}`), `redact_allowlist` (strings of 8 characters or more that are never
   redacted), `git_sign_commits` (default `false`) and `native_memory_dir` (where search finds Claude
   Code's built-in memory, when not in the default place).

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

4. Install the hooks, from a terminal:

   ```sh
   python3 aiml.py install --agent claude-code
   ```

   It prints every change to `~/.claude/settings.json` and the three skills it writes under
   `~/.claude/skills/`, and asks before applying anything. The hook commands use the absolute path of
   the Python that ran `install`.

5. Check the result:

   ```sh
   python3 aiml.py status
   ```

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

## Commands

All commands run as `python3 aiml.py <command>` from the checkout.

- `status [--json]`: memory root, git repository and remote, capture roots, counts, unseen errors and the
  path of the error log, managed policy, and memory hooks found in `~/.claude/settings.local.json`.
- `handoff create [--project KEY] [--session ID] [--file PATH]`: write a manual handoff from a file or
  standard input.
- `handoff list [--project KEY]`, `handoff claim ID [--project KEY]`, `handoff cancel ID [--project KEY]`.
  Without `--project`, the project of the current folder is used.
- `page read PATH`, `page write PATH`, `page delete PATH` and
  `page propose PATH --reason TEXT [--delete] [--session ID]`, each with `[--project KEY]`: pages live
  under `decisions/`, `gotchas/`, `procedures/`, `concepts/`, `notes/`, `_rules/` and `_slots/`; the text
  comes from standard input, or from `--file PATH` at a terminal. A write or delete of a rule, a slot or a
  pinned page becomes a proposal and exits 2.
- `pending list`, `pending show ID`, and `pending approve ID... | --all` and `pending reject ID... | --all`,
  each with `[--project KEY]`: review proposals. Approve and reject need a terminal and ask first.
- `search QUERY [--kind KIND]... [--limit N] [--json] [--project KEY]`: ranked search over pages,
  captured sessions and Claude Code's built-in memory.
- `recent [--limit N] [--project KEY]`: the most recently changed committed pages.
- `install --agent claude-code [--yes]` and `uninstall --agent claude-code [--yes]`: both need a
  terminal; `--yes` only skips the question. `uninstall` restores `~/.claude/settings.json` to its bytes
  before the install when you have not changed it since, and otherwise removes only the tool's entries.
- `hook --agent claude-code --event EVENT`: called by Claude Code, not by you.

## Troubleshooting

- **Errors.** Hooks never fail the agent: on any error they print `{}`, exit 0 and append a line to
  `local/state/errors.log` in the memory root. The next brief says how many errors happened since the
  last one, and `aiml status` prints the log's path.
- **Health lines.** The brief can also say that the memory repository has a remote, that the health
  state is unreadable, or that recent Claude Code sessions in captured folders left no captured events.
  Run `aiml status` for details.
- **Nothing is captured.** Check that the repository is under a capture root and has no marker with
  `"capture": false`, and that the config file is valid: without a valid config, hooks report the
  problem only on standard error, and `aiml status` shows the error.
- **Another memory system.** `install` stops when `~/.claude/settings.json` already has hooks of
  ai-memory or of the daily-work engine; remove them first. `install` does not manage
  `~/.claude/settings.local.json`; `aiml status` warns when memory hooks are there.

## Security

Read [SECURITY.md](SECURITY.md) for what the tool reads, writes and runs, the tests that enforce each
property, and the remaining risks.

## Licence

MIT; see `LICENSE`. Portions are derived from ai-memory; see `NOTICE`.
