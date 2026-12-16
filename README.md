# Jira Workbench

Jira Workbench syncs a Jira project into a local JSON directory and serves a small local web UI for browsing and searching the synced work items.

Jira Workbench talks to Jira exclusively through the REST API (via `atlassian-python-api`) — no external CLI dependency.

## Features

- Incremental project sync using the Jira Cloud REST API
- Local component-oriented storage under `jira/components/<component>/<key>/`
- Per-work-item `issue.json`, `comments.json`, `attachments.json`, and `sync.json`
- Local shadow edits for fields and comments before pushing to Jira
- Generated `manifest.json` for fast browsing and search
- Local web UI via `jira-wb serve`, including a lightweight work-order Roadmap
- Jira project metadata admin commands through `atlassian-python-api`

## Requirements

- Python 3.11 or newer
- Jira API token credentials (a Jira Cloud API token plus your account email and site URL)

## Installation

```bash
python -m pip install --user -e .
```

Confirm the command is available:

```bash
jira-wb --help
```

## Usage

Create `~/.config/jira-wb/config.toml`:

```toml
project = "SAT"
jira_url = "https://example.atlassian.net"
jira_email = "you@example.com"
jira_api_token = "..."

# Optional. Where synced issues, caches, and shadows live -- like a mail
# client's local profile, one shared store regardless of which directory you
# happen to run jira-wb from. Defaults to $XDG_DATA_HOME/jira-wb (usually
# ~/.local/share/jira-wb) if unset; only set this to override that default.
jira_dir = "jira"

# Optional. Defaults to Jira's native components field.
component_field = "customfield_10071"

# Optional. Only sync Done issues that have been in that status for this
# many months or less -- see "Limiting sync history" below. Unset means
# unbounded (sync every issue regardless of age), same as today.
sync_history_months = 24

[view]
# project, status, component, fix_version, and assignee each accept either a
# bare string (one value, shown here) or an array of strings (multiple
# values, matched as "any of") -- e.g. status = ["To Do", "In Progress"].
project = "SAT"
status = "To Do"
component = "helm-chart"
fix_version = "2026.07"
assignee = "you@example.com"
board = "SAT board"
board_scope = "active"
filter = "prometheus"
swimlane = "component"
active = true
preview_lines = 10
# Optional. When a Kanban board's "active" scope is selected, hide Done/Close
# items whose status last changed more than this many days ago. Unset means
# never hide them. This is a local, explicit setting -- not a replica of
# Jira's own (unqueryable) "days to show completed issues" board setting.
hide_done_after_days = 7
# Optional, default false. Use Nerd Font v3 glyphs for the index's type-icon
# column instead of plain Unicode shapes (◆●■▲). Only turn this on if your
# terminal font is actually a Nerd Font -- there's no way for this tool to
# detect that, so the wrong setting here just shows broken/tofu glyphs
# instead of the plain shapes. No effect on anything else in the app.
nerd_font = true
# Optional. The custom field Jira Cloud mirrors its "Development" panel data
# (branches/PRs) into -- already part of a normal sync (fields="*all"), so
# the index's Dev column reads it with no extra API calls. "customfield_10000"
# is the common default, but custom field ids can differ per Jira instance.
dev_status_field = "customfield_10000"

[versions]
# Applies to the Meta fix-versions browser's `/` filter only (see below) --
# not the fixVersion picker used when editing/creating an issue, which is
# always scoped to that issue's own project (see [versions.by_component]).
filter = "helm-chart-sa 3\\.[45]"

# Optional. A regex fix-version filter per component, scoped per project --
# applied only to the fixVersion *picker* (Detail's Fix Version row, New
# Issue's Version row), narrowing an already project-scoped list further.
# Keyed by whatever the issue's own component value is (case-insensitive).
# A component with no entry here just sees every version in its project,
# unfiltered. Scoped per project (not one flat table) since the same
# component name can mean, and be versioned, completely differently across
# two different configured projects.
[versions.by_component.SAT]
helm-chart = "helm-chart-sa"
terraform = "infra-\\d+"

[versions.by_component.PLAT]
helm-chart = "plat-helm"

[issue]
# Default --type for `jira-wb issue create` (both CLI and the New issue TUI
# screen's own default logic is separate -- see Creating issues below).
# No built-in fallback name; set this to whatever your project actually uses.
default_type = "Story"

[serve]
host = "127.0.0.1"
port = 8765
```

`jira-wb sync` syncs all configured Jira projects and Freshdesk sources.
Each Jira project sync also refreshes that project's metadata caches —
versions, assignees (project Access members), components, and boards —
so `jira-wb meta refresh` is only needed to refresh metadata without
syncing issues. A metadata refresh failure is reported but never aborts
the issue sync.
Use `jira-wb sync --source jira` or `jira-wb sync --source freshdesk` to sync
only one source kind. `--force` applies to both; `--project` and other
Jira options only affect Jira sync. A Freshdesk-only configuration needs no
Jira project or credentials.

To include Freshdesk, add a source to `config.toml`:

```toml
[[sources]]
kind = "freshdesk"
domain = "acme" # The subdomain in acme.freshdesk.com.
api_key = "..."
```

