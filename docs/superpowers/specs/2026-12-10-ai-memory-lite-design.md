# ai-memory-lite design

Date: 2026-12-10
Status: approved direction; owner answers of 2026-12-10 folded in

## Intent

Give one engineer on a company laptop the day-to-day memory quality of
[ai-memory](https://github.com/akitaonrails/ai-memory) for AI coding agents, with a much
smaller attack surface: plain files in a local git folder, short-lived scripts called from
agent hooks, and nothing running or listening.

Why: ai-memory keeps work data in a database behind an always-on HTTP/MCP server, which a
corporate security team will not accept. The owner's earlier file-based system
(`daily-work`) was safe but worked worse, because enrichment and recall depended on manual
steps. This project takes ai-memory's behaviour and `daily-work`'s storage model.

## Goals

- Automatic capture of each session with no manual step.
- A session-start brief: pending handoff, rules and pinned pages, under a size budget.
- Automatic session summary and handoff, with no LLM call from the tool.
- Typed durable pages as markdown, versioned in git.
- Ranked full-text search from the command line, used by the agent through a skill.
- Memory that improves over time: finished sessions are distilled into proposed pages,
  which the user approves.
- Read-only use of Claude Code's built-in memory.
- A daily work log in a second folder: an automatic day file plus agent-written task
  files, in the layout of the owner's `daily-work` repo.
- A configurable model per background job, so a cheap model keeps the work log and a
  stronger one builds memory pages.
- An adapter layer for several agents. Only the Claude Code adapter ships now.
- Code small and plain enough for a security reviewer to read in one sitting.

## Non-goals

- Server, MCP, web UI, authentication, tokens, multi-user features.
- Embeddings, model downloads, any LLM call made by the tool itself.
- Cross-project inbox, workstream launcher, cross-project profile. These may come later.
- Other ai-memory features left out of the first release: entity and link-graph expansion
  in ranking, the decay score and forget sweep (only `expires_at` is honoured), lint,
  page feedback, the `_global` shared scope, bootstrap from git history, and time-travel
  queries.
- Adapters for Kimi or other agents in the first release.
- Syncing memory between machines.

## Anti-goals

These would make the project a failure even if it works:

- Any network code in the tool, or any long-running process.
- Raw prompts or tool output reaching git history.
- A feature that only works if the user remembers to type a command.
- A capture failure that goes unnoticed.
- Third-party runtime dependencies, or a build step.

## Constraints

- Python, standard library only at runtime. Development tools (pytest, ruff, pyright) are
  allowed as dev-only dependencies.
- Python 3.9 or newer, so Apple's bundled `/usr/bin/python3` works with nothing
  installed. Config and marker files are JSON, because 3.9 has no TOML reader.
- macOS first. Nothing should prevent Linux.
- The only external program the tool runs is `git`, with a fixed argument list.
- Upstream ai-memory is MIT licensed (Copyright (c) 2026 Fabio Akita). Ported logic must
  keep that notice; the repo ships a `NOTICE` file listing what was ported and from which
  upstream commit.

## Approaches

Three were considered.

1. **Python, standard library only.** A small command-line tool called by hooks and
   skills. Plain source, nothing to compile or download, reuses parts of the `daily-work`
   engine. Costs a few tens of milliseconds of start-up per hook call and a rewrite of
   ai-memory's logic.
2. **Rust single binary cut down from ai-memory.** Reuses ai-memory's exact behaviour and
   is fast. It must be compiled on the laptop (toolchain plus a crates.io download) or
   copied over as an unsigned binary. A code study also found no storage trait to
   implement: the kept logic would be copied into a new workspace and the storage,
   claim-once and search parts rewritten anyway, leaving roughly 45 to 70 crates.
3. **Thin layer on Claude Code's built-in memory.** Least code, but tied to Claude Code,
   with no automatic capture.

**Chosen: 1.** The owner first picked 2, then switched to 1 on learning that Rust needs a
build step, since easy installation and review matter more here than speed.

## Decisions made by the owner

- Raw session text is redacted and kept in the memory folder but gitignored.
- Session pages, handoffs and durable pages are committed as they are produced, after
  redaction. Several commits per session are fine.
- The memory repo is local only and is never pushed. It is where the owner browses
  history, and it also holds the gitignored raw files.
- Python 3.9, so it runs out of the box.
- The memory folder and the tool folder are separate and both configurable.
- A work log folder (`worklog_root`) is kept up to date with a day file and task files.
  The rest of `daily-work` (backlog, archives, standups, issue watching, `brain/`) is
  out of scope.
- Models are configurable per job.
- Python, standard library only.
- Adapter layer from the start; Claude Code only for now.
- Auto-improve is kept in a no-server form: proposals go to a pending folder and need
  approval.
- Built-in Claude Code memory is integrated where it helps.
- Cross-project inbox is a future feature.

## Architecture

Two separate folders:

- **The tool** (this repo): Python package plus adapters and skills. Its path is
  recorded at install time.
- **The memory root**: the folder holding data, set as `memory_root` in the config file.
  It is either the root of a local git repository or a folder inside one (for example a
  folder in an existing work-tracking repo). The tool commits only paths under the
  memory root. It never adds a remote, fetches or pushes.

```
<memory-root>/
  .gitignore                        ignores local/
  projects/<project-key>/           COMMITTED
    _meta.md                        project name, identity, created date
    _rules/  decisions/  gotchas/  procedures/  concepts/  notes/
    _slots/                         current-state pages, always in the brief
    sessions/<date>-<sid8>.md       rule-based session page, refreshed each turn
    handoffs/open/<id>.md
    handoffs/claimed/<id>.md
    _pending/                       proposed pages awaiting approval
    log-YYYY-MM.md                  activity log of page changes
  local/                            GITIGNORED
    raw/<project-key>/<session-id>.jsonl      redacted events, append-only
    state/                          distill queue, markers, locks, error log
```

What is committed: everything under `projects/`, all of it redacted before it is written.
Session pages and handoffs quote prompt text, so redacted prompt text is in git history.
The owner accepted this because the repo never leaves the laptop. Only the raw event
files and tool state stay out of git.

### Components

```
agent hook --stdin JSON--> adapter (claude_code) --Event--> core
                                                           |-- redact
                                                           |-- capture   (append to raw)
                                                           |-- synth     (session page)
                                                           |-- handoff   (build, claim)
                                                           |-- brief     (compose injection)
                                                           |-- recap
                                                           |-- search    (bm25 + authority)
                                                           |-- pages     (read, write, commit)
                                                           |-- distill   (queue, pending)
                                                           |-- identity  (project key)
                                                           `-- health    (errors, coverage)
adapter <--injection text-- core
```

- **core** knows nothing about any agent. It works on a normalized `Event` and returns
  plain text to inject.
- **adapter** is one module per agent with four jobs: parse the agent's hook JSON into an
  `Event`; wrap injection text in the agent's output envelope; declare which events can
  inject; install and uninstall the agent's hook and skill configuration.
- **cli** is one entry point, `aiml`, with subcommands used by hooks, skills and the user.

### Command surface

| Command | Used by | Purpose |
|---|---|---|
| `aiml hook --agent claude-code --event <name>` | hooks | Capture the event; print injection if any |
| `aiml search <query> [--project K] [--kind K] [--limit N]` | search skill | Ranked results with snippets |
| `aiml page read <path>` / `page write <path>` / `page delete <path>` | skills | Durable pages; write and delete commit |
| `aiml recent [--limit N]` | search skill | Most recently changed pages |
| `aiml handoff create` / `list` / `claim` / `cancel` | handoff skill | Manual handoffs |
| `aiml distill next` / `distill context --session S` / `distill done --session S` | distill skill | Lease queued sessions; print one session's context; mark processed |
| `aiml page propose <path> --reason R` | distill skill | Create a proposal for any page |
| `aiml worklog context` / `worklog write` / `worklog day` | worklog skill, user | Task file input and output; rebuild a day file |
| `aiml pending list` / `show` / `approve` / `reject` | user, distill skill | Review proposals |
| `aiml status` | user, brief | Counts, capture health, queue length |
| `aiml install --agent claude-code` / `uninstall` | user | Print the settings change, apply on confirmation |

### Claude Code adapter: hooks

| Event | Captured | Injected |
|---|---|---|
| SessionStart (`startup`, `resume`, `clear`) | Session opened | The brief (below) |
| SessionStart (`compact`) | Compaction marker | Recap of the stretch the compaction just dropped, plus rules and slots |
| UserPromptSubmit | Prompt, redacted, capped at 16 KB | Nothing, unless the prompt starts with `reload context`, which returns the recap |
| PostToolUse, PostToolUseFailure | Tool name, outcome, file path for file tools, result excerpt capped at 2 KB, redacted | Nothing |
| Stop | Assistant final text, capped at 2 KB, redacted. Then refresh the local session page and the open auto-handoff | Nothing |
| PreCompact | Checkpoint marker | Nothing |
| SessionEnd | Session closed, best effort | Nothing |

Notes:

- PreToolUse and subagent events are not hooked. Events carrying an `agent_id`
  (subagent activity) are stored only as a count on the parent session.
- The session page and handoff are refreshed on every Stop because Claude Code gives
  SessionEnd 1.5 seconds by default and does not document that it runs when the terminal
  is closed. After each turn the local handoff is already current.
- No per-prompt recall. ai-memory does not do it for Claude Code either; the agent
  searches through the skill.
- Every hook call has a hard deadline of 2 seconds, always exits 0, and prints an empty
  result on any failure. Failures are appended to `local/state/errors.log`. The result
  is printed before any commit runs, so a slow commit cannot drop a brief.
- A session belongs to the project of its first event, even if the directory changes.
- A resumed or forked session (`resume`, `fork`) never claims a handoff written by its
  own session id.
- Hook commands are installed with the absolute path of the Python interpreter chosen at
  install time, so a version manager cannot switch interpreters per directory.

### The brief

Composed at session start, in this order, under a default budget of 4,000 characters
(configurable, never above Claude Code's 10,000-character limit per injection):

1. Health line, only when something is wrong: hook errors since the last brief, or
   transcripts with no captured session.
2. Pending handoff, wrapped in untrusted-history markers.
3. Pinned pages, then `_rules/` and `_slots/` page bodies.
4. Titles of the 10 most recently changed pages.
5. One line each for: sessions waiting to be distilled, proposals waiting for approval.

The brief has two parts. **Tool-authored lines** (health, counts, the fixed instruction
to distill) are constant strings with numbers filled in; they sit outside the markers so
the agent may act on them. **Stored content** (the handoff, page bodies, titles) is
wrapped as untrusted history with a closing-marker escape, as ai-memory does. Each
section is cut to its share of the budget.

### Handoffs

- **Automatic:** built by rules from the session's events (first and last prompt, a
  closing question or the last substantive prompt, files touched). No LLM. Rebuilt on
  each Stop; sessions with no prompt or tool event produce none.
- **Manual:** the agent writes one through the handoff skill when the user asks.
- **Selection at session start:** same project only. Manual before automatic, then
  newest. A handoff whose source session was active in the last 10 minutes is skipped,
  so a parallel session does not steal it.
- **Claim once:** claiming is an atomic rename from `open/` to `claimed/`. Only one
  process can win.

### Search

`aiml search` scores files in-process on every query. There is no index file.

- **Corpus:** pages of the current project, including session pages; raw event files
  under `local/`; Claude Code's built-in memory folder for the project (read-only).
- **Tokenizer:** lowercase, accents folded, `/`, `_` and `-` kept inside tokens, no
  stemming. Stopwords dropped from bare queries; remaining terms are OR-joined.
- **Ranking:** pages are ranked by BM25 over title, body and path, multiplied by
  ai-memory's authority factor (0.55 to 1.50: rules and decisions up, procedures and
  gotchas up, session pages down, pinned up, `canonical` tag up, `superseded` and
  `historical` capped). Raw session text gives a second list in which each session's
  best match votes for that session's page. The two lists are fused by reciprocal rank
  fusion (k=60). Applying the authority factor after fusion was tried and rejected,
  because it let page kind outweigh relevance. Sessions therefore appear among pages in
  the results; a check in the test suite requires a durable page that is the expected
  answer to rank above every session.
- **Results:** 10 by default, each with path, title, kind, score and a snippet of about
  24 tokens. Pages past their `expires_at` are skipped. If no page matches, raw matches
  are returned, marked as raw.
- **Scope:** the current project. `--project` selects another one explicitly. There is no
  search across all projects.

If scanning becomes slow, a rebuildable cache under `local/` may be added. It must never
be the only copy of anything.

### Pages

Markdown with YAML-style frontmatter, limited to a flat subset the tool parses itself:
`title`, `kind`, `tier`, `pinned`, `tags`, `entities`, `abstract`, `expires_at`,
`session_id`, `agent`. The kind defaults from the top folder. Links use `[[path]]`.

Writes are atomic (temporary file, fsync, rename). `page write` and `page delete` append
a line to the monthly log and commit.

### Who may change what

Pages in `_rules/` and `_slots/`, and any page with `pinned: true`, are injected into
every session, so a bad one persists. The agent must not be able to put one there alone.

- `aiml page write` and `page delete` refuse those paths and refuse `pinned: true`. For
  them the command writes a proposal into `_pending/` instead.
- `aiml pending approve` and `pending reject` are human-only. They require an interactive
  terminal, show the diff, and ask for confirmation. The agent's shell has no terminal,
  so a call from the agent fails.
- The installer also adds Claude Code permission rules that deny these two commands,
  and `install` and `uninstall`, to the agent, and allow the tool's other commands so
  background jobs are not stopped by a prompt. The docs say such rules are not a
  security boundary, so the terminal check is the real gate.
- Other page kinds (decisions, gotchas, procedures, concepts, notes) may be written
  directly by the save skill when the user asks, and by approval otherwise.
- Only committed content is injected. Hooks commit nothing but session pages and
  handoffs, and the brief skips any page whose file is untracked or modified, so a file
  written around these commands never reaches a session. The health line counts such
  files.
- Remaining risk: an agent with shell access could run `git` in the memory repository
  itself. `SECURITY.md` states this.

### Git handling

- Each commit names the exact files it covers, so nothing else staged in that repository
  is swept in. Hooks commit only `sessions/` and `handoffs/` of the session's project;
  page and approval commands commit the files they changed.
- Commits take a file lock under `local/state/` so parallel sessions do not collide.
- Every `git` call passes `-c core.hooksPath=/dev/null` so hooks inside the memory repo
  cannot run code.
- Before committing, each file is scanned with the redaction patterns. A file with a
  match is left out and reported; the other files are still committed.
- The Stop hook refreshes the session page and handoff on every turn and commits them at
  most once every 10 minutes per session (configurable). Session start and session end
  commit anything left over. If the commit lock is busy the hook skips, and the next
  sweep picks the files up.
- The tool never adds a remote, fetches or pushes. If the repository has a remote
  configured, the brief's health line and `aiml status` say so, because pushing would
  send prompt text off the laptop.

### Distill: auto-improve without a server

- When a session ends, or is found idle at a later session start, it joins the distill
  queue if it has at least 8 events and lasted at least 2 minutes (ai-memory's
  thresholds).
- Distilling starts automatically. When the queue is not empty, the brief carries a
  fixed instruction to launch the distill skill in a background subagent, so the user's
  task is not delayed and no command has to be typed.
- A run handles at most 3 queued sessions, and the instruction is given once per session,
  to bound the tokens spent.
- For each session the agent reads the redacted events through `aiml distill context`,
  follows the ported consolidation rules (stay faithful to the events, the final state
  wins, keep the user's wording for decisions, keep metrics verbatim, write nothing
  durable if nothing durable happened), and writes proposals into `_pending/`.
- A proposal is a full page plus a target path. It may create a decision, gotcha,
  concept or note, or replace a rule or procedure. It never targets a session page; a
  session's narrative goes to its work log task file.
- A session being distilled is leased for 30 minutes so two sessions do not process it
  at once. A session that gains enough new activity after being distilled is queued
  again, with only the new events.
- Nothing in `_pending/` is injected or searched. `aiml pending approve` moves accepted
  proposals to their target paths in one commit, so the change is one reviewable diff.
  `aiml pending reject` deletes them.
- The brief shows the pending count so proposals do not pile up unseen.

**This is the top risk in the design.** Two steps depend on behaviour, not on code: the
agent acting on the brief's instruction to distill, and the user approving proposals.
`daily-work` failed at exactly this kind of step. Three things limit the damage:

- Capture, the session page, the handoff, the brief and search over raw text are all
  deterministic. If distill never runs, those still work, which is already more than
  `daily-work` delivered.
- Phase 3 starts with a throwaway spike: run the brief instruction for a week of real
  sessions and count how often the agent dispatches the distill subagent.
- If the spike shows it is ignored, the fallback is a Stop hook that returns the distill
  instruction as additional context once per session when the queue is not empty, which
  Claude Code supports.

The agent may also propose promoting an entry from Claude Code's built-in memory into a
page, through the same pending review.

### Work log

A second folder, `worklog_root` in the config, separate from the memory root. It is a
local git repository or a folder inside one, with the same commit rules as the memory
root: redacted text only, throttled commits, never pushed, and a warning if a remote is
configured. If `worklog_root` is not set, the feature is off.

```
<worklog-root>/
  YYYY/MM/DD/
    _day.md           written by the tool on every turn; no model involved
    <task-slug>.md    task file, written by the agent
```

- **Day file.** Regenerated from that day's captured sessions across all projects: per
  project, each session's title, start and end time, files touched, and the open next
  steps from its handoff. Dates use the local time zone from the config; stored
  timestamps are UTC.
- **Task files.** One per piece of work, in the `daily-work` format: a `Status:` line,
  then Summary, References, Progress, Findings, Decisions and Next sections. Frontmatter
  records the project key and the session ids that contributed.
- **Who writes task files.** The `memory-worklog` subagent, which reads the redacted
  events since the last update through `aiml worklog context` and writes through
  `aiml worklog write`. It creates a task file or updates the one the session is already
  linked to. The distill step also fills in a task file for any session that ended
  without one.
- **No approval step.** Task files are never injected automatically, so they are written
  directly.
- **Search.** The work log is part of the search corpus.

### Background jobs, models and enforcement

Two jobs need a model. Each is a named Claude Code subagent installed by `aiml install`,
with its model taken from the config:

| Subagent | Job | Default model |
|---|---|---|
| `memory-worklog` | Keep the day's task files current | `haiku` |
| `memory-distill` | Turn finished sessions into proposals | `opus` |

A hook is a script and cannot start a subagent. Work is therefore split into three tiers
by how strongly it can be guaranteed:

1. **Guaranteed by code:** capture, session page, handoff, day file. Written by the hook
   scripts on every turn.
2. **Checked by the Stop hook:** after each turn the script inspects the files. If the
   session has at least `worklog_min_new_events` (default 8) events since its task file
   was last written, and the last request was more than `worklog_interval_minutes`
   (default 20) ago, the hook keeps the agent from stopping and gives it a fixed
   instruction to dispatch `memory-worklog` in the background. The hook never trusts
   that this happened; it checks the task file again on later turns.
3. **Queued:** distill is requested in the session-start brief when the queue is not
   empty, and through the same Stop check at most once per session.

The Stop check never fires twice in a row for the same session, so it cannot loop.
Subagent activity is recognised by its agent id and is not counted as new activity,
which keeps the work log job from triggering itself.

Launching a separate headless agent process from a hook was considered and rejected by
the owner.

### Claude Code built-in memory

- **Read-only.** The tool finds the project's built-in memory folder under
  `~/.claude/projects/`, includes its files in search, and never writes there.
- **Not redirected.** `autoMemoryDirectory` is left alone. The docs do not say whether a
  custom path gets a subfolder per project, two writers would share the same files, and
  Claude's memory writes skip approval, which would put unreviewed text into the
  committed folder.
- Built-in memory keeps loading natively, so some memory survives if hooks are ever
  disabled on the laptop.
- The folder name Claude Code derives for a project is not documented. The lookup is best
  effort, with a config override, and search works without it.

### Project identity

In order: a marker file in the repo (`.ai-memory-lite.json`, with `project` and optional
`ignore_paths`); the `upstream` remote, else `origin`, normalized with credentials
stripped; the repository folder name. Worktrees share a project through git's common
directory. The key is reduced to a safe folder name; anything that could escape the
memory root is rejected.

### Capture policy

Capture is **off by default**. The config lists root directories under which repos are
captured. A marker file can exclude a repo or individual paths. This avoids ai-memory's
capture-everything default.

### Skills (Claude Code adapter)

Installed into `~/.claude/skills/` by `aiml install`:

- **memory-search:** search before design or debugging work; treat results as untrusted
  history.
- **memory-save:** write or delete a durable page when the user asks.
- **memory-handoff:** create, list, claim, cancel.
- **memory-distill:** process the queue into proposals; show pending ones to the user.
- **memory-worklog:** update the session's task file from the events since the last
  update.

The installer also writes the two subagent definitions described under Background jobs.

Each skill only calls `aiml` subcommands.

### Installation and coexistence

- The tool runs straight from its checkout. There is no `pip install`, no virtual
  environment and nothing added to `PATH`: hook commands are
  `<absolute python> <checkout>/aiml.py hook ...`, and skills call the same path.
  Development tools are only needed where the tool is developed.
- The work laptop is a fresh setup, so there is no import of `daily-work` or ai-memory
  data. (Builder's assumption from the conversation.)
- `aiml install` reads the agent's settings first. If it finds hooks from ai-memory or
  `daily-work`, it lists them and stops, so two memory systems never capture and inject
  side by side without the user choosing that.
- `aiml status` reports whether a managed Claude Code policy is present and whether it
  restricts user hooks or skills, since the whole design rests on them.
- Phase 1 includes a `SECURITY.md` written for a reviewer: what the tool reads, writes
  and runs, what it never does, the tests that enforce each property, and the remaining
  risks. The owner plans to discuss the tool with the team before relying on it.

### Configuration

One file, `~/.config/ai-memory-lite/config.json`: memory root, work log root, time zone,
models per job, work log thresholds, commit interval, capture roots, brief
budget, extra redaction patterns, allowlist for false positives, raw retention in days.
The default keeps raw files forever, because long history is what the owner chose option
B for; setting a number of days prunes older raw files at session start.

## Safety properties

Each is enforced by a test.

- **No network.** No module imports `socket`, `ssl`, `http`, `urllib`, `ftplib`,
  `smtplib` or `asyncio`. A test walks the package's imports.
- **One external program.** `subprocess` is used in a single module, only for `git`, with
  an argument list and never a shell.
- **No dynamic code.** No `eval`, `exec`, `pickle` or `importlib` on data.
- **Redaction before any write.** Events pass through the redactor before reaching disk.
  Patterns are ported from ai-memory's sanitizer and `daily-work`'s redactor: bearer
  tokens, vendor key prefixes, JWTs, PEM keys, credentials in URLs, `*_KEY|TOKEN|SECRET=`
  assignments, sensitive paths, terminal escape and bidi characters. Order is scrub, then
  truncate. Redaction is best effort and does not catch arbitrary high-entropy strings.
- **Path confinement.** Every path is resolved and checked to be inside the memory root.
- **Permissions.** Directories 0700, files 0600.
- **Injected text is untrusted.** Wrapped, size-capped, and limited to the current
  project.
- **Fails open and visibly.** A hook failure never blocks the agent, and always shows up
  in the next brief.
- **Installer.** No download. It prints the exact change to the agent's settings and
  applies it only after confirmation, keeping a backup.

Risks that remain: plain files readable by any process running as the user (rely on disk
encryption); a secret the patterns miss can reach git history through a session page or
handoff, and removing it means rewriting local history; pages the user
approves are trusted on the user's review.

## Prior art to port

From ai-memory, as specifications and test sources (paths in the upstream repo):

| Logic | Source | Tests to port |
|---|---|---|
| Redaction | `crates/ai-memory-core/src/sanitize.rs` | 54 |
| Hook payload parsing, capture policy | `crates/ai-memory-hooks/src/payload.rs`, `capture_policy.rs` | Claude Code cases only |
| Rule-based session page | `crates/ai-memory-hooks/src/synth.rs` | 28 |
| Auto-handoff builders | `crates/ai-memory-hooks/src/router.rs` (`build_auto_handoff`, `derive_open_questions`) | sync cases |
| Brief rendering, untrusted markers | `router.rs` (`render_session_brief`, `combine_handoff_and_brief`) | sync cases |
| Recap text helpers | `crates/ai-memory-hooks/src/recap.rs` | 16 |
| Project identity | `crates/ai-memory-core/src/repository_identity.rs` | 26 |
| Authority factor | `crates/ai-memory-store/src/reader.rs` (`PageAuthority`) | behaviour |
| Query building | `crates/ai-memory-store/src/fts_query.rs` | stopword cases |
| Consolidation rules | `crates/ai-memory-consolidate/prompts/batch_consolidate_system.md` | none |

From `daily-work`: the redactor, atomic writes, the per-channel budget check, the
coverage alarm that counts transcripts with no captured session, and the rule of no LLM
inside hooks.

## Testing

- Unit tests per module, written first, using temporary directories. Tests use the
  standard library's `unittest`, so they run on the work laptop with nothing installed.
- Golden tests for the hook adapter: recorded Claude Code hook payloads in, expected
  events and envelopes out.
- A concurrency test: several processes claim one handoff; exactly one wins.
- The safety tests listed above.
- A retrieval check against a small fixed corpus, compared with a plain grep baseline.

## Delivery phases

1. **Capture and continuity:** config, identity, redaction, capture, session page,
   handoff, brief, recap, health, Claude Code adapter and installer.
2. **Pages and search:** page read, write, delete with commits; search; the search, save
   and handoff skills; built-in memory in search.
3. **Work log:** day file, task files, the worklog subagent and the Stop check.
4. **Distill:** queue, the distill subagent, pending review, promotion from built-in
   memory.

Each phase is usable on its own.

## Left to the builder

- Module layout inside the package and internal function names.
- The exact BM25 parameters and field weights, tuned on the retrieval check.
- The frontmatter parser's accepted subset.
- Wording of the skills and of the brief's section headings.
- Commit message formats.

## Open questions

1. **Approval friction.** Proposals need an explicit approve step. If that step is
   skipped in practice, an option to auto-approve new gotcha and note pages (never rules)
   can be added.
