# Handler UI Design Guide

This guide is the single source of truth for how Handler's web console looks and behaves. Read it before you build or restyle a tab. If a change needs to break a rule here, update this file in the same change rather than drifting in code. The `ui-ux` skill (`.agents/skills/ui-ux/`) holds the workflow for applying it.

**Live UI:** `src/handler/runtime/web/static/app/` (`index.html`, `app.js`, `style.css`). It is plain HTML, CSS and JS, with no build step and no CDN. `src/handler/channels/static/` is the legacy personal-instance UI. It is frozen: don't copy from it.

**Reference tabs:**

| Job | Copy |
|---|---|
| A list with row actions | Automations |
| A list plus an editor | Memory |
| Forms | Settings |
| The conversation | Chat |

When this guide is silent, do what the reference tab does.

Crontal (hephaestus) has its own guide. The two products don't share a look, and Crontal's rules (light-only, slate) don't apply here.

---

## 1. Principles

Handler is an operator's console for an agent: people come to talk to it, check what it did, and change how it behaves. It should feel like a quiet, warm workspace where the conversation is the main thing and everything else is a tool beside it.

1. **The conversation comes first.** Chat gets the most space, the calmest surface and the least chrome. Supporting tabs (Tasks, Usage, Logs) are for checking and adjusting, so they favour density and scanning.
2. **Show what the agent did, plainly.** Tool calls, steps, approvals and errors are visible and can be inspected (collapsed by default, one click to open). Never hide a failure, and never make a run look more finished than it is.
3. **One job and one primary action per tab.** The primary action is the filled button. Everything else is a small secondary button or an inline link.
4. **Neutral surfaces, meaningful colour.** The accent marks the current place (active nav item, active thread) and the main action. Status colour is paired with a text label.
5. **Familiar controls.** Buttons look like buttons. Lists are rows you click. Inputs look like inputs. Reuse the existing pattern before you invent one.
6. **Respond to every action.** A button gets disabled while its request runs. Success and failure both produce a toast or an inline message.
7. **Works on a phone.** The sidebar and thread list turn into drawers, and the layout never scrolls sideways.

---

## 2. Shell and layout

### 2.1 Shell

`#app` is a full-height flex row: `#sidebar` on the left and `#content` holding one active `.tab-pane`.

- **Sidebar** (224px; collapses to 64px; below 900px it becomes a drawer with `#sidebar-scrim`). The brand block is at the top. Nav items are grouped under `.nav-section-label` headings (Workspace / Operations / Manage). The user card and the theme / log-out actions are at the bottom.
- **Nav items** are `<button class="nav-item" data-tab="…">`, each with a `.nav-icon` (a text glyph, `aria-hidden`), a `.nav-label` and an optional `.nav-badge` count. Admin-only items carry `data-admin hidden`.
- **Tabs** are `<section id="tab-<name>" class="tab-pane …" aria-label="…">`. `switchTab()` shows one at a time and keeps the location hash in sync. A tab's data loads in `loaders[<name>]`.

To add a tab, add the nav button, the section and the loader, and extend `tests/runtime/web/test_ui_shell.py`.

### 2.2 Pane types

Pick one of these. Don't invent a fourth.

| Pane | Class | Used by | Structure |
|---|---|---|---|
| Page | `tab-pane scroll-pane` | Automations, Tasks, Approvals, Notifications, Usage, Files, Tools, Connections, Users | `.pane-title` (title text followed by its buttons), then cards, tables and forms. The content column is centred and at most 1180px wide. |
| List + detail | `tab-pane split-layout` (Settings: `config-layout` → `.settings-layout`) | Chat, Memory, Settings | `.split-left` list (220px; 286px for the chat rail) with a `.panel-header`, and a `.split-right`, `.chat-body` or `.settings-body` for the detail or editor. |
| Stream | `tab-pane logs-layout` | Logs | A `.panel-header` with filters, above a monospace `.log-output` that fills the pane. |

### 2.3 Page title

```html
<div class="pane-title">Automations
  <button class="btn-small" id="auto-refresh" type="button">Refresh</button>
  <button class="btn-small btn-primary" id="auto-new" type="button">+ New</button>
</div>
```

- The title is plain text: no eyebrow and no subtitle unless the tab is ambiguous without one.
- Buttons follow the title, with the primary one last. Use at most one primary button per title.

### 2.4 Panel header

`.panel-header` is the 48px strip at the top of a list or editor. It holds a muted label or a filename input on the left and a `.btn-row` of `.btn-small` buttons on the right. Controls inside it use the compact input size (12px).

### 2.5 Chat

