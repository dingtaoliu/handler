# Agent instructions

The runtime rebuild is in progress on branch `main`. Before doing anything, read `docs/rebuild/HANDOFF.md`: it has the current state, the work in flight, what's next, and the rules to follow. `CLAUDE.md` describes the legacy code in `src/handler/` (outside `src/handler/runtime/`).

## Crontal V1 development workflow

Track all development work for Hephaestus and Handler in [Crontal V1](https://github.com/users/dingtaoliu/projects/3), the private GitHub Project `3` under `dingtaoliu`. The project is linked to `dingtaoliu/hephaestus` and `dingtaoliu/handler`.

1. For a new task or requirement, use the chat to agree on **What** will change, **Why** it matters, and **How** to approach it. Use those three headings in the issue description.
2. Once the task is defined, reuse an existing issue or create one in the owning repository. Use `dingtaoliu/hephaestus` for Hephaestus work, tasks spanning both repos, and any task that needs private discussion. Use `dingtaoliu/handler` for Handler-only work that can be discussed publicly. Add the issue to Crontal V1 if needed, set new items to `Todo`, and share the issue link in chat. Continue existing items from their current status and update the description when the agreed scope changes.
3. When implementation starts, set the item to `In Progress`. Read the issue and its comments when resuming work in another session. Record agent work in the same issue throughout the task, including progress, decisions, blockers, verification results, and links to related pull requests. Use issue comments for updates.
4. Post a final summary and verification results in the issue. Set the item to `Done` when the agreed work is complete. Record any remaining work or blockers in the issue.

Use an authenticated GitHub connection to read and update the project. With GitHub CLI, use `--owner dingtaoliu` for Project 3 and specify the issue's repository with `--repo`. If access fails, tell the user which GitHub update is pending.
