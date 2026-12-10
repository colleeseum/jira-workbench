from __future__ import annotations

import json
import re
import shutil
import time
import errno
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import requests


class JiraSyncClient(Protocol):
    def enhanced_jql_get_list_of_tickets(
        self,
        jql: str,
        fields: str | list[str] = "*all",
        limit: int | None = None,
        expand: str | None = None,
    ) -> list[dict[str, Any]]:
        pass

    def get_issue(
        self,
        issue_id_or_key: str,
        fields: str | list | tuple | set | None = None,
        properties: str | None = None,
        update_history: bool = True,
        expand: str | None = None,
    ) -> Any:
        pass

    def issue_get_comments(self, issue_id: str) -> Any:
        pass

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        pass

    def resource_url(self, resource: str, api_root: str = "rest/api", api_version: str | int = "latest") -> str:
        pass


class SyncError(RuntimeError):
    pass


ISSUE_KEY_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9_]*-\d+")

Progress = Callable[[str], None]

# Either one component field applied to every issue (the legacy, single-project
# shape) or a per-project mapping (project key -> that project's component field,
# None meaning Jira's native `components`). Projects can configure different
# fields, so anything that derives components for issues of several projects
# (an index rebuild walks every synced project) needs the mapping.
ComponentFields = str | Mapping[str, str | None] | None


@dataclass(frozen=True)
class SyncConfig:
    project: str
    jira_dir: Path
    component_field: str = "components"
    force: bool = False
    # None means unbounded (sync everything, today's default). Set to bound
    # how far back Done issues are pulled in -- a project with thousands of
    # ancient closed tickets doesn't need to keep re-fetching all of them on
    # every sync. Currently-open issues are never excluded regardless of age;
    # only issues already in Jira's Done status category are subject to this.
    # Issues that age out (or that a newly-added cutoff excludes) are simply
    # left alone on disk, not deleted -- see build_index_jql.
    history_months: int | None = None
    # Every configured project's component field (project key -> field), used
    # when rebuilding the index: the rebuild covers all synced projects, not
    # only `project`. `component_field` still wins for `project` itself.
    # None keeps the legacy behaviour of applying `component_field` to every
    # issue.
    index_component_fields: Mapping[str, str | None] | None = None

    def component_fields_for_index(self) -> ComponentFields:
        if self.index_component_fields is None:
            return self.component_field
        return {**self.index_component_fields, self.project: self.component_field}


@dataclass(frozen=True)
class SyncResult:
    work_item_count: int
    changed_count: int
    skipped_count: int
    version_count: int = 0
    backfilled_parent_count: int = 0
    deleted_keys: tuple[str, ...] = ()
    shadow_protected_deleted_keys: tuple[str, ...] = ()
    assignee_count: int | None = None
    component_count: int | None = None
    board_count: int | None = None


def utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_work_items(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in ("values", "issues"):
            value = payload.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    if isinstance(payload, dict):
        return [payload]
    return []


def normalize_issue(payload: Any, key: str) -> dict[str, Any]:
    if isinstance(payload, dict):
        return payload
    if isinstance(payload, list) and len(payload) == 1 and isinstance(payload[0], dict):
        return payload[0]
    if isinstance(payload, list):
        shape = f"list with {len(payload)} items"
    else:
        shape = type(payload).__name__
    raise SyncError(
        f"Jira work item {key} returned unexpected JSON from the Jira API ({shape}). "
        "Expected a single issue object."
    )


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def read_json(path: Path) -> Any:
    return json.loads(path.read_text())


def updated_at(issue: dict[str, Any]) -> str | None:
    fields = issue.get("fields")
    if isinstance(fields, dict):
        value = fields.get("updated")
        if isinstance(value, str):
            return value
    value = issue.get("updated")
    return value if isinstance(value, str) else None


def component_slug(issue: dict[str, Any], field_name: str) -> str:
    fields = issue.get("fields")
    value: Any = None
    if isinstance(fields, dict):
        field_value = fields.get(field_name)
        if isinstance(field_value, list):
            parts = [field_value_name(item) for item in field_value]
            value = "--".join(part for part in parts if part)
        elif isinstance(field_value, dict):
            value = field_value_name(field_value)
        elif isinstance(field_value, str):
            value = field_value
    if not value:
        value = "_unassigned"
    slug = re.sub(r"[^a-z0-9._-]", "-", str(value).lower())
    if not slug or set(slug) <= {"."}:
        return "_unassigned"
    return slug


def field_value_name(value: Any) -> str:
    if isinstance(value, dict):
        for key in ("value", "name", "displayName", "key"):
            item = value.get(key)
            if isinstance(item, str):
                return item
    if isinstance(value, str):
        return value
    return ""


def issue_key_sort_key(key: str) -> tuple[str, int, str]:
    match = re.fullmatch(r"([A-Za-z][A-Za-z0-9_]*)-(\d+)", key)
    if match:
        return (match.group(1).upper(), int(match.group(2)), "")
    return (key.upper(), -1, key)


def issue_project_key(issue: dict[str, Any]) -> str | None:
    """The Jira project an issue belongs to, e.g. "SAT" for issue "SAT-123".

    Prefers the issue's own synced fields.project.key (present since a sync
    fetches fields="*all"); falls back to the issue key's own letter prefix
    if that field is ever missing. Lives here (the lowest layer both
    shadow.py and view.py already depend on) rather than in either -- pure,
    operates on an already-loaded issue dict, no I/O.
    """
    fields = issue.get("fields")
    if isinstance(fields, dict):
        project = fields.get("project")
        if isinstance(project, dict):
            key = project.get("key")
            if isinstance(key, str) and key:
                return key
    key = issue.get("key")
    if isinstance(key, str):
        match = re.fullmatch(r"([A-Za-z][A-Za-z0-9_]*)-\d+", key)
        if match:
            return match.group(1)
    return None


def resolve_component_field(component_fields: ComponentFields, project_key: str | None) -> str | None:
    """The component field for an issue of `project_key`. A plain field (or None)
    applies to every project; a mapping resolves per project, and a project missing
    from it uses Jira's native field (None), matching
    WorkbenchConfig.effective_component_field for unconfigured projects."""
    if component_fields is None or isinstance(component_fields, str):
        return component_fields
    return component_fields.get(project_key or "")


def status_category_key(status: Any) -> str | None:
    """Jira's real status classification (statusCategory.key: "new" /
    "indeterminate" / "done"), not the display name -- a project's
    workflow can name its statuses anything ("Solved", "Verified",
    "Shipped"), but every one of them still belongs to one of these three
    fixed system categories. Returns None if `status` isn't a full status
    dict (e.g. it's been shadow-overwritten to a bare name, or predates
    this app syncing statusCategory at all)."""
    if not isinstance(status, dict):
        return None
    category = status.get("statusCategory")
    if not isinstance(category, dict):
        return None
    key = category.get("key")
    return key if isinstance(key, str) and key else None


# Last-resort fallback only, for a status whose real statusCategory isn't
# known yet (a manifest/issue.json synced before status_category_key
# existed, or -- for a bare shadow-overwritten status name -- one that's
# never been observed anywhere else in the locally synced instance
# either). A custom workflow status not covered by these literal English
# words is exactly the bug this whole mechanism exists to avoid; this is
# only a stopgap until the next sync repopulates the real category.
FALLBACK_DONE_STATUS_NAMES = {"close", "closed", "done", "resolved"}


def issue_path_sort_key(path: Path) -> tuple[str, int, str]:
    return issue_key_sort_key(path.parent.name)


def find_existing_issue(components_dir: Path, key: str, *, component_hint: str | None = None) -> Path | None:
    """Locate a synced issue's issue.json under its component directory.

    `component_hint` (e.g. a manifest item's own already-known "component",
    which build_manifest derives directly from this same directory
    structure -- see build_manifest) lets a caller skip the `*/{key}/...`
    wildcard glob entirely via one direct path check. That glob has to walk
    every component subdirectory for every single lookup, which is the
    dominant cost of enriching a large manifest's worth of items one by
    one -- falls back to the glob if the hint is missing or turns out
    stale (e.g. a locally shadow-edited component doesn't move the file,
    but nothing else should make the hint wrong either)."""
    if not components_dir.exists():
        return None
    if component_hint:
        direct = components_dir / component_hint / key / "issue.json"
        if direct.exists():
            return direct
    for path in components_dir.glob(f"*/{key}/issue.json"):
        return path
    return None


def build_index_jql(project: str, history_months: int | None = None) -> str:
    """The JQL used to list a project's issues for syncing.

    With no cutoff, every issue in the project is listed (today's default).
    With a cutoff, currently-open issues are still listed regardless of age
    -- only issues Jira already considers Done are excluded, and only once
    they've been in that status for longer than the cutoff. This uses
    statuscategorychangedate (how long an issue has sat in its current
    status), the same field [view].hide_done_after_days already keys off of,
    rather than `updated` -- an unrelated bulk edit (e.g. relabeling) bumps
    `updated` without meaning the issue is any less stale.
    """
    if history_months is None:
        return f"project={project} ORDER BY key"
    days = history_months * 30
    return f"project={project} AND (statusCategory != Done OR statuscategorychangedate >= -{days}d) ORDER BY key"


def fetch_work_item_index(
    project: str, client: JiraSyncClient, *, history_months: int | None = None
) -> list[dict[str, Any]]:
    payload = client.enhanced_jql_get_list_of_tickets(
        build_index_jql(project, history_months),
        fields=["issuetype", "key", "updated"],
    )
    return normalize_work_items(payload)


def _chunked(items: list[str], size: int) -> Iterator[list[str]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def detect_deleted_issues(
    jira_dir: Path,
    project: str,
    client: JiraSyncClient,
    fresh_keys: set[str],
) -> tuple[list[str], list[str]]:
    """Finds locally-synced issues Jira no longer returns at all -- deleted,
    or no longer visible to this account (Jira hides both the same way).

    A key indexed locally but missing from `fresh_keys` (this sync's own
    fresh index fetch) isn't necessarily deleted -- it can simply have aged
    out of `history_months`'s cutoff (an old Done issue Jira still has, just
    not listed by this sync's own scoped JQL). Disambiguates with one extra
    `key in (...)` query, scoped to just the candidates and ignoring
    history_months entirely: a key Jira still returns there is still real,
    just out of this sync's scope; only a key Jira no longer returns at all
    is a genuine deletion. Queried in batches to stay well under Jira's JQL
    clause-length limits regardless of how many candidates there are.

    Returns (genuinely_deleted, shadow_protected): the second list is
    genuinely-deleted keys deliberately left untouched -- they still carry
    an unpushed local shadow.json, so the caller must report them, never
    silently delete their local files.
    """
    from . import db as _db

    components_dir = jira_dir / "components"
    local_keys = _db.project_item_keys(jira_dir, project)
    candidates = sorted(local_keys - fresh_keys)
    if not candidates:
        return [], []

    still_exists: set[str] = set()
    for batch in _chunked(candidates, 200):
        try:
            still_exists.update(_keys_jira_still_returns(project, batch, client))
        except requests.HTTPError:
            # Jira can reject the whole `key in (...)` query (HTTP 400) when
            # one listed key no longer exists. Check each key on its own so
            # one deleted key cannot abort the sync.
            for key in batch:
                try:
                    still_exists.update(_keys_jira_still_returns(project, [key], client))
                except requests.HTTPError as exc:
                    if _http_status(exc) not in (400, 404):
                        # Unknown failure: treat the key as still existing
                        # rather than moving away a possibly-live issue.
                        still_exists.add(key)

    genuinely_deleted = []
    shadow_protected = []
    for key in candidates:
        if key in still_exists:
            continue
        existing = find_existing_issue(components_dir, key)
        has_shadow = existing is not None and (existing.parent / "shadow.json").exists()
        (shadow_protected if has_shadow else genuinely_deleted).append(key)
    return genuinely_deleted, shadow_protected


def _keys_jira_still_returns(project: str, keys: list[str], client: JiraSyncClient) -> set[str]:
    jql = f"project={project} AND key in ({', '.join(keys)})"
    payload = client.enhanced_jql_get_list_of_tickets(jql, fields=["key"])
    return {item["key"] for item in normalize_work_items(payload) if isinstance(item.get("key"), str)}


def _http_status(exc: requests.HTTPError) -> int | None:
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    return status if isinstance(status, int) else None


TRASH_DIR_NAME = "trash"


def trash_dir(jira_dir: Path) -> Path:
    """Where issues that vanished from Jira are moved instead of deleted.
    Outside components/, so nothing indexes or lists them."""
    return jira_dir / TRASH_DIR_NAME


def remove_deleted_issues(jira_dir: Path, keys: list[str]) -> list[str]:
    """Moves the local directory of each confirmed-missing key into
    `<jira_dir>/trash/<KEY>-<UTC timestamp>/` rather than deleting it: Jira
    hides issues the account can no longer browse (issue security, project
    permissions) exactly like deleted ones, so absence from a search is not
    proof of deletion and the data must stay recoverable. Skips any key that
    carries a shadow.json -- belt-and-suspenders on top of
    detect_deleted_issues already excluding shadow-protected keys, in case
    one appeared between detection and this call. Returns the keys actually
    moved; the next manifest/reindex drops them from the index."""
    components_dir = jira_dir / "components"
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    removed = []
    for key in keys:
        existing = find_existing_issue(components_dir, key)
        if existing is None:
            continue
        if (existing.parent / "shadow.json").exists():
            continue
        dest = trash_dir(jira_dir) / f"{key}-{stamp}"
        suffix = 1
        while dest.exists():
            suffix += 1
            dest = trash_dir(jira_dir) / f"{key}-{stamp}-{suffix}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(existing.parent), str(dest))
        removed.append(key)
    return removed


def issue_attachments(issue: dict[str, Any]) -> Any:
    fields = issue.get("fields")
    if isinstance(fields, dict) and isinstance(fields.get("attachment"), list):
        return fields["attachment"]
    return []


def fetch_issue_comments(client: JiraSyncClient, key: str) -> Any:
    payload = client.issue_get_comments(key)
    if not isinstance(payload, dict):
        return payload
    comments = list(payload.get("comments") or [])
    total = payload.get("total")
    max_results = payload.get("maxResults")
    start_at = payload.get("startAt")
    if isinstance(total, int) and isinstance(max_results, int) and isinstance(start_at, int) and max_results > 0:
        next_start = start_at + max_results
        comment_url = f"{client.resource_url('issue')}/{key}/comment"
        while next_start < total:
            page = client.get(comment_url, params={"startAt": next_start, "maxResults": max_results})
            page_comments = page.get("comments") if isinstance(page, dict) else None
            if not page_comments:
                break
            comments.extend(page_comments)
            next_start += len(page_comments)
    return {**payload, "comments": comments}


def issue_summary(component: str, key: str, issue_path: Path, base_dir: Path) -> dict[str, str | None]:
    issue = read_json(issue_path)
    fields = issue.get("fields") if isinstance(issue, dict) else {}
    if not isinstance(fields, dict):
        fields = {}
    status = fields.get("status")
    issue_type = fields.get("issuetype")
    priority = fields.get("priority")
    assignee = fields.get("assignee")
    fix_versions = fields.get("fixVersions")
    parent = fields.get("parent")
    parent_fields = parent.get("fields") if isinstance(parent, dict) else {}
    if not isinstance(parent_fields, dict):
        parent_fields = {}
    directory = issue_path.parent
    return {
        "component": component,
        "epic": parent.get("key") if isinstance(parent, dict) else None,
        "epicSummary": parent_fields.get("summary") if isinstance(parent_fields.get("summary"), str) else None,
        "fixVersion": field_value_name(fix_versions[0]) if isinstance(fix_versions, list) and fix_versions else None,
        "key": key,
        "priority": priority.get("name") if isinstance(priority, dict) else None,
        "assignee": assignee.get("displayName") if isinstance(assignee, dict) else None,
        "summary": fields.get("summary") if isinstance(fields.get("summary"), str) else None,
        "status": status.get("name") if isinstance(status, dict) else None,
        "statusCategory": status_category_key(status),
        "type": issue_type.get("name") if isinstance(issue_type, dict) else None,
        "updated": updated_at(issue) if isinstance(issue, dict) else None,
        "path": directory.relative_to(base_dir).as_posix(),
        "project": issue_project_key(issue) if isinstance(issue, dict) else None,
    }


def build_manifest(
    jira_dir: Path, component_field: ComponentFields = None, *, dev_status_field: str | None = None
) -> dict[str, Any]:
    components_dir = jira_dir / "components"
    items: list[dict[str, Any]] = []
    if components_dir.exists():
        for issue_path in sorted(components_dir.glob("*/*/issue.json"), key=issue_path_sort_key):
            issue_dir = issue_path.parent
            component = issue_dir.parent.name
            key = issue_dir.name
            items.append(issue_summary(component, key, issue_path, jira_dir))

    components = []
    for component in sorted({item["component"] for item in items if item.get("component")}):
        work_items = sorted(
            (item["key"] for item in items if item["component"] == component),
            key=issue_key_sort_key,
        )
        components.append({"component": component, "count": len(work_items), "workItems": work_items})

    manifest = {
        "generatedAt": utc_now(),
        "workItemCount": len(items),
        "components": components,
        "workItems": items,
    }
    write_json(jira_dir / "manifest.json", manifest)
    from . import db as _db

    _db.reindex_items(jira_dir, component_field, dev_status_field=dev_status_field)
    return manifest


def backfill_missing_parents(
    jira_dir: Path,
    project: str,
    client: JiraSyncClient,
    component_field: str,
    *,
    progress: Progress | None = None,
) -> int:
    """Ensure every locally synced issue's parent is itself synced, even
    one a history_months cutoff would otherwise exclude -- any parent
    (Epic, Story, Task, whatever `fields.parent` points at -- this isn't
    Epic-specific) closed over a year ago can still have a child that's
    open right now (or was itself touched more recently), and a child
    whose own parent was never fetched is exactly what forces the index's
    swimlane header to fall back to a denormalized (and possibly very
    long) cached summary instead of a real, resolvable issue.

    Loops until a pass finds nothing new to backfill, so a multi-level gap
    (e.g. a subtask's parent Story, and that Story's own parent Epic, both
    missing) gets fully resolved, not just one hop of it. Only backfills
    same-project parents: a parent that lives in a different project needs
    that project configured and synced too, which this can't do on its
    own. Each pass re-reads every locally cached issue (same full-directory
    walk build_manifest already does every sync, so no new order of
    magnitude of I/O), so this also reconciles gaps left over from before
    this existed, not just ones from this run.
    """
    components_dir = jira_dir / "components"
    if not components_dir.exists():
        return 0

    backfilled = 0
    unfetchable: set[str] = set()
    while True:
        missing_keys: dict[str, None] = {}
        for issue_path in components_dir.glob("*/*/issue.json"):
            issue = read_json(issue_path)
            if not isinstance(issue, dict):
                continue
            fields = issue.get("fields")
            parent = fields.get("parent") if isinstance(fields, dict) else None
            parent_key = parent.get("key") if isinstance(parent, dict) else None
            if not isinstance(parent_key, str) or not parent_key or parent_key in unfetchable:
                continue
            if issue_project_key({"key": parent_key}) != project:
                continue
            if find_existing_issue(components_dir, parent_key) is not None:
                continue
            missing_keys[parent_key] = None

        if not missing_keys:
            break

        total = len(missing_keys)
        progressed = False
        for index, key in enumerate(missing_keys, start=1):
            if progress:
                progress(f"[5/7] Backfilling parents excluded by the history cutoff... {index}/{total} {key}")
            try:
                issue = normalize_issue(client.get_issue(key, fields="*all", expand="changelog"), key)
            except Exception as exc:
                unfetchable.add(key)
                if progress:
                    progress(f"could not backfill parent {key}: {exc}")
                continue
            component = component_slug(issue, component_field)
            dest = components_dir / component / key
            dest.mkdir(parents=True, exist_ok=True)
            write_json(dest / "issue.json", issue)
            write_json(dest / "comments.json", fetch_issue_comments(client, key))
            write_json(dest / "attachments.json", issue_attachments(issue))
            write_json(dest / "sync.json", {"key": key, "component": component, "syncedAt": utc_now()})
            backfilled += 1
            progressed = True

        if not progressed:
            break
    return backfilled


def write_synced_issue(
    components_dir: Path,
    client: JiraSyncClient,
    key: str,
    issue: dict[str, Any],
    component_field: str,
    existing: Path | None,
) -> None:
    """Writes one freshly fetched issue into its component directory,
    moving it if its component changed and carrying over any local shadow
    edit -- shared by the full sync and the background quick sync."""
    component = component_slug(issue, component_field)
    dest = components_dir / component / key
    old_dest = existing.parent if existing is not None else None
    shadow = None
    if old_dest is not None:
        shadow_path = old_dest / "shadow.json"
        if shadow_path.exists():
            shadow = read_json(shadow_path)

    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    write_json(dest / "issue.json", issue)
    write_json(dest / "comments.json", fetch_issue_comments(client, key))
    write_json(dest / "attachments.json", issue_attachments(issue))
    write_json(dest / "sync.json", {"key": key, "component": component, "syncedAt": utc_now()})
    if shadow is not None:
        write_json(dest / "shadow.json", shadow)

    if old_dest is not None and old_dest != dest and old_dest.exists():
        shutil.rmtree(old_dest)


def sync_project(
    config: SyncConfig,
    client: JiraSyncClient,
    *,
    progress: Progress | None = print,
) -> SyncResult:
    jira_dir = config.jira_dir
    components_dir = jira_dir / "components"
    components_dir.mkdir(parents=True, exist_ok=True)

    if progress:
        progress("[1/7] Refreshing project metadata...")
    from .issue import fetch_all_field_names
    from .metadata import refresh_versions_api, remember_field_names

    version_count = 0
    try:
        version_cache = refresh_versions_api(jira_dir, config.project, client)
        versions = version_cache.get("versions")
        version_count = len(versions) if isinstance(versions, list) else 0
    except Exception as exc:
        if progress:
            progress(f"metadata refresh skipped: {exc}")

    try:
        # Populated here (not just opportunistically from the TUI's Detail
        # screen) so a CLI-only workflow -- `jira-wb shadow set` / `shadow
        # report`, no TUI involved -- still shows friendly custom field
        # names instead of raw ids like "customfield_10082".
        remember_field_names(jira_dir, fetch_all_field_names(client))
    except Exception as exc:
        if progress:
            progress(f"field name refresh skipped: {exc}")

    # Everything `jira-wb meta refresh` covers is refreshed here too, so one
    # sync leaves no metadata cache stale (users added to the project's
    # Access page, new component options, ...). Each step is best-effort:
    # a metadata failure is reported but never aborts the issue sync.
    # Boards are refreshed later, after the manifest is rebuilt, because
    # refresh_boards_api recomputes every item's board membership.
    assignee_count = _refresh_assignees(jira_dir, config.project, client, progress)
    component_count = _refresh_components(jira_dir, config.project, config.component_field, client, progress)

    if progress:
        progress("[2/7] Refreshing project index...")
    work_items = fetch_work_item_index(config.project, client, history_months=config.history_months)
    write_json(jira_dir / "project.json", work_items)

    if progress:
        progress("[3/7] Syncing changed issues...")
    changed = 0
    skipped = 0
    total = len(work_items)
    for index, work_item in enumerate(work_items, start=1):
        key = work_item.get("key")
        if not isinstance(key, str) or not ISSUE_KEY_PATTERN.fullmatch(key):
            continue

        if progress:
            progress(
                f"[3/7] Syncing changed issues... {index}/{total} {key} "
                f"changed={changed} unchanged={skipped}"
            )

        existing = find_existing_issue(components_dir, key)
        index_updated = updated_at(work_item)
        if not config.force and existing is not None and index_updated is not None:
            existing_issue = read_json(existing)
            if isinstance(existing_issue, dict) and updated_at(existing_issue) == index_updated:
                skipped += 1
                continue

        # expand="changelog" -- Jira's issue fields alone carry no
        # "updated by"/"resolved by" person, only timestamps; the embedded
        # changelog (written verbatim into issue.json below, no extra
        # plumbing needed) is what view.py's last_changed_by/resolved_by
        # read from for the Detail page. Free-riding on this same call
        # already made for every changed issue, not a separate request.
        issue = normalize_issue(client.get_issue(key, fields="*all", expand="changelog"), key)

        if not config.force and existing is not None:
            existing_issue = read_json(existing)
            if isinstance(existing_issue, dict) and updated_at(existing_issue) == updated_at(issue):
                skipped += 1
                continue

        write_synced_issue(components_dir, client, key, issue, config.component_field, existing)
        changed += 1

    if progress:
        progress("[4/7] Checking for issues deleted in Jira...")
    fresh_keys = {
        key for work_item in work_items if isinstance(key := work_item.get("key"), str) and ISSUE_KEY_PATTERN.fullmatch(key)
    }
    deletable, shadow_protected = detect_deleted_issues(jira_dir, config.project, client, fresh_keys)
    removed = remove_deleted_issues(jira_dir, deletable)
    if progress and removed:
        progress(
            f"[4/7] Moved {len(removed)} item(s) no longer found in Jira to "
            f"{trash_dir(jira_dir)}: {', '.join(removed)}"
        )
    if progress and shadow_protected:
        progress(
            f"[4/7] {len(shadow_protected)} item(s) deleted in Jira were kept locally "
            f"because of unpushed changes: {', '.join(shadow_protected)}"
        )

    if progress:
        progress("[5/7] Backfilling parents excluded by the history cutoff...")
    backfilled = backfill_missing_parents(jira_dir, config.project, client, config.component_field, progress=progress)

    if progress:
        progress("[6/7] Building manifest...")
    build_manifest(jira_dir, config.component_fields_for_index())
    board_count = _refresh_boards(jira_dir, config.project, config.component_field, client, progress)
    if progress:
        progress("[7/7] Done.")
    return SyncResult(
        work_item_count=len(work_items),
        changed_count=changed,
        skipped_count=skipped,
        version_count=version_count,
        backfilled_parent_count=backfilled,
        deleted_keys=tuple(removed),
        shadow_protected_deleted_keys=tuple(shadow_protected),
        assignee_count=assignee_count,
        component_count=component_count,
        board_count=board_count,
    )


def _refresh_assignees(jira_dir: Path, project: str, client: Any, progress: Progress | None) -> int | None:
    from .metadata import refresh_assignees_api

    try:
        cache = refresh_assignees_api(jira_dir, project, client)
    except Exception as exc:  # noqa: BLE001 -- best-effort, see sync_project
        if progress:
            progress(f"assignee refresh skipped: {exc}")
        return None
    if cache.get("source") == "role-api-fallback" and progress:
        progress(
            "warning: Jira's internal Access-page API was unavailable -- assignees fell back to the "
            "classic role-based API, which can include people who no longer have project access"
        )
    return len(cache.get("assignees", []))


def _refresh_components(
    jira_dir: Path, project: str, component_field: str, client: Any, progress: Progress | None
) -> int | None:
    from .metadata import refresh_component_field_options_api, refresh_components_api

    try:
        if component_field and component_field != "components":
            cache = refresh_component_field_options_api(jira_dir, project, component_field, client)
            return len(cache.get("options", []))
        cache = refresh_components_api(jira_dir, project, client)
        return len(cache.get("components", []))
    except Exception as exc:  # noqa: BLE001 -- best-effort, see sync_project
        if progress:
            progress(f"component refresh skipped: {exc}")
        return None


def _refresh_boards(
    jira_dir: Path, project: str, component_field: str, client: Any, progress: Progress | None
) -> int | None:
    from .metadata import refresh_boards_api

    try:
        cache = refresh_boards_api(jira_dir, project, client, component_field or "components")
    except Exception as exc:  # noqa: BLE001 -- best-effort, see sync_project
        if progress:
            progress(f"board refresh skipped: {exc}")
        return None
    return len(cache.get("boards", []))


# ---------------------------------------------------------------------------
# Background "quick" sync (jira-wb serve --watch) and the cross-process lock
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class QuickSyncProject:
    project: str
    component_field: str = "components"
    history_months: int | None = None


@dataclass(frozen=True)
class QuickSyncResult:
    changed_keys: tuple[str, ...] = ()
    board_projects: tuple[str, ...] = ()


def build_changed_since_jql(projects: list[QuickSyncProject], since_minutes: int) -> str:
    """One query across every project: what changed in the last N minutes,
    each project still restricted by its own history cutoff (the same
    clause build_index_jql uses), so a quick sync never pulls in an issue a
    full sync would deliberately leave out."""
    clauses = []
    for entry in projects:
        clause = f"project={entry.project}"
        if entry.history_months is not None:
            days = entry.history_months * 30
            clause += f" AND (statusCategory != Done OR statuscategorychangedate >= -{days}d)"
        clauses.append(f"({clause})")
    scope = " OR ".join(clauses)
    return f"({scope}) AND updated >= -{max(1, int(since_minutes))}m ORDER BY key"


def quick_sync(
    jira_dir: Path,
    projects: list[QuickSyncProject],
    client: JiraSyncClient,
    *,
    since_minutes: int,
    progress: Progress | None = None,
) -> QuickSyncResult:
    """The cheap 5-minute tick: one JQL request for issues updated since the
    last check. When nothing changed (the common case) that single request
    is the whole cost -- no full index, no metadata, no rescan of every
    issue.json. Changed issues are fetched and written exactly like a full
    sync (shadow edits preserved), then only their rows are re-indexed and
    only their projects' boards refreshed.

    Deliberately NOT covered here, left to the periodic full sync: issues
    deleted in Jira, metadata (versions/assignees/components), and anything
    that changes without bumping an issue's `updated` timestamp."""
    if not projects:
        return QuickSyncResult()
    by_project = {entry.project: entry for entry in projects}
    payload = client.enhanced_jql_get_list_of_tickets(
        build_changed_since_jql(projects, since_minutes), fields=["issuetype", "key", "updated"]
    )
    components_dir = jira_dir / "components"
    components_dir.mkdir(parents=True, exist_ok=True)
    changed: list[str] = []
    try:
        for work_item in normalize_work_items(payload):
            key = work_item.get("key")
            if not isinstance(key, str) or not ISSUE_KEY_PATTERN.fullmatch(key):
                continue
            entry = by_project.get(key.rsplit("-", 1)[0])
            if entry is None:
                continue
            existing = find_existing_issue(components_dir, key)
            index_updated = updated_at(work_item)
            # The query window overlaps the previous one on purpose (Jira's
            # relative dates are minute-granular) -- skip what's already current.
            if existing is not None and index_updated is not None:
                existing_issue = read_json(existing)
                if isinstance(existing_issue, dict) and updated_at(existing_issue) == index_updated:
                    continue
            issue = normalize_issue(client.get_issue(key, fields="*all", expand="changelog"), key)
            write_synced_issue(components_dir, client, key, issue, entry.component_field, existing)
            changed.append(key)
            if progress:
                progress(f"quick sync: updated {key}")

    finally:
        # Publish every completed write even if a later fetch fails.
        from . import db as _db

        changed_projects = sorted({key.rsplit("-", 1)[0] for key in changed})
        for project in changed_projects:
            keys = [key for key in changed if key.rsplit("-", 1)[0] == project]
            update_manifest_items(jira_dir, keys)
            _db.reindex_items(jira_dir, {name: entry.component_field for name, entry in by_project.items()}, keys=keys)
    if not changed:
        return QuickSyncResult()

    board_projects = []
    for project in changed_projects:
        if _refresh_boards(jira_dir, project, by_project[project].component_field, client, progress) is not None:
            board_projects.append(project)
    return QuickSyncResult(changed_keys=tuple(changed), board_projects=tuple(board_projects))


def update_manifest_items(jira_dir: Path, keys: list[str]) -> None:
    """Patches just `keys`' entries in manifest.json instead of rebuilding it
    from a scan of every issue.json (build_manifest). Falls back to a full
    build when there's no manifest yet."""
    manifest_path = jira_dir / "manifest.json"
    manifest = read_json(manifest_path) if manifest_path.exists() else None
    if not isinstance(manifest, dict) or not isinstance(manifest.get("workItems"), list):
        build_manifest(jira_dir)
        return
    components_dir = jira_dir / "components"
    wanted = set(keys)
    items = [item for item in manifest["workItems"] if not (isinstance(item, dict) and item.get("key") in wanted)]
    for key in keys:
        existing = find_existing_issue(components_dir, key)
        if existing is not None:
            items.append(issue_summary(existing.parent.parent.name, key, existing, jira_dir))
    # Same order build_manifest produces (issue_path_sort_key: by key).
    items.sort(key=lambda item: issue_key_sort_key(str(item.get("key") or "")))
    components = []
    for component in sorted({item["component"] for item in items if item.get("component")}):
        work_items = [item["key"] for item in items if item["component"] == component]
        components.append({"component": component, "count": len(work_items), "workItems": work_items})
    write_json(
        manifest_path,
        {"generatedAt": utc_now(), "workItemCount": len(items), "components": components, "workItems": items},
    )


class SyncLockBusy(Exception):
    """Another process (or the background syncer) already holds the lock."""


@contextmanager
def sync_lock(jira_dir: Path, *, blocking: bool = True) -> Iterator[None]:
    """Cross-process lock around anything that writes synced issues, so a
    manual `jira-wb sync` and `serve --watch`'s background thread never
    write the same directory at once. Non-blocking mode raises
    SyncLockBusy instead of waiting (the background syncer just skips a
    tick)."""
    try:
        import fcntl
    except ImportError:
        fcntl = None
        import msvcrt

    jira_dir.mkdir(parents=True, exist_ok=True)
    with open(jira_dir / ".sync.lock", "a+") as handle:
        if fcntl is not None:
            flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
            try:
                fcntl.flock(handle, flags)
            except BlockingIOError as exc:
                raise SyncLockBusy(str(jira_dir)) from exc
        else:
            # Windows locks a byte range. Keep one byte present and retry
            # only contention errors when the caller requests blocking.
            handle.seek(0, 2)
            if handle.tell() == 0:
                handle.write("0")
                handle.flush()
            while True:
                handle.seek(0)
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    if not blocking:
                        raise SyncLockBusy(str(jira_dir)) from exc
                    time.sleep(.05)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(handle, fcntl.LOCK_UN)
            else:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