- **Rail:** a `.thread-rail-head` (eyebrow + title + the `+` new-chat icon button), a `.thread-search`, and `.thread-item` rows. The active thread has `--nav-active-bg` and a 2px accent line on its left edge.
- **Header:** `.chat-header`, with the title and a status line on the left. A quiet `.header-action` link sits on the right.
- **Messages** sit in a centred column at most 780px wide:
  - user messages are a `--panel-3` bubble aligned right;
  - assistant messages have no bubble and run the full column width, rendered with `md()`;
  - tool calls are a collapsed `<details class="msg tool">`;
  - events and system notes are small centred pills;
  - a pending reply shows `.thinking-dots`.
- **Composer:** `.composer-wrap` holds the rounded `#input-area` card: the textarea, then a row with attach, model and effort selects on the left and send on the right.
- **Empty chat:** `.chat-empty` shows the brand mark, a heading, one line of copy and up to three `.starter` prompts.

---

## 3. Components

| Need | Use |
|---|---|
| Primary action | Default `<button>` (filled accent). In a title or toolbar: `.btn-small.btn-primary`. |
| Secondary action | `.btn-small` |
| Destructive action | `.btn-small.btn-danger`, placed last, always behind `confirmDialog()` |
| Icon-only action | `.icon-btn` (34px) with `aria-label` and `title` |
| Inline navigation | `a.link`, or `.header-action` in the chat header |
| Grouped content | `.card` (13px radius, `--card-bg`, 1px border, no shadow) |
| Key numbers | `.stat-cards` holding `.stat-card`s, each with `.stat-label`, `.stat-value` and `.stat-sub` |
| Rows of data | `.table-wrap` → `table.data-table`. Use `<b>` for the primary cell, a `.muted` second line for detail, `.mono` for ids and specs, and `.inline-actions` for row buttons. |
| Status | `badge(text, kind)` with kind `green` (done/ok), `blue` (info/running), `yellow` (waiting/pending), `red` (failed) or `gray` (neutral). For inline status text, use `statusClass(status)`. |
| Forms | `.form-grid` with `<label>`s: an uppercase 11px label, the control, and an optional `.help` line. On Settings, use `.sf-field` and `fieldset.sf-group`. |
| Simple bars | `.bar-row` / `.bar-track` / `.bar-fill`, built from CSS. No chart library. |
| Confirmation | `await confirmDialog(message, okLabel)`, which renders `.modal-bg` / `.modal`. Don't write another modal. |
| Feedback | `toast(msg)` for success; `fail(err)` or `toast(msg, true)` for errors; `.err-text` with `role="alert"` for errors next to a field. |
| A secret shown once | `.token-reveal` |

Build markup with template strings, and pass every value through `esc()`. Handle clicks with `data-action="name"` plus `actions[name] = async (el) => …`. The shared handler routes thrown errors to `fail`. Don't attach a listener to each row.

---

## 4. States

Every data view handles each of these:

| State | Pattern |
|---|---|
| Loading | Put `empty("Loading…")` in the container before the first fetch. When refreshing, keep the stale content until the new data arrives. |
| Empty | `empty("No automations yet")`. Use specific copy, and distinguish "nothing yet" from "no match" and "API not available" (`apiOpt` returns `null`). |
| Error | The loader throws, so `switchTab` → `fail` toasts it. For errors scoped to a form, also use an inline `.err-text` with `role="alert"`. Never stop at `console.error`. |
| Busy action | Set `disabled` on the button until the request settles (disabled buttons render at 35% opacity). A message being sent renders as `.msg.pending`. |
| Read-only | Explain why in a muted line (see `#chat-readonly`). Don't just hide the controls. |

---

## 5. Tokens

### 5.1 Colour

Dark is the default. Light comes from `body.light`, set by the toggle and stored in `pref`. The first visit follows `prefers-color-scheme`. **Use the variables only.** A new rule never hard-codes a colour, and every change is checked in both themes.

| Variable | Role |
|---|---|
| `--bg` | Canvas and chat background |
| `--sidebar-bg` | Sidebar |
| `--panel` | Rails, headers, list panes |
| `--panel-2` / `--card-bg` | Cards, editors, the composer |
| `--panel-3` | Inputs, hover, the user bubble, insets |
| `--panel-4` | Inline code, bar tracks, neutral badges |
| `--text` / `--muted` | Primary and secondary text |
| `--border` | All borders and dividers |
| `--primary` (+ `-hover`, `-subtle`) | Warm terracotta accent: the primary action, active marker, links, focus ring, selected row (`-subtle`) |
| `--danger` (+ `-hover`) | Destructive actions and errors |
| `--nav-active-bg` / `--nav-hover-bg` | Selected and hovered nav items and threads |