Freshdesk sync is read-only and stores tickets under `jira_dir/freshdesk/`.
Each sync removes local copies of tickets Freshdesk lists as deleted or spam;
a full sync (the first one, or `--force`) also removes local tickets missing
from the complete active-ticket listing. Changing the source's `domain` or
`slug` makes the next sync a full one that replaces the previous account's
cached tickets; changing only the `api_key` does not (the key is never written
to the cache).
Tickets appear as `FD-<id>`, so a configuration with a Freshdesk source cannot
also sync a Jira project keyed `FD`. The source slug `jira` is reserved.
Only one Freshdesk source is supported for now: a second `[[sources]]` entry
is rejected as a configuration error, because every Freshdesk source would
share the `freshdesk/` cache and the `FD-<id>` key space.

### Multiple projects

`project = "SAT"` above is shorthand for a single, default, read-write project.
To sync several projects from the same Jira Cloud site into one shared
`jira_dir`, replace it with a `[[projects]]` array instead:

```toml
[[projects]]
key = "SAT"
default = true

[[projects]]
key = "OTHERPROJ"
read_only = true
```

- Exactly one entry may set `default = true` -- this is the project the TUI
  opens against and the one `jira-wb issue create` targets when `--project`
  isn't passed.
- `read_only = true` blocks field/status edits and new-issue creation for that
  project everywhere (CLI, TUI, and web UI). It is also enforced at push time:
  field/status changes staged before the project became read-only are refused
  by `shadow push` (and the TUI/web push actions) and stay staged. **Comments
  still always work**, even on a read-only project: comment additions, edits,
  and deletions are pushed, and a shadow mixing both pushes its comment
  changes and keeps only the refused field/status changes staged.
- Setting `read_only = true` takes effect on the next command, without a
  sync. Removing it (making a project writable again) takes effect after the
  next `jira-wb sync`.
- All projects share the same `jira_url`/`jira_email`/`jira_api_token` --
  multi-project support assumes one Jira Cloud site with shared credentials,
  not several separate instances.
- `jira-wb sync` with no `--project` syncs every configured project in turn;
  `jira-wb sync --project X` still syncs just that one project, same as
  before.

### Limiting sync history

A project with several thousand issues will have plenty that were closed a
long time ago and aren't worth continuing to sync. `sync_history_months`
(top-level, applies to every project) and a per-project `history_months`
override bound how far back **Done** issues are pulled in:

```toml
sync_history_months = 24  # default: 2 years of closed-issue history

[[projects]]
key = "SAT"
default = true
# no override -- uses the 24-month default above

[[projects]]
key = "HUGEPROJ"
history_months = 6  # this one project only keeps the last 6 months of Done issues
```

Currently-open issues are **never** excluded by this, regardless of how old
they are -- only issues Jira already considers Done, and only once they've
sat in that status longer than the cutoff. `--history-months N` on the CLI
overrides both settings for that one sync run, across every project being
synced.

This only changes what a *future* sync fetches -- an issue that's already
been synced and later ages out of the window is left alone on disk, not
deleted. If a project's local storage grows too large over time, pruning
old synced issues is a separate concern this doesn't address yet.

An issue Jira no longer returns at all -- not even through a direct
`key in (...)` lookup that ignores the history cutoff -- is either deleted or
no longer visible to your account (issue security or project permissions);
Jira hides both the same way. Sync therefore never deletes its local copy:
it moves the issue's folder to `jira_dir/trash/<KEY>-<UTC timestamp>/` and
drops it from the index. Move a folder back under `components/` and sync
again to restore it, or delete `trash/` entries once you no longer need them.
Issues with unpushed local edits (`shadow.json`) are kept in place and
reported instead.

One consequence of excluding old Done issues: a parent (Epic, Story, or
anything else `fields.parent` can point at) might be old and Done enough to
fall outside the cutoff while a child of it is still open, or was itself
touched more recently. Every sync backfills these regardless of the cutoff
-- as long as the parent lives in a project you're already syncing, its
child never ends up pointing at a parent your local copy doesn't have.

Sync the configured project:

```bash
jira-wb sync
```

Or pass the sync values explicitly:

```bash
jira-wb sync --project SAT --component-field customfield_10071 --jira-dir jira \
  --jira-url https://example.atlassian.net --jira-email you@example.com --jira-api-token "..."
```

A normal sync skips an issue whose own `updated` timestamp hasn't changed. That
misses drift caused by something *else* changing -- e.g. a fix version renamed in
Jira doesn't bump the timestamp of every issue that references it, so their locally
cached fix version name can go stale even though nothing about the issue itself
changed. Pass `--force` to re-fetch every issue regardless of its timestamp:

```bash
jira-wb sync --force
```

To refresh just the one issue you're looking at, without waiting on a full
project sync, press `R` on its Detail screen in the interactive view -- an
immediate, single-issue equivalent of `sync --force`. Any local shadow edit
on that issue is preserved.

Serve the local browser:

```bash
jira-wb serve
```

Or pass the server values explicitly:

```bash
jira-wb serve --jira-dir jira --host 127.0.0.1 --port 8765
```

Status changes are staged locally. Choosing a Done-category status asks for a
resolution before saving. While saving, the editor shows a progress message.
If a sync keeps the cache busy for more than five seconds, a retry page keeps
your selected status and resolution without saving them. Retry explicitly after
the sync finishes; nothing is pushed to Jira by this action.

