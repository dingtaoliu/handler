# Handler: instructions for agents and contributors

This is the single instruction file for this repository, read by Codex directly and by Claude Code through `CLAUDE.md` (which only contains `@AGENTS.md`). Component folders under `src/handler/` have their own `AGENTS.md`.

The runtime rebuild is in progress on branch `main`. Before doing anything, read `docs/rebuild/HANDOFF.md`: it has the current state, the work in flight, what's next, and the rules to follow. The "Legacy code" section at the end describes the code in `src/handler/` outside `src/handler/runtime/`.

<!-- BEGIN crontal-workflow: shared by hephaestus and handler. Edit it only in hephaestus/AGENTS.md, then run `ops/orchestrator/bin/orchestrator sync-workflow` to copy it into handler/AGENTS.md. -->
## Crontal V1 development workflow

This section applies to everyone who works on Hephaestus or Handler: the owner, chat agents (Claude Code, Codex) and agents started by the orchestrator. It is the same text in both repositories.

### Instruction files

`AGENTS.md` is the only instruction file, at the repo root and in any folder that needs its own notes. Every `CLAUDE.md` contains only `@AGENTS.md`, so Claude Code loads the same text that Codex reads. Put new instructions in `AGENTS.md`, never only in `CLAUDE.md`. Edit this workflow section only in `hephaestus/AGENTS.md`, then copy it to handler with `ops/orchestrator/bin/orchestrator sync-workflow`. `sync-workflow --check` reports drift, and `orchestrator status` warns when the copies on `origin/main` differ.

### Skills

Skills live in `.agents/skills/<name>/SKILL.md` in each repo, where Codex looks. `.claude/skills` is a committed symlink to `../.agents/skills`, so Claude Code loads the same files. Add or edit skills only under `.agents/skills/`.

