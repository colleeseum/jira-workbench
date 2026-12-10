from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from jira_workbench.config import ProjectSettings
from jira_workbench.metadata import write_project_registry
from jira_workbench.shadow import (
    ShadowError,
    add_comment,
    add_link,
    remove_link,
    commit_shadow,
    conflicting_fields,
    delete_comment,
    edit_comment,
    load_shadow,
    push_shadows,
    remove_local_comment,
    render_diff,
    set_status_change,
    set_field,
    shadow_path,
    shadow_status,
    undelete_comment,
    unset_field,
)
from jira_workbench.sync import SyncConfig, read_json, sync_project, write_json
from test_sync import FakeJiraClient


class PushJiraClient:
    def __init__(self, updated: str | dict[str, str]) -> None:
        self.updated = updated
        self.add_comment_calls: list[tuple[str, str]] = []
        self.edit_comment_calls: list[tuple[str, str, str]] = []
        self.deleted_paths: list[str] = []
        self.issue_update_calls: list[tuple[str, dict[str, Any], dict[Any, Any] | None, bool | None]] = []
        self.refreshed_comments: dict[str, Any] = {}
        self.refreshed_issues: dict[str, Any] = {}
        self.transition_calls: list[tuple[str, str]] = []
        self.update_calls: list[tuple[str, dict[str, Any], bool]] = []

    def get_issue(self, issue_id_or_key: str, fields: str | list | tuple | set | None = None, **kwargs: Any) -> Any:
        updated = self.updated.get(issue_id_or_key) if isinstance(self.updated, dict) else self.updated
        if fields == "*all":
            return self.refreshed_issues.get(
                issue_id_or_key,
                {
                    "key": issue_id_or_key,
                    "fields": {
                        "updated": f"{updated}-refreshed",
                        "summary": f"Refreshed {issue_id_or_key}",
                        "components": [{"name": "api-team"}],
                        "customfield_10071": {"value": "helm-chart"},
                    },
                },
            )
        return {"key": issue_id_or_key, "fields": {"updated": updated}}

    def get_all_resolutions(self) -> list[dict[str, str]]:
        return [
            {"id": "10000", "name": "Done"},
            {"id": "10001", "name": "Won't Do"},
        ]

    def issue_get_comments(self, issue_id: str) -> Any:
        return self.refreshed_comments.get(issue_id, {"comments": []})

    def issue_transition(self, issue_key: str, status: str) -> None:
        self.transition_calls.append((issue_key, status))

    def issue_update(
        self,
        issue_key: str,
        fields: str | dict[str, Any],
        update: dict[Any, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        self.issue_update_calls.append(
            (issue_key, fields if isinstance(fields, dict) else {"fields": fields}, update, kwargs.get("notify_users"))
        )

    def issue_add_comment(self, issue_key: str, comment: str, visibility: dict[str, Any] | None = None) -> None:
        self.add_comment_calls.append((issue_key, comment))

    def issue_edit_comment(
        self,
        issue_key: str,
        comment_id: str,
        comment: str,
        visibility: dict[str, Any] | None = None,
        notify_users: bool = True,
    ) -> None:
        self.edit_comment_calls.append((issue_key, comment_id, comment))

    def resource_url(self, resource: str, api_root: str = "rest/api", api_version: str | int = "latest") -> str:
        return f"https://example.atlassian.net/{api_root}/{api_version}/{resource}"

    def delete(self, path: str, params: dict[str, Any] | None = None) -> None:
        self.deleted_paths.append(path)

    def update_issue_field(self, key: str, fields: dict[str, Any], notify_users: bool = True) -> None:
        self.update_calls.append((key, fields, notify_users))


class FailingUpdateJiraClient(PushJiraClient):
    def update_issue_field(self, key: str, fields: dict[str, Any], notify_users: bool = True) -> None:
        raise RuntimeError("Operation value must be a string")


class FailingRefreshJiraClient(PushJiraClient):
    def get_issue(self, issue_id_or_key: str, fields: str | list | tuple | set | None = None, **kwargs: Any) -> Any:
        if fields == "*all":
            raise RuntimeError("refresh failed")
        return super().get_issue(issue_id_or_key, fields=fields, **kwargs)


def synced_jira_dir(tmp_path: Path) -> Path:
    sync_project(
        SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path),
        FakeJiraClient(),
        progress=None,
    )
    return tmp_path


def test_load_shadow_component_hint_is_a_pure_speed_shortcut(tmp_path: Path) -> None:
    # component_hint must never change the *result* -- only skip the
    # directory glob to find it. A missing shadow, a real shadow via a
    # correct hint, and the same shadow found via a stale/wrong hint (falls
    # back to the glob) must all agree.
    write_json(tmp_path / "components/helm-chart/SAT-1/issue.json", {"key": "SAT-1"})

    assert load_shadow(tmp_path, "SAT-1") is None
    assert load_shadow(tmp_path, "SAT-1", component_hint="helm-chart") is None
    assert load_shadow(tmp_path, "SAT-1", component_hint="terraform") is None

    set_field(tmp_path, "SAT-1", "summary", "Updated summary")

    expected = load_shadow(tmp_path, "SAT-1")
    assert expected is not None
    assert load_shadow(tmp_path, "SAT-1", component_hint="helm-chart") == expected
    assert load_shadow(tmp_path, "SAT-1", component_hint="terraform") == expected
    assert shadow_path(tmp_path, "SAT-1", component_hint="helm-chart") == tmp_path / "components/helm-chart/SAT-1/shadow.json"


def test_shadow_set_comment_diff_and_commit(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)

    set_field(jira_dir, "SAT-1", "description", "Local description")
    add_comment(jira_dir, "SAT-1", "Local comment")
    diff = render_diff(jira_dir, "SAT-1")
    commit_shadow(jira_dir, "SAT-1")
    rows = shadow_status(jira_dir)

    assert "field: description" in diff
    assert "+ [working] Local comment" in diff
    assert rows[0]["key"] == "SAT-1"
    assert rows[0]["state"] == "committed"


def test_edit_comment_mutates_local_unpushed_comment_in_place(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    add_comment(jira_dir, "SAT-1", "Original")
    local_id = load_shadow(jira_dir, "SAT-1")["comments"][0]["id"]

    edit_comment(jira_dir, "SAT-1", local_id, "Edited before push")

    shadow = load_shadow(jira_dir, "SAT-1")
    assert shadow["comments"][0]["body"] == "Edited before push"
    assert "commentEdits" not in shadow


def test_edit_comment_queues_edit_for_already_synced_remote_comment(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)

    edit_comment(jira_dir, "SAT-1", "10001", "New body")

    shadow = load_shadow(jira_dir, "SAT-1")
    assert shadow["commentEdits"] == {"10001": "New body"}
    assert shadow["comments"] == []


def test_remove_local_comment_discards_unpushed_comment(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    add_comment(jira_dir, "SAT-1", "Throwaway")
    local_id = load_shadow(jira_dir, "SAT-1")["comments"][0]["id"]

    remove_local_comment(jira_dir, "SAT-1", local_id)

    assert load_shadow(jira_dir, "SAT-1")["comments"] == []


def test_delete_comment_queues_deletion_and_clears_pending_edit(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    edit_comment(jira_dir, "SAT-1", "10001", "edited first")

    delete_comment(jira_dir, "SAT-1", "10001")

    shadow = load_shadow(jira_dir, "SAT-1")
    assert shadow["commentDeletes"] == ["10001"]
    assert "10001" not in shadow["commentEdits"]


def test_undelete_comment_removes_pending_deletion(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    delete_comment(jira_dir, "SAT-1", "10001")

    undelete_comment(jira_dir, "SAT-1", "10001")

    assert load_shadow(jira_dir, "SAT-1")["commentDeletes"] == []


def test_push_applies_comment_edits_and_deletes(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    edit_comment(jira_dir, "SAT-1", "10001", "Edited body")
    delete_comment(jira_dir, "SAT-1", "10002")
    commit_shadow(jira_dir, "SAT-1")
    client = PushJiraClient("2026-07-20T00:00:01.000+0000")
    client.refreshed_issues["SAT-1"] = {
        "key": "SAT-1",
        "fields": {
            "updated": "2026-07-22T10:30:00.000+0000",
            "components": [{"name": "api-team"}],
            "customfield_10071": {"value": "helm-chart"},
        },
    }

    result = push_shadows(jira_dir, ["SAT-1"], client, progress=None)

    assert result.pushed == 1
    assert client.edit_comment_calls == [("SAT-1", "10001", "Edited body")]
    assert client.deleted_paths == ["https://example.atlassian.net/rest/api/latest/issue/SAT-1/comment/10002"]
    assert load_shadow(jira_dir, "SAT-1") is None


def test_push_shadows_resolves_the_component_field_per_issue(tmp_path: Path) -> None:
    # SAT keeps its component in customfield_10071, PLAT in the native components field. One
    # push covering both must refresh each issue with its own project's field.
    for key in ("SAT-1", "PLAT-1"):
        write_json(
            tmp_path / f"components/old/{key}/issue.json",
            {"key": key, "fields": {"updated": "2026-07-20T00:00:00.000+0000", "summary": "Old"}},
        )
        set_field(tmp_path, key, "summary", "New")
        commit_shadow(tmp_path, key)
    client = PushJiraClient("2026-07-20T00:00:00.000+0000")
    fields = {"SAT": "customfield_10071", "PLAT": "components"}

    result = push_shadows(
        tmp_path,
        ["SAT-1", "PLAT-1"],
        client,
        progress=None,
        component_field_for=lambda key: fields[key.split("-")[0]],
    )

    assert result.pushed == 2
    assert (tmp_path / "components/helm-chart/SAT-1/issue.json").exists()
    assert (tmp_path / "components/api-team/PLAT-1/issue.json").exists()


def test_push_rebuilds_the_index_with_each_projects_own_component_field(tmp_path: Path) -> None:
    # Every issue carries values in both fields (SAT's customfield_10071 and PLAT's native
    # components), as do PushJiraClient's refreshed issues. Each push rebuilds the whole index;
    # whichever project triggers it, every issue's indexed component must come from its own
    # project's field, not the pushing project's.
    from jira_workbench.db import list_items

    for key in ("SAT-1", "PLAT-1"):
        write_json(
            tmp_path / f"components/old/{key}/issue.json",
            {
                "key": key,
                "fields": {
                    "updated": "2026-07-20T00:00:00.000+0000",
                    "summary": "Old",
                    "components": [{"name": "api-team"}],
                    "customfield_10071": {"value": "helm-chart"},
                },
            },
        )
    client = PushJiraClient("2026-07-20T00:00:00.000+0000")
    fields = {"SAT": "customfield_10071", "PLAT": None}

    for key in ("PLAT-1", "SAT-1", "PLAT-1"):
        set_field(tmp_path, key, "summary", f"New {key}")
        commit_shadow(tmp_path, key)
        result = push_shadows(
            tmp_path,
            [key],
            client,
            progress=None,
            component_field=fields[key.split("-")[0]] or "components",
            index_component_fields=fields,
        )
        assert result.pushed == 1
        indexed = {item["key"]: item["component"] for item in list_items(tmp_path)}
        assert indexed == {"SAT-1": "helm-chart", "PLAT-1": "api-team"}, f"after pushing {key}"


class ChangelogJiraClient(PushJiraClient):
    """Like Jira, returns the changelog only when it is requested with expand=changelog."""

    def get_issue(self, issue_id_or_key: str, fields: str | list | tuple | set | None = None, **kwargs: Any) -> Any:
        issue = super().get_issue(issue_id_or_key, fields=fields)
        if fields == "*all" and kwargs.get("expand") == "changelog":
            issue = {**issue, "changelog": {"histories": [{"id": "1", "author": {"displayName": "Ada"}}]}}
        return issue


def test_post_push_refresh_keeps_the_changelog(tmp_path: Path) -> None:
    # Last changed by / Resolved by are read from the cached changelog; a post-push refresh that
    # dropped it blanked them until the next full sync.
    jira_dir = synced_jira_dir(tmp_path)
    set_field(jira_dir, "SAT-1", "summary", "New summary")
    commit_shadow(jira_dir, "SAT-1")
    client = ChangelogJiraClient("2026-07-20T00:00:01.000+0000")

    result = push_shadows(jira_dir, ["SAT-1"], client, progress=None)

    assert result.pushed == 1
    issue_path = next((jira_dir / "components").glob("*/SAT-1/issue.json"))
    assert read_json(issue_path)["changelog"]["histories"][0]["author"]["displayName"] == "Ada"


def test_push_blocks_when_remote_change_conflicts_with_a_shadow_edited_field(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    set_field(jira_dir, "SAT-1", "description", "Local description")
    commit_shadow(jira_dir, "SAT-1")
    client = PushJiraClient("2026-07-20T99:99:99.000+0000")
    # A genuine remote edit to the same field ("description") the shadow
    # itself is trying to push -- a real conflict, not just an unrelated
    # timestamp bump.
    client.refreshed_issues["SAT-1"] = {
        "key": "SAT-1",
        "fields": {"updated": "2026-07-20T99:99:99.000+0000-refreshed", "description": "Someone else's remote edit"},
    }

    result = push_shadows(jira_dir, ["SAT-1"], client, progress=None)

    assert result.blocked == 1
    assert client.update_calls == []


def test_push_proceeds_when_remote_updated_moved_but_no_field_actually_conflicts(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    set_field(jira_dir, "SAT-1", "description", "Local description")
    commit_shadow(jira_dir, "SAT-1")
    client = PushJiraClient("2026-07-20T99:99:99.000+0000")
    # The issue's own `updated` timestamp differs from this shadow's base
    # (e.g. someone added a comment, or linked a dependency, elsewhere) --
    # but nothing about the "description" field itself changed remotely
    # (the fake's default *all response has no "description" key at all,
    # same as the locally synced base), so this is not a real conflict.

    result = push_shadows(jira_dir, ["SAT-1"], client, progress=None)

    assert result.pushed == 1
    assert result.blocked == 0


def test_conflicting_fields_empty_when_shadow_edited_field_unchanged_remotely(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    set_field(jira_dir, "SAT-1", "description", "Local description")
    shadow = load_shadow(jira_dir, "SAT-1")
    remote_issue = {"key": "SAT-1", "fields": {"description": None, "priority": {"name": "Medium"}}}

    assert conflicting_fields(jira_dir, "SAT-1", shadow, remote_issue) == []


def test_conflicting_fields_flags_a_field_the_shadow_edits_that_also_changed_remotely(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    set_field(jira_dir, "SAT-1", "description", "Local description")
    shadow = load_shadow(jira_dir, "SAT-1")
    remote_issue = {"key": "SAT-1", "fields": {"description": "Someone else's remote edit"}}

    assert conflicting_fields(jira_dir, "SAT-1", shadow, remote_issue) == ["description"]


def test_conflicting_fields_ignores_a_version_rename_id_stays_the_same(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    issue_path = jira_dir / "components/api-team/SAT-1/issue.json"
    issue = read_json(issue_path)
    issue["fields"]["fixVersions"] = [{"id": "10001", "name": "helm-chart-sa 3.3.0"}]
    write_json(issue_path, issue)
    set_field(jira_dir, "SAT-1", "fixVersions", [{"id": "10001", "name": "helm-chart-sa 3.3.0"}])
    shadow = load_shadow(jira_dir, "SAT-1")
    # Same version id, just renamed remotely -- not a real conflict, per _field_identity.
    remote_issue = {"key": "SAT-1", "fields": {"fixVersions": [{"id": "10001", "name": "helm-chart-sa 3.3.0-renamed"}]}}

    assert conflicting_fields(jira_dir, "SAT-1", shadow, remote_issue) == []


def test_conflicting_fields_ignores_status_field(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    set_field(jira_dir, "SAT-1", "status", "Done")
    shadow = load_shadow(jira_dir, "SAT-1")
    remote_issue = {"key": "SAT-1", "fields": {"status": {"name": "In Progress"}}}

    assert conflicting_fields(jira_dir, "SAT-1", shadow, remote_issue) == []


def test_set_field_blocked_for_a_read_only_project(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)  # SAT-1 belongs to project "SAT"
    write_project_registry(jira_dir, (ProjectSettings(key="SAT", read_only=True),))

    with pytest.raises(ShadowError):
        set_field(jira_dir, "SAT-1", "summary", "New summary")


def test_unset_field_blocked_for_a_read_only_project(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    write_project_registry(jira_dir, (ProjectSettings(key="SAT", read_only=True),))

    with pytest.raises(ShadowError):
        unset_field(jira_dir, "SAT-1", "summary")


def test_set_status_change_blocked_for_a_read_only_project(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    write_project_registry(jira_dir, (ProjectSettings(key="SAT", read_only=True),))

    with pytest.raises(ShadowError):
        set_status_change(jira_dir, "SAT-1", resolution="Done")


def test_add_comment_still_allowed_for_a_read_only_project(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    write_project_registry(jira_dir, (ProjectSettings(key="SAT", read_only=True),))

    add_comment(jira_dir, "SAT-1", "still allowed")

    shadow = load_shadow(jira_dir, "SAT-1")
    assert shadow is not None
    assert shadow["comments"][0]["body"] == "still allowed"


def test_set_field_allowed_for_a_read_write_project(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    write_project_registry(jira_dir, (ProjectSettings(key="SAT", read_only=False),))

    set_field(jira_dir, "SAT-1", "summary", "New summary")

    shadow = load_shadow(jira_dir, "SAT-1")
    assert shadow is not None
    assert shadow["fields"]["summary"] == "New summary"


def test_set_field_allowed_when_no_registry_exists_at_all(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)  # no write_project_registry call at all

    set_field(jira_dir, "SAT-1", "summary", "New summary")

    shadow = load_shadow(jira_dir, "SAT-1")
    assert shadow is not None
    assert shadow["fields"]["summary"] == "New summary"


def test_push_refuses_field_edits_staged_before_the_project_became_read_only(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    set_field(jira_dir, "SAT-1", "summary", "New summary")
    set_field(jira_dir, "SAT-1", "status", "Done")
    commit_shadow(jira_dir, "SAT-1")
    write_project_registry(jira_dir, (ProjectSettings(key="SAT", read_only=True),))
    client = PushJiraClient("2026-07-20T00:00:01.000+0000")

    result = push_shadows(jira_dir, ["SAT-1"], client, progress=None)

    assert result.failed == 1
    assert result.pushed == 0
    assert "project SAT is read-only" in result.errors[0]
    assert client.update_calls == []
    assert client.transition_calls == []
    assert load_shadow(jira_dir, "SAT-1")["fields"] == {"summary": "New summary", "status": "Done"}


def test_push_dry_run_reports_read_only_field_edits_as_refused(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    set_field(jira_dir, "SAT-1", "summary", "New summary")
    write_project_registry(jira_dir, (ProjectSettings(key="SAT", read_only=True),))

    result = push_shadows(
        jira_dir, ["SAT-1"], PushJiraClient("2026-07-20T00:00:01.000+0000"), dry_run=True, progress=None
    )

    assert result.failed == 1
    assert "read-only" in result.errors[0]


def test_push_still_pushes_comment_only_shadows_on_a_read_only_project(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    write_project_registry(jira_dir, (ProjectSettings(key="SAT", read_only=True),))
    add_comment(jira_dir, "SAT-1", "Local comment")
    edit_comment(jira_dir, "SAT-1", "10001", "Edited body")
    delete_comment(jira_dir, "SAT-1", "10002")
    client = PushJiraClient("2026-07-20T00:00:01.000+0000")

    result = push_shadows(jira_dir, ["SAT-1"], client, progress=None)

    assert result.pushed == 1
    assert client.add_comment_calls == [("SAT-1", "Local comment")]
    assert client.edit_comment_calls == [("SAT-1", "10001", "Edited body")]
    assert len(client.deleted_paths) == 1
    assert load_shadow(jira_dir, "SAT-1") is None


def test_push_of_a_mixed_shadow_on_a_read_only_project_pushes_comments_and_keeps_fields_staged(
    tmp_path: Path,
) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    set_field(jira_dir, "SAT-1", "summary", "New summary")
    set_status_change(jira_dir, "SAT-1", resolution="Done")
    add_comment(jira_dir, "SAT-1", "Local comment")
    write_project_registry(jira_dir, (ProjectSettings(key="SAT", read_only=True),))
    client = PushJiraClient("2026-07-20T00:00:01.000+0000")

    result = push_shadows(jira_dir, ["SAT-1"], client, progress=None)

    assert result.failed == 1
    assert "comments pushed" in result.errors[0]
    assert client.add_comment_calls == [("SAT-1", "Local comment")]
    assert client.update_calls == []
    remaining = load_shadow(jira_dir, "SAT-1")
    assert remaining["fields"] == {"summary": "New summary"}
    assert remaining["statusChange"] == {"resolution": "Done"}
    assert remaining["comments"] == []


def test_set_field_and_delete_shadow_keep_the_sql_index_has_shadow_flag_current(tmp_path: Path) -> None:
    # save_shadow/delete_shadow are the choke point that keeps
    # db.items.has_shadow accurate between reindexes -- this must happen
    # without a jira-wb sync in between, since load_manifest_items trusts
    # the flag alone to decide whether an item needs its shadow content
    # read at all.
    from jira_workbench.db import list_items
    from jira_workbench.shadow import delete_shadow

    jira_dir = synced_jira_dir(tmp_path)
    assert {item["key"]: item for item in list_items(jira_dir)}["SAT-1"]["hasShadow"] is False

    set_field(jira_dir, "SAT-1", "summary", "New summary")

    assert {item["key"]: item for item in list_items(jira_dir)}["SAT-1"]["hasShadow"] is True

    delete_shadow(jira_dir, "SAT-1")

    assert {item["key"]: item for item in list_items(jira_dir)}["SAT-1"]["hasShadow"] is False


def test_push_applies_supported_fields_and_comments(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    set_field(jira_dir, "SAT-1", "description", "Local description")
    add_comment(jira_dir, "SAT-1", "Local comment")
    commit_shadow(jira_dir, "SAT-1")
    client = PushJiraClient("2026-07-20T00:00:01.000+0000")
    client.refreshed_issues["SAT-1"] = {
        "key": "SAT-1",
        "fields": {
            "updated": "2026-07-22T10:30:00.000+0000",
            "description": "Remote refreshed description",
            "summary": "Remote refreshed summary",
            "components": [{"name": "api-team"}],
            "customfield_10071": {"value": "helm-chart"},
            "attachment": [{"id": "att-1", "filename": "note.txt"}],
        },
    }
    client.refreshed_comments["SAT-1"] = {"comments": [{"id": "comment-1", "body": "Remote comment"}]}

    result = push_shadows(jira_dir, ["SAT-1"], client, progress=None)

    assert result.pushed == 1
    assert client.update_calls == [
        (
            "SAT-1",
            {"description": "Local description"},
            False,
        )
    ]
    assert client.add_comment_calls == [("SAT-1", "Local comment")]
    assert not shadow_path(jira_dir, "SAT-1").exists()
    assert shadow_status(jira_dir) == []
    refreshed_issue = read_json(jira_dir / "components/api-team/SAT-1/issue.json")
    assert refreshed_issue["fields"]["summary"] == "Remote refreshed summary"
    assert read_json(jira_dir / "components/api-team/SAT-1/comments.json") == {
        "comments": [{"id": "comment-1", "body": "Remote comment"}]
    }
    assert read_json(jira_dir / "components/api-team/SAT-1/attachments.json") == [
        {"id": "att-1", "filename": "note.txt"}
    ]


def test_push_shadows_reports_progress_before_each_item(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    set_field(jira_dir, "SAT-1", "summary", "Changed")
    events: list[str] = []
    client = PushJiraClient("2026-07-20T00:00:01.000+0000")

    push_shadows(jira_dir, ["SAT-1"], client, progress=events.append)

    assert events[0] == "SAT-1: pushing (1/1)"
    assert events[-1] == "SAT-1: pushed"


def test_push_serializes_structured_supported_fields(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    set_field(jira_dir, "SAT-1", "labels", ["one", "two"])
    set_field(jira_dir, "SAT-1", "priority", {"name": "High"})
    client = PushJiraClient("2026-07-20T00:00:01.000+0000")

    result = push_shadows(jira_dir, ["SAT-1"], client, progress=None)

    assert result.pushed == 1
    assert client.update_calls == [
        ("SAT-1", {"labels": ["one", "two"], "priority": {"name": "High"}}, False)
    ]


def test_push_serializes_single_value_custom_field_as_jira_option(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    set_field(jira_dir, "SAT-1", "customfield_10071", {"value": "helm-chart"})
    client = PushJiraClient("2026-07-20T00:00:01.000+0000")

    result = push_shadows(jira_dir, ["SAT-1"], client, progress=None)

    assert result.pushed == 1
    assert client.update_calls == [("SAT-1", {"customfield_10071": {"value": "helm-chart"}}, False)]


def test_push_refresh_uses_configured_component_field(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    set_field(jira_dir, "SAT-1", "summary", "Changed")
    client = PushJiraClient("2026-07-20T00:00:01.000+0000")
    client.refreshed_issues["SAT-1"] = {
        "key": "SAT-1",
        "fields": {
            "updated": "2026-07-22T10:35:00.000+0000",
            "summary": "Changed",
            "customfield_10071": {"value": "helm-chart"},
        },
    }

    result = push_shadows(jira_dir, ["SAT-1"], client, progress=None, component_field="customfield_10071")

    assert result.pushed == 1
    assert (jira_dir / "components/helm-chart/SAT-1/issue.json").exists()
    assert not (jira_dir / "components/api-team/SAT-1/shadow.json").exists()


def test_push_wraps_jira_update_errors_with_key_and_fields(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    set_field(jira_dir, "SAT-1", "description", "Local description")
    client = FailingUpdateJiraClient("2026-07-20T00:00:01.000+0000")

    result = push_shadows(jira_dir, ["SAT-1"], client, progress=None)

    assert result.failed == 1
    message = result.errors[0]
    assert "SAT-1" in message
    assert "description" in message
    assert "description=\"Local description\"" in message
    assert "Operation value must be a string" in message


def test_push_fixversion_error_includes_attempted_version_and_hint(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    set_field(jira_dir, "SAT-1", "fixVersions", [{"name": "missing version"}])
    client = FailingUpdateJiraClient("2026-07-20T00:00:01.000+0000")

    result = push_shadows(jira_dir, ["SAT-1"], client, progress=None)

    assert result.failed == 1
    message = result.errors[0]
    assert "SAT-1: Jira update failed for fields [fixVersions]" in message
    assert "fixVersions=missing version" in message
    assert "verify the fixVersion exists in Jira and the value matches exactly" in message


def test_push_keeps_shadow_when_post_push_refresh_fails(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    set_field(jira_dir, "SAT-1", "summary", "Changed")
    client = FailingRefreshJiraClient("2026-07-20T00:00:01.000+0000")

    result = push_shadows(jira_dir, ["SAT-1"], client, progress=None)

    assert result.failed == 1
    assert "refresh failed" in result.errors[0]
    assert shadow_path(jira_dir, "SAT-1").exists()


def test_push_shadows_continues_after_item_error(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    set_field(jira_dir, "SAT-1", "description", "Local description")
    set_field(jira_dir, "SAT-2", "summary", "Changed summary")

    class FailsFirstUpdateJiraClient(PushJiraClient):
        def update_issue_field(self, key: str, fields: dict[str, Any], notify_users: bool = True) -> None:
            if key == "SAT-1":
                raise RuntimeError("first failed")
            super().update_issue_field(key, fields, notify_users)

    events: list[str] = []
    client = FailsFirstUpdateJiraClient(
        {
            "SAT-1": "2026-07-20T00:00:01.000+0000",
            "SAT-2": str(load_shadow(jira_dir, "SAT-2").get("baseUpdated")),
        }
    )

    result = push_shadows(jira_dir, ["SAT-1", "SAT-2"], client, progress=events.append)

    assert result.failed == 1
    assert result.pushed == 1
    assert any("SAT-1: failed:" in event for event in events)
    assert ("SAT-2", {"summary": "Changed summary"}, False) in client.update_calls


def test_push_shadows_orders_parent_before_child(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/helm-chart/SAT-371/issue.json",
        {"key": "SAT-371", "fields": {"updated": "2026-07-20T00:00:01.000+0000"}},
    )
    write_json(
        tmp_path / "components/helm-chart/SAT-593/issue.json",
        {"key": "SAT-593", "fields": {"updated": "2026-07-20T00:00:02.000+0000"}},
    )
    set_field(tmp_path, "SAT-371", "type", "Epic")
    set_field(tmp_path, "SAT-593", "parent", {"key": "SAT-371"})
    client = PushJiraClient(
        {
            "SAT-371": "2026-07-20T00:00:01.000+0000",
            "SAT-593": "2026-07-20T00:00:02.000+0000",
        }
    )
    events: list[str] = []

    result = push_shadows(tmp_path, ["SAT-593", "SAT-371"], client, progress=events.append)

    assert result.pushed == 2
    assert events.index("SAT-371: pushing (1/2)") < events.index("SAT-593: pushing (2/2)")
    assert client.update_calls[0] == ("SAT-371", {"issuetype": {"name": "Epic"}}, False)
    assert client.update_calls[1] == ("SAT-593", {"parent": {"key": "SAT-371"}}, False)


def test_push_shadows_blocks_child_when_parent_dependency_does_not_push(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/helm-chart/SAT-371/issue.json",
        {"key": "SAT-371", "fields": {"updated": "2026-07-20T00:00:01.000+0000"}},
    )
    write_json(
        tmp_path / "components/helm-chart/SAT-593/issue.json",
        {"key": "SAT-593", "fields": {"updated": "2026-07-20T00:00:02.000+0000"}},
    )
    set_field(tmp_path, "SAT-371", "type", "Epic")
    set_field(tmp_path, "SAT-593", "parent", {"key": "SAT-371"})
    client = PushJiraClient(
        {
            "SAT-371": "2026-07-21T00:00:01.000+0000",
            "SAT-593": "2026-07-20T00:00:02.000+0000",
        }
    )
    # A genuine remote conflict on the same field the shadow edits (type),
    # not just an unrelated timestamp bump, so SAT-371 is blocked for cause.
    client.refreshed_issues["SAT-371"] = {
        "key": "SAT-371",
        "fields": {"updated": "2026-07-21T00:00:01.000+0000", "issuetype": {"name": "Task"}},
    }
    events: list[str] = []

    result = push_shadows(tmp_path, ["SAT-593", "SAT-371"], client, progress=events.append)

    assert result.pushed == 0
    assert result.blocked == 2
    assert "SAT-371: blocked, remote changed for type since local edits" in events
    assert "SAT-593: blocked, dependency did not push: SAT-371" in events
    assert client.update_calls == []


def test_push_shadows_allows_child_when_unmodified_parent_is_epic(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/helm-chart/SAT-371/issue.json",
        {"key": "SAT-371", "fields": {"issuetype": {"name": "Epic"}, "updated": "2026-07-20T00:00:01.000+0000"}},
    )
    write_json(
        tmp_path / "components/helm-chart/SAT-593/issue.json",
        {"key": "SAT-593", "fields": {"updated": "2026-07-20T00:00:02.000+0000"}},
    )
    set_field(tmp_path, "SAT-593", "parent", {"key": "SAT-371"})
    client = PushJiraClient({"SAT-593": "2026-07-20T00:00:02.000+0000"})

    result = push_shadows(tmp_path, ["SAT-593"], client, progress=None)

    assert result.pushed == 1
    assert client.update_calls == [("SAT-593", {"parent": {"key": "SAT-371"}}, False)]


def test_push_shadows_blocks_child_when_unmodified_parent_is_not_epic(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/helm-chart/SAT-371/issue.json",
        {"key": "SAT-371", "fields": {"issuetype": {"name": "Story"}, "updated": "2026-07-20T00:00:01.000+0000"}},
    )
    write_json(
        tmp_path / "components/helm-chart/SAT-593/issue.json",
        {"key": "SAT-593", "fields": {"updated": "2026-07-20T00:00:02.000+0000"}},
    )
    set_field(tmp_path, "SAT-593", "parent", {"key": "SAT-371"})
    client = PushJiraClient({"SAT-593": "2026-07-20T00:00:02.000+0000"})
    events: list[str] = []

    result = push_shadows(tmp_path, ["SAT-593"], client, progress=events.append)

    assert result.pushed == 0
    assert result.blocked == 1
    assert "SAT-593: blocked, parent SAT-371 is Story, not Epic" in events
    assert client.update_calls == []


def test_push_shadows_blocks_child_when_parent_has_unselected_shadow(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/helm-chart/SAT-371/issue.json",
        {"key": "SAT-371", "fields": {"issuetype": {"name": "Story"}, "updated": "2026-07-20T00:00:01.000+0000"}},
    )
    write_json(
        tmp_path / "components/helm-chart/SAT-593/issue.json",
        {"key": "SAT-593", "fields": {"updated": "2026-07-20T00:00:02.000+0000"}},
    )
    set_field(tmp_path, "SAT-371", "type", "Epic")
    set_field(tmp_path, "SAT-593", "parent", {"key": "SAT-371"})
    client = PushJiraClient({"SAT-593": "2026-07-20T00:00:02.000+0000"})
    events: list[str] = []

    result = push_shadows(tmp_path, ["SAT-593"], client, progress=events.append)

    assert result.pushed == 0
    assert result.blocked == 1
    assert "SAT-593: blocked, parent SAT-371 has unpushed local changes and is not included in this push" in events
    assert client.update_calls == []


def test_push_transitions_status_sets_resolution_and_adds_comment(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    set_field(jira_dir, "SAT-1", "status", "Close")
    set_status_change(jira_dir, "SAT-1", resolution="Won't Do")
    add_comment(jira_dir, "SAT-1", "Closed because this is no longer strategic.")
    client = PushJiraClient("2026-07-20T00:00:01.000+0000")

    result = push_shadows(jira_dir, ["SAT-1"], client, progress=None)

    assert result.pushed == 1
    assert client.transition_calls == [("SAT-1", "Close")]
    assert client.update_calls == [("SAT-1", {"resolution": {"id": "10001"}}, False)]
    assert client.add_comment_calls == [("SAT-1", "Closed because this is no longer strategic.")]


def test_push_removes_parent_with_jira_parent_update_operation(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    set_field(jira_dir, "SAT-1", "parent", None)
    client = PushJiraClient("2026-07-20T00:00:01.000+0000")

    result = push_shadows(jira_dir, ["SAT-1"], client, progress=None)

    assert result.pushed == 1
    assert client.issue_update_calls == [
        ("SAT-1", {}, {"parent": [{"set": {"none": True}}]}, False)
    ]


def test_push_refuses_unsupported_fields(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    set_field(jira_dir, "SAT-1", "fix_version", "1.2.3")
    commit_shadow(jira_dir, "SAT-1")
    client = PushJiraClient("2026-07-20T00:00:01.000+0000")

    result = push_shadows(jira_dir, ["SAT-1"], client, progress=None)

    assert result.failed == 1
    assert "fix_version" in result.errors[0]


def test_push_supports_duedate_field(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    set_field(jira_dir, "SAT-1", "duedate", "2026-08-01")
    client = PushJiraClient("2026-07-20T00:00:01.000+0000")

    result = push_shadows(jira_dir, ["SAT-1"], client, progress=None)

    assert result.pushed == 1
    assert client.update_calls == [("SAT-1", {"duedate": "2026-08-01"}, False)]


def test_push_supports_custom_labels_type_field(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    set_field(jira_dir, "SAT-1", "customfield_10082", ["acme", "globex"])
    client = PushJiraClient("2026-07-20T00:00:01.000+0000")

    result = push_shadows(jira_dir, ["SAT-1"], client, progress=None)

    assert result.pushed == 1
    assert client.update_calls == [("SAT-1", {"customfield_10082": ["acme", "globex"]}, False)]


def test_user_payload_resolves_a_project_member_not_on_any_synced_issue(tmp_path: Path) -> None:
    # Someone just added to the project's Access list: only in the refreshed
    # assignees cache, not assignee/reporter of any synced issue yet.
    from jira_workbench.shadow import user_payload
    from jira_workbench.sync import write_json

    write_json(
        tmp_path / "meta/SAT/assignees.json",
        {"project": "SAT", "assignees": [{"accountId": "712020:abc", "displayName": "Elena Smith"}]},
    )

    assert user_payload(tmp_path, "Elena Smith") == {"accountId": "712020:abc"}
    assert user_payload(tmp_path, "(unassigned)") is None


@pytest.mark.parametrize('cached', [True, False])
def test_user_payload_scopes_duplicate_display_names_to_target_project(tmp_path: Path, cached: bool) -> None:
    from jira_workbench.shadow import user_payload
    from jira_workbench.sync import write_json

    for project, account_id in [('AAA', 'other-id'), ('SAT', 'target-id')]:
        user = {'accountId': account_id, 'displayName': 'Same Name'}
        if cached:
            write_json(tmp_path / f'meta/{project}/assignees.json', {'assignees': [user]})
        else:
            write_json(tmp_path / f'components/example/{project}-1/issue.json', {
                'key': f'{project}-1', 'fields': {'project': {'key': project}, 'assignee': user},
            })

    assert user_payload(tmp_path, 'Same Name', project='SAT') == {'accountId': 'target-id'}


def test_push_resolves_assignee_in_the_issues_project(tmp_path: Path) -> None:
    from jira_workbench.sync import write_json

    jira_dir = synced_jira_dir(tmp_path)
    for project, account_id in [('AAA', 'other-id'), ('SAT', 'target-id')]:
        write_json(jira_dir / f'meta/{project}/assignees.json', {
            'assignees': [{'accountId': account_id, 'displayName': 'Same Name'}],
        })
    set_field(jira_dir, 'SAT-1', 'assignee', 'Same Name')
    client = PushJiraClient("2026-07-20T00:00:01.000+0000")

    result = push_shadows(jira_dir, ['SAT-1'], client)

    assert result.pushed == 1
    assert client.update_calls == [('SAT-1', {'assignee': {'accountId': 'target-id'}}, False)]


from jira_workbench.shadow import all_draft_keys, create_draft, discard_draft, load_draft, pushed_draft_keys  # noqa: E402

def draft(jira_dir: Path, **fields: Any) -> str:
    return str(create_draft(jira_dir, project="SAT", fields=fields, component_field="customfield_10071")["key"])



def test_create_draft_numbers_keys_and_never_reuses_a_discarded_one(tmp_path: Path) -> None:
    first = draft(tmp_path, type="Epic", summary="One")
    second = draft(tmp_path, type="Epic", summary="Two")
    discard_draft(tmp_path, second)
    third = draft(tmp_path, type="Epic", summary="Three")

    assert (first, second, third) == ("DRAFT-1", "DRAFT-2", "DRAFT-3")
    assert all_draft_keys(tmp_path) == ["DRAFT-1", "DRAFT-3"]



def test_create_draft_drops_empty_values_and_splits_labels(tmp_path: Path) -> None:
    key = draft(tmp_path, type="Story", summary=" Trimmed ", description="", labels="a, b,", parent=None)

    stored = load_draft(tmp_path, key)
    assert stored is not None
    assert stored["fields"] == {"type": "Story", "summary": "Trimmed", "labels": ["a", "b"]}
    assert stored["project"] == "SAT"
    assert stored["componentField"] == "customfield_10071"



def test_create_draft_requires_type_and_summary(tmp_path: Path) -> None:
    with pytest.raises(ShadowError, match="needs type and summary"):
        draft(tmp_path, description="no type, no summary")



def test_create_draft_rejects_unknown_fields_and_missing_draft_parent(tmp_path: Path) -> None:
    with pytest.raises(ShadowError, match="not supported: storypoints"):
        draft(tmp_path, type="Story", summary="x", storypoints="3")
    with pytest.raises(ShadowError, match="DRAFT-7 is not an existing draft"):
        draft(tmp_path, type="Story", summary="x", parent="DRAFT-7")



def test_create_draft_blocked_for_a_read_only_project(tmp_path: Path) -> None:
    write_project_registry(tmp_path, (ProjectSettings(key="SAT", read_only=True),))
    with pytest.raises(ShadowError, match="project SAT is read-only"):
        draft(tmp_path, type="Story", summary="x")



def test_set_and_unset_field_route_draft_keys_to_the_draft(tmp_path: Path) -> None:
    epic = draft(tmp_path, type="Epic", summary="Epic")
    story = draft(tmp_path, type="Story", summary="Story", priority="High")

    set_field(tmp_path, story, "parent", epic.lower())
    set_field(tmp_path, story, "summary", "Renamed story")
    unset_field(tmp_path, story, "priority")

    fields = load_draft(tmp_path, story)["fields"]  # type: ignore[index]
    assert fields == {"type": "Story", "summary": "Renamed story", "parent": "DRAFT-1"}
    with pytest.raises(ShadowError, match="summary is required"):
        unset_field(tmp_path, story, "summary")
    with pytest.raises(ShadowError, match="cannot be its own parent"):
        set_field(tmp_path, story, "parent", story)



def test_status_diff_and_commit_include_drafts(tmp_path: Path) -> None:
    epic = draft(tmp_path, type="Epic", summary="Migrate sandboxes", description="line one\nline two")
    story = draft(tmp_path, type="Story", summary="Pilot", parent=epic)
    commit_shadow(tmp_path, story)

    rows = {row["key"]: row for row in shadow_status(tmp_path)}
    assert rows[epic]["state"] == "working"
    assert (rows[story]["draft"], rows[story]["state"], rows[story]["parent"]) == (True, "committed", "DRAFT-1")
    assert render_diff(tmp_path, epic).splitlines() == [
        "DRAFT-1 (new SAT issue, working)",
        "+ type: Epic",
        "+ summary: Migrate sandboxes",
        "+ description:",
        "+   line one",
        "+   line two",
    ]



def test_discard_refuses_a_draft_that_is_still_another_drafts_parent(tmp_path: Path) -> None:
    epic = draft(tmp_path, type="Epic", summary="Epic")
    draft(tmp_path, type="Story", summary="Story", parent=epic)

    with pytest.raises(ShadowError, match="parent of draft\\(s\\) DRAFT-2"):
        discard_draft(tmp_path, epic)



class DraftJiraClient(PushJiraClient):
    """Fake create endpoint: issue_createmeta/myself/issue_create, numbered SAT-1000 upward."""

    def __init__(self, *, failing_summaries: tuple[str, ...] = (), updated: str = "2026-07-22T00:00:00.000+0000") -> None:
        super().__init__(updated)
        self.created: list[dict[str, Any]] = []
        self.failing_summaries = failing_summaries

    def issue_createmeta(self, project: str) -> dict[str, Any]:
        common = {"summary": {}, "description": {}, "issuetype": {}, "project": {}, "customfield_10071": {}}
        return {
            "projects": [
                {
                    "key": project,
                    "issuetypes": [
                        {"name": "Epic", "fields": {**common}},
                        {"name": "Story", "fields": {**common, "parent": {}, "priority": {}, "reporter": {}}},
                    ],
                }
            ]
        }

    def myself(self) -> dict[str, str]:
        return {"accountId": "me"}

    def issue_create(self, fields: dict[str, Any]) -> dict[str, str]:
        if fields.get("summary") in self.failing_summaries:
            raise RuntimeError("Jira said no")
        self.created.append(fields)
        key = f"SAT-{999 + len(self.created)}"
        # What the post-create refresh reads back, as real Jira would return it.
        self.refreshed_issues[key] = {
            "key": key,
            "fields": {
                "updated": "2026-07-22T00:00:00.000+0000",
                "summary": fields["summary"],
                "issuetype": fields["issuetype"],
                "customfield_10071": {"value": "helm-chart"},
            },
        }
        return {"key": key}



def test_push_creates_parent_draft_first_and_rewrites_child_parent_to_real_key(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    story = draft(jira_dir, type="Story", summary="Child", component="helm-chart", priority="High")
    epic = draft(jira_dir, type="Epic", summary="Parent")
    set_field(jira_dir, story, "parent", epic)  # child drafted before its parent: order comes from the link
    client = DraftJiraClient()

    result = push_shadows(jira_dir, [], client, progress=None, component_field="customfield_10071")

    assert (result.pushed, result.blocked, result.failed) == (2, 0, 0)
    assert [fields["summary"] for fields in client.created] == ["Parent", "Child"]
    epic_fields, story_fields = client.created
    assert "parent" not in epic_fields
    assert story_fields["parent"] == {"key": "SAT-1000"}
    assert story_fields["priority"] == {"name": "High"}
    assert story_fields["customfield_10071"] == {"value": "helm-chart"}
    assert story_fields["reporter"] == {"accountId": "me"}
    assert all_draft_keys(jira_dir) == []
    assert pushed_draft_keys(jira_dir) == {epic: "SAT-1000", story: "SAT-1001"}
    assert list(jira_dir.glob("components/*/SAT-1001/issue.json"))



def test_push_dry_run_validates_drafts_without_creating_anything(tmp_path: Path) -> None:
    epic = draft(tmp_path, type="Epic", summary="Parent")
    draft(tmp_path, type="Story", summary="Child", parent=epic)
    draft(tmp_path, type="Bug", summary="Wrong type")
    messages: list[str] = []
    client = DraftJiraClient()

    result = push_shadows(tmp_path, [], client, dry_run=True, progress=messages.append)

    assert client.created == []
    assert (result.pushed, result.failed) == (2, 1)
    assert "issue type Bug is not available for project SAT" in result.errors[0]
    assert all_draft_keys(tmp_path) == ["DRAFT-1", "DRAFT-2", "DRAFT-3"]
    assert "DRAFT-2: would create SAT Story: Child" in messages



def test_push_dry_run_reports_fields_deferred_past_the_create_screen(tmp_path: Path) -> None:
    draft(tmp_path, type="Epic", summary="Epic with extras", priority="High", fixVersion="v1")
    messages: list[str] = []

    result = push_shadows(tmp_path, [], DraftJiraClient(), dry_run=True, progress=messages.append)

    assert (result.pushed, result.failed) == (1, 0)
    assert "DRAFT-1: would set fixVersions, priority after create (not on the create screen)" in messages



def test_push_sets_fields_missing_from_the_create_screen_right_after_create(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    draft(jira_dir, type="Story", summary="Story", priority="High", fixVersion="envctl-gsk 1.0", labels="x")
    client = DraftJiraClient()

    result = push_shadows(jira_dir, [], client, progress=None)

    assert (result.pushed, result.failed, result.errors) == (1, 0, ())
    created = client.created[0]
    assert created["priority"] == {"name": "High"}  # on the Story create screen: sent on create
    assert "fixVersions" not in created and "labels" not in created
    assert client.update_calls == [("SAT-1000", {"fixVersions": [{"name": "envctl-gsk 1.0"}], "labels": ["x"]}, False)]



def test_push_reports_a_failed_post_create_update_without_losing_the_created_issue(tmp_path: Path) -> None:
    class RejectsUpdate(DraftJiraClient):
        def update_issue_field(self, key: str, fields: dict[str, Any], notify_users: bool = True) -> None:
            raise RuntimeError("Version not found")

    jira_dir = synced_jira_dir(tmp_path)
    draft(jira_dir, type="Story", summary="Story", fixVersion="nope")

    result = push_shadows(jira_dir, [], RejectsUpdate(), progress=None)

    assert result.pushed == 1
    assert "DRAFT-1: created SAT-1000, but setting fixVersions failed: Version not found" in result.errors[0]
    assert all_draft_keys(jira_dir) == []
    assert pushed_draft_keys(jira_dir) == {"DRAFT-1": "SAT-1000"}



def test_push_still_rejects_a_parent_the_issue_type_cannot_take_on_create(tmp_path: Path) -> None:
    epic = draft(tmp_path, type="Epic", summary="Parent")
    draft(tmp_path, type="Epic", summary="Epic under an epic", parent=epic)

    result = push_shadows(tmp_path, [], DraftJiraClient(), dry_run=True, progress=None)

    assert result.failed == 1
    assert "DRAFT-2: issue type Epic cannot set parent during create" in result.errors[0]



def test_push_blocks_child_when_its_draft_parent_fails_to_create(tmp_path: Path) -> None:
    epic = draft(tmp_path, type="Epic", summary="Broken parent")
    draft(tmp_path, type="Story", summary="Orphan", parent=epic)
    client = DraftJiraClient(failing_summaries=("Broken parent",))

    result = push_shadows(tmp_path, [], client, progress=None)

    assert (result.pushed, result.blocked, result.failed) == (0, 1, 1)
    assert client.created == []
    assert all_draft_keys(tmp_path) == ["DRAFT-1", "DRAFT-2"]



def test_push_of_a_child_alone_uses_a_draft_parent_pushed_earlier(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    epic = draft(jira_dir, type="Epic", summary="Parent")
    story = draft(jira_dir, type="Story", summary="Child", parent=epic)
    client = DraftJiraClient()
    push_shadows(jira_dir, [epic], client, progress=None)

    assert load_draft(jira_dir, story)["fields"]["parent"] == "SAT-1000"  # type: ignore[index]
    result = push_shadows(jira_dir, [story], client, progress=None)

    assert result.pushed == 1
    assert client.created[1]["parent"] == {"key": "SAT-1000"}



def test_push_blocks_a_child_whose_draft_parent_is_not_selected(tmp_path: Path) -> None:
    epic = draft(tmp_path, type="Epic", summary="Parent")
    story = draft(tmp_path, type="Story", summary="Child", parent=epic)

    result = push_shadows(tmp_path, [story], DraftJiraClient(), progress=None)

    assert (result.pushed, result.blocked) == (0, 1)



def test_existing_issue_shadow_with_a_draft_parent_follows_the_draft_to_its_real_key(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    epic = draft(jira_dir, type="Epic", summary="New epic")
    set_field(jira_dir, "SAT-1", "parent", {"key": epic})
    unchanged_remote = str(load_shadow(jira_dir, "SAT-1")["baseUpdated"])  # type: ignore[index]
    messages: list[str] = []

    blocked = push_shadows(jira_dir, ["SAT-1"], DraftJiraClient(updated=unchanged_remote), progress=messages.append)
    assert blocked.blocked == 1
    assert any("DRAFT-1 is a draft that has not been pushed yet" in m for m in messages)

    client = DraftJiraClient(updated=unchanged_remote)
    result = push_shadows(jira_dir, [epic, "SAT-1"], client, progress=None)

    assert (result.pushed, result.blocked, result.failed) == (2, 0, 0)
    assert client.update_calls[-1][1]["parent"] == {"key": "SAT-1000"}



class OrderedPushJiraClient(PushJiraClient):
    """Records issue_update and issue_transition calls in one ordered list."""

    def __init__(self, updated: str) -> None:
        super().__init__(updated)
        self.events: list[str] = []

    def issue_transition(self, issue_key: str, status: str) -> None:
        self.events.append(f"transition {issue_key} {status}")
        super().issue_transition(issue_key, status)

    def issue_update(self, issue_key: str, fields: Any, update: Any = None, **kwargs: Any) -> None:
        self.events.append(f"update {issue_key}")
        super().issue_update(issue_key, fields, update, **kwargs)



def test_add_link_stages_once_and_shows_in_status_and_diff(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)

    add_link(jira_dir, "SAT-2", "Duplicate", "SAT-1")
    add_link(jira_dir, "SAT-2", "Duplicate", "SAT-1")

    shadow = load_shadow(jira_dir, "SAT-2")
    assert shadow is not None
    assert shadow["links"] == [{"type": "Duplicate", "direction": "outward", "key": "SAT-1", "state": "working"}]
    assert [row["links"] for row in shadow_status(jira_dir) if row["key"] == "SAT-2"] == [1]
    assert "+ [working] SAT-2 Duplicate -> SAT-1" in render_diff(jira_dir, "SAT-2")

    commit_shadow(jira_dir, "SAT-2")
    committed = load_shadow(jira_dir, "SAT-2")
    assert committed is not None
    assert committed["links"][0]["state"] == "committed"



def test_add_link_rejects_self_link_bad_direction_and_drafts(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)

    with pytest.raises(ShadowError, match="itself"):
        add_link(jira_dir, "SAT-1", "Duplicate", "SAT-1")
    with pytest.raises(ShadowError, match="direction"):
        add_link(jira_dir, "SAT-1", "Duplicate", "SAT-2", direction="sideways")
    with pytest.raises(ShadowError, match="draft"):
        add_link(jira_dir, "SAT-1", "Duplicate", "DRAFT-1")



def test_remove_link_drops_only_the_staged_link(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    add_link(jira_dir, "SAT-2", "Duplicate", "SAT-1")
    add_link(jira_dir, "SAT-2", "Relates", "SAT-1")

    remove_link(jira_dir, "SAT-2", "Duplicate", "SAT-1")

    shadow = load_shadow(jira_dir, "SAT-2")
    assert shadow is not None
    assert [link["type"] for link in shadow["links"]] == ["Relates"]
    with pytest.raises(ShadowError, match="no staged Duplicate link"):
        remove_link(jira_dir, "SAT-2", "Duplicate", "SAT-1")



def test_push_adds_link_before_closing_as_duplicate(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    add_link(jira_dir, "SAT-2", "Duplicate", "SAT-1")
    add_link(jira_dir, "SAT-2", "Relates", "SAT-1", direction="inward")
    set_field(jira_dir, "SAT-2", "status", "Close")
    set_status_change(jira_dir, "SAT-2", resolution="Won't Do")
    client = OrderedPushJiraClient("2026-07-20T00:00:02.000+0000")

    result = push_shadows(jira_dir, ["SAT-2"], client, progress=None)

    assert result.pushed == 1
    assert client.events == ["update SAT-2", "update SAT-2", "transition SAT-2 Close"]
    assert client.issue_update_calls == [
        ("SAT-2", {}, {"issuelinks": [{"add": {"type": {"name": "Duplicate"}, "outwardIssue": {"key": "SAT-1"}}}]}, False),
        ("SAT-2", {}, {"issuelinks": [{"add": {"type": {"name": "Relates"}, "inwardIssue": {"key": "SAT-1"}}}]}, False),
    ]
    assert load_shadow(jira_dir, "SAT-2") is None



def test_push_skips_link_jira_already_has(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    issue_file = shadow_path(jira_dir, "SAT-2").parent / "issue.json"
    issue = read_json(issue_file)
    issue["fields"]["issuelinks"] = [{"type": {"name": "Duplicate"}, "outwardIssue": {"key": "SAT-1"}}]
    write_json(issue_file, issue)
    add_link(jira_dir, "SAT-2", "Duplicate", "SAT-1")
    client = PushJiraClient("2026-07-20T00:00:02.000+0000")

    client.refreshed_issues["SAT-2"] = issue

    result = push_shadows(jira_dir, ["SAT-2"], client, progress=None)

    assert result.pushed == 1
    assert client.issue_update_calls == []



def test_push_reports_failed_link(tmp_path: Path) -> None:
    class RejectsLink(PushJiraClient):
        def issue_update(self, issue_key: str, fields: Any, update: Any = None, **kwargs: Any) -> None:
            raise RuntimeError("link type not found")

    jira_dir = synced_jira_dir(tmp_path)
    add_link(jira_dir, "SAT-2", "Dupe", "SAT-1")

    result = push_shadows(jira_dir, ["SAT-2"], RejectsLink("2026-07-20T00:00:02.000+0000"), progress=None)

    assert result.failed == 1
    assert "could not add link Dupe -> SAT-1: link type not found" in result.errors[0]
    assert load_shadow(jira_dir, "SAT-2") is not None



@pytest.mark.parametrize("dry_run", [False, True])
def test_push_refuses_links_staged_before_project_became_read_only(tmp_path: Path, dry_run: bool) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    add_link(jira_dir, "SAT-1", "Relates", "SAT-2")
    write_project_registry(jira_dir, (ProjectSettings(key="SAT", read_only=True),))
    client = PushJiraClient("2026-07-20T00:00:01.000+0000")

    result = push_shadows(jira_dir, ["SAT-1"], client, dry_run=dry_run, progress=None)

    assert result.failed == 1
    assert result.pushed == 0
    assert "project SAT is read-only" in result.errors[0]
    assert client.update_calls == []
    assert load_shadow(jira_dir, "SAT-1")["links"][0]["key"] == "SAT-2"

@pytest.mark.parametrize("parent", ["DRAFT-999", "discarded"])
def test_draft_parent_edit_requires_existing_draft(tmp_path: Path, parent: str) -> None:
    key = draft(tmp_path, type="Story", summary="Child")
    if parent == "discarded":
        parent = draft(tmp_path, type="Epic", summary="Gone")
        discard_draft(tmp_path, parent)
    before = load_draft(tmp_path, key)
    with pytest.raises(ShadowError, match="not an existing draft"):
        set_field(tmp_path, key, "parent", parent)
    assert load_draft(tmp_path, key) == before


@pytest.mark.parametrize("operation", ["set", "unset"])
def test_draft_field_edits_recheck_read_only_project(tmp_path: Path, operation: str) -> None:
    key = draft(tmp_path, type="Story", summary="Child", priority="High")
    before = load_draft(tmp_path, key)
    write_project_registry(tmp_path, (ProjectSettings(key="SAT", read_only=True),))
    with pytest.raises(ShadowError, match="project SAT is read-only"):
        if operation == "set":
            set_field(tmp_path, key, "priority", "Low")
        else:
            unset_field(tmp_path, key, "priority")
    assert load_draft(tmp_path, key) == before


def test_synced_draft_project_issue_uses_shadow_and_allocator_skips_it(tmp_path: Path) -> None:
    from jira_workbench.view import detailed_shadow_report_lines

    write_json(tmp_path / "components/_unassigned/DRAFT-1/issue.json", {
        "key": "DRAFT-1", "fields": {"summary": "Real issue", "project": {"key": "DRAFT"}},
    })
    key = draft(tmp_path, type="Story", summary="Local draft")
    assert key == "DRAFT-2"
    set_field(tmp_path, "DRAFT-1", "summary", "Real edit")
    set_field(tmp_path, "DRAFT-1", "priority", "High")
    unset_field(tmp_path, "DRAFT-1", "priority")
    commit_shadow(tmp_path, "DRAFT-1")
    assert load_shadow(tmp_path, "DRAFT-1")["fields"] == {"summary": "Real edit"}
    assert "Real edit" in render_diff(tmp_path, "DRAFT-1")
    assert "Real edit" in "\n".join(detailed_shadow_report_lines(tmp_path, ["DRAFT-1"]))
    assert load_draft(tmp_path, key)["fields"]["summary"] == "Local draft"
    # Even a pre-existing collision must not redirect a synced issue's edits.
    write_json(tmp_path / "drafts/DRAFT-1.json", {"key": "DRAFT-1", "fields": {"summary": "Unrelated"}})
    set_field(tmp_path, "DRAFT-1", "summary", "Still real")
    assert load_draft(tmp_path, "DRAFT-1")["fields"]["summary"] == "Unrelated"


@pytest.mark.parametrize("valid_parent", [True, False])
def test_dry_run_orders_draft_parent_and_existing_child_without_writing(tmp_path: Path, valid_parent: bool) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    parent = draft(jira_dir, type="Epic" if valid_parent else "Unavailable", summary="Parent")
    set_field(jira_dir, "SAT-1", "parent", {"key": parent})
    before = {p.relative_to(jira_dir): p.read_bytes() for p in jira_dir.rglob('*') if p.is_file()}
    client = DraftJiraClient(updated=str(load_shadow(jira_dir, "SAT-1")["baseUpdated"]))

    result = push_shadows(jira_dir, ["SAT-1", parent], client, dry_run=True, progress=None)

    assert (result.pushed, result.blocked, result.failed) == ((2, 0, 0) if valid_parent else (0, 1, 1))
    assert client.created == [] and client.update_calls == []
    assert before == {p.relative_to(jira_dir): p.read_bytes() for p in jira_dir.rglob('*') if p.is_file()}


@pytest.mark.parametrize("failing_parent", [False, True])
def test_draft_child_waits_for_existing_parent_shadow(tmp_path: Path, failing_parent: bool) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    set_field(jira_dir, "SAT-1", "type", "Epic")
    key = draft(jira_dir, type="Story", summary="Child", parent="SAT-1")

    class PromotionClient(DraftJiraClient):
        promoted = False

        def update_issue_field(self, key: str, fields: dict[str, Any], notify_users: bool = True) -> None:
            if key == "SAT-1":
                if failing_parent:
                    raise RuntimeError("Promotion refused")
                self.promoted = True
            super().update_issue_field(key, fields, notify_users=notify_users)

        def issue_create(self, fields: dict[str, Any]) -> dict[str, str]:
            assert self.promoted, "child created before parent promotion"
            return super().issue_create(fields)

    client = PromotionClient(updated=str(load_shadow(jira_dir, "SAT-1")["baseUpdated"]))
    result = push_shadows(jira_dir, [key, "SAT-1"], client, progress=None)

    assert (result.pushed, result.blocked, result.failed) == ((0, 1, 1) if failing_parent else (2, 0, 0))
    assert len(client.created) == (0 if failing_parent else 1)


def test_deferred_update_failure_marks_failure_and_retry_does_not_recreate(tmp_path: Path) -> None:
    class RejectUpdate(DraftJiraClient):
        def update_issue_field(self, key: str, fields: dict[str, Any], notify_users: bool = True) -> None:
            raise RuntimeError("Version rejected")

    key = draft(tmp_path, type="Story", summary="Child", fixVersion="missing")
    client = RejectUpdate()
    result = push_shadows(tmp_path, [key], client, progress=None)
    assert result.failed == 1
    assert result.pushed == 1
    assert "created SAT-1000" in result.errors[0]
    assert pushed_draft_keys(tmp_path)[key] == "SAT-1000"
    push_shadows(tmp_path, [], client, progress=None)
    assert len(client.created) == 1


@pytest.mark.parametrize("cache_has_link,remote_has_link", [(True, False), (False, True)])
def test_push_link_duplicate_detection_uses_current_jira_relationships(
    tmp_path: Path, cache_has_link: bool, remote_has_link: bool,
) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    path = shadow_path(jira_dir, "SAT-2").parent / "issue.json"
    issue = read_json(path)
    link = {"type": {"name": "Duplicate"}, "outwardIssue": {"key": "SAT-1"}}
    issue["fields"]["issuelinks"] = [link] if cache_has_link else []
    write_json(path, issue)
    add_link(jira_dir, "SAT-2", "Duplicate", "SAT-1")
    client = PushJiraClient("2026-07-21T00:00:00.000+0000")
    remote = {"key": "SAT-2", "fields": {**issue["fields"], "issuelinks": [link] if remote_has_link else []}}
    client.refreshed_issues["SAT-2"] = remote

    result = push_shadows(jira_dir, ["SAT-2"], client, progress=None)

    assert (result.pushed, result.failed) == (1, 0)
    assert len(client.issue_update_calls) == (0 if remote_has_link else 1)
    assert load_shadow(jira_dir, "SAT-2") is None


def test_failed_live_link_read_keeps_shadow_and_does_not_transition(tmp_path: Path) -> None:
    class FailLiveLinks(PushJiraClient):
        def get_issue(self, issue_id_or_key: str, fields: Any = None, **kwargs: Any) -> Any:
            if fields == "*all":
                raise RuntimeError("Jira unavailable")
            return super().get_issue(issue_id_or_key, fields, **kwargs)

    jira_dir = synced_jira_dir(tmp_path)
    add_link(jira_dir, "SAT-2", "Duplicate", "SAT-1")
    set_field(jira_dir, "SAT-2", "status", "Close")
    client = FailLiveLinks("2026-07-20T00:00:02.000+0000")
    result = push_shadows(jira_dir, ["SAT-2"], client, progress=None)
    assert result.failed == 1
    assert "could not read current Jira links" in result.errors[0]
    assert client.transition_calls == []
    assert load_shadow(jira_dir, "SAT-2")["links"]