Press Ctrl-C to stop the web server. It announces shutdown, stops background
refresh when enabled, and exits without a traceback for the interrupt. Server
errors still propagate after cleanup.

The web assignee editors use refreshed project members, excluding `exclude_assignees`.
Former members remain visible on existing assignments and in filters, but are not offered
for new assignments. The Assignee filter offers `(assigned)` to match anyone with an
assignee, in both the web and terminal interfaces. Without a refreshed roster, editors fall back to locally observed users.

Then open:

```text
http://127.0.0.1:8765
```

A work item's Children section uses the same inline editors as the Items list.
The `+` creates a child with the parent and its component, fix version, priority,
and assignee prefilled. Under a standard issue (Story, Task, or Bug), this
form offers only Jira subtask types and automatically selects the type when
there is just one. Epic children retain the issue-type choice. Subtasks have no
child-creation section. Subtasks in the Items list stay directly under their
visible parent, including across swimlanes.

With a Jira board selected, each row shows its Active/Backlog Scope control,
including when Scope is filtered to Active or Backlog. Changing it moves the
issue in Jira immediately and preserves the current filters; an issue moved
out of the selected scope disappears from that filtered list. The pill shows
“Moving…” while the request is pending and updates after server confirmation.
Unfiltered swimlane views update in place; filtered or sectioned views refresh
automatically while preserving the list scroll position. A failed or unconfirmed move keeps the last confirmed label and
shows an inline error.

### Roadmap

The **Roadmap** page (`/roadmap`) is a read-only, lightweight answer to "what
do I work on next?" for one cached Jira board. It is not Jira's timeline
roadmap. It shows:

- The board's open issues in Jira rank order, Active section before Backlog.
  This supplies the starting order, adjusted by the following constraints.
- Earlier numeric fix versions precede later ones within the same text prefix:
  `kube 1.5.0` before `kube 1.6.0`, independently of `envctl-gsk 1.0` before
  `envctl-gsk 1.1`. Numbers compare numerically (`1.9` before `1.10`), and
  trailing zeroes are equivalent (`1.0` equals `1.0.0`). Prefixes are matched
  case-insensitively, separated from the dotted number by whitespace.
  Jira rank breaks ties between eligible tasks, including independent prefixes
  and tasks with no recognized numeric version. Multi-version tasks use their
  earliest version per prefix. Completed tasks and epic context impose no
  release prerequisite. These rules order the displayed work, without changing
  Jira rank or restricting status transitions.
- Each issue placed after any open issue on the board that blocks it, from
  Jira "Blocks" links. Blockers that aren't on the board are listed on the row
  but don't move it. Conflicting blocker or version constraints form a cycle;
  its members keep their rank order and are flagged.
- One numbered list of non-epic tasks, read from top to bottom in work order.
  Epic and parent context appears above each task, so tasks from different
  epics can interleave without moving a task ahead of its blocker. Parents
  outside the board appear dimmed. Epics provide context rather than numbered work.

Select one or more **Versions** to plan work for those fix versions; tasks
assigned to any selected version are included once, even when they have several
fix versions. **All versions** clears the selection, and **No version** shows
unassigned work. Parent context and open blockers outside the selected versions
remain visible, while numbered tasks stay within the version selection. Version
choices include only unreleased, unarchived versions from the selected board's
cached project metadata. Released, archived, and unknown versions are excluded,
even if they appear on cached issues or in an old page URL. Changing Board or Show done preserves
your version selection.

Pick the board from the page (it defaults to `[view].board`). Boards with the
same name show their Jira IDs so each remains selectable. Missing rank data or
unsupported board filters are indicated on the page. Tick **Show
done** to include finished issues. The rank comes from the cached board data,
so run `jira-wb meta refresh --boards` to pick up re-ranking done in Jira.
Blocker links are read at sync time. A cache synced before this feature
existed shows no blockers until the next `jira-wb sync` or `jira-wb db reindex`.

To keep the cache fresh while the server runs, add `--watch` (or set
`watch = true` under `[serve]`):

```bash
jira-wb serve --watch
```

It refreshes in two tiers, keeping load on Jira minimal:

- **Quick check, every 5 minutes**: a single "updated in the last N minutes"
  query across all configured projects. When nothing changed, that one
  request is the whole cost. Changed issues are fetched like a normal sync
  (local shadow edits are preserved) and only their entries are re-indexed.
- **Full refresh, every hour**: the same work as `jira-wb sync` — this also
  picks up deleted issues, metadata (versions, assignees, components), and
  board changes that don't touch an issue's `updated` time.

Web edits wait for an active sync before reading or changing cached issues, so a
refresh cannot overwrite an edit submitted at the same time. The shared sync lock
supports POSIX and Windows. Invalid refresh intervals are rejected.

Watch scheduling state is saved atomically. Missing or malformed state, or a change
to the Jira account, project list, component fields, or history scope, triggers a full
refresh. Rate-limit retries wait at least Jira's `Retry-After` delay.

