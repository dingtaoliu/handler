---
name: ui-ux
description: Design philosophy and workflow for Handler's web UI. Use before building, changing or restyling any tab, pane, table, form, dialog, chat element, empty/loading/error state or style rule in src/handler/runtime/web/static/, and when reviewing a UI change, so new UI matches the existing tabs.
---

# Handler UI/UX

The design rules live in [docs/ui-design-guide.md](../../../docs/ui-design-guide.md). That guide is the single source of truth: this skill is the workflow for applying it, so don't copy its rules here or into code comments. The live UI is `src/handler/runtime/web/static/app/` (`index.html`, `app.js`, `style.css`). `src/handler/channels/static/` is the legacy personal-instance UI: don't use it as a reference and don't restyle it.

## Before you write UI

1. Read the whole guide. It is short. The principles at the top decide cases the recipe doesn't cover.
2. Find the closest existing tab and copy its structure:
   - Automations or Tasks for a list with actions
   - Memory for a list plus an editor
   - Settings for forms (sections list plus a form body)
   - Chat for anything in the conversation

   Open its markup in `index.html` and its loader in `app.js` before inventing a layout.
3. Reuse what exists:
   - the helpers in `app.js` (`api`/`apiOpt`, `esc`, `empty`, `badge`, `statusClass`, `toast`/`fail`, `confirmDialog`, the `fmt*` formatters, delegated `data-action` handlers, `loaders[tab]`);
   - the shared classes in `style.css` (`.scroll-pane`, `.pane-title`, `.card`, `.data-table`, `.btn-small`, `.form-grid`, `.badge-*`, `.empty-state`).

   Don't add a new class for something an existing class already does.
4. Decide the tab's one primary job and its one primary action. If you can't name them, settle that with the owner first rather than in code.

## While you build

- Use the theme variables (`--bg`, `--panel*`, `--text`, `--muted`, `--border`, `--primary`, `--danger`). Never hard-code a colour in a rule or an inline style, and check both dark and light themes.
- Every data view handles loading, empty, error and busy states. Errors reach the user through `fail`/`toast` or an inline `.err-text`, never only through the console.
- Everything rendered from data goes through `esc()`. Markdown goes through `md()`.
- Every clickable thing is a real `<button>` or `<a>`, keyboard-reachable, with an `aria-label` when it shows only an icon.
- There is no build step and nothing from a CDN.
- Check the change at phone width (below 700px).

## When the guide doesn't fit

Don't drift silently. Either:

- make the design fit the guide, or
- change the guide in the same change (add the new pattern, or amend the rule) and say so in the handoff.

## Before you hand off

1. Go through the review checklist at the end of the guide, and report each item in the handoff (one line each is enough).
2. Run `uv run pytest tests/runtime/web -q`. `test_ui_shell.py` checks the shell markup. Extend it when you add a tab or a shell element.
3. For a visible change, open it on a local runtime in both themes, at desktop and phone width, and name the tab and the records the owner should open.
