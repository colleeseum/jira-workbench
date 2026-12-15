from __future__ import annotations

import difflib
import json
import re
import shutil
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

from .metadata import is_project_read_only
from .sync import (
    ComponentFields,
    build_manifest,
    component_slug,
    find_existing_issue,
    issue_key_sort_key,
    issue_project_key,
    read_json,
    updated_at,
    utc_now,
    write_json,
)


API_PUSH_FIELDS = {
    "assignee",
    "description",
    "duedate",
    "fixVersions",
    "labels",
    "parent",
    "priority",
    "summary",
    "type",
}
TRANSITION_PUSH_FIELDS = {"status"}


class ShadowError(RuntimeError):
    pass


class JiraClient(Protocol):
    def get_issue(self, issue_id_or_key: str, fields: str | list | tuple | set | None = None, **kwargs: Any) -> Any:
        pass

    def get_all_resolutions(self) -> Any:
        pass

    def issue_transition(self, issue_key: str, status: str) -> Any:
        pass

    def issue_update(
        self,
        issue_key: str,
        fields: str | dict[str, Any],
        update: dict[Any, Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        pass

    def issue_add_comment(self, issue_key: str, comment: str, visibility: dict[str, Any] | None = None) -> Any:
        pass

    def issue_edit_comment(
        self,
        issue_key: str,
        comment_id: str,
        comment: str,
        visibility: dict[str, Any] | None = None,
        notify_users: bool = True,
    ) -> Any:
        pass

    def update_issue_field(self, key: str, fields: dict[str, Any], notify_users: bool = True) -> Any:
        pass

    def resource_url(self, resource: str, api_root: str = "rest/api", api_version: str | int = "latest") -> str:
        pass

    def delete(self, path: str, params: dict[str, Any] | None = None) -> Any:
        pass


Progress = Callable[[str], None]


@dataclass(frozen=True)
class PushResult:
    pushed: int
    skipped: int
    blocked: int
    failed: int = 0
    errors: tuple[str, ...] = ()


def now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def issue_dir(jira_dir: Path, key: str, *, component_hint: str | None = None) -> Path:
    issue_path = find_existing_issue(jira_dir / "components", key, component_hint=component_hint)
    if issue_path is None:
        raise ShadowError(f"work item {key} is not synced locally")
    return issue_path.parent


def issue_path(jira_dir: Path, key: str) -> Path:
    return issue_dir(jira_dir, key) / "issue.json"


def shadow_path(jira_dir: Path, key: str, *, component_hint: str | None = None) -> Path:
    return issue_dir(jira_dir, key, component_hint=component_hint) / "shadow.json"


def load_shadow(jira_dir: Path, key: str, *, component_hint: str | None = None) -> dict[str, Any] | None:
    # component_hint (a manifest item's own already-known "component") lets
    # a caller looping over many items skip find_existing_issue's directory
    # glob -- see its own docstring. Every enriched item already carries
    # this, and with_local_index_fields is exactly that hot loop.
    path = shadow_path(jira_dir, key, component_hint=component_hint)
    if not path.exists():
        return None
    value = read_json(path)
    if not isinstance(value, dict):
        raise ShadowError(f"shadow file for {key} is not a JSON object")
    return value


def new_shadow(jira_dir: Path, key: str) -> dict[str, Any]:
    issue = read_json(issue_path(jira_dir, key))
    if not isinstance(issue, dict):
        raise ShadowError(f"local issue file for {key} is not a JSON object")
    return {
        "key": key,
        "baseUpdated": updated_at(issue),
        "state": "working",
        "fields": {},
        "comments": [],
        "createdAt": now(),
        "updatedAt": now(),
    }


def save_shadow(jira_dir: Path, key: str, shadow: dict[str, Any]) -> None:
    shadow["updatedAt"] = now()
    write_json(shadow_path(jira_dir, key), shadow)
    from . import db as _db  # deferred: avoid a module-level import cycle (db -> view -> shadow)

    _db.set_item_has_shadow(jira_dir, key, True)


def delete_shadow(jira_dir: Path, key: str) -> None:
    path = shadow_path(jira_dir, key)
    if path.exists():
        path.unlink()
    from . import db as _db  # deferred: avoid a module-level import cycle (db -> view -> shadow)

    _db.set_item_has_shadow(jira_dir, key, False)


def ensure_shadow(jira_dir: Path, key: str) -> dict[str, Any]:
    return load_shadow(jira_dir, key) or new_shadow(jira_dir, key)


def raise_if_project_read_only(jira_dir: Path, key: str) -> None:
    """Blocks field/status edits for an issue whose project is marked
    read-only in the local project registry (see metadata.py's
    write_project_registry/is_project_read_only) -- the one enforcement
    point shared by every field-editing caller across the CLI and TUI.
    Comments are unaffected: add_comment/edit_comment/delete_comment/
    remove_local_comment are separate functions and never call this.
    """
    issue = read_json(issue_path(jira_dir, key))
    if not isinstance(issue, dict):
        return
    project = issue_project_key(issue)
    if is_project_read_only(jira_dir, project):
        raise ShadowError(f"{key}: project {project} is read-only (comments are still allowed)")


def set_field(jira_dir: Path, key: str, field: str, value: Any) -> dict[str, Any]:
    if is_draft_key(key, jira_dir):
        return set_draft_field(jira_dir, key, field, value)
    raise_if_project_read_only(jira_dir, key)
    shadow = ensure_shadow(jira_dir, key)
    fields = shadow.setdefault("fields", {})
    if not isinstance(fields, dict):
        raise ShadowError(f"shadow fields for {key} are not a JSON object")
    fields[field] = value
    shadow["state"] = "working"
    save_shadow(jira_dir, key, shadow)
    return shadow


def unset_field(jira_dir: Path, key: str, field: str) -> dict[str, Any]:
    if is_draft_key(key, jira_dir):
        return unset_draft_field(jira_dir, key, field)
    raise_if_project_read_only(jira_dir, key)
    shadow = ensure_shadow(jira_dir, key)
    fields = shadow.setdefault("fields", {})
    if not isinstance(fields, dict):
        raise ShadowError(f"shadow fields for {key} are not a JSON object")
    fields.pop(field, None)
    shadow["state"] = "working"
    save_shadow(jira_dir, key, shadow)
    return shadow


def add_comment(jira_dir: Path, key: str, body: str) -> dict[str, Any]:
    shadow = ensure_shadow(jira_dir, key)
    comments = shadow.setdefault("comments", [])
    if not isinstance(comments, list):
        raise ShadowError(f"shadow comments for {key} are not a JSON array")
    comments.append(
        {
            "id": f"local-{uuid4().hex}",
            "body": body,
            "createdAt": now(),
            "state": "working",
        }
    )
    shadow["state"] = "working"
    save_shadow(jira_dir, key, shadow)
    return shadow


def is_local_comment_id(comment_id: str) -> bool:
    return comment_id.startswith("local-")


def edit_comment(jira_dir: Path, key: str, comment_id: str, body: str) -> dict[str, Any]:
    """Edit a comment's body.

    A local-only (unpushed) comment is mutated in place. An already-synced
    remote comment is instead recorded in commentEdits, keyed by its remote
    id, and applied via issue_edit_comment on the next push.
    """
    shadow = ensure_shadow(jira_dir, key)
    if is_local_comment_id(comment_id):
        comments = shadow.setdefault("comments", [])
        for comment in comments:
            if isinstance(comment, dict) and comment.get("id") == comment_id:
                comment["body"] = body
                break
    else:
        edits = shadow.setdefault("commentEdits", {})
        if not isinstance(edits, dict):
            raise ShadowError(f"shadow commentEdits for {key} are not a JSON object")
        edits[comment_id] = body
    shadow["state"] = "working"
    save_shadow(jira_dir, key, shadow)
    return shadow


def remove_local_comment(jira_dir: Path, key: str, comment_id: str) -> dict[str, Any]:
    """Discard a local-only (unpushed) comment entirely -- nothing to push, so nothing to mark."""
    shadow = ensure_shadow(jira_dir, key)
    comments = shadow.setdefault("comments", [])
    if not isinstance(comments, list):
        raise ShadowError(f"shadow comments for {key} are not a JSON array")
    shadow["comments"] = [c for c in comments if not (isinstance(c, dict) and c.get("id") == comment_id)]
    shadow["state"] = "working"
    save_shadow(jira_dir, key, shadow)
    return shadow



LINK_DIRECTIONS = ("outward", "inward")



def shadow_links(shadow: dict[str, Any] | None) -> list[dict[str, Any]]:
    links = shadow.get("links") if shadow is not None else None
    return [link for link in links if isinstance(link, dict)] if isinstance(links, list) else []



def describe_link(link: dict[str, Any]) -> str:
    arrow = "->" if link.get("direction", "outward") == "outward" else "<-"
    return f"{link.get('type')} {arrow} {link.get('key')}"



def add_link(jira_dir: Path, key: str, link_type: str, target: str, *, direction: str = "outward") -> dict[str, Any]:
    """Stage a new issue link from ``key`` to ``target``.

    ``direction`` follows Jira's own read representation of a link on ``key``:
    "outward" means ``key`` <outward phrase> ``target`` (for Duplicate:
    "SAT-2 duplicates SAT-1"), "inward" the reverse. The link is pushed with
    the issue-edit ``update.issuelinks.add`` operation, which uses the same
    convention, so there is no inward/outward swap to get wrong.
    """
    if is_draft_key(key, jira_dir) or is_draft_key(target, jira_dir):
        raise ShadowError("links on draft issues are not supported; push the draft first")
    if direction not in LINK_DIRECTIONS:
        raise ShadowError(f"link direction must be one of {', '.join(LINK_DIRECTIONS)}")
    if target == key:
        raise ShadowError(f"{key}: cannot link an issue to itself")
    if not link_type.strip():
        raise ShadowError("link type is required")
    raise_if_project_read_only(jira_dir, key)
    shadow = ensure_shadow(jira_dir, key)
    links = shadow.setdefault("links", [])
    if not isinstance(links, list):
        raise ShadowError(f"shadow links for {key} are not a JSON array")
    wanted = {"type": link_type, "direction": direction, "key": target}
    if not any(all(link.get(name) == value for name, value in wanted.items()) for link in shadow_links(shadow)):
        links.append({**wanted, "state": "working"})
    shadow["state"] = "working"
    save_shadow(jira_dir, key, shadow)
    return shadow



def remove_link(jira_dir: Path, key: str, link_type: str, target: str, *, direction: str = "outward") -> dict[str, Any]:
    """Drop a staged (not yet pushed) link. Existing Jira links are not touched."""
    shadow = ensure_shadow(jira_dir, key)
    links = shadow_links(shadow)
    kept = [
        link
        for link in links
        if not (link.get("type") == link_type and link.get("key") == target and link.get("direction") == direction)
    ]
    if len(kept) == len(links):
        raise ShadowError(f"{key}: no staged {link_type} link to {target}")
    shadow["links"] = kept
    shadow["state"] = "working"
    save_shadow(jira_dir, key, shadow)
    return shadow



def existing_link(issue: Any, link: dict[str, Any]) -> bool:
    fields = issue.get("fields") if isinstance(issue, dict) else None
    remote = fields.get("issuelinks") if isinstance(fields, dict) else None
    side = f"{link.get('direction', 'outward')}Issue"
    for item in remote if isinstance(remote, list) else []:
        if not isinstance(item, dict):
            continue
        link_type = item.get("type") if isinstance(item.get("type"), dict) else {}
        other = item.get(side) if isinstance(item.get(side), dict) else {}
        if link_type.get("name") == link.get("type") and other.get("key") == link.get("key"):
            return True
    return False



def push_links(jira_dir: Path, key: str, shadow: dict[str, Any], jira_client: JiraClient) -> None:
    """Add every staged link that Jira doesn't already have, via issue edit."""
    links = shadow_links(shadow)
    if not links:
        return
    try:
        issue = jira_client.get_issue(key, fields="*all")
    except Exception as exc:
        raise ShadowError(f"{key}: could not read current Jira links: {exc}") from exc
    if not isinstance(issue, dict) or not isinstance(issue.get("fields"), dict):
        raise ShadowError(f"{key}: could not read current Jira links")
    for link in links:
        if existing_link(issue, link):
            continue
        side = f"{link.get('direction', 'outward')}Issue"
        update = {"issuelinks": [{"add": {"type": {"name": link.get("type")}, side: {"key": link.get("key")}}}]}
        try:
            jira_client.issue_update(key, fields={}, update=update, notify_users=False)
        except Exception as exc:
            raise ShadowError(f"{key}: could not add link {describe_link(link)}: {exc}") from exc


def delete_comment(jira_dir: Path, key: str, comment_id: str) -> dict[str, Any]:
    """Mark an already-synced remote comment for deletion on the next push.

    Clears any pending edit for the same comment -- a queued delete wins.
    """
    shadow = ensure_shadow(jira_dir, key)
    deletes = shadow.setdefault("commentDeletes", [])
    if not isinstance(deletes, list):
        raise ShadowError(f"shadow commentDeletes for {key} are not a JSON array")
    if comment_id not in deletes:
        deletes.append(comment_id)
    edits = shadow.get("commentEdits")
    if isinstance(edits, dict):
        edits.pop(comment_id, None)
    shadow["state"] = "working"
    save_shadow(jira_dir, key, shadow)
    return shadow


def undelete_comment(jira_dir: Path, key: str, comment_id: str) -> dict[str, Any]:
    """Undo a pending delete-on-push mark for a remote comment."""
    shadow = ensure_shadow(jira_dir, key)
    deletes = shadow.get("commentDeletes")
    if isinstance(deletes, list) and comment_id in deletes:
        deletes.remove(comment_id)
    shadow["state"] = "working"
    save_shadow(jira_dir, key, shadow)
    return shadow


def delete_remote_comment(client: JiraClient, key: str, comment_id: str) -> None:
    """Delete a comment on Jira directly -- atlassian-python-api has no wrapper for this endpoint."""
    url = f"{client.resource_url('issue')}/{key}/comment/{comment_id}"
    client.delete(url)


def set_status_change(
    jira_dir: Path,
    key: str,
    *,
    resolution: str | None = None,
) -> dict[str, Any]:
    raise_if_project_read_only(jira_dir, key)
    shadow = ensure_shadow(jira_dir, key)
    if resolution:
        shadow["statusChange"] = {"resolution": resolution}
    else:
        shadow.pop("statusChange", None)
    shadow["state"] = "working"
    save_shadow(jira_dir, key, shadow)
    return shadow


def commit_shadow(jira_dir: Path, key: str) -> dict[str, Any]:
    if is_draft_key(key, jira_dir):
        return commit_draft(jira_dir, key)
    shadow = load_shadow(jira_dir, key)
    if shadow is None:
        raise ShadowError(f"work item {key} has no local shadow changes")
    shadow["state"] = "committed"
    shadow["committedAt"] = now()
    for item in [*shadow.get("comments", []), *shadow_links(shadow)]:
        if isinstance(item, dict) and item.get("state") == "working":
            item["state"] = "committed"
    save_shadow(jira_dir, key, shadow)
    return shadow


def all_shadow_keys(jira_dir: Path) -> list[str]:
    components = jira_dir / "components"
    if not components.exists():
        return []
    return sorted((path.parent.name for path in components.glob("*/*/shadow.json")), key=issue_key_sort_key)


def shadow_status(jira_dir: Path) -> list[dict[str, Any]]:
    rows = []
    for key in all_shadow_keys(jira_dir):
        shadow = load_shadow(jira_dir, key)
        if shadow is None:
            continue
        fields = shadow.get("fields", {})
        comments = shadow.get("comments", [])
        rows.append(
            {
                "key": key,
                "state": shadow.get("state", "working"),
                "fields": len(fields) if isinstance(fields, dict) else 0,
                "comments": len(comments) if isinstance(comments, list) else 0,
                "links": len(shadow_links(shadow)),
                "baseUpdated": shadow.get("baseUpdated"),
            }
        )
    return rows + draft_status_rows(jira_dir)


def field_value(issue: dict[str, Any], field: str) -> Any:
    fields = issue.get("fields", {})
    if not isinstance(fields, dict):
        return None
    if field == "type":
        field = "issuetype"
    value = fields.get(field)
    if isinstance(value, dict) and "name" in value:
        return value["name"]
    return value


def render_diff(jira_dir: Path, key: str) -> str:
    if is_draft_key(key, jira_dir):
        return render_draft(jira_dir, key)
    shadow = load_shadow(jira_dir, key)
    if shadow is None:
        return f"{key}: no local shadow changes"
    issue = read_json(issue_path(jira_dir, key))
    if not isinstance(issue, dict):
        raise ShadowError(f"local issue file for {key} is not a JSON object")

    lines = [f"{key} ({shadow.get('state', 'working')})"]
    fields = shadow.get("fields", {})
    if isinstance(fields, dict):
        for field in sorted(fields):
            before = json.dumps(field_value(issue, field), indent=2, sort_keys=True).splitlines()
            after = json.dumps(fields[field], indent=2, sort_keys=True).splitlines()
            lines.append(f"\nfield: {field}")
            lines.extend(
                difflib.unified_diff(
                    before,
                    after,
                    fromfile=f"remote/{field}",
                    tofile=f"shadow/{field}",
                    lineterm="",
                )
            )

    comments = shadow.get("comments", [])
    if isinstance(comments, list) and comments:
        lines.append("\ncomments:")
        for comment in comments:
            if isinstance(comment, dict):
                state = comment.get("state", "working")
                lines.append(f"+ [{state}] {comment.get('body', '')}")
    links = shadow_links(shadow)
    if links:
        lines.append("\nlinks:")
        for link in links:
            lines.append(f"+ [{link.get('state', 'working')}] {key} {describe_link(link)}")
    status_change = shadow.get("statusChange", {})
    if isinstance(status_change, dict) and status_change:
        lines.append("\nstatus change:")
        resolution = status_change.get("resolution")
        if resolution:
            lines.append(f"+ resolution: {resolution}")
    return "\n".join(lines)


def unsupported_fields(shadow: dict[str, Any]) -> list[str]:
    fields = shadow.get("fields", {})
    if not isinstance(fields, dict):
        return []
    return sorted(
        field
        for field in fields
        if field not in API_PUSH_FIELDS and field not in TRANSITION_PUSH_FIELDS and not field.startswith("customfield_")
    )


def remote_updated(client: JiraClient, key: str) -> str | None:
    try:
        payload = client.get_issue(key, fields="updated")
    except Exception as exc:
        raise ShadowError(f"could not read remote updated value for {key}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ShadowError(f"could not read remote updated value for {key}")
    return updated_at(payload)


def resolution_payload(client: JiraClient, resolution: str) -> dict[str, str]:
    normalized = resolution.strip().lower()
    try:
        for item in client.get_all_resolutions():
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id") or "")
            item_name = str(item.get("name") or "")
            if normalized in {item_id.lower(), item_name.lower()}:
                return {"id": item_id} if item_id else {"name": item_name}
    except Exception:
        pass
    return {"name": resolution}


def plain_text_adf(value: str) -> dict[str, Any]:
    paragraphs = value.splitlines() or [""]
    return {
        "type": "doc",
        "version": 1,
        "content": [
            {
                "type": "paragraph",
                "content": [{"type": "text", "text": line}] if line else [],
            }
            for line in paragraphs
        ],
    }


def user_payload(jira_dir: Path, value: Any, *, project: str | None = None) -> Any:
    text = str(value).strip()
    if not text or text == "(unassigned)":
        return None
    # The refreshed project-member caches first (meta/<PROJECT>/assignees.json,
    # what the assignee dropdown offers): someone newly added to a project
    # isn't assignee/reporter on any synced issue yet, so the issue scan
    # below can't resolve them -- and an unresolved display name sent as an
    # accountId is rejected by Jira ("Specify a valid value for assignee").
    paths = [jira_dir / "meta" / project / "assignees.json"] if project else sorted(
        (jira_dir / "meta").glob("*/assignees.json")
    )
    for path in paths:
        if not path.exists():
            continue
        cache = read_json(path)
        users = cache.get("assignees") if isinstance(cache, dict) else None
        for user in users if isinstance(users, list) else []:
            if not isinstance(user, dict):
                continue
            account_id = str(user.get("accountId") or "")
            if account_id and text in {account_id, str(user.get("displayName") or "")}:
                return {"accountId": account_id}
    for path in (jira_dir / "components").glob("*/*/issue.json"):
        issue = read_json(path)
        if project and issue_project_key(issue) != project:
            continue
        fields = issue.get("fields") if isinstance(issue, dict) else {}
        if not isinstance(fields, dict):
            continue
        for field in ("assignee", "reporter"):
            user = fields.get(field)
            if not isinstance(user, dict):
                continue
            candidates = {
                str(user.get("accountId") or ""),
                str(user.get("displayName") or ""),
                str(user.get("emailAddress") or ""),
                str(user.get("name") or ""),
            }
            if text in candidates:
                account_id = str(user.get("accountId") or "")
                if account_id:
                    return {"accountId": account_id}
    return {"accountId": text}


def api_field_name(field: str) -> str:
    return "issuetype" if field == "type" else field


def api_field_value(jira_dir: Path, field: str, value: Any, *, project: str | None = None) -> Any:
    if field == "type" and isinstance(value, str):
        return {"name": value}
    if field == "assignee":
        return user_payload(jira_dir, value, project=project)
    return value


def _field_identity(value: Any) -> Any:
    """Normalized, hashable identity for a Jira field value, used to decide
    whether two snapshots of the same field genuinely differ. Prefers a
    stable identifier (id/key/accountId) over a display name -- e.g. a fix
    version renamed between the shadow's base and now is the same version,
    not a conflicting edit, the same reasoning as resolve_fix_version_names
    in view.py."""
    if isinstance(value, dict):
        for id_key in ("id", "key", "accountId", "name", "value"):
            if value.get(id_key) is not None:
                return (id_key, value[id_key])
        return json.dumps(value, sort_keys=True) if value else None
    if isinstance(value, list):
        return frozenset(_field_identity(item) for item in value)
    return value


def conflicting_fields(jira_dir: Path, key: str, shadow: dict[str, Any], remote_issue: dict[str, Any]) -> list[str]:
    """Which of the shadow's own edited fields also changed remotely since
    the shadow's base snapshot -- a genuine edit-vs-edit conflict, as opposed
    to the issue's overall `updated` timestamp moving for an unrelated reason
    (someone else's comment, a linked dependency, an unrelated field, etc.).
    Status/resolution is transition-based, not a plain field diff, and is
    excluded here; new comment additions are always safe to push regardless
    (Jira comments are additive) and are likewise not covered by this check.
    """
    base_issue = read_json(issue_path(jira_dir, key))
    base_fields = base_issue.get("fields") if isinstance(base_issue, dict) else None
    remote_fields = remote_issue.get("fields") if isinstance(remote_issue, dict) else None
    shadow_fields = shadow.get("fields")
    if not isinstance(shadow_fields, dict) or not isinstance(base_fields, dict) or not isinstance(remote_fields, dict):
        return list(shadow_fields) if isinstance(shadow_fields, dict) else []
    conflicts = []
    for field in shadow_fields:
        if field == "status":
            continue
        api_name = api_field_name(field)
        if _field_identity(base_fields.get(api_name)) != _field_identity(remote_fields.get(api_name)):
            conflicts.append(field)
    return conflicts


def update_field_summary(field: str, value: Any) -> str:
    if field == "fixVersions" and isinstance(value, list):
        names = []
        for item in value:
            if isinstance(item, dict):
                name = item.get("name") or item.get("id")
                if name:
                    names.append(str(name))
            elif item:
                names.append(str(item))
        return f"fixVersions={', '.join(names) if names else '(none)'}"
    if field == "parent" and isinstance(value, dict):
        parent = value.get("key") or value.get("id")
        return f"parent={parent}" if parent else "parent=(unknown)"
    if field == "issuetype" and isinstance(value, dict):
        issue_type = value.get("name") or value.get("id")
        return f"type={issue_type}" if issue_type else "type=(unknown)"
    if field == "priority" and isinstance(value, dict):
        priority = value.get("name") or value.get("id")
        return f"priority={priority}" if priority else "priority=(unknown)"
    if field == "assignee" and isinstance(value, dict):
        assignee = value.get("displayName") or value.get("accountId")
        return f"assignee={assignee}" if assignee else "assignee=(unassigned)"
    return f"{field}={json.dumps(value, sort_keys=True)}"


def update_fields_summary(fields: dict[str, Any]) -> str:
    return "; ".join(update_field_summary(field, value) for field, value in sorted(fields.items()))


def jira_update_error(key: str, fields: dict[str, Any], exc: Exception) -> ShadowError:
    names = ", ".join(sorted(fields)) or "(none)"
    values = update_fields_summary(fields)
    detail = f" ({values})" if values else ""
    hint = ""
    if "fixVersions" in fields:
        hint = "; verify the fixVersion exists in Jira and the value matches exactly"
    return ShadowError(f"{key}: Jira update failed for fields [{names}]{detail}: {exc}{hint}")


def shadow_parent_key(shadow: dict[str, Any]) -> str | None:
    fields = shadow.get("fields")
    if not isinstance(fields, dict):
        return None
    parent = fields.get("parent")
    if not isinstance(parent, dict):
        return None
    key = parent.get("key")
    return key if isinstance(key, str) and key else None


def optional_shadow(jira_dir: Path, key: str) -> dict[str, Any] | None:
    issue_path = find_existing_issue(jira_dir / "components", key)
    if issue_path is None:
        return None
    path = issue_path.parent / "shadow.json"
    if not path.exists():
        return None
    value = read_json(path)
    if not isinstance(value, dict):
        raise ShadowError(f"shadow file for {key} is not a JSON object")
    return value


def local_issue_type(jira_dir: Path, key: str) -> str | None:
    issue_path = find_existing_issue(jira_dir / "components", key)
    if issue_path is None:
        return None
    issue = read_json(issue_path)
    fields = issue.get("fields") if isinstance(issue, dict) else {}
    if not isinstance(fields, dict):
        return None
    issue_type = fields.get("issuetype")
    if isinstance(issue_type, dict):
        name = issue_type.get("name")
        return name if isinstance(name, str) and name else None
    return None


def push_dependencies(
    jira_dir: Path, keys: list[str], *, deferred_descriptions: set[str] | None = None,
) -> dict[str, set[str]]:
    selected = set(keys)
    dependencies: dict[str, set[str]] = {key: set() for key in keys}
    descriptions: dict[str, set[str]] = {}
    for key in keys:
        draft = is_draft_key(key, jira_dir)
        shadow = load_draft(jira_dir, key) if draft else load_shadow(jira_dir, key)
        if shadow is None or (not draft and withheld_read_only_changes(jira_dir, key, shadow)):
            continue
        parent_key = _draft_parent(shadow) if draft else shadow_parent_key(shadow)
        if parent_key in selected and parent_key != key:
            dependencies[key].add(parent_key)
        if not draft:
            description = shadow.get("fields", {}).get("description")
            if isinstance(description, str):
                descriptions[key] = _draft_description_references(jira_dir, description) & selected

    # Parent changes must precede child creation. If a parent's description
    # refers back to its new child, send that description in a second pass.
    def depends_on(key: str, target: str) -> bool:
        pending = [key]
        seen: set[str] = set()
        while pending:
            candidate = pending.pop()
            if candidate == target:
                return True
            if candidate not in seen:
                seen.add(candidate)
                pending.extend(dependencies.get(candidate, ()))
        return False

    for key, references in descriptions.items():
        if any(depends_on(reference, key) for reference in references):
            if deferred_descriptions is not None:
                deferred_descriptions.add(key)
        else:
            dependencies[key].update(references)
    return dependencies


def unselected_parent_blocker(jira_dir: Path, key: str, selected: set[str]) -> str | None:
    shadow = load_draft(jira_dir, key) if is_draft_key(key, jira_dir) else load_shadow(jira_dir, key)
    if shadow is None:
        return None
    if not is_draft_key(key, jira_dir) and withheld_read_only_changes(jira_dir, key, shadow):
        return None
    parent_key = _draft_parent(shadow) if is_draft_key(key, jira_dir) else shadow_parent_key(shadow)
    if parent_key is None or parent_key in selected:
        return None
    if is_draft_key(parent_key, jira_dir):
        return f"parent {parent_key} is a draft that has not been pushed yet"
    parent_shadow = optional_shadow(jira_dir, parent_key)
    if parent_shadow is not None:
        return f"parent {parent_key} has unpushed local changes and is not included in this push"
    parent_type = local_issue_type(jira_dir, parent_key)
    if parent_type is None:
        return f"parent {parent_key} is not synced locally, cannot verify it can accept children"
    if parent_type.lower() != "epic":
        return f"parent {parent_key} is {parent_type}, not Epic"
    return None


def order_push_keys(
    jira_dir: Path, keys: list[str], *, deferred_descriptions: set[str] | None = None,
) -> tuple[list[str], dict[str, set[str]]]:
    ordered_input = list(dict.fromkeys(keys))
    dependencies = push_dependencies(jira_dir, ordered_input, deferred_descriptions=deferred_descriptions)
    ordered: list[str] = []
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(key: str) -> None:
        if key in visited:
            return
        if key in visiting:
            return
        visiting.add(key)
        for dependency in sorted(dependencies.get(key, set()), key=issue_key_sort_key):
            visit(dependency)
        visiting.remove(key)
        visited.add(key)
        ordered.append(key)

    for key in ordered_input:
        visit(key)
    return ordered, dependencies


def refreshed_comments(client: JiraClient, key: str, issue: dict[str, Any]) -> Any:
    issue_get_comments = getattr(client, "issue_get_comments", None)
    if callable(issue_get_comments):
        return issue_get_comments(key)
    fields = issue.get("fields")
    if isinstance(fields, dict) and isinstance(fields.get("comment"), dict):
        return fields["comment"]
    return {"comments": []}


def refreshed_attachments(issue: dict[str, Any]) -> Any:
    fields = issue.get("fields")
    if isinstance(fields, dict) and isinstance(fields.get("attachment"), list):
        return fields["attachment"]
    return []


def refresh_local_issue_after_push(
    jira_dir: Path,
    key: str,
    jira_client: JiraClient,
    component_field: str,
    *,
    index_component_fields: ComponentFields = None,
) -> None:
    """Re-fetches one issue after a push/create into the local cache, then
    rebuilds the index. `component_field` picks this issue's folder; the
    rebuild covers every synced project, so pass `index_component_fields`
    (project key -> component field) to derive each issue's component with its
    own project's field -- without it `component_field` is applied to all."""
    try:
        issue = jira_client.get_issue(key, fields="*all", expand="changelog")
    except Exception as exc:
        raise ShadowError(f"{key}: Jira push succeeded but local refresh failed: {exc}") from exc
    if not isinstance(issue, dict):
        raise ShadowError(f"{key}: Jira push succeeded but local refresh returned non-object issue")

    components_dir = jira_dir / "components"
    existing = find_existing_issue(components_dir, key)
    old_dest = existing.parent if existing is not None else None
    component = component_slug(issue, component_field)
    dest = components_dir / component / key

    if old_dest is not None and old_dest != dest and dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True, exist_ok=True)
    write_json(dest / "issue.json", issue)
    write_json(dest / "comments.json", refreshed_comments(jira_client, key, issue))
    write_json(dest / "attachments.json", refreshed_attachments(issue))
    write_json(dest / "sync.json", {"key": key, "component": component, "syncedAt": utc_now()})

    if old_dest is not None and old_dest != dest and old_dest.exists():
        shutil.rmtree(old_dest)
    build_manifest(
        jira_dir,
        {**index_component_fields, issue_project_key(issue) or "": component_field}
        if isinstance(index_component_fields, Mapping)
        else component_field,
    )


COMMENT_SHADOW_KEYS = ("comments", "commentEdits", "commentDeletes")
FIELD_SHADOW_KEYS = ("fields", "statusChange", "links")


def shadow_has_field_changes(shadow: dict[str, Any]) -> bool:
    return any(shadow.get(name) for name in FIELD_SHADOW_KEYS)


def shadow_has_comment_changes(shadow: dict[str, Any]) -> bool:
    comments = shadow.get("comments")
    if isinstance(comments, list) and any(
        isinstance(comment, dict) and comment.get("state") != "pushed" for comment in comments
    ):
        return True
    return bool(shadow.get("commentEdits")) or bool(shadow.get("commentDeletes"))


def withheld_read_only_changes(jira_dir: Path, key: str, shadow: dict[str, Any]) -> str | None:
    """The read-only project key when `shadow` stages field/status changes
    for an issue in a read-only project (which must not be pushed), else None."""
    if not shadow_has_field_changes(shadow):
        return None
    issue = read_json(issue_path(jira_dir, key)) if issue_path(jira_dir, key).exists() else None
    project = issue_project_key(issue) if isinstance(issue, dict) else None
    return project if project and is_project_read_only(jira_dir, project) else None


def comment_only_shadow(shadow: dict[str, Any]) -> dict[str, Any]:
    stripped = {name: value for name, value in shadow.items() if name not in FIELD_SHADOW_KEYS}
    stripped["fields"] = {}
    return stripped


def field_only_shadow(shadow: dict[str, Any]) -> dict[str, Any]:
    stripped = {name: value for name, value in shadow.items() if name not in COMMENT_SHADOW_KEYS}
    stripped["comments"] = []
    return stripped


def push_key(
    jira_dir: Path,
    key: str,
    jira_client: JiraClient,
    *,
    dry_run: bool = False,
    progress: Progress | None = print,
    component_field: str = "components",
    index_component_fields: ComponentFields = None,
    validated_drafts: set[str] | None = None,
    defer_description: bool = False,
) -> str:
    shadow = load_shadow(jira_dir, key)
    if shadow is None:
        return "skipped"

    # Read-only is enforced again here, not only at staging time: a shadow
    # staged while its project was writable must not reach Jira once the
    # project is read-only. Comments stay allowed, so a mixed shadow pushes
    # just its comment changes and keeps the field/status part staged.
    withheld = withheld_read_only_changes(jira_dir, key, shadow)
    if withheld is not None:
        if not shadow_has_comment_changes(shadow):
            raise ShadowError(
                f"{key}: project {withheld} is read-only; staged field/status changes were not pushed "
                "(revert them; comments are still allowed)"
            )
        withheld_shadow = shadow
        shadow = comment_only_shadow(shadow)

    deferred_description = None
    description = shadow.get("fields", {}).get("description")
    if defer_description and isinstance(description, str):
        deferred_description = description
        shadow = {**shadow, "fields": {k: v for k, v in shadow["fields"].items() if k != "description"}}
        description = None
    if isinstance(description, str):
        resolved = _resolve_draft_description(jira_dir, description, pushed_draft_keys(jira_dir))
        unresolved = _draft_description_references(jira_dir, resolved)
        if dry_run:
            unresolved -= validated_drafts or set()
        if unresolved:
            if progress:
                progress(f"{key}: blocked, description references uncreated drafts: {', '.join(sorted(unresolved))}")
            return "blocked"
        # Preserve the staged snapshot on failed pushes and dry runs. Resolve
        # known mappings in the payload shared by every single-issue caller.
        shadow = {**shadow, "fields": {**shadow["fields"], "description": resolved}}

    current_updated = remote_updated(jira_client, key)
    if shadow.get("baseUpdated") != current_updated:
        # The issue changed remotely since this shadow was based -- but that
        # doesn't necessarily conflict with what THIS shadow is pushing (a
        # comment from someone else, a linked dependency, an unrelated field
        # all bump the issue's own `updated` timestamp too). Only block if a
        # field the shadow itself edits also changed remotely; anything else
        # is safe to push as-is and gets reconciled by the post-push refresh
        # below regardless.
        try:
            remote_issue = jira_client.get_issue(key, fields="*all")
        except Exception as exc:
            raise ShadowError(f"could not read remote issue {key} to check for conflicts: {exc}") from exc
        if not isinstance(remote_issue, dict):
            raise ShadowError(f"could not read remote issue {key} to check for conflicts")
        conflicts = conflicting_fields(jira_dir, key, shadow, remote_issue)
        if conflicts:
            if progress:
                progress(f"{key}: blocked, remote changed for {', '.join(conflicts)} since local edits")
            return "blocked"
        if progress:
            progress(f"{key}: remote changed since local edits, but no conflicting fields -- pushing")

    unsupported = unsupported_fields(shadow)
    if unsupported:
        raise ShadowError(
            f"{key} has fields that cannot be pushed yet: {', '.join(unsupported)}. "
            f"Supported push fields: {', '.join(sorted(API_PUSH_FIELDS | TRANSITION_PUSH_FIELDS))}, customfield_*"
        )

    if dry_run:
        if withheld is not None:
            raise ShadowError(
                f"{key}: project {withheld} is read-only; would push only its comment changes "
                "(staged field/status changes would stay staged)"
            )
        if progress:
            progress(f"{key}: would push")
        return "pushed"

    # Links go in before any status transition: a closed issue may no longer
    # be editable, and the common case here is "link as duplicate, then close".
    push_links(jira_dir, key, shadow, jira_client)

    fields = shadow.get("fields", {})
    if isinstance(fields, dict) and fields:
        status = fields.get("status")
        if status:
            try:
                jira_client.issue_transition(key, str(status))
            except Exception as exc:
                raise ShadowError(f"{key}: could not transition to status {status}: {exc}") from exc
            status_change = shadow.get("statusChange", {})
            resolution = status_change.get("resolution") if isinstance(status_change, dict) else None
            if resolution:
                resolution_fields = {"resolution": resolution_payload(jira_client, str(resolution))}
                try:
                    jira_client.update_issue_field(
                        key,
                        resolution_fields,
                        notify_users=False,
                    )
                except Exception as exc:
                    raise jira_update_error(key, resolution_fields, exc) from exc
        project = issue_project_key(read_json(issue_path(jira_dir, key)))
        update_fields = {
            api_field_name(field): api_field_value(jira_dir, field, value, project=project)
            for field, value in fields.items()
            if field != "status" and (field != "parent" or value is not None)
        }
        if fields.get("parent") is None and "parent" in fields:
            jira_client.issue_update(
                key,
                fields={},
                update={"parent": [{"set": {"none": True}}]},
                notify_users=False,
            )
        if update_fields:
            try:
                jira_client.update_issue_field(key, update_fields, notify_users=False)
            except Exception as exc:
                raise jira_update_error(key, update_fields, exc) from exc
            if "description" in update_fields:
                # A confirmed explicit replacement supersedes the old template.
                # Keep it queued if the update raises or is only a dry run.
                pending = _pending_draft_descriptions(jira_dir)
                if key in pending:
                    del pending[key]
                    write_json(drafts_dir(jira_dir) / "_descriptions.json", pending)

    comments = shadow.get("comments", [])
    if isinstance(comments, list):
        for comment in comments:
            if isinstance(comment, dict) and comment.get("state") != "pushed":
                try:
                    jira_client.issue_add_comment(key, str(comment.get("body", "")))
                except Exception as exc:
                    raise ShadowError(f"{key}: could not add comment: {exc}") from exc

    comment_edits = shadow.get("commentEdits", {})
    if isinstance(comment_edits, dict):
        for comment_id, body in comment_edits.items():
            try:
                jira_client.issue_edit_comment(key, str(comment_id), str(body))
            except Exception as exc:
                raise ShadowError(f"{key}: could not edit comment {comment_id}: {exc}") from exc

    comment_deletes = shadow.get("commentDeletes", [])
    if isinstance(comment_deletes, list):
        for comment_id in comment_deletes:
            try:
                delete_remote_comment(jira_client, key, str(comment_id))
            except Exception as exc:
                raise ShadowError(f"{key}: could not delete comment {comment_id}: {exc}") from exc

    if deferred_description is not None:
        # Retain the cached baseline until the description is sent. Refreshing
        # after a promotion here could erase an intervening description conflict.
        remaining = {
            name: value for name, value in shadow.items()
            if name not in FIELD_SHADOW_KEYS + COMMENT_SHADOW_KEYS
        }
        remaining.update(fields={"description": deferred_description}, comments=[])
        save_shadow(jira_dir, key, remaining)
        if progress:
            progress(f"{key}: pushed prerequisites; description stays staged until child creation")
        return "pushed"

    refresh_local_issue_after_push(
        jira_dir, key, jira_client, component_field, index_component_fields=index_component_fields
    )
    if withheld is not None:
        save_shadow(jira_dir, key, field_only_shadow(withheld_shadow))
        raise ShadowError(
            f"{key}: comments pushed, but project {withheld} is read-only; "
            "staged field/status changes were not pushed and remain staged"
        )
    delete_shadow(jira_dir, key)
    if progress:
        progress(f"{key}: pushed")
    return "pushed"


def push_shadows(
    jira_dir: Path,
    keys: list[str],
    jira_client: JiraClient,
    *,
    dry_run: bool = False,
    progress: Progress | None = print,
    component_field: str = "components",
    component_field_for: Callable[[str], str] | None = None,
    index_component_fields: ComponentFields = None,
) -> PushResult:
    """Push drafts and shadows in a shared parent and description dependency order.

    Per-issue component fields and project-specific index mappings are preserved.
    Dry runs carry successful draft validation in memory without rewriting files.
    """
    pending_descriptions = _pending_draft_descriptions(jira_dir)
    requested = list(keys) if keys else list(dict.fromkeys(
        all_draft_keys(jira_dir) + all_shadow_keys(jira_dir) + list(pending_descriptions)
    ))
    aliases = {entry["draftKey"]: key for key, entry in pending_descriptions.items()}
    requested = list(dict.fromkeys(
        aliases.get(key.upper(), key.upper()) if is_draft_key(key, jira_dir) else key
        for key in requested
    ))
    deferred_descriptions: set[str] = set()
    selected, dependencies = order_push_keys(jira_dir, [
        key for key in requested
        if key not in pending_descriptions or optional_shadow(jira_dir, key) is not None
    ], deferred_descriptions=deferred_descriptions)
    selected_set = set(selected)
    pushed = skipped = blocked = failed = 0
    errors: list[str] = []
    results: dict[str, str] = {}
    validated_drafts: dict[str, str] = {}
    total = len(selected)
    for index, key in enumerate(selected, start=1):
        unmet = sorted(
            (dependency for dependency in dependencies.get(key, set()) if results.get(dependency) != "pushed"),
            key=issue_key_sort_key,
        )
        blocker = unselected_parent_blocker(jira_dir, key, selected_set)
        if unmet or blocker:
            blocked += 1
            results[key] = "blocked"
            if progress:
                detail = f"dependency did not push: {', '.join(unmet)}" if unmet else blocker
                progress(f"{key}: blocked, {detail}")
            continue
        if is_draft_key(key, jira_dir):
            result = push_drafts(
                jira_dir, [key], jira_client, dry_run=dry_run, progress=progress,
                component_field=component_field, index_component_fields=index_component_fields,
                validated_parents=validated_drafts,
                finalize_descriptions=False,
            )
            pushed += result.pushed
            skipped += result.skipped
            blocked += result.blocked
            failed += result.failed
            errors.extend(result.errors)
            status = "pushed" if result.pushed and not (result.failed or result.blocked) else "failed"
            results[key] = status
            if dry_run and status == "pushed":
                validated_drafts[key] = key
            continue
        if progress:
            progress(f"{key}: pushing ({index}/{total})")
        try:
            status = push_key(
                jira_dir, key, jira_client, dry_run=dry_run, progress=progress,
                component_field=component_field_for(key) if component_field_for else component_field,
                index_component_fields=index_component_fields,
                validated_drafts=set(validated_drafts),
                defer_description=key in deferred_descriptions,
            )
        except ShadowError as exc:
            failed += 1
            errors.append(str(exc))
            results[key] = "failed"
            if progress:
                progress(f"{key}: failed: {exc}")
            continue
        if status == "pushed":
            pushed += 1
        elif status == "blocked":
            blocked += 1
        else:
            skipped += 1
        results[key] = status
    for key in selected:
        if key not in deferred_descriptions or results.get(key) != "pushed":
            continue
        try:
            status = push_key(
                jira_dir, key, jira_client, dry_run=dry_run, progress=progress,
                component_field=component_field_for(key) if component_field_for else component_field,
                index_component_fields=index_component_fields,
                validated_drafts=set(validated_drafts),
            )
        except ShadowError as exc:
            status = "failed"
            failed += 1
            errors.append(str(exc))
            if progress:
                progress(f"{key}: failed: {exc}")
        if status != "pushed":
            pushed -= 1
            if status == "blocked":
                blocked += 1
            elif status == "skipped":
                skipped += 1
        results[key] = status

    descriptions = _push_draft_descriptions(
        jira_dir, set(requested), jira_client, dry_run=dry_run, progress=progress,
        component_field=component_field, index_component_fields=index_component_fields,
        shadow_results=results,
    )
    return PushResult(
        pushed=pushed + descriptions.pushed, skipped=skipped,
        blocked=blocked + descriptions.blocked, failed=failed + descriptions.failed,
        errors=tuple(errors) + descriptions.errors,
    )


DRAFT_PREFIX = "DRAFT-"



DRAFT_FIELDS = {
    "type",
    "summary",
    "description",
    "component",
    "priority",
    "parent",
    "fixVersion",
    "labels",
    "assignee",
}



_DRAFT_REQUIRED = ("type", "summary")



DRAFT_FIELD_ORDER = ("type", "summary", "parent", "component", "priority", "fixVersion", "labels", "assignee", "description")



def is_draft_key(key: str, jira_dir: Path | None = None) -> bool:
    if not (key.upper().startswith(DRAFT_PREFIX) and key[len(DRAFT_PREFIX):].isdigit()):
        return False
    # Synced Jira identities take precedence over the local placeholder syntax.
    return jira_dir is None or find_existing_issue(jira_dir / "components", key.upper()) is None



def drafts_dir(jira_dir: Path) -> Path:
    return jira_dir / "drafts"



def draft_path(jira_dir: Path, key: str) -> Path:
    return drafts_dir(jira_dir) / f"{key.upper()}.json"



def _next_draft_key(jira_dir: Path) -> str:
    counter_path = drafts_dir(jira_dir) / "_next.json"
    counter = read_json(counter_path) if counter_path.exists() else {}
    stored = counter.get("next") if isinstance(counter, dict) else None
    existing = [int(key[len(DRAFT_PREFIX):]) for key in all_draft_keys(jira_dir)]
    number = max([stored if isinstance(stored, int) else 1, *(n + 1 for n in existing)])
    while not is_draft_key(f"{DRAFT_PREFIX}{number}", jira_dir):
        number += 1
    write_json(counter_path, {"next": number + 1})
    return f"{DRAFT_PREFIX}{number}"



def all_draft_keys(jira_dir: Path) -> list[str]:
    directory = drafts_dir(jira_dir)
    if not directory.exists():
        return []
    return sorted(
        (path.stem for path in directory.glob(f"{DRAFT_PREFIX}*.json") if is_draft_key(path.stem)),
        key=issue_key_sort_key,
    )



def load_draft(jira_dir: Path, key: str) -> dict[str, Any] | None:
    path = draft_path(jira_dir, key)
    if not path.exists():
        return None
    value = read_json(path)
    if not isinstance(value, dict):
        raise ShadowError(f"draft file for {key} is not a JSON object")
    return value



def require_draft(jira_dir: Path, key: str) -> dict[str, Any]:
    draft = load_draft(jira_dir, key)
    if draft is None:
        raise ShadowError(f"draft {key} does not exist")
    return draft



def save_draft(jira_dir: Path, draft: dict[str, Any]) -> None:
    draft["updatedAt"] = now()
    write_json(draft_path(jira_dir, str(draft["key"])), draft)



def _clean_draft_fields(fields: dict[str, Any]) -> dict[str, Any]:
    unknown = sorted(set(fields) - DRAFT_FIELDS)
    if unknown:
        raise ShadowError(
            f"draft fields not supported: {', '.join(unknown)}. Supported: {', '.join(sorted(DRAFT_FIELDS))}"
        )
    cleaned: dict[str, Any] = {}
    for field, value in fields.items():
        if value is None or value == "" or value == []:
            continue
        if field == "labels":
            if isinstance(value, str):
                value = [part.strip() for part in value.split(",") if part.strip()]
            if not isinstance(value, list):
                raise ShadowError("draft labels must be a list or a comma-separated string")
            value = [str(item) for item in value]
        elif field == "parent" and isinstance(value, dict):
            value = value.get("key")
        if field != "labels":
            value = str(value).strip()
            if not value:
                continue
            if field == "parent" and is_draft_key(value):
                value = value.upper()
        cleaned[field] = value
    return cleaned



def create_draft(
    jira_dir: Path,
    *,
    project: str,
    fields: dict[str, Any],
    component_field: str = "components",
    placement: dict[str, Any] | None = None,
) -> dict[str, Any]:
    project = project.strip().upper()
    if not project:
        raise ShadowError("a draft needs a project")
    if is_project_read_only(jira_dir, project):
        raise ShadowError(f"cannot draft an issue: project {project} is read-only")
    cleaned = _clean_draft_fields(fields)
    missing = [field for field in _DRAFT_REQUIRED if field not in cleaned]
    if missing:
        raise ShadowError(f"a draft needs {' and '.join(missing)}")
    parent = cleaned.get("parent")
    if isinstance(parent, str) and is_draft_key(parent, jira_dir) and load_draft(jira_dir, parent) is None:
        raise ShadowError(f"parent {parent} is not an existing draft")
    drafts_dir(jira_dir).mkdir(parents=True, exist_ok=True)
    draft = {
        "key": _next_draft_key(jira_dir),
        "project": project,
        "componentField": component_field,
        "state": "working",
        "fields": cleaned,
        "createdAt": now(),
        "updatedAt": now(),
    }
    if placement is not None:
        draft["placement"] = dict(placement)
    save_draft(jira_dir, draft)
    return draft



def set_draft_field(jira_dir: Path, key: str, field: str, value: Any) -> dict[str, Any]:
    draft = require_draft(jira_dir, key)
    if is_project_read_only(jira_dir, str(draft["project"])):
        raise ShadowError(f"project {draft['project']} is read-only")
    cleaned = _clean_draft_fields({field: value})
    fields = draft.setdefault("fields", {})
    if field in cleaned:
        if field == "parent" and cleaned[field] == str(draft["key"]):
            raise ShadowError(f"{key} cannot be its own parent")
        if field == "parent" and is_draft_key(cleaned[field], jira_dir) and load_draft(jira_dir, cleaned[field]) is None:
            raise ShadowError(f"parent {cleaned[field]} is not an existing draft")
        fields[field] = cleaned[field]
    elif field in _DRAFT_REQUIRED:
        raise ShadowError(f"{key}: {field} cannot be empty")
    else:
        fields.pop(field, None)
    draft["state"] = "working"
    save_draft(jira_dir, draft)
    return draft



def unset_draft_field(jira_dir: Path, key: str, field: str) -> dict[str, Any]:
    if field in _DRAFT_REQUIRED:
        raise ShadowError(f"{key}: {field} is required on a draft and cannot be unset")
    draft = require_draft(jira_dir, key)
    if is_project_read_only(jira_dir, str(draft["project"])):
        raise ShadowError(f"project {draft['project']} is read-only")
    draft.setdefault("fields", {}).pop(field, None)
    draft["state"] = "working"
    save_draft(jira_dir, draft)
    return draft



def commit_draft(jira_dir: Path, key: str) -> dict[str, Any]:
    draft = require_draft(jira_dir, key)
    draft["state"] = "committed"
    draft["committedAt"] = now()
    save_draft(jira_dir, draft)
    return draft



def discard_draft(jira_dir: Path, key: str) -> None:
    """Delete a draft. Refused while another draft still names it as parent,
    so discarding can't orphan a child that would then push with a dangling
    DRAFT-n parent."""
    require_draft(jira_dir, key)
    children = [
        child for child in all_draft_keys(jira_dir) if _draft_parent(load_draft(jira_dir, child)) == key.upper()
    ]
    if children:
        raise ShadowError(f"{key} is the parent of draft(s) {', '.join(children)}; change or discard them first")
    draft_path(jira_dir, key).unlink()



def _draft_parent(draft: dict[str, Any] | None) -> str | None:
    fields = draft.get("fields") if isinstance(draft, dict) else None
    parent = fields.get("parent") if isinstance(fields, dict) else None
    return parent if isinstance(parent, str) and parent else None



def draft_status_rows(jira_dir: Path) -> list[dict[str, Any]]:
    rows = []
    for key in all_draft_keys(jira_dir):
        draft = load_draft(jira_dir, key)
        if draft is None:
            continue
        fields = draft.get("fields") if isinstance(draft.get("fields"), dict) else {}
        rows.append(
            {
                "key": key,
                "state": draft.get("state", "working"),
                "fields": len(fields),
                "comments": 0,
                "baseUpdated": None,
                "draft": True,
                "project": draft.get("project"),
                "type": fields.get("type"),
                "summary": fields.get("summary"),
                "parent": fields.get("parent"),
            }
        )
    return rows



def render_draft(jira_dir: Path, key: str) -> str:
    draft = require_draft(jira_dir, key)
    fields = draft.get("fields") if isinstance(draft.get("fields"), dict) else {}
    lines = [f"{draft['key']} (new {draft.get('project')} issue, {draft.get('state', 'working')})"]
    placement = draft.get("placement")
    if isinstance(placement, dict):
        lines.append(f"+ board placement: {placement.get('boardId')} / {placement.get('scope')}")
    for field in DRAFT_FIELD_ORDER:
        if field not in fields:
            continue
        value = fields[field]
        if field == "labels":
            value = ", ".join(value)
        if field == "description":
            lines.append("+ description:")
            lines.extend(f"+   {line}" for line in str(value).splitlines())
        else:
            lines.append(f"+ {field}: {value}")
    return "\n".join(lines)



def pushed_draft_keys(jira_dir: Path) -> dict[str, str]:
    """DRAFT-n -> real Jira key for every draft already pushed, so a child
    pushed later (in a separate push) can still resolve its draft parent."""
    path = drafts_dir(jira_dir) / "_pushed.json"
    value = read_json(path) if path.exists() else {}
    return {str(k): str(v) for k, v in value.items()} if isinstance(value, dict) else {}



def _record_pushed_draft(jira_dir: Path, draft_key: str, real_key: str) -> None:
    mapping = pushed_draft_keys(jira_dir)
    mapping[draft_key] = real_key
    write_json(drafts_dir(jira_dir) / "_pushed.json", mapping)


_DRAFT_DESCRIPTION_KEY = re.compile(r"(?<![\w-])DRAFT-\d+(?![\w-])")


def _resolve_draft_description(jira_dir: Path, description: str, mapping: dict[str, str]) -> str:
    return _DRAFT_DESCRIPTION_KEY.sub(
        lambda match: mapping.get(match[0], match[0]) if is_draft_key(match[0], jira_dir) else match[0],
        description,
    )


def _draft_description_references(jira_dir: Path, description: str) -> set[str]:
    return {key for key in _DRAFT_DESCRIPTION_KEY.findall(description) if is_draft_key(key, jira_dir)}


def _pending_draft_descriptions(jira_dir: Path) -> dict[str, Any]:
    path = drafts_dir(jira_dir) / "_descriptions.json"
    pending = read_json(path) if path.exists() else {}
    if not isinstance(pending, dict):
        raise ShadowError("pending draft descriptions file is not a JSON object")
    return pending


def pending_description_corrections(jira_dir: Path) -> list[dict[str, Any]]:
    """Queued corrections and their current targets, including unsynced creations."""
    mapping = pushed_draft_keys(jira_dir)
    return [
        {
            **entry, "key": key,
            "resolvedDescription": _resolve_draft_description(jira_dir, entry["description"], mapping),
        }
        for key, entry in sorted(_pending_draft_descriptions(jira_dir).items(), key=lambda pair: issue_key_sort_key(pair[0]))
    ]


def _push_draft_descriptions(
    jira_dir: Path, selected: set[str], jira_client: JiraClient, *,
    dry_run: bool, progress: Progress | None, component_field: str,
    index_component_fields: ComponentFields,
    shadow_results: Mapping[str, str] | None = None,
) -> PushResult:
    """Finish description references after all selected drafts have identities.

    Keep the last confirmed remote description on disk until every reference
    resolves. A retry can confirm an ambiguous update without recreating issues
    or overwriting a description somebody edited in Jira in the meantime.
    """
    pending = _pending_draft_descriptions(jira_dir)
    mapping = pushed_draft_keys(jira_dir)
    pushed = blocked = failed = 0
    errors: list[str] = []
    for key, entry in list(pending.items()):
        if key not in selected and entry["draftKey"] not in selected:
            continue
        shadow_status = (shadow_results or {}).get(key)
        if optional_shadow(jira_dir, key) is not None and not (dry_run and shadow_status == "pushed"):
            # A blocked or failed shadow still owns the cached conflict
            # baseline. Neither a correction nor its refresh may replace it.
            if shadow_status not in {"blocked", "failed"}:
                blocked += 1
            if progress:
                progress(f"{key}: description correction deferred, unpushed local changes remain")
            continue
        original = entry["description"]
        resolved = _resolve_draft_description(jira_dir, original, mapping)
        unresolved = sorted(_draft_description_references(jira_dir, resolved))
        if is_project_read_only(jira_dir, entry["project"]):
            blocked += 1
            if progress:
                progress(f"{key}: description references pending, project is read-only")
            continue
        if dry_run:
            if entry["draftKey"] not in selected and shadow_status != "pushed":
                pushed += 1
            if progress:
                progress(f"{key}: would resolve draft references in description")
            continue
        try:
            if resolved != original:
                remote = jira_client.get_issue(key, fields="*all")
                current = remote["fields"].get("description")
                expected = [original, resolved]
                attempted = entry.get("attemptedDescription")
                if isinstance(attempted, str):
                    expected.append(attempted)
                if current not in expected:
                    raise ShadowError("description changed in Jira; pending replacement was not applied")
                if current != resolved:
                    # Save the exact payload before sending: a connection error
                    # can hide a successful partial replacement, and more draft
                    # mappings may become available before the next retry.
                    entry["description"] = current
                    entry["attemptedDescription"] = resolved
                    write_json(drafts_dir(jira_dir) / "_descriptions.json", pending)
                    jira_client.update_issue_field(key, {"description": resolved}, notify_users=False)
                entry["description"] = resolved
                entry.pop("attemptedDescription", None)
            if unresolved:
                blocked += 1
                if progress:
                    progress(f"{key}: description references pending: {', '.join(unresolved)}")
            else:
                del pending[key]
                if entry["draftKey"] not in selected and shadow_status != "pushed":
                    pushed += 1
                if progress:
                    progress(f"{key}: resolved draft references in description")
            write_json(drafts_dir(jira_dir) / "_descriptions.json", pending)
        except Exception as exc:
            failed += 1
            error = f"{key}: description reference update failed (kept for retry): {exc}"
            errors.append(error)
            if progress:
                progress(error)
            continue
        if resolved != original and optional_shadow(jira_dir, key) is None:
            try:
                refresh_local_issue_after_push(
                    jira_dir, key, jira_client, entry.get("componentField") or component_field,
                    index_component_fields=index_component_fields,
                )
            except ShadowError as exc:
                if progress:
                    progress(str(exc))
    return PushResult(pushed=pushed, skipped=0, blocked=blocked, failed=failed, errors=tuple(errors))



def _rewrite_draft_references(jira_dir: Path, draft_key: str, real_key: str) -> None:
    for key in all_draft_keys(jira_dir):
        draft = load_draft(jira_dir, key)
        if draft is not None:
            changed = False
            if _draft_parent(draft) == draft_key:
                draft["fields"]["parent"] = real_key
                changed = True
            description = draft["fields"].get("description")
            if isinstance(description, str):
                resolved = _resolve_draft_description(jira_dir, description, {draft_key: real_key})
                if resolved != description:
                    draft["fields"]["description"] = resolved
                    changed = True
            if changed:
                save_draft(jira_dir, draft)
    for key in all_shadow_keys(jira_dir):
        shadow = load_shadow(jira_dir, key)
        if shadow is not None:
            changed = False
            if shadow_parent_key(shadow) == draft_key:
                shadow["fields"]["parent"] = {"key": real_key}
                changed = True
            description = shadow.get("fields", {}).get("description")
            if isinstance(description, str):
                resolved = _resolve_draft_description(jira_dir, description, {draft_key: real_key})
                if resolved != description:
                    shadow["fields"]["description"] = resolved
                    changed = True
            if changed:
                save_shadow(jira_dir, key, shadow)



def _draft_dependencies(jira_dir: Path, keys: list[str]) -> dict[str, str | None]:
    """Each selected draft's draft parent (if its parent is itself a draft)."""
    return {key: (p if (p := _draft_parent(load_draft(jira_dir, key))) and is_draft_key(p) else None) for key in keys}



def _order_drafts(jira_dir: Path, keys: list[str]) -> list[str]:
    parents = _draft_dependencies(jira_dir, keys)
    ordered: list[str] = []
    visiting: set[str] = set()

    def visit(key: str) -> None:
        if key in ordered or key in visiting:
            return
        visiting.add(key)
        parent = parents.get(key)
        if parent in parents:
            visit(parent)
        visiting.discard(key)
        ordered.append(key)

    for key in keys:
        visit(key)
    return ordered



def _draft_create_fields(
    jira_dir: Path,
    draft: dict[str, Any],
    jira_client: Any,
    *,
    parent: str | None,
    component_field: str,
    type_fields_cache: dict[str, dict[str, dict[str, object]]],
    reporter_cache: dict[str, Any],
) -> tuple[dict[str, object], dict[str, object]]:
    """(create payload, fields to set right after create).

    Jira's create screen for a type can omit a field its edit screen still
    allows -- e.g. a Task that can't take a fix version on create but
    routinely gets one afterwards. Those optional fields are left out of the
    create payload and returned separately for a follow-up update instead of
    failing the whole draft. Parent and the required fields can't be
    deferred: a missing parent slot still fails here.
    """
    from .issue import (
        IssueError,
        build_create_fields,
        fetch_issue_type_fields,
        issue_component_value,
        resolve_reporter,
    )

    project = str(draft.get("project") or "")
    fields = draft.get("fields") if isinstance(draft.get("fields"), dict) else {}
    issue_type = str(fields.get("type") or "")
    try:
        if project not in type_fields_cache:
            type_fields_cache[project] = fetch_issue_type_fields(jira_client, project)
        type_fields = type_fields_cache[project]
        matched = next((name for name in type_fields if name.lower() == issue_type.lower()), None)
        if matched is None:
            raise IssueError(f"issue type {issue_type} is not available for project {project}")
        create_fields = type_fields[matched]
        reporter = None
        if "reporter" in create_fields:
            if "reporter" not in reporter_cache:
                reporter_cache["reporter"] = resolve_reporter(jira_client)
            reporter = reporter_cache["reporter"]
        assignee = fields.get("assignee")
        effective_component_field = str(draft.get("componentField") or component_field)
        # draft field -> (Jira field id, API value) for every optional field
        # that may be deferred when the create screen lacks it.
        optional: dict[str, tuple[str, object]] = {}
        if fields.get("component"):
            optional["component"] = (
                effective_component_field,
                issue_component_value(effective_component_field, str(fields["component"])),
            )
        if fields.get("priority"):
            optional["priority"] = ("priority", {"name": fields["priority"]})
        if fields.get("fixVersion"):
            optional["fixVersion"] = ("fixVersions", [{"name": fields["fixVersion"]}])
        if fields.get("labels"):
            optional["labels"] = ("labels", fields["labels"])
        if assignee:
            optional["assignee"] = ("assignee", user_payload(jira_dir, assignee, project=project))
        deferred = {
            jira_field: value for jira_field, value in optional.values() if jira_field not in create_fields
        }
        on_create = {name for name, (jira_field, _) in optional.items() if jira_field in create_fields}
        payload = build_create_fields(
            project=project,
            issue_type=matched,
            summary=str(fields.get("summary") or ""),
            description=str(fields.get("description") or ""),
            component_field=effective_component_field,
            component=fields.get("component") if "component" in on_create else None,
            parent=parent,
            priority=fields.get("priority") if "priority" in on_create else None,
            fix_version=fields.get("fixVersion") if "fixVersion" in on_create else None,
            labels=fields.get("labels") if "labels" in on_create else None,
            assignee=optional["assignee"][1] if "assignee" in on_create else None,  # type: ignore[arg-type]
            create_fields=create_fields,
            reporter=reporter,
        )
        return payload, deferred
    except IssueError as exc:
        raise ShadowError(f"{draft.get('key')}: {exc}") from exc



def push_drafts(
    jira_dir: Path,
    keys: list[str],
    jira_client: Any,
    *,
    dry_run: bool = False,
    progress: Progress | None = print,
    component_field: str = "components",
    index_component_fields: ComponentFields = None,
    validated_parents: dict[str, str] | None = None,
    finalize_descriptions: bool = True,
) -> PushResult:
    """Create every selected draft in Jira, parents before children.

    A child whose draft parent failed, was blocked, or isn't selected (and
    wasn't pushed earlier) is blocked rather than created without its parent.
    On dry run nothing is created: each draft's create payload is built
    against Jira's live create metadata (read-only calls) to validate it.
    """
    from .issue import IssueError, create_issue

    selected = _order_drafts(jira_dir, [key.upper() for key in dict.fromkeys(keys)])
    pushed = skipped = blocked = failed = 0
    errors: list[str] = []
    created: dict[str, str] = dict(validated_parents or {})
    type_fields_cache: dict[str, dict[str, dict[str, object]]] = {}
    reporter_cache: dict[str, Any] = {}
    previously_pushed = pushed_draft_keys(jira_dir)
    total = len(selected)
    for index, key in enumerate(selected, start=1):
        draft = load_draft(jira_dir, key)
        if draft is None:
            skipped += 1
            if progress:
                progress(f"{key}: skipped, no such draft")
            continue
        project = str(draft.get("project") or "")
        if is_project_read_only(jira_dir, project):
            blocked += 1
            if progress:
                progress(f"{key}: blocked, project {project} is read-only")
            continue
        parent = _draft_parent(draft)
        if parent and is_draft_key(parent, jira_dir):
            if parent in created:
                parent = created[parent]
            elif parent in previously_pushed:
                parent = previously_pushed[parent]
            else:
                blocked += 1
                if progress:
                    progress(f"{key}: blocked, draft parent {parent} was not created")
                continue
        if progress:
            progress(f"{key}: {'validating' if dry_run else 'creating'} ({index}/{total})")
        try:
            description = draft.get("fields", {}).get("description")
            if isinstance(description, str):
                draft["fields"]["description"] = _resolve_draft_description(
                    jira_dir, description, pushed_draft_keys(jira_dir),
                )
            create_fields, deferred = _draft_create_fields(
                jira_dir,
                draft,
                jira_client,
                parent=parent,
                component_field=component_field,
                type_fields_cache=type_fields_cache,
                reporter_cache=reporter_cache,
            )
            if dry_run:
                created[key] = key  # placeholder: lets this draft's children validate too
                pushed += 1
                if progress:
                    progress(f"{key}: would create {project} {draft['fields'].get('type')}: {draft['fields'].get('summary')}")
                    if deferred:
                        progress(f"{key}: would set {', '.join(sorted(deferred))} after create (not on the create screen)")
                continue
            try:
                real_key = create_issue(jira_client, create_fields)
            except IssueError as exc:
                raise ShadowError(f"{key}: {exc}") from exc
        except ShadowError as exc:
            failed += 1
            errors.append(str(exc))
            if progress:
                progress(f"{key}: failed: {exc}")
            continue
        created[key] = real_key
        _record_pushed_draft(jira_dir, key, real_key)
        description = create_fields.get("description")
        if isinstance(description, str) and _draft_description_references(jira_dir, description):
            pending = _pending_draft_descriptions(jira_dir)
            pending[real_key] = {
                "draftKey": key, "project": project, "description": description,
                "componentField": str(draft.get("componentField") or component_field),
            }
            write_json(drafts_dir(jira_dir) / "_descriptions.json", pending)
        draft_path(jira_dir, key).unlink()
        _rewrite_draft_references(jira_dir, key, real_key)
        pushed += 1
        if progress:
            progress(f"{key}: created {real_key}")
        if deferred:
            try:
                jira_client.update_issue_field(real_key, deferred, notify_users=False)
                if progress:
                    progress(f"{real_key}: set {', '.join(sorted(deferred))} after create")
            except Exception as exc:  # noqa: BLE001 -- the issue exists; report, don't undo
                error = f"{key}: created {real_key}, but setting {', '.join(sorted(deferred))} failed: {exc}"
                failed += 1
                errors.append(error)
                if progress:
                    progress(error)
        placement = draft.get("placement")
        if isinstance(placement, dict):
            from .metadata import move_issue_to_backlog, move_issue_to_board, refresh_boards_api

            try:
                if placement.get("scope") == "backlog":
                    move_issue_to_backlog(jira_client, placement.get("boardId"), real_key)
                elif placement.get("scope") == "active":
                    move_issue_to_board(jira_client, placement.get("boardId"), real_key)
                else:
                    raise ShadowError("invalid saved board scope")
                refresh_boards_api(jira_dir, project, jira_client, str(draft.get("componentField") or component_field))
            except Exception as exc:
                failed += 1
                error = f"{key}: created {real_key}, but board placement failed: {exc}"
                errors.append(error)
                if progress:
                    progress(error)
        try:
            refresh_local_issue_after_push(
                jira_dir, real_key, jira_client, str(draft.get("componentField") or component_field),
                index_component_fields=index_component_fields,
            )
        except ShadowError as exc:
            # The issue exists in Jira now; only the local copy is missing,
            # and the next sync picks it up. Not a failed push.
            if progress:
                progress(f"{key}: created {real_key}, but local refresh failed: {exc}")
    if finalize_descriptions:
        descriptions = _push_draft_descriptions(
            jira_dir, set(selected), jira_client, dry_run=dry_run, progress=progress,
            component_field=component_field, index_component_fields=index_component_fields,
        )
        blocked += descriptions.blocked
        failed += descriptions.failed
        errors.extend(descriptions.errors)
    return PushResult(pushed=pushed, skipped=skipped, blocked=blocked, failed=failed, errors=tuple(errors))