The background refresh pauses after 15 minutes without UI activity and
resumes on the next page load (the status indicator's own polling doesn't
count). It backs off on errors (honoring Jira's `Retry-After` on rate
limits), and never overlaps a manual `jira-wb sync` — whichever starts
second waits or skips. The sidebar shows when it last synced, with a
reload link once items have changed; pages never reload on their own.
Freshdesk sources are not refreshed in the background.

```toml
[serve]
watch = true
refresh_interval = 300        # seconds between quick checks
full_refresh_interval = 3600  # seconds between full refreshes
idle_pause = 900              # pause after this long without UI activity
```

Refresh and inspect cached Jira project metadata:

```bash
jira-wb meta
jira-wb meta doctor
jira-wb meta refresh
jira-wb meta refresh --components
jira-wb meta versions
jira-wb meta versions --cached
jira-wb meta components
jira-wb meta components --cached
jira-wb meta version-add "helm-chart-sa 3.5.0"
jira-wb meta version-rename "helm-chart-sa 3.5.0" "helm-chart-sa 3.5.1"
jira-wb meta version-release "helm-chart-sa 3.5.1" --release-date 2026-07-21
jira-wb meta version-archive "helm-chart-sa 3.5.1"
jira-wb meta version-delete "helm-chart-sa 3.5.1"
jira-wb meta version-delete "old-version" --move-fix-to "new-version"
jira-wb meta native-component-add "helm-chart"
jira-wb meta refresh --boards
jira-wb meta boards
jira-wb meta boards --cached
```