The surfaces are warm neutrals, not blue-grey. Don't add decorative colour (tinted cards, per-item colours, gradients). If a new semantic colour is needed, add a variable for both themes in the `2026 workspace refresh` block and document it here.

### 5.2 Typography

Inter, falling back to the system sans-serif; monospace for code, logs and ids (`.mono`). The base size is 14px.

| Use | Size |
|---|---|
| Empty-chat heading | 24–34px (`clamp`) |
| Pane title | 20px, weight 600, tight tracking |
| Rail title | 16px |
| Chat messages, body | 14px |
| Tables, buttons, inputs | 13px |
| Small buttons, panel headers, help text, list rows | 12px |
| Form labels and section titles | 11px uppercase, letter-spaced |
| Eyebrows, table headers, the composer note | 9–10px uppercase |

Reach for weight before size. Body copy is never smaller than 12px.

### 5.3 Spacing, radius, elevation

- **Spacing:** multiples of 4px in general (6px button gaps and 10–14px padding exist in the legacy layer: match the neighbouring rule). Page padding is set by `.scroll-pane`, so don't add more.
- **Radius:**

  | Element | Radius |
  |---|---|
  | Composer and user bubble | 18px |
  | Cards | 13px |
  | Starters | 12px |
  | Icon buttons and nav items | 9–10px |
  | Small buttons and inputs | 6px |
  | Badges | 4px |
  | File chips and event pills | Pill |

- **Elevation:** cards have no shadow at rest. Shadows are reserved for floating things: the composer, modals, drawers and toasts (`--shadow-md`).

### 5.4 Icons

Nav and icon buttons use text glyphs (Unicode), sized by `font-size`. Mark the glyph `aria-hidden` and put the name in a label or `aria-label`. Don't add an icon library or image icons. The logo SVG is the only image in the UI.

### 5.5 Motion

Transitions are short (0.12–0.2s) and limited to colour, background, border, shadow and drawer slide. Buttons press with `scale(.97)`. The only looping animation is `.thinking-dots`. `prefers-reduced-motion` turns motion off. Keep that rule last in the file.

---

## 6. Build rules

- **No build step, no dependencies:** plain HTML, CSS and JS served from `static/app/`. No CDN, no framework, no icon font.
- **Accessibility:**
  - Use a real `<button>` or `<a>` for everything clickable. A `<div onclick>` is never acceptable.
  - Give every input a `<label>` or an `aria-label`, and put `aria-label` on icon-only buttons.
  - Use `role="alert"` on inline errors and `aria-live="polite"` on regions that update.
  - Keep the `:focus-visible` outline (2px `--primary`).
  - Don't rely on colour alone for status.
- **Safety:** `esc()` everything rendered from data. Render assistant markdown with `md()`, never with raw `innerHTML` from the server.
- **Responsive:** below 900px the sidebar becomes a drawer. Below 700px the chat rail becomes a drawer, the starters stack, and the composer drops its hints. Wide tables scroll inside `.table-wrap`. The page never scrolls sideways.
- **CSS placement:** `style.css` has three layers: the legacy port, "Phase 4 additions", and "2026 workspace refresh", which overrides the earlier two. Change the existing rule for an element instead of appending another override. Put new components after the refresh block and before the media queries.

---

## 7. Review checklist

Before merging a UI change:

1. Does the tab use one of the three pane types, with its title and buttons in the standard place?
2. Is there exactly one primary action, and is it obvious?
3. Is anything said or offered twice?
4. Does every colour come from a variable, and does it look right in both dark and light?
5. Are loading, empty, error and busy states all handled? Does every failure reach the user?
6. Is every clickable thing a real button or link with hover and focus states and an accessible name?
7. Is everything rendered from data escaped?
8. Does it work at phone width?
9. Do `uv run pytest tests/runtime/web -q` pass, with the shell test extended for new tabs?

## 8. Known drift

Bring these onto the guide when you touch them:

- **Hard-coded colours:**
  - the status text colours (`.status-*`: `#22a559`, `#d97706`);
  - the log level colours;
  - `.nav-section-label` (`#666760`) and `.nav-icon` (`#85867e`);
  - the toast colours;
  - the `.user-avatar` gradient, which is also decorative.

  The fix is theme variables, such as `--ok` and `--warn`.
- **Badge colours** are hex pairs per theme (`.badge-*` and `body.light .badge-*`). They are acceptable until there are status variables.
- **Loading states:** most tabs render nothing until their fetch returns. Add `empty("Loading…")` when you touch a loader.
- **`login.html` and `timeline.html`** use their own inline styles (system font, blue accent) and don't share `style.css`.
- **Overridden legacy rules:** `style.css` still carries legacy rules (the blue `--primary` palette, the 160px sidebar) that the refresh block overrides. Remove dead rules when you edit that area.