- **Frontmatter:** only `name` and `description`, and the description says when to use the skill.
- **Body:** don't name a tool that only one agent has.
- **Rules stay in their doc:** a skill holds a workflow and points at the doc that owns the rules (for example, `ui-ux` points at the repo's UI guide) instead of copying them.
- **Retired skills** move to `docs/archive/skills/` in hephaestus.

### Board

Track all development work for Hephaestus and Handler in [Crontal V1](https://github.com/users/dingtaoliu/projects/3), the private GitHub Project `3` under `dingtaoliu`. The project is linked to `dingtaoliu/hephaestus` and `dingtaoliu/handler`.

| Status | Meaning |
|---|---|
| **Todo** | Written down but not triaged. Not enough detail for an agent to start. |
| **Ready** | Triaged with What/Why/How and queued. The orchestrator picks these up in board order. |
| **In Progress** | Being worked on by the owner, a chat agent or the orchestrator. |
| **Done** | The work is merged into `main`. Deployment is tracked separately. |

Needs-input and blocked are labels (`agent:needs-input`, `agent:blocked`), not statuses.

Use an authenticated GitHub connection to read and update the project. With GitHub CLI, use `--owner dingtaoliu` for Project 3 and specify the issue's repository with `--repo`. If access fails, tell the owner which GitHub update is pending.

### Define and track work

1. For a new task or requirement, use the chat to agree on **What** will change, **Why** it matters, and **How** to approach it. Use those three headings in the issue description.
2. Once the task is defined, reuse an existing issue or create one in the owning repository.
   - Use `dingtaoliu/hephaestus` for Hephaestus work, tasks spanning both repos, and any task that needs private discussion.
   - Use `dingtaoliu/handler` for Handler-only work that can be discussed publicly.
   - Add the issue to Crontal V1 if needed, set new items to **Todo**, and share the issue link in chat.
   - Continue existing items from their current status, and update the description when the agreed scope changes.
   - Move an item to **Ready** only when it can be implemented without further discussion.
3. Before implementing, create a worktree in each repository that needs changes (see the worktree protocol below). When resuming an issue, read its comments and reuse its existing worktree and branch.
4. When implementation starts, set the item to **In Progress**. Record progress, decisions, blockers, verification results and related pull request links in issue comments.
5. When implementation and automated checks are complete, commit, push the branch and post a handoff comment on the issue with:
   - the design and code pointers;
   - the verification results;
   - test steps for the owner, with prerequisites, expected results, the `dev-data reset` command and the sample records;
   - any remaining blockers;
   - the branch name and commit SHA, or the pull request link.
6. Merge into `main` (next section) and set the item to **Done**. State the merge and the deployment status separately.

### Focused verification

During triage, include a focused check and its working directory in the issue’s **How** section. During implementation, verify one main happy path and reproduce any reported bug. Reuse a single regression test when it covers both. For documentation or prompts, check the relevant links or rendered instructions. On retry, rerun the failing case and any checks affected by the repair. Report what ran and any unresolved failures. Leave the configured merge checks to the merge step.

### Merge into main

- Work merges into `main` once its checks pass. An issue labelled `manual-test` merges only after the owner has verified it locally (see "Test locally" below).
- An orchestrated task agent merges and pushes using the exact `agent-merge` command in its current run brief. This is the only authorized path to publish an automated change to `main`. Never push `main` directly, force it, or reuse an old run ID. Older runs without this command must hand off as instructed and wait for a new merge turn.
- The command holds the orchestrator’s exclusive repository lock through rebase, scoped checks, migration validation and a non-force squash push. It rechecks the active run and manual approval before publication. After exit, the orchestrator reconciles the recorded outcome, updates the issue and cleans up. Repair conflicts on the task branch outside the lock.
- A chat session merges when the owner asks it to, and follows the same steps: rebase onto a fresh `origin/main`, run all checks, confirm a single Alembic head, push to `main` without force.
- **Merging never deploys.** Deploys are a separate step (see "Integrate and deploy").

### Test locally

This applies to `manual-test` issues, and to any work the owner wants to try before it merges. The owner verifies the feature through the dev servers. Run both servers from the same feature or integration worktree. For Hephaestus that is `pdm run dev` in `backend` and `npm run dev` in `frontend`. In the handoff, give the worktree to run, the app URL and the sample records to open.

- **Own database and ports.** Each worktree has its own Postgres database (`hephaestus_issue_<n>`) and dev ports, written to `.env.worktree` by `wt create` (`wt env` adds it to an older worktree). The dev servers, migrations and `dev-data` read it. The owner's primary checkout uses the shared `hephaestus` database on ports 5000 and 5173.
- **Test data is code.** `pdm run dev-data reset base <scenario>…` in `backend` rebuilds the worktree's database from its own models and migrations and loads the named scenarios; `pdm run dev-data list` shows them. Records an issue needs go in a new scenario, `issue-<n>-<topic>`, under `backend/src/api_server/dev_data/scenarios/`, with recognizable records and stable keys so loading it twice creates no duplicates. Never create test data by hand that the owner has to keep.
- **Schema.** `dev-data reset` builds the checkout's schema, so a migration needs no coordination. Agents never touch the shared `hephaestus` database (`dev-data` refuses it without `--yes-shared`). Automated tests use the SQLite test config; `pdm run test-pg` runs the Postgres tier on throwaway copies.
- **Several issues together.** The integration chat assembles an integration worktree, reorders migrations into a single head, and resets its database with every issue's scenario. The owner then verifies each issue against the combined build with its own sample records.

### Integrate and deploy

One chat thread, designated by the owner, is the integration chat. It:

- deploys releases;
- integrates branches that cannot merge on their own (conflicts, migrations from the same base, changes spanning both repos);
- records merge and deployment outcomes in the relevant issues.

Feature chats and orchestrator agents hand off through issue comments.

### Agent orchestrator

The orchestrator (`ops/orchestrator/` in hephaestus; see its README) wakes on agent exits and merge outcomes, runs a 15-minute recovery pass and works the **Ready** column in board order.

- **Claiming.** It sets the item to **In Progress**, assigns it and posts a claim comment with a hidden `crontal-orchestrator` marker. It then starts a headless Claude Code or Codex agent in that issue's own worktree. It only manages items that carry its marker, and never picks up Todo items.
- **Labels and dependencies.** `agent:claude` / `agent:codex` pick the pool, and `model:<id>` picks the model. A line `Depends on #N` in the issue holds it until #N is Done.
- **Agent outcomes.** The scheduler handles these outcomes.
  - **ready to merge** records the handoff. Only a confirmed push completes the task.
  - **retry** resumes recoverable work within the retry budget. A fresh session may repair a failed merge in the same worktree if the original session is unavailable or the repair fails.
  - **needs input:** it posted a question and the issue gets the `agent:needs-input` label. The same session resumes after the owner replies in a comment;
  - **blocked:** the issue gets the `agent:blocked` label. Move the item back to Ready to retry.
- **Usage limits.** When a provider hits its usage limit, the orchestrator pauses that provider until the reset time and resumes the same session afterwards.
- **Stopping.** Moving a claimed item off **In Progress** stops its agent. `orchestrator pause` stops new launches and merges.

### Worktree protocol

Every worktree follows the same rules, whether the orchestrator, a chat agent or the owner creates it. The tool is `ops/orchestrator/bin/wt` in hephaestus.

- **Create** worktrees only with `wt create <repo> <issue>`. That gives the path `~/dev/repos/<repo>-issue-<n>`, the branch `<prefix>/<n>-<slug>` from a fresh `origin/main`, and the dependencies installed. Never create worktrees under `/tmp`, with `isolation: "worktree"`, or in `.claude/worktrees`.
- **One per issue per repo.** Integration worktrees are named `~/dev/repos/<repo>-integrate-<ids>`.
- **Push early.** Push the branch to origin after the first commit and after every later commit, so no work exists only on the laptop.
- **Stop processes first.** Stop dev servers and anything else running in a worktree before removing it.
- **Remove** a worktree only with `wt remove <path|repo#issue>`, once its work is contained in `origin/main`. It refuses otherwise, and on success it deletes the local and remote branch.
- **Audit.** `wt audit` lists every worktree with a verdict (removable, active, needs-decision).
- **Never remove `~/dev/repos/hephaestus-orchestrator`.** It is the orchestrator's runtime checkout.
<!-- END crontal-workflow -->

---

## Legacy code (`src/handler/` outside `src/handler/runtime/`)

Autonomous personal agent framework. The user owns the event loop, Handler provides composable components.

### Quick Reference

```bash
uv sync                    # install deps (creates .venv automatically)
handler start              # start daemonized → http://localhost:8000
handler stop               # graceful shutdown
handler status             # check if running
handler run                # run in foreground (dev mode)
handler logs               # tail recent log output
```

Requires `OPENAI_API_KEY` — set it in `~/.handler/.env` or as an environment variable. Optional: `TELEGRAM_BOT_TOKEN`. Override workspace with `HANDLER_DATA_DIR`.

### Architecture

Two-loop design: Handler owns the outer event loop (channels → store → agent → response), the agent backend owns the inner reasoning loop (LLM → tool calls → repeat). The Claude backend uses the Claude Agent SDK (`claude_agent_sdk`) with tools exposed via an in-process MCP server. The OpenAI backend uses the OpenAI Agents SDK Runner.

#### Core modules

| Module | File | Responsibility |
|---|---|---|
| **Environment** | `environment.py` | Event loop — starts channels, consumes events from queue, routes to agent, delivers responses. Also defines the `Channel` ABC. |
| **Paths** | `paths.py` | Centralized path constants — every module imports from here instead of recomputing paths locally. |
| **Agent** | `agent.py` | Inner reasoning loop — wraps OpenAI Agents SDK, manages compaction (auto-summarize when >100k input tokens), tracks token usage per turn. |
| **EventStore** | `event_store.py` | SQLite persistence — conversations, messages, summaries, cron jobs, token usage, audit log. Self-contained, no handler imports. |
| **Memory** | `memory/` | Agent-controlled knowledge — markdown files in `data/memory/` with an index.md for prompt inclusion. Self-contained, no handler imports. |
| **AgentContext** | `context/` | System prompt assembly — layers: system config → identity → persona → compaction summary → memory → health checks. |
| **Types** | `types.py` | `Event`, `Message`, and `RunContext` — shared data types across all modules. |

#### Component docs

Subfolders have their own AGENTS.md with detailed documentation:

- `context/AGENTS.md` — **full breakdown of what the LLM sees** (system prompt, messages, tools, token budget)
- `tools/AGENTS.md` — tool system, factory pattern, self-modification safety
- `channels/AGENTS.md` — channel ABC, web/telegram/scheduler/gmail details
- `watchdog/AGENTS.md` — liveness probe, release auto-update, rollback strategy, auto-configuration

#### Request flow

1. Channel creates `Event` → pushes to `Environment.queue`
2. `Environment._process()`: loads messages from SQLite, adds user message, calls `Agent.run()`
3. `Agent.run()`: builds system prompt via `AgentContext.build()`, creates SDK agent, calls `Runner.run()`
4. SDK handles tool-calling loop (up to `max_turns=20`)
5. Response stored in SQLite, delivered back through channel

#### Dependency direction

```
__main__.py (wiring)
    ├── Environment ← Agent, EventStore, Channels
    ├── Agent ← AgentContext, EventStore, Actions
    ├── AgentContext ← Memory
    └── Channels ← EventStore, types.Event
```

EventStore, Memory, and Types have zero handler imports — they are leaf dependencies.

### Key Conventions

- **Model**: `gpt-5.4-2026-03-05` (set in `__main__.py`)
- **Workspace**: `~/.handler/` by default; override with `HANDLER_DATA_DIR` env var
- **Config on disk**: `~/.handler/config/{system,identity,persona}.md` — plain text, not YAML
- **Memory on disk**: `~/.handler/memory/*.md` — managed by `Memory` class, indexed via `~/.handler/memory/index.md`
- **Database**: `~/.handler/handler.db` (SQLite)
- **Logs**: `~/.handler/logs/handler-YYYY-MM-DD.log` (daily files)
- **PID file**: `~/.handler/handler.pid`
- **Watchdog config**: `~/.handler/scheduler.json` — backend choice plus release auto-update state
- **Paths**: all defined in `paths.py` — do not recompute `Path(__file__)` in other modules

### File Structure

```
handler/
├── __main__.py          # entry point, wiring
├── cli.py               # CLI: start, stop, restart, status, run, logs
├── paths.py             # centralized path constants (DATA_DIR, PID_PATH, etc.)
├── agent.py             # Agent — LLM reasoning + compaction
├── context/             # AgentContext — system prompt builder (see context/AGENTS.md)
├── environment.py       # Environment + Channel ABC
├── event_store.py       # EventStore — SQLite persistence
├── memory/              # Memory — agent knowledge files + index (see memory/AGENTS.md)
├── types.py             # Event, Message, RunContext dataclasses
├── utils.py             # schedule parsing helpers
├── tools/               # tools (see tools/AGENTS.md)
│   ├── builtin.py       # read_file, write_file, shell, web_search, memory_tool
│   ├── selfmod.py       # _git_checkpoint helper for guarded edits
│   ├── coding.py        # search_codebase, edit_file
│   ├── session.py       # compact_messages, compact_tool, cron_tool
│   ├── gmail.py         # gmail tool (search, read, draft_reply via action param)
│   ├── gdrive.py        # google_drive tool (list, read, create/update docs & sheets)
│   └── watchdog.py      # get_health_problems (non-tool health check)
├── channels/            # event sources/sinks (see channels/AGENTS.md)
│   ├── web.py           # FastAPI chat UI (chat endpoints only)
│   ├── admin.py         # Admin API router (memory, config, cron, logs, files, tools)
│   ├── telegram.py      # Telegram bot (per-chat conversations)
│   ├── scheduler.py     # session expiry + cron job execution
│   └── static/          # web UI assets
├── watchdog/            # liveness probe (see watchdog/AGENTS.md)
│   ├── core.py          # PID checks, release updates, restart, import test, rollback
│   └── backends.py      # launchd, systemd, crontab installers + scheduler config
~/.handler/              # workspace (outside repo, works with pip install)
    ├── .env             # OPENAI_API_KEY, TELEGRAM_BOT_TOKEN, etc.
    ├── config/          # system.md, identity.md, persona.md
    ├── memory/          # agent's persistent memory files + index.md
    ├── credentials/     # Gmail OAuth (desktop.json, token.json)
    ├── uploads/         # file uploads from web UI
    ├── logs/            # daily log files (handler-YYYY-MM-DD.log)
    └── handler.db       # SQLite database
```