Project fix versions are cached under `jira/meta/versions.json`. Project components are cached under `jira/meta/components.json`. Kanban boards are cached under `jira/meta/boards.json` (see [Boards (Kanban)](#boards-kanban) below). `jira-wb sync` refreshes the version cache. `jira-wb meta` commands use the Jira API credentials; use `--cached` for offline inspection.

`jira-wb meta version-add` and `jira-wb meta component-add` write directly to Jira through the Python API and then refresh the corresponding local cache. These project metadata operations do not use the issue shadow workflow.

Without a subcommand, `jira-wb meta` opens an interactive metadata browser (built with [Textual](https://textual.textualize.io/), with full mouse support): Enter opens the fix-versions browser, shows component metadata, lists Kanban boards, or opens the labels browser; `n` adds a version or component. This same screen is also reachable with `M` from inside `jira-wb view`, so you don't need to leave your browsing session to check metadata.

The labels browser lists every label used across your locally synced issues (shadow-merged, so a pending local edit shows immediately) with its issue count. Jira has no API for labels as an independent entity, unlike fix versions/components -- a label is just free text on each issue's `labels` field. So `e` (rename) and `d` (delete) here find every locally synced issue with the selected label, edit each one's shadow, and push them -- the same thing Jira's own bulk-edit issue navigator does under the hood, just without a dedicated API for it. Both ask for confirmation (with the affected issue count) before touching anything, and require Jira API credentials to push. `n` (new) doesn't create anything -- Jira has no standalone label registry to add to, so it just explains that and points you at applying a label directly to an issue instead (Detail or the New issue screen's Labels field).

The `[versions].filter` setting applies to the fix-versions browser's `/` filter. It uses Python regular expression syntax, case-insensitive. It is not a full PCRE engine.

The fixVersion **picker** (Detail's Fix Version row, New Issue's Version row) is a separate thing from the browser above and always scoped to the issue's own project -- Jira refuses to assign a fixVersion from a different project on push, so the picker never offers one. `[versions.by_component]` (see the config example above) additionally narrows that already project-scoped list by a regex keyed on the issue's own component, for projects where fix versions are themselves organized per component.

By default the picker only offers versions that are both unreleased and unarchived -- assigning new work to an already-shipped version is unusual enough to want a deliberate second step rather than a default option. Archived versions are never offered at all, matching Jira's own UI (archiving a version removes it from every Fix Version/Affects Version picker for good). A "show released" checkbox inside the picker reveals released-but-unarchived versions too, without leaving it -- toggle it with a click, Tab to it and press Space/Enter, or press `Ctrl+R` as a shortcut from the filter box.

## Boards (Kanban)

A Jira board is not a field on an issue — it's a saved filter (JQL), plus a separate active/backlog split tracked by Jira itself. Jira Workbench reproduces both locally:

- **Board membership**: each board's filter is fetched once (`jira-wb meta refresh --boards`) and compiled into a small local predicate, then evaluated against your *locally synced and shadow-edited* copy of each issue — so editing a component or label locally updates board membership immediately, without waiting for a push or another refresh, the same way every other local filter already works.
- **Active vs. backlog**: fetched from Jira's real backlog data (`GET /rest/agile/1.0/board/{id}/backlog`) at refresh time and cached alongside membership, for every board type. This part genuinely can't be shadow-live — it's a classification Jira computes server-side, not a field — so it reflects the state as of your last `meta refresh --boards`, the same kind of staleness this tool already accepts for versions and components between refreshes.

Only a narrow, deliberately-scoped subset of JQL is supported: `field = value` / `field != value` / `field IN (...)` / `field NOT IN (...)` clauses (a configured component field, `labels`, or `project`), combined with `AND`/`OR` and parentheses, with a trailing `ORDER BY` ignored. A board whose filter uses anything else (functions like `currentUser()`, date comparisons, other fields) is marked **unsupported** in `jira-wb meta boards` output rather than silently evaluated incorrectly.

A board's saved filter is evaluated exactly as written: the project the board was fetched from adds no implicit constraint, because a company-managed board's filter can span several projects (a filter such as `labels = vip` matches every synced project's issues with that label). Jira boards only ever match Jira issues, never Freshdesk tickets; local boards can match either.

**For Scrum boards, "active" means "in some sprint" (open, future, or closed), not specifically the currently-active sprint** — Jira's backlog endpoint only distinguishes "not yet pulled into any sprint" (backlog) from everything else, and Jira Workbench keeps that same binary split rather than introducing a third "which sprint" state.

> **TODO**: refine Scrum board_scope to distinguish sprint states (e.g. only the currently-active sprint counts as "active", with issues in a closed sprint treated as their own bucket) instead of the current binary active/backlog split inherited from Kanban boards. Deliberately left as-is for now — binary is fine for filtering purposes, and a three-state model needs its own design (what does "active" mean for a board with zero active sprints, or several boards sharing overlapping sprints?).

In the interactive `view`, use `f` (Filters) to filter by board and by active/backlog scope, or `S` (swimlane) to group by board — an item genuinely can belong to more than one board at once (board membership isn't exclusive), so its swimlane shows every matching board joined together rather than duplicating the row.

"Moving an item between boards" and editing a board's filter from Jira Workbench are not supported yet — board membership follows directly from the same component/label fields you already edit via the normal shadow workflow, and the ambiguity of which field to change for an OR-based filter needs its own design before that's added.

### Local boards (bespoke filters) and the active toggle

`jira-wb meta` → Boards (`M` then Enter on Boards) lists every Jira board across every synced project, plus any **local** boards you've defined yourself — one unified list, one `Type` column showing `jira`, `jira unsupported`, or `local`:

```
Name            Active  Type             Status                          Backlog
SAT board       yes     jira             ok                              12 issues
PLAT board      no      jira unsupported unsupported: unsupported...     n/a
My PLAT Filter  yes     local            -                               -
```

A **local** board is a named, saved combination of the same filters Filters (`f`) already has — project/status/component/fix version/assignee plus a text pattern, each multi-select — matched the same way any other local filter is (no JQL involved), so it works regardless of what the JQL compiler above can or can't parse. From the Boards screen, `n` (new) or `e` (edit) opens a single pane with the board's Name as its own row alongside every filter row — edit any of them with Enter, same as Filters — then `ctrl+s` saves (a name is required) or `q`/Esc cancels without saving anything. `d` deletes a local board. Jira boards are list-only here — `e`/`d` on one just tells you to change the underlying Jira board or the issue's own fields instead.

Every board — Jira or local — has an **Active** toggle (`a`), which is purely local and independent of whether Jira's own filter is supported: it only controls whether that board is offered as an option in the Filters screen's board picker (this Meta list always shows everything, active or not, so you can find and re-enable something later). Toggling active never affects matching for a board you've already selected, e.g. via a saved `[view].board` default.

A local board can also define its own **Active filter** row — a Jira board's active/backlog split always comes from Jira's own live-fetched backlog data (see above), but a local board has no such data, so by default `board_scope` is a no-op for it. Setting an Active filter (Enter on that row opens the same kind of filter-row sub-editor, minus the Name row) changes that: whatever matches it counts as "active"; everything else already on the board counts as "backlog" — mirroring Jira's own strict two-way split, just defined locally instead of fetched. Clearing it (`d` on that row) goes back to the no-op default.

## Creating issues

`issue create` stages a new issue as a local **draft** by default. Nothing is sent to Jira until you review it and run `shadow push` (see [Draft issues](#draft-issues)). Pass `--push` to create the issue in Jira immediately and sync it locally:

```bash
jira-wb issue create --summary "Fix helm chart values" --type Story --component helm-chart   # draft
jira-wb issue create --summary "Fix helm chart values" --type Bug --priority High \
  --parent SAT-100 --description "Steps to reproduce..." --push                              # live now
jira-wb issue create --summary "Dry run only" --type Story --dry-run
```

`--type` is required -- pass it explicitly, or set `[issue].default_type` in `config.toml` to skip typing it every time (`--type` still overrides the configured default for one run). There's no built-in fallback name, since which issue types actually exist is entirely up to your project. Which of `--component`, `--parent`, and `--priority` are accepted depends on the issue type's create screen in Jira -- passing one that type doesn't support fails with an error rather than being silently dropped. `--dry-run` prints the fields that would be sent instead of creating the issue. A draft is not checked against the type's create screen until it is pushed (or validated with `shadow push --dry-run`); `--push` and `--dry-run` check it right away.

A richer version of the same flow is available from the interactive `view`: press `c` from the index to open a New issue screen -- one screen, laid out like the work-item Detail view (a Field/Value table), covering the same fields Detail shows for an existing issue except Comments and the `O`-toggled Other fields: Summary, Description, Type, Status, Priority, Version, Assignee, Reporter, Parent, Component, Labels. Each editable in place with Enter (a picker or text prompt, same widgets used everywhere else in the app), except Status. Press `p` to create (asks to confirm first); `q`/Esc cancels.

- **Summary, Description, and Type** have no default and are required -- creating fails with a warning until all three are filled in.
- **Status** always reads "To Do" and can't be edited: Jira has no create-time status field at all (a new issue always starts at its workflow's initial status; reaching any other one is only possible as a separate transition after creation), so this form doesn't send it anywhere -- it's shown for information only.
- **Priority, Version (fix version), Assignee, Labels, and Component** default to the epic under the cursor's own values -- on an Epic row that's the epic itself; on any of its children, the same epic (creating a sibling) -- in any swimlane mode, not just grouped by epic. With no epic in context (including the "(none)" epic lane), these start blank.
- **Parent** defaults to that same epic's key.
- **Reporter** is independent of the epic and always defaults to whichever account your configured API credentials belong to.
- Component, Version, Priority, Labels, Assignee, Reporter, and Parent only appear once you pick a Type -- Jira lets different issue types have different create screens, so which of these apply depends on the selected Type's actual create screen in Jira, and updates live if you change Type again.
- **Labels** opens a checklist (toggle with Space) of every label already used across your locally synced issues, instead of free text -- since you sync the whole project, that's the full set as of your last sync, so there's no risk of a typo silently minting a new label. A separate input below the list is the only way to add a genuinely new one, so that's always a deliberate, visible action.

Every default is just a starting point -- change any field before creating. The new issue is synced locally and selected in the list as soon as it's created.

View synced work items in the terminal:

```bash
jira-wb view
jira-wb view --components
jira-wb view --component helm-chart
jira-wb view --filter prometheus
jira-wb view --all
jira-wb view SAT-1
jira-wb view SAT-1 --original
jira-wb view SAT-1 --diff
```

Without a work item key, `jira-wb view` opens an interactive browser built with [Textual](https://textual.textualize.io/) — mail-style index navigation with full mouse support (click a row to open it, scroll wheel on any list or table). Active-only filtering is enabled by default; pass `--all` to include closed, done, and resolved items. Configure `[view].component` and `[view].filter` to choose the default interactive subset; pass `--component` or `--filter` to override them for one run. `[view]` also accepts `project`, `status`, `fix_version`, `assignee`, `board`, `board_scope`, `swimlane`, and `active` (boolean) to set every other filter dimension's default. `project`, `status`, `component`, `fix_version`, and `assignee` each accept a bare string or an array of strings (see the config example above) — an array matches "any of" those values, the same as picking several in the Filters screen itself. `[view].nerd_font` (boolean, default `false`) switches the index's type-icon column from plain Unicode shapes to Nerd Font v3 glyphs -- purely cosmetic, opt-in only, since there's no reliable way for this tool to detect whether your terminal font actually has those glyphs. Press `s` from the index to save your current filters (all of the above, but not modified-only, which is a transient toggle) as the new `[view]` defaults, written back to `config.toml` in place -- comments and unrelated settings are preserved. `[view].preview_lines` (default 10) controls how many lines of Description and Comments are each previewed in the detail table before opening the full viewer. Click a column header to sort by it (click again to reverse; an arrow marks the active sort). Use `h` for full help, `j`/`k` or arrow keys to move, Enter or click to open an item, `/` to search rows vi-style such as `SAT-612`, `n`/`N` to repeat search, `g` to go to a matching row, `v` to type and view a work item key, `a` to toggle active-only filtering, `m` to toggle modified-only filtering, `f` to open the consolidated Filters screen (project, status, component, fix version, assignee, board, board scope, and free-text — each a row you can edit, clear, or clear all at once; every field except board/board scope is multi-select, via a checkbox picker: type to narrow, Enter picks the top match and clears the filter box so you can keep picking, Esc/Done closes), `c` to create a new Jira issue (see [Creating issues](#creating-issues) above), `s` to save the current filters as the default, `S` to cycle swimlane grouping (including by board), `z` to collapse or expand the lane under the cursor (shows a hidden-item count while collapsed), `Z` to collapse or expand every visible lane at once, `P` to push all local shadow changes (opens a review list first — Enter on an item shows a full side-by-side diff, `p` pushes, `q`/Esc cancels), `M` to open Jira metadata (fix versions, components) without leaving the session, `s`/`o`/`d` for the local shadow view / original synced issue / shadow diff on a work item, `r` to revert the current item shadow, `p` to push the current item shadow to Jira, and `q` to go back or quit.

Work item detail shows local hierarchy when available. Child items show their parent epic above the title; epics show locally synced children below the epic line.

When Jira API access is configured, the detail view also shows a **Development** panel listing any branches/PRs already linked to the issue (via whatever git-hosting integration your Jira site has — GitHub, Bitbucket, etc.), fetched once when you open the item. This reads Jira's own Development panel data — read-only in this tool, and no GitHub/GitLab token or config is needed for it. Since that data comes from an internal Jira API rather than an officially documented one, the panel simply stays empty if it's ever unavailable rather than erroring. (Creating branches/PRs from jira-workbench is not implemented yet.)

That same live check (`issue_editmeta`, fetched once per item opened) also drives two more editable fields beyond the fixed set: **Due date**, and *any* labels-type custom field your Jira site has (the same underlying field type as native Labels — for example a "Customers" field), discovered generically rather than hardcoded to one specific field. Neither shows up until that fetch succeeds, and both stay hidden (not erroring) if it fails or no API is configured — native Labels editing is unaffected either way, since it's always available regardless of that fetch. Due date takes `YYYY-MM-DD`; typing `(none)` clears it, leaving the prompt blank cancels (same convention as everywhere else a "no value" option exists). A labels-type custom field opens the same checklist picker as Labels.

Custom `[view].dev_status_field` settings are honored when reading indexed issues;
older indexes remain usable. Renaming a fix version also updates local board
membership and active-scope filters without requiring an issue resync.

The index list also has a **Dev** column with an at-a-glance Git/PR indicator for every synced issue — blank if there's no branch/PR, "Branch" if there's a branch but no PR yet, or the PR's state (Open/Draft/Merged/Declined) if there is one. Unlike the Development panel above, this needs no live API call at all: Jira Cloud already mirrors a summary of that data into a regular custom field (`[view].dev_status_field`, default `customfield_10000`) that a normal sync fetches for every issue. Click a Dev cell to resolve and open the actual branch/PR — that click is the one point this does make a live call (to fetch the real URL), and only for that one issue; if there's more than one branch/PR linked, a picker lets you choose which to open.

If an issue has Jira issue links (blocks/is blocked by/relates to/etc.), Detail shows one row per link phrase, each a pill per linked issue key. This is read-only for now — selecting the row just notes that it isn't editable yet.

The generated layout is:

```text
jira/
├── project.json
├── meta/
│   ├── versions.json
│   └── boards.json
├── manifest.json
└── components/
    └── <component>/
        └── <issue-key>/
            ├── issue.json
            ├── comments.json
            ├── attachments.json
            ├── sync.json
            └── shadow.json
```

## Scoped API tokens (recommended over classic tokens)

`jira_api_token` above accepts either a classic Atlassian API token (long-lived, full account access) or a newer **scoped API token** (fine-grained permissions, 1–365 day expiration). Scoped tokens are a drop-in replacement — same `jira_email` + `jira_api_token` Basic Auth, no code or config shape changes — with two differences:

1. Create one at https://id.atlassian.com/manage-profile/security/api-tokens → "Create API token with scopes", picking a Jira scope set such as `read:jira-work write:jira-work read:jira-user manage:jira-project`, and an expiration (max 365 days — you'll need to regenerate and update your config when it expires).
2. Point `jira_url` at the cloud-routed endpoint instead of your tenant domain: `https://api.atlassian.com/ex/jira/<cloud_id>`. Find your cloud ID with:

   ```bash
   curl -s https://your-site.atlassian.net/_edge/tenant_info
   ```

There's no OAuth app registration, no client secret, and no browser flow involved — it's the same static-credential model as classic tokens, just scoped and time-boxed.

## Local shadow workflow

Assignee and reporter names resolve within the target project, using its refreshed
member cache before synced issues. Explicit account IDs remain supported.

Shadow changes are local-only until pushed. They are stored beside each synced issue in `shadow.json`; `issue.json` remains the last synced Jira snapshot. After a successful push, Jira Workbench removes `shadow.json`.

Set a local field:

```bash
jira-wb shadow set SAT-1 description "Local draft description"
jira-wb shadow set SAT-1 fix_version "2026.07"
```

Add a local comment:

```bash
jira-wb shadow comment SAT-1 "Local draft comment"
```

Stage an issue link, for example to close a duplicate:

```bash
jira-wb shadow link SAT-2 SAT-1 --type Duplicate      # SAT-2 duplicates SAT-1
jira-wb shadow link SAT-2 SAT-3 --type Blocks --inward # SAT-3 blocks SAT-2
jira-wb shadow set SAT-2 status Close
jira-wb shadow status-change SAT-2 --resolution Duplicate
jira-wb shadow unlink SAT-2 SAT-1 --type Duplicate    # drop a staged link before pushing
```

`--type` is the link type's name (Duplicate, Blocks, Relates…). By default the link reads with the type's outward phrase from the staged issue ("SAT-2 duplicates SAT-1"); `--inward` flips it. Links are pushed with Jira's issue-edit `issuelinks` add operation, before any status transition (a closed issue may no longer be editable), and a link currently present in Jira is skipped after reading its live relationships. Staged links are shown in the TUI push review and side-by-side diff. `shadow unlink` only drops staged links; it never removes an existing Jira link.

Review and mark changes ready:

```bash
jira-wb shadow status
jira-wb shadow diff SAT-1
jira-wb shadow commit SAT-1
```

Push committed local changes:

```bash
jira-wb shadow push SAT-1
```

Before pushing a work item, Jira Workbench fetches the remote `updated` value and compares it to the value captured when the first local shadow edit was created. If it differs, that doesn't necessarily mean a conflict -- a comment from someone else, a linked dependency, or any other unrelated change also bumps `updated` without touching the fields you're pushing. In that case Jira Workbench re-fetches the full issue and checks, field by field, whether anything *you're actually editing* also changed remotely (a version rename is not treated as a conflict, since the underlying version id is unchanged -- only the display name). The push is blocked only if a field you edited was also genuinely changed remotely; otherwise it proceeds, and the post-push refresh picks up whatever else changed remotely along the way.

Current push support is intentionally narrow to the Jira REST API fields Jira Workbench has verified update behavior for:

- `description`
- `summary`
- `labels`
- `assignee`
- `type`
- comments

Other fields, such as `fix_version`, can be stored locally and diffed, but push refuses them until the field-edit adapter is added.

### Draft issues

A draft is a brand-new issue staged locally. It has no Jira key yet, so it gets a placeholder key, `DRAFT-<n>`, and is stored in `drafts/DRAFT-<n>.json` under the cache directory, separate from synced issues (a sync or refresh never touches it). Draft numbers are never reused.

```bash
jira-wb issue create --type Epic  --summary "Migrate sandboxes"                       # -> DRAFT-1
jira-wb issue create --type Story --summary "Pilot" --parent DRAFT-1 \
  --component iac-fluxcd --priority High --description-file pilot.txt                 # -> DRAFT-2
jira-wb shadow status                       # lists drafts with type, parent and summary
jira-wb shadow diff DRAFT-2                 # every field shown as new
jira-wb shadow set DRAFT-2 summary "Pilot migration"
jira-wb shadow unset DRAFT-2 priority
jira-wb shadow discard DRAFT-2              # delete a draft
jira-wb shadow push --dry-run               # validate every draft against Jira's create metadata; creates nothing
jira-wb shadow push                         # create drafts (and push other shadow edits)
```

- **Draft fields:** `type`, `summary`, `description`, `component`, `priority`, `parent`, `fixVersion`, `labels` (a list, or comma-separated), `assignee`. `type` and `summary` are required. The reporter is the account behind your API credentials, as with `--push`.
- **Push order:** draft creation and existing-issue updates share one dependency order for parents and existing-issue description references, including parent promotions. A parent's description that refers to a new child stays staged until after child creation, while its other changes push first. Dry runs validate dependencies without changing local files.
- **Parents:** a draft's parent may be a real key or another draft. Push creates parents before children, whatever order they were drafted in, then rewrites every `DRAFT-n` parent reference (in other drafts and in existing issues' shadows) to the new real key. A child is blocked, not created parentless, when its draft parent fails to create or isn't part of the push. A parent pushed in an earlier run is still resolved (mapping kept in `drafts/_pushed.json`). A draft can't be discarded while another draft names it as parent.
- **Description links:** push replaces complete `DRAFT-n` references in description text and link URLs with their real Jira keys. Synced issues from a real Jira project named `DRAFT` keep their identities. Known keys are replaced before creation. Existing-issue descriptions resolve known keys at push time, and their pushes wait for referenced drafts in the same selection; if a referenced draft is unselected, missing, or fails, those edits remain staged. Self references and links to drafts created later in the batch are corrected after creation. References in remaining local drafts and staged descriptions are also rewritten locally. Unresolved references and failed follow-up updates are retained in `drafts/_descriptions.json`; `shadow push` retries them, or select the created Jira key explicitly. Selecting other issues does not push these pending corrections. Attempted replacements are saved before sending so retries can recognize an update whose response was lost, even when more draft keys have since resolved. A retry checks the current Jira description and refuses to overwrite a remote edit. Corrections wait while the issue has unpushed staged edits, preserving their cached conflict baseline and files; a successful staged push can be followed by its pending correction in the same attempt. A successfully pushed replacement description retires its superseded correction. Withheld descriptions in read-only projects do not block allowed comment pushes. Draft selections are case-insensitive, including correction retries by the original draft key. Dry runs leave local files unchanged.
- **Validation:** drafting is offline and only checks what it can locally (required fields, project read-only, draft parent exists). Whether the issue type accepts each field is checked against Jira's create metadata at push time; `shadow push --dry-run` runs that check with read-only Jira calls. When the type's create screen lacks an optional field (`component`, `priority`, `fixVersion`, `labels`, `assignee`) -- e.g. a Task that can't take a fix version on create -- the issue is created without it and the field is set by an update right after; the dry run lists those as "would set … after create". If that update fails, the issue still exists and the push reports a failure with its created key. `parent` can't be deferred: a type whose create screen has no parent slot fails.
- **Web UI:** the New issue form has a **Save as draft** button next to **Create issue**. Drafts appear on the *Review & push* page with their fields and a **Discard draft** button, the Items list's review button counts them, and **Push** creates them along with other staged changes. Board-section placement selected with the section's **+** button is saved with the draft, shown in review, and applied after creation. Push failures display the created key and the failed update or placement. Parents are pushed before children across projects. Pending description corrections remain on Review & push with their last confirmed, last attempted (when applicable), and proposed descriptions; the Items review button counts them, and Push retries them even if the created issue has not synced locally.

The terminal UI continues to create issues immediately after confirmation.
Use the CLI or web form to save a local draft.

## Development

JavaScript UI regression tests use Node.js (22 in CI) without npm dependencies.
They are skipped locally when Node.js is unavailable.

```bash
python -m pip install -e ".[test,lint]" build
python -m compileall -q src
ruff check .
pytest
```

## Release

The release workflow is tag-driven. Update `pyproject.toml`, commit, then push an annotated tag that matches the package version:

```bash
git tag -a v0.1.0 -m "Release 0.1.0"
git push origin v0.1.0
```

The workflow builds the wheel and source distribution, runs tests, smoke-tests the generated wheel, and publishes a GitHub Release.
