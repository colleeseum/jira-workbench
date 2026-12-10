from __future__ import annotations

from pathlib import Path
from typing import Any

from jira_workbench.sync import (
    SyncConfig,
    SyncError,
    backfill_missing_parents,
    build_index_jql,
    build_manifest,
    component_slug,
    detect_deleted_issues,
    find_existing_issue,
    issue_key_sort_key,
    issue_project_key,
    issue_summary,
    normalize_issue,
    normalize_work_items,
    read_json,
    remove_deleted_issues,
    status_category_key,
    sync_project,
    write_json,
)


class FakeJiraClient:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    def get_project_versions(self, key: str) -> Any:
        self.calls.append(("get_project_versions", key))
        return [
            {"id": "10001", "name": "helm-chart-sa 3.3.0", "released": True},
            {"id": "10002", "name": "helm-chart-sa 3.4.0", "released": False},
        ]

    def enhanced_jql_get_list_of_tickets(
        self,
        jql: str,
        fields: str | list[str] = "*all",
        limit: int | None = None,
        expand: str | None = None,
    ) -> list[dict[str, Any]]:
        self.calls.append(("enhanced_jql_get_list_of_tickets", jql, fields, limit))
        return [
            {"key": "SAT-1", "fields": {"updated": "2026-07-20T00:00:01.000+0000"}},
            {"key": "SAT-2", "fields": {"updated": "2026-07-20T00:00:02.000+0000"}},
        ]

    def get_issue(
        self,
        issue_id_or_key: str,
        fields: str | list | tuple | set | None = None,
        properties: str | None = None,
        update_history: bool = True,
        expand: str | None = None,
    ) -> Any:
        self.calls.append(("get_issue", issue_id_or_key, fields))
        key = issue_id_or_key
        if key == "SAT-100":
            # SAT-1's parent, deliberately never one of this fixture's own
            # work items -- simulates a parent that isn't independently
            # fetchable (e.g. permissions), so backfill_missing_parents
            # skips it gracefully instead of adding a 3rd synced issue that
            # every test relying on this fixture's "2 issues" shape would
            # otherwise have to account for.
            raise RuntimeError("simulated: SAT-100 is not fetchable in this fixture")
        component = "API Team" if key == "SAT-1" else None
        return {
            "key": key,
            "fields": {
                "summary": f"Summary for {key}",
                "status": {"name": "Open"},
                "priority": {"name": "Medium"},
                "assignee": {"displayName": "Serge Colle"},
                "issuetype": {"name": "Task"},
                "updated": f"2026-07-20T00:00:0{key[-1]}.000+0000",
                "fixVersions": [{"name": "helm-chart-sa 3.4.4"}] if key == "SAT-1" else [],
                "parent": (
                    {"key": "SAT-100", "fields": {"summary": "Feature Epic"}} if key == "SAT-1" else None
                ),
                "customfield_10071": {"value": component} if component else None,
                "attachment": [{"filename": "notes.txt"}] if key == "SAT-1" else [],
            },
        }

    def issue_get_comments(self, issue_id: str) -> Any:
        self.calls.append(("issue_get_comments", issue_id))
        return {"comments": [{"body": "comment"}]} if issue_id == "SAT-1" else {"comments": []}

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        raise AssertionError("comment pagination should not be exercised by these tests")

    def resource_url(self, resource: str, api_root: str = "rest/api", api_version: str | int = "latest") -> str:
        return f"https://example.atlassian.net/rest/api/3/{resource}"

    def get_all_fields(self) -> Any:
        self.calls.append(("get_all_fields",))
        return [
            {"id": "customfield_10071", "name": "Component Team", "custom": True},
            {"id": "customfield_10082", "name": "Customers SAT", "custom": True},
        ]


class FakeJiraClientWithoutIndexUpdated(FakeJiraClient):
    def enhanced_jql_get_list_of_tickets(
        self,
        jql: str,
        fields: str | list[str] = "*all",
        limit: int | None = None,
        expand: str | None = None,
    ) -> list[dict[str, Any]]:
        self.calls.append(("enhanced_jql_get_list_of_tickets", jql, fields, limit))
        return [{"key": "SAT-1"}, {"key": "SAT-2"}]


class FakeJiraClientRecordingExpand(FakeJiraClient):
    """FakeJiraClient's own recorded calls deliberately omit `expand` (its
    3-tuple shape, e.g. ("get_issue", "SAT-1", "*all"), is asserted on
    verbatim by several other tests) -- this subclass captures it
    separately instead of changing that shared shape."""

    def __init__(self) -> None:
        super().__init__()
        self.expand_seen: list[str | None] = []

    def get_issue(
        self,
        issue_id_or_key: str,
        fields: str | list | tuple | set | None = None,
        properties: str | None = None,
        update_history: bool = True,
        expand: str | None = None,
    ) -> Any:
        self.expand_seen.append(expand)
        return super().get_issue(issue_id_or_key, fields, properties, update_history, expand)


def test_normalize_work_items_accepts_common_shapes() -> None:
    assert normalize_work_items([{"key": "A-1"}]) == [{"key": "A-1"}]
    assert normalize_work_items({"values": [{"key": "A-1"}]}) == [{"key": "A-1"}]
    assert normalize_work_items({"issues": [{"key": "A-1"}]}) == [{"key": "A-1"}]


def test_normalize_issue_accepts_single_item_list() -> None:
    assert normalize_issue([{"key": "A-1"}], "A-1") == {"key": "A-1"}


def test_normalize_issue_rejects_unexpected_shape() -> None:
    try:
        normalize_issue([], "A-1")
    except SyncError as exc:
        assert "Jira work item A-1 returned unexpected JSON" in str(exc)
    else:
        raise AssertionError("expected SyncError")


def test_component_slug_matches_original_shell_behavior() -> None:
    issue = {"fields": {"customfield_10071": {"value": "API Team / Core"}}}
    assert component_slug(issue, "customfield_10071") == "api-team---core"


def test_component_slug_uses_native_components_by_default() -> None:
    issue = {"fields": {"components": [{"name": "Helm Chart"}, {"name": "Cloud"}]}}
    assert component_slug(issue, "components") == "helm-chart--cloud"


def test_issue_key_sort_key_sorts_by_numeric_suffix() -> None:
    keys = ["SAT-100", "SAT-9", "SAT-10", "SAT-2"]

    assert sorted(keys, key=issue_key_sort_key) == ["SAT-2", "SAT-9", "SAT-10", "SAT-100"]


def test_find_existing_issue_finds_via_glob_without_a_hint(tmp_path: Path) -> None:
    write_json(tmp_path / "components/helm-chart/SAT-1/issue.json", {"key": "SAT-1"})

    path = find_existing_issue(tmp_path / "components", "SAT-1")

    assert path == tmp_path / "components/helm-chart/SAT-1/issue.json"


def test_find_existing_issue_uses_the_hint_directly(tmp_path: Path) -> None:
    write_json(tmp_path / "components/helm-chart/SAT-1/issue.json", {"key": "SAT-1"})

    path = find_existing_issue(tmp_path / "components", "SAT-1", component_hint="helm-chart")

    assert path == tmp_path / "components/helm-chart/SAT-1/issue.json"


def test_find_existing_issue_falls_back_to_glob_when_hint_is_stale(tmp_path: Path) -> None:
    # A hint that no longer matches reality (e.g. built from a stale
    # manifest) must not silently return "not found" -- it should fall back
    # to the same glob search a missing hint would use.
    write_json(tmp_path / "components/helm-chart/SAT-1/issue.json", {"key": "SAT-1"})

    path = find_existing_issue(tmp_path / "components", "SAT-1", component_hint="terraform")

    assert path == tmp_path / "components/helm-chart/SAT-1/issue.json"


def test_find_existing_issue_none_when_missing(tmp_path: Path) -> None:
    assert find_existing_issue(tmp_path / "components", "SAT-1") is None
    assert find_existing_issue(tmp_path / "components", "SAT-1", component_hint="helm-chart") is None


def test_find_existing_issue_with_a_valid_hint_never_globs(tmp_path: Path, monkeypatch) -> None:
    # The whole point of component_hint is to skip the `*/{key}/...`
    # wildcard glob (an O(every component directory) scan) -- a valid hint
    # must resolve via one direct path check, not fall through to it.
    from pathlib import Path as PathClass

    write_json(tmp_path / "components/helm-chart/SAT-1/issue.json", {"key": "SAT-1"})

    def fail_glob(self, pattern):
        raise AssertionError(f"glob({pattern!r}) should not have been called with a valid hint")

    monkeypatch.setattr(PathClass, "glob", fail_glob)

    path = find_existing_issue(tmp_path / "components", "SAT-1", component_hint="helm-chart")

    assert path == tmp_path / "components/helm-chart/SAT-1/issue.json"


def test_issue_project_key_prefers_synced_fields_project() -> None:
    issue = {"key": "SAT-1", "fields": {"project": {"key": "SAT", "name": "Solution Architecture Team"}}}

    assert issue_project_key(issue) == "SAT"


def test_issue_project_key_falls_back_to_key_prefix_when_project_field_missing() -> None:
    assert issue_project_key({"key": "OTHERPROJ-45", "fields": {}}) == "OTHERPROJ"
    assert issue_project_key({"key": "OTHERPROJ-45"}) == "OTHERPROJ"


def test_issue_project_key_none_when_unresolvable() -> None:
    assert issue_project_key({}) is None
    assert issue_project_key({"key": "not-a-jira-key"}) is None


def test_status_category_key_reads_the_real_category_not_the_name() -> None:
    # Regression: a custom workflow status like "Solved" belongs to Jira's
    # "Done" category without ever being *named* "done"/"closed"/"resolved"
    # -- must read statusCategory.key, not guess from the display name.
    status = {"name": "Solved", "statusCategory": {"key": "done", "name": "Done", "colorName": "green"}}

    assert status_category_key(status) == "done"


def test_status_category_key_none_when_unavailable() -> None:
    assert status_category_key({"name": "Solved"}) is None  # no statusCategory at all
    assert status_category_key("Solved") is None  # shadow-overwritten to a bare name
    assert status_category_key(None) is None


def test_issue_summary_includes_status_category(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/helm-chart/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "summary": "Custom workflow issue",
                "status": {"name": "Solved", "statusCategory": {"key": "done", "name": "Done"}},
            },
        },
    )
    issue_path = tmp_path / "components/helm-chart/SAT-1/issue.json"

    summary = issue_summary("helm-chart", "SAT-1", issue_path, tmp_path)

    assert summary["status"] == "Solved"
    assert summary["statusCategory"] == "done"


def test_build_index_jql_unbounded_by_default() -> None:
    assert build_index_jql("SAT") == "project=SAT ORDER BY key"
    assert build_index_jql("SAT", None) == "project=SAT ORDER BY key"


def test_build_index_jql_excludes_old_done_issues_but_keeps_open_ones() -> None:
    assert build_index_jql("SAT", 12) == (
        "project=SAT AND (statusCategory != Done OR statuscategorychangedate >= -360d) ORDER BY key"
    )


def test_sync_project_threads_history_months_into_the_index_jql(tmp_path: Path) -> None:
    client = FakeJiraClient()

    sync_project(
        SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path, history_months=6),
        client,
        progress=None,
    )

    assert (
        "enhanced_jql_get_list_of_tickets",
        "project=SAT AND (statusCategory != Done OR statuscategorychangedate >= -180d) ORDER BY key",
        ["issuetype", "key", "updated"],
        None,
    ) in client.calls


def test_sync_project_writes_component_layout_and_manifest(tmp_path: Path) -> None:
    client = FakeJiraClient()
    progress: list[str] = []
    result = sync_project(
        SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path),
        client,
        progress=progress.append,
    )

    assert result.work_item_count == 2
    assert result.changed_count == 2
    assert result.skipped_count == 0
    assert result.version_count == 2
    assert ("get_project_versions", "SAT") in client.calls
    assert ("enhanced_jql_get_list_of_tickets", "project=SAT ORDER BY key", ["issuetype", "key", "updated"], None) in client.calls
    assert ("get_issue", "SAT-1", "*all") in client.calls
    assert (tmp_path / "meta/SAT/versions.json").exists()
    assert (tmp_path / "components/api-team/SAT-1/issue.json").exists()
    assert (tmp_path / "components/_unassigned/SAT-2/issue.json").exists()
    assert read_json(tmp_path / "components/api-team/SAT-1/attachments.json") == [{"filename": "notes.txt"}]
    assert read_json(tmp_path / "components/api-team/SAT-1/comments.json") == {"comments": [{"body": "comment"}]}
    assert (tmp_path / "manifest.json").exists()
    manifest = read_json(tmp_path / "manifest.json")
    assert manifest["workItems"][0]["fixVersion"] == "helm-chart-sa 3.4.4"
    assert manifest["workItems"][0]["priority"] == "Medium"
    assert manifest["workItems"][0]["assignee"] == "Serge Colle"
    assert manifest["workItems"][0]["epic"] == "SAT-100"
    assert "[3/7] Syncing changed issues... 1/2 SAT-1 changed=0 unchanged=0" in progress
    assert "[3/7] Syncing changed issues... 2/2 SAT-2 changed=1 unchanged=0" in progress


def test_sync_project_rebuilds_the_index_with_each_projects_own_component_field(tmp_path: Path) -> None:
    from jira_workbench.db import list_items

    # Already synced by an earlier PLAT sync: PLAT uses the native components field, but the
    # issue also has a value in SAT's customfield_10071.
    write_json(
        tmp_path / "components/plat-native/PLAT-7/issue.json",
        {
            "key": "PLAT-7",
            "fields": {
                "summary": "PLAT issue",
                "status": {"name": "Open"},
                "components": [{"name": "Plat Native"}],
                "customfield_10071": {"value": "Not PLAT's field"},
            },
        },
    )

    sync_project(
        SyncConfig(
            project="SAT",
            component_field="customfield_10071",
            jira_dir=tmp_path,
            index_component_fields={"SAT": "components", "PLAT": None},
        ),
        FakeJiraClient(),
        progress=None,
    )

    components = {item["key"]: item["component"] for item in list_items(tmp_path)}
    assert components["PLAT-7"] == "Plat Native"
    # The synced project's own (possibly --component-field overridden) field wins over the map.
    assert components["SAT-1"] == "API Team"


def test_sync_project_fetches_each_issue_with_its_changelog(tmp_path: Path) -> None:
    # expand="changelog" -- written verbatim into issue.json (sync.py does
    # no filtering of the raw API response) so view.py's last_changed_by/
    # resolved_by have something to read on the Detail page, since Jira's
    # plain issue fields carry no "updated by"/"resolved by" person.
    client = FakeJiraClientRecordingExpand()

    sync_project(SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path), client, progress=None)

    # 3 calls, not 2 -- backfill_missing_parents also tries SAT-1's parent
    # (SAT-100, per FakeJiraClient's own docstring not independently
    # fetchable), with the same expand.
    assert client.expand_seen == ["changelog"] * 3


class FakeJiraClientWithFetchableEpic(FakeJiraClient):
    """FakeJiraClient, but SAT-1's parent (SAT-100) can actually be
    fetched -- simulates an epic excluded by a history_months cutoff (or
    just never independently synced) while a child stays in scope."""

    def get_issue(self, issue_id_or_key: str, fields: Any = None, **kwargs: Any) -> Any:
        self.calls.append(("get_issue", issue_id_or_key, fields))
        if issue_id_or_key == "SAT-100":
            return {
                "key": "SAT-100",
                "fields": {
                    "summary": "The real epic",
                    "issuetype": {"name": "Epic"},
                    "status": {"name": "Done"},
                    "updated": "2020-01-01T00:00:00.000+0000",
                },
            }
        return super().get_issue(issue_id_or_key, fields, **kwargs)

    def issue_get_comments(self, issue_id: str) -> Any:
        return {"comments": []} if issue_id == "SAT-100" else super().issue_get_comments(issue_id)


def test_sync_project_backfills_a_parent_excluded_by_the_history_cutoff(tmp_path: Path) -> None:
    client = FakeJiraClientWithFetchableEpic()
    progress: list[str] = []

    result = sync_project(
        SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path, history_months=12),
        client,
        progress=progress.append,
    )

    assert result.backfilled_parent_count == 1
    epic_path = next(tmp_path.glob("components/*/SAT-100/issue.json"))
    assert read_json(epic_path)["fields"]["summary"] == "The real epic"
    assert any("Backfilling parents" in line for line in progress)
    manifest = read_json(tmp_path / "manifest.json")
    assert manifest["workItemCount"] == 3  # SAT-1, SAT-2, and the backfilled SAT-100


class FakeParentClient:
    """Minimal client for backfill_missing_parents tests -- serves whatever
    issue dict `issues` maps a key to, and records get_issue calls."""

    def __init__(self, issues: dict[str, dict[str, Any]], *, unfetchable: set[str] = frozenset()) -> None:
        self.issues = issues
        self.unfetchable = unfetchable
        self.calls: list[str] = []

    def get_issue(self, issue_id_or_key: str, fields: Any = None, **kwargs: Any) -> Any:
        self.calls.append(issue_id_or_key)
        if issue_id_or_key in self.unfetchable:
            raise RuntimeError(f"cannot fetch {issue_id_or_key}")
        return self.issues[issue_id_or_key]

    def issue_get_comments(self, issue_id: str) -> Any:
        return {"comments": []}


def _write_local_issue(tmp_path: Path, key: str, component: str, parent_key: str | None = None) -> None:
    fields: dict[str, Any] = {"summary": f"Summary for {key}", "issuetype": {"name": "Task"}}
    if parent_key:
        fields["parent"] = {"key": parent_key, "fields": {"summary": "stale cached parent summary"}}
    write_json(tmp_path / f"components/{component}/{key}/issue.json", {"key": key, "fields": fields})


def test_backfill_missing_parents_fetches_a_missing_same_project_parent(tmp_path: Path) -> None:
    _write_local_issue(tmp_path, "SAT-1", "helm-chart", parent_key="SAT-100")
    client = FakeParentClient({"SAT-100": {"key": "SAT-100", "fields": {"summary": "The epic", "issuetype": {"name": "Epic"}}}})

    count = backfill_missing_parents(tmp_path, "SAT", client, "components")

    assert count == 1
    assert client.calls == ["SAT-100"]
    epic_path = next(tmp_path.glob("components/*/SAT-100/issue.json"))
    assert read_json(epic_path)["fields"]["summary"] == "The epic"


def test_backfill_missing_parents_reports_a_progress_counter(tmp_path: Path) -> None:
    _write_local_issue(tmp_path, "SAT-1", "helm-chart", parent_key="SAT-100")
    _write_local_issue(tmp_path, "SAT-2", "helm-chart", parent_key="SAT-101")
    client = FakeParentClient(
        {
            "SAT-100": {"key": "SAT-100", "fields": {"summary": "Epic one", "issuetype": {"name": "Epic"}}},
            "SAT-101": {"key": "SAT-101", "fields": {"summary": "Epic two", "issuetype": {"name": "Epic"}}},
        }
    )
    progress: list[str] = []

    count = backfill_missing_parents(tmp_path, "SAT", client, "components", progress=progress.append)

    assert count == 2
    assert any(line.endswith("1/2 SAT-100") or line.endswith("2/2 SAT-100") for line in progress)
    assert any(line.endswith("1/2 SAT-101") or line.endswith("2/2 SAT-101") for line in progress)


def test_backfill_missing_parents_ignores_parent_type(tmp_path: Path) -> None:
    # Not epic-specific -- a subtask's parent Story is backfilled the same way.
    _write_local_issue(tmp_path, "SAT-2", "helm-chart", parent_key="SAT-50")
    client = FakeParentClient({"SAT-50": {"key": "SAT-50", "fields": {"summary": "A story", "issuetype": {"name": "Story"}}}})

    count = backfill_missing_parents(tmp_path, "SAT", client, "components")

    assert count == 1
    assert read_json(next(tmp_path.glob("components/*/SAT-50/issue.json")))["fields"]["issuetype"]["name"] == "Story"


def test_backfill_missing_parents_skips_cross_project_parents(tmp_path: Path) -> None:
    _write_local_issue(tmp_path, "PLAT-1", "helm-chart", parent_key="OTHERPROJ-5")
    client = FakeParentClient({})

    count = backfill_missing_parents(tmp_path, "PLAT", client, "components")

    assert count == 0
    assert client.calls == []


def test_backfill_missing_parents_resolves_multi_level_chains(tmp_path: Path) -> None:
    # SAT-1's parent (SAT-50, a Story) is itself missing, and that Story's
    # own parent (SAT-100, an Epic) is also missing -- one call must
    # resolve both hops, not just the first.
    _write_local_issue(tmp_path, "SAT-1", "helm-chart", parent_key="SAT-50")
    client = FakeParentClient(
        {
            "SAT-50": {
                "key": "SAT-50",
                "fields": {"summary": "A story", "issuetype": {"name": "Story"}, "parent": {"key": "SAT-100"}},
            },
            "SAT-100": {"key": "SAT-100", "fields": {"summary": "The epic", "issuetype": {"name": "Epic"}}},
        }
    )

    count = backfill_missing_parents(tmp_path, "SAT", client, "components")

    assert count == 2
    assert sorted(client.calls) == ["SAT-100", "SAT-50"]
    assert (tmp_path / "components/_unassigned/SAT-50/issue.json").exists() or list(
        tmp_path.glob("components/*/SAT-50/issue.json")
    )
    assert list(tmp_path.glob("components/*/SAT-100/issue.json"))


def test_backfill_missing_parents_skips_unfetchable_parents_without_crashing(tmp_path: Path) -> None:
    _write_local_issue(tmp_path, "SAT-1", "helm-chart", parent_key="SAT-100")
    client = FakeParentClient({}, unfetchable={"SAT-100"})

    progress: list[str] = []
    count = backfill_missing_parents(tmp_path, "SAT", client, "components", progress=progress.append)

    assert count == 0
    assert not list(tmp_path.glob("components/*/SAT-100/issue.json"))
    assert any("could not backfill parent SAT-100" in line for line in progress)


def test_backfill_missing_parents_returns_zero_when_nothing_missing(tmp_path: Path) -> None:
    _write_local_issue(tmp_path, "SAT-1", "helm-chart")

    assert backfill_missing_parents(tmp_path, "SAT", FakeParentClient({}), "components") == 0


def test_sync_project_caches_field_names(tmp_path: Path) -> None:
    from jira_workbench.metadata import load_field_names

    client = FakeJiraClient()
    sync_project(
        SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path),
        client,
        progress=None,
    )

    assert ("get_all_fields",) in client.calls
    assert load_field_names(tmp_path) == {
        "customfield_10071": "Component Team",
        "customfield_10082": "Customers SAT",
    }


def test_sync_project_tolerates_field_name_fetch_failure(tmp_path: Path) -> None:
    class NoFieldsClient(FakeJiraClient):
        def get_all_fields(self) -> Any:
            raise RuntimeError("boom")

    progress: list[str] = []
    result = sync_project(
        SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path),
        NoFieldsClient(),
        progress=progress.append,
    )

    assert result.work_item_count == 2  # sync still completes
    assert any("field name refresh skipped" in line for line in progress)


def test_sync_project_skips_unchanged_items(tmp_path: Path) -> None:
    client = FakeJiraClient()
    config = SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path)
    sync_project(config, client, progress=None)

    client.calls = []
    second = sync_project(config, client, progress=None)

    assert second.changed_count == 0
    assert second.skipped_count == 2
    # SAT-1/SAT-2 themselves are unchanged and shouldn't be re-fetched --
    # backfill_missing_parents retrying SAT-1's still-missing parent
    # (SAT-100, deliberately unfetchable in this fixture) every run is a
    # separate, expected concern this test isn't about.
    assert not any(call[0] == "get_issue" and call[1] in ("SAT-1", "SAT-2") for call in client.calls)


def test_sync_project_force_refetches_even_when_updated_matches(tmp_path: Path) -> None:
    client = FakeJiraClient()
    config = SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path)
    sync_project(config, client, progress=None)

    client.calls = []
    forced_config = SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path, force=True)
    second = sync_project(forced_config, client, progress=None)

    assert second.changed_count == 2
    assert second.skipped_count == 0
    assert ("get_issue", "SAT-1", "*all") in client.calls
    assert ("get_issue", "SAT-2", "*all") in client.calls


def test_sync_project_falls_back_to_view_when_index_has_no_updated(tmp_path: Path) -> None:
    client = FakeJiraClientWithoutIndexUpdated()
    config = SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path)
    sync_project(config, client, progress=None)

    client.calls = []
    second = sync_project(config, client, progress=None)

    assert second.changed_count == 0
    assert second.skipped_count == 2
    assert ("get_issue", "SAT-1", "*all") in client.calls
    assert ("get_issue", "SAT-2", "*all") in client.calls


def test_sync_project_preserves_shadow_when_refreshing_changed_issue(tmp_path: Path) -> None:
    client = FakeJiraClient()
    config = SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path)
    sync_project(config, client, progress=None)
    issue_path = tmp_path / "components/api-team/SAT-1/issue.json"
    issue = read_json(issue_path)
    issue["fields"]["updated"] = "2026-07-19T00:00:01.000+0000"
    write_json(issue_path, issue)
    shadow = {
        "key": "SAT-1",
        "baseUpdated": "2026-07-19T00:00:01.000+0000",
        "state": "working",
        "fields": {"summary": "local summary"},
        "comments": [],
    }
    write_json(tmp_path / "components/api-team/SAT-1/shadow.json", shadow)

    result = sync_project(config, client, progress=None)

    assert result.changed_count == 1
    assert read_json(tmp_path / "components/api-team/SAT-1/shadow.json") == shadow


def test_build_manifest_reads_existing_issue_layout(tmp_path: Path) -> None:
    client = FakeJiraClient()
    sync_project(
        SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path),
        client,
        progress=None,
    )

    manifest = build_manifest(tmp_path)

    assert manifest["workItemCount"] == 2
    assert manifest["components"][0]["component"] == "_unassigned"
    assert manifest["workItems"][0]["path"].startswith("components/")


def test_build_manifest_orders_work_items_by_issue_number(tmp_path: Path) -> None:
    for key in ("SAT-100", "SAT-9", "SAT-10"):
        write_json(
            tmp_path / f"components/helm-chart/{key}/issue.json",
            {"key": key, "fields": {"summary": key, "status": {"name": "To Do"}}},
        )

    manifest = build_manifest(tmp_path)

    assert [item["key"] for item in manifest["workItems"]] == ["SAT-9", "SAT-10", "SAT-100"]
    assert manifest["components"][0]["workItems"] == ["SAT-9", "SAT-10", "SAT-100"]


class FakeJiraClientForDeletionCheck(FakeJiraClient):
    """Controls both JQL shapes sync.py's deleted-issue detection issues:
    the plain project-index query (via `index_keys`) and the `key in
    (...)` disambiguation query (via `still_exists_keys`) used to tell a
    genuine Jira deletion apart from an issue that merely aged out of this
    sync's own history_months cutoff."""

    def __init__(self, index_keys: list[str] | None = None, still_exists_keys: set[str] = frozenset()) -> None:
        super().__init__()
        self.index_keys = ["SAT-1", "SAT-2"] if index_keys is None else index_keys
        self.still_exists_keys = still_exists_keys

    def enhanced_jql_get_list_of_tickets(
        self,
        jql: str,
        fields: str | list[str] = "*all",
        limit: int | None = None,
        expand: str | None = None,
    ) -> list[dict[str, Any]]:
        self.calls.append(("enhanced_jql_get_list_of_tickets", jql, fields, limit))
        if "key in (" in jql:
            return [{"key": key} for key in self.still_exists_keys]
        return [
            {"key": key, "fields": {"updated": f"2026-07-20T00:00:0{key[-1]}.000+0000"}} for key in self.index_keys
        ]


def test_detect_deleted_issues_flags_a_key_missing_from_both_the_index_and_a_direct_lookup(tmp_path: Path) -> None:
    client = FakeJiraClientForDeletionCheck()
    sync_project(SyncConfig(project="SAT", jira_dir=tmp_path), client, progress=None)

    client.still_exists_keys = set()
    deleted, shadow_protected = detect_deleted_issues(tmp_path, "SAT", client, {"SAT-1"})

    assert deleted == ["SAT-2"]
    assert shadow_protected == []


def test_detect_deleted_issues_leaves_a_key_alone_if_jira_still_has_it(tmp_path: Path) -> None:
    client = FakeJiraClientForDeletionCheck()
    sync_project(SyncConfig(project="SAT", jira_dir=tmp_path), client, progress=None)

    client.still_exists_keys = {"SAT-2"}
    deleted, shadow_protected = detect_deleted_issues(tmp_path, "SAT", client, {"SAT-1"})

    assert deleted == []
    assert shadow_protected == []


def test_detect_deleted_issues_reports_but_does_not_flag_a_key_with_unpushed_edits(tmp_path: Path) -> None:
    client = FakeJiraClientForDeletionCheck()
    sync_project(SyncConfig(project="SAT", jira_dir=tmp_path), client, progress=None)
    write_json(tmp_path / "components/_unassigned/SAT-2/shadow.json", {"key": "SAT-2", "fields": {}})

    client.still_exists_keys = set()
    deleted, shadow_protected = detect_deleted_issues(tmp_path, "SAT", client, {"SAT-1"})

    assert deleted == []
    assert shadow_protected == ["SAT-2"]


def test_detect_deleted_issues_returns_nothing_when_no_candidates_are_missing(tmp_path: Path) -> None:
    client = FakeJiraClientForDeletionCheck()
    sync_project(SyncConfig(project="SAT", jira_dir=tmp_path), client, progress=None)

    deleted, shadow_protected = detect_deleted_issues(tmp_path, "SAT", client, {"SAT-1", "SAT-2"})

    assert deleted == []
    assert shadow_protected == []
    assert not any("key in (" in call[1] for call in client.calls if call[0] == "enhanced_jql_get_list_of_tickets")


def test_remove_deleted_issues_deletes_the_local_directory(tmp_path: Path) -> None:
    client = FakeJiraClient()
    sync_project(SyncConfig(project="SAT", jira_dir=tmp_path), client, progress=None)
    directory = tmp_path / "components/_unassigned/SAT-2"
    assert directory.exists()

    removed = remove_deleted_issues(tmp_path, ["SAT-2"])

    assert removed == ["SAT-2"]
    assert not directory.exists()


def test_remove_deleted_issues_moves_the_directory_to_a_recoverable_trash(tmp_path: Path) -> None:
    # Regression (#52 review): Jira hides issues the account can no longer
    # browse exactly like deleted ones, so the local copy must stay recoverable.
    from jira_workbench.sync import trash_dir

    client = FakeJiraClient()
    sync_project(SyncConfig(project="SAT", jira_dir=tmp_path), client, progress=None)
    original = read_json(tmp_path / "components/_unassigned/SAT-2/issue.json")

    remove_deleted_issues(tmp_path, ["SAT-2"])

    trashed = list(trash_dir(tmp_path).glob("SAT-2-*"))
    assert len(trashed) == 1
    assert trash_dir(tmp_path) == tmp_path / "trash"
    assert read_json(trashed[0] / "issue.json") == original
    assert {path.name for path in trashed[0].iterdir()} >= {"issue.json", "comments.json", "attachments.json", "sync.json"}


def test_remove_deleted_issues_keeps_both_copies_when_a_key_is_trashed_twice(tmp_path: Path) -> None:
    from jira_workbench.sync import trash_dir

    for _ in range(2):
        write_json(tmp_path / "components/_unassigned/SAT-2/issue.json", {"key": "SAT-2", "fields": {}})
        assert remove_deleted_issues(tmp_path, ["SAT-2"]) == ["SAT-2"]

    assert len(list(trash_dir(tmp_path).glob("SAT-2-*"))) == 2


def test_remove_deleted_issues_refuses_to_delete_a_directory_with_a_shadow(tmp_path: Path) -> None:
    client = FakeJiraClient()
    sync_project(SyncConfig(project="SAT", jira_dir=tmp_path), client, progress=None)
    directory = tmp_path / "components/_unassigned/SAT-2"
    write_json(directory / "shadow.json", {"key": "SAT-2", "fields": {}})

    removed = remove_deleted_issues(tmp_path, ["SAT-2"])

    assert removed == []
    assert directory.exists()


def test_sync_project_removes_a_locally_synced_issue_deleted_in_jira(tmp_path: Path) -> None:
    client = FakeJiraClientForDeletionCheck()
    config = SyncConfig(project="SAT", jira_dir=tmp_path)
    sync_project(config, client, progress=None)
    assert (tmp_path / "components/_unassigned/SAT-2/issue.json").exists()

    client.index_keys = ["SAT-1"]
    client.still_exists_keys = set()
    progress: list[str] = []
    result = sync_project(config, client, progress=progress.append)

    assert result.deleted_keys == ("SAT-2",)
    assert result.shadow_protected_deleted_keys == ()
    assert not (tmp_path / "components/_unassigned/SAT-2").exists()
    assert any("Moved 1 item(s) no longer found in Jira" in line and "SAT-2" in line for line in progress)
    from jira_workbench import db
    from jira_workbench.sync import trash_dir

    assert (next(trash_dir(tmp_path).glob("SAT-2-*")) / "issue.json").exists()
    assert {item["key"] for item in db.list_items(tmp_path)} == {"SAT-1"}


def test_sync_project_falls_back_to_per_key_checks_when_the_batch_query_is_rejected(tmp_path: Path) -> None:
    # Jira may answer `key in (...)` with HTTP 400 when one listed key no
    # longer exists; that must not abort the sync or hide the other keys.
    import requests

    class RejectingClient(FakeJiraClientForDeletionCheck):
        def enhanced_jql_get_list_of_tickets(self, jql, fields="*all", limit=None, expand=None):
            if "key in (" in jql:
                self.calls.append(("enhanced_jql_get_list_of_tickets", jql, fields, limit))
                keys = jql.split("key in (", 1)[1].rstrip(")").split(", ")
                missing = [key for key in keys if key not in self.still_exists_keys]
                if missing:
                    response = requests.Response()
                    response.status_code = 400
                    raise requests.HTTPError(f"An issue key {missing[0]} does not exist", response=response)
                return [{"key": key} for key in keys]
            return super().enhanced_jql_get_list_of_tickets(jql, fields, limit, expand)

    client = RejectingClient(index_keys=["SAT-1", "SAT-2", "SAT-3"])
    config = SyncConfig(project="SAT", jira_dir=tmp_path)
    sync_project(config, client, progress=None)

    client.index_keys = ["SAT-1"]
    client.still_exists_keys = {"SAT-3"}
    result = sync_project(config, client, progress=None)

    assert result.deleted_keys == ("SAT-2",)
    assert (tmp_path / "components/_unassigned/SAT-3/issue.json").exists()
    assert not (tmp_path / "components/_unassigned/SAT-2").exists()
    single_key_queries = [call[1] for call in client.calls if call[0] == "enhanced_jql_get_list_of_tickets" and "key in (SAT-" in call[1] and "," not in call[1]]
    assert any("key in (SAT-2)" in jql for jql in single_key_queries)


def test_detect_deleted_issues_keeps_a_key_whose_single_lookup_fails_unexpectedly(tmp_path: Path) -> None:
    import requests

    class FailingClient(FakeJiraClientForDeletionCheck):
        def enhanced_jql_get_list_of_tickets(self, jql, fields="*all", limit=None, expand=None):
            if "key in (" in jql:
                response = requests.Response()
                response.status_code = 503
                raise requests.HTTPError("unavailable", response=response)
            return super().enhanced_jql_get_list_of_tickets(jql, fields, limit, expand)

    client = FailingClient()
    sync_project(SyncConfig(project="SAT", jira_dir=tmp_path), client, progress=None)

    deleted, shadow_protected = detect_deleted_issues(tmp_path, "SAT", client, {"SAT-1"})

    assert deleted == []
    assert shadow_protected == []


def test_sync_project_keeps_a_deleted_issue_with_unpushed_edits_and_reports_it(tmp_path: Path) -> None:
    client = FakeJiraClientForDeletionCheck()
    config = SyncConfig(project="SAT", jira_dir=tmp_path)
    sync_project(config, client, progress=None)
    write_json(tmp_path / "components/_unassigned/SAT-2/shadow.json", {"key": "SAT-2", "fields": {}})

    client.index_keys = ["SAT-1"]
    client.still_exists_keys = set()
    progress: list[str] = []
    result = sync_project(config, client, progress=progress.append)

    assert result.deleted_keys == ()
    assert result.shadow_protected_deleted_keys == ("SAT-2",)
    assert (tmp_path / "components/_unassigned/SAT-2/issue.json").exists()
    assert any("kept locally" in line and "SAT-2" in line for line in progress)


def test_sync_project_does_not_delete_an_issue_that_merely_aged_out_of_history_months(tmp_path: Path) -> None:
    client = FakeJiraClientForDeletionCheck()
    config = SyncConfig(project="SAT", jira_dir=tmp_path)
    sync_project(config, client, progress=None)

    client.index_keys = ["SAT-1"]
    client.still_exists_keys = {"SAT-2"}
    result = sync_project(config, client, progress=None)

    assert result.deleted_keys == ()
    assert result.shadow_protected_deleted_keys == ()
    assert (tmp_path / "components/_unassigned/SAT-2/issue.json").exists()


def test_sync_project_refreshes_assignees_components_and_boards(tmp_path: Path, monkeypatch: Any) -> None:
    # One sync should leave every metadata cache `jira-wb meta refresh`
    # covers fresh -- boards last, after the manifest exists, since
    # refresh_boards_api recomputes each item's board membership.
    import jira_workbench.metadata as metadata

    calls: list[str] = []

    def fake_assignees(jira_dir: Path, project: str, client: Any) -> dict[str, Any]:
        calls.append(f"assignees:{project}")
        return {"assignees": [{"displayName": "New Person"}], "source": "internal-access-api"}

    def fake_field_options(jira_dir: Path, project: str, field_id: str, client: Any) -> dict[str, Any]:
        calls.append(f"components:{project}:{field_id}")
        return {"options": [{"value": "a"}, {"value": "b"}]}

    def fake_boards(jira_dir: Path, project: str, client: Any, component_field: str) -> dict[str, Any]:
        assert (jira_dir / "manifest.json").exists()
        calls.append(f"boards:{project}")
        return {"boards": [{"name": "SAT board"}]}

    monkeypatch.setattr(metadata, "refresh_assignees_api", fake_assignees)
    monkeypatch.setattr(metadata, "refresh_component_field_options_api", fake_field_options)
    monkeypatch.setattr(metadata, "refresh_boards_api", fake_boards)

    result = sync_project(
        SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path),
        FakeJiraClient(),
        progress=None,
    )

    assert calls == ["assignees:SAT", "components:SAT:customfield_10071", "boards:SAT"]
    assert (result.assignee_count, result.component_count, result.board_count) == (1, 2, 1)


def test_sync_project_survives_metadata_refresh_failures(tmp_path: Path, monkeypatch: Any) -> None:
    import jira_workbench.metadata as metadata

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("nope")

    for name in ("refresh_assignees_api", "refresh_component_field_options_api", "refresh_boards_api"):
        monkeypatch.setattr(metadata, name, boom)
    progress: list[str] = []

    result = sync_project(
        SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path),
        FakeJiraClient(),
        progress=progress.append,
    )

    assert result.work_item_count == 2
    assert (result.assignee_count, result.component_count, result.board_count) == (None, None, None)
    assert any("assignee refresh skipped: nope" in line for line in progress)
    assert any("board refresh skipped: nope" in line for line in progress)


# --- serve --watch quick sync ------------------------------------------------


class FakeQuickClient(FakeJiraClient):
    """A Jira whose "changed since" query returns `changed` (key -> updated)."""

    def __init__(self, changed: dict[str, str]) -> None:
        super().__init__()
        self.changed = changed

    def enhanced_jql_get_list_of_tickets(self, jql: str, fields: Any = "*all", limit: Any = None, expand: Any = None) -> Any:
        self.calls.append(("enhanced_jql_get_list_of_tickets", jql, fields, limit))
        return [{"key": key, "fields": {"updated": updated}} for key, updated in self.changed.items()]

    def get_issue(self, issue_id_or_key: str, fields: Any = None, properties: Any = None, update_history: bool = True, expand: Any = None) -> Any:
        issue = super().get_issue(issue_id_or_key, fields=fields, expand=expand)
        if issue_id_or_key in self.changed:
            issue["fields"]["updated"] = self.changed[issue_id_or_key]
            issue["fields"]["summary"] = f"Changed {issue_id_or_key}"
        return issue


def _initial_sync(tmp_path: Path) -> None:
    sync_project(SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path), FakeJiraClient(), progress=None)


def test_build_changed_since_jql_keeps_each_projects_history_cutoff() -> None:
    from jira_workbench.sync import QuickSyncProject, build_changed_since_jql

    jql = build_changed_since_jql([QuickSyncProject("SAT", history_months=6), QuickSyncProject("PLAT")], 7)

    assert jql == (
        "((project=SAT AND (statusCategory != Done OR statuscategorychangedate >= -180d)) OR (project=PLAT))"
        " AND updated >= -7m ORDER BY key"
    )


def test_quick_sync_with_no_changes_costs_one_request_and_writes_nothing(tmp_path: Path, monkeypatch: Any) -> None:
    from jira_workbench.sync import QuickSyncProject, quick_sync

    _initial_sync(tmp_path)
    manifest_before = (tmp_path / "manifest.json").read_text()
    client = FakeQuickClient({})

    result = quick_sync(tmp_path, [QuickSyncProject("SAT", "customfield_10071")], client, since_minutes=7)

    assert result.changed_keys == ()
    assert [call[0] for call in client.calls] == ["enhanced_jql_get_list_of_tickets"]
    assert (tmp_path / "manifest.json").read_text() == manifest_before


def test_quick_sync_fetches_only_changed_issues_and_patches_index(tmp_path: Path, monkeypatch: Any) -> None:
    import jira_workbench.metadata as metadata
    from jira_workbench import db
    from jira_workbench.sync import QuickSyncProject, quick_sync

    _initial_sync(tmp_path)
    board_refreshes: list[str] = []
    monkeypatch.setattr(
        metadata, "refresh_boards_api", lambda jira_dir, project, client, field: board_refreshes.append(project) or {"boards": []}
    )
    # SAT-1 is unchanged (same `updated` as on disk -- the overlapping
    # window re-reports it); SAT-2 really changed.
    client = FakeQuickClient({"SAT-1": "2026-07-20T00:00:01.000+0000", "SAT-2": "2026-11-17T10:00:00.000+0000"})

    result = quick_sync(tmp_path, [QuickSyncProject("SAT", "customfield_10071")], client, since_minutes=7)

    assert result.changed_keys == ("SAT-2",)
    assert ("get_issue", "SAT-1", "*all") not in client.calls
    assert read_json(tmp_path / "components/_unassigned/SAT-2/issue.json")["fields"]["summary"] == "Changed SAT-2"
    manifest = read_json(tmp_path / "manifest.json")
    assert [item["key"] for item in manifest["workItems"]] == ["SAT-1", "SAT-2"]
    assert next(item for item in manifest["workItems"] if item["key"] == "SAT-2")["updated"] == "2026-11-17T10:00:00.000+0000"
    conn = db.connect(tmp_path)
    try:
        title = conn.execute("SELECT title FROM items WHERE external_key = 'SAT-2'").fetchone()["title"]
    finally:
        conn.close()
    assert title == "Changed SAT-2"
    assert board_refreshes == ["SAT"]


def test_quick_sync_preserves_shadow_edits(tmp_path: Path) -> None:
    from jira_workbench.sync import QuickSyncProject, quick_sync

    _initial_sync(tmp_path)
    write_json(tmp_path / "components/_unassigned/SAT-2/shadow.json", {"fields": {"summary": "local edit"}})

    quick_sync(
        tmp_path,
        [QuickSyncProject("SAT", "customfield_10071")],
        FakeQuickClient({"SAT-2": "2026-11-17T10:00:00.000+0000"}),
        since_minutes=7,
    )

    assert read_json(tmp_path / "components/_unassigned/SAT-2/shadow.json") == {"fields": {"summary": "local edit"}}


def test_sync_lock_non_blocking_reports_busy(tmp_path: Path) -> None:
    import pytest

    from jira_workbench.sync import SyncLockBusy, sync_lock

    with sync_lock(tmp_path):
        with pytest.raises(SyncLockBusy):
            with sync_lock(tmp_path, blocking=False):
                pass
    with sync_lock(tmp_path, blocking=False):
        pass


def test_quick_sync_ignores_issues_from_unconfigured_projects(tmp_path: Path) -> None:
    from jira_workbench.sync import QuickSyncProject, quick_sync

    _initial_sync(tmp_path)
    client = FakeQuickClient({"OTHER-1": "2026-11-17T10:00:00.000+0000"})

    result = quick_sync(tmp_path, [QuickSyncProject("SAT", "customfield_10071")], client, since_minutes=7)

    assert result.changed_keys == ()
    assert not any(call[0] == "get_issue" for call in client.calls)


def test_quick_sync_moves_an_issue_whose_component_changed(tmp_path: Path, monkeypatch: Any) -> None:
    import jira_workbench.metadata as metadata
    from jira_workbench.sync import QuickSyncProject, quick_sync

    _initial_sync(tmp_path)
    monkeypatch.setattr(metadata, "refresh_boards_api", lambda *args: {"boards": []})

    class MovingClient(FakeQuickClient):
        def get_issue(self, issue_id_or_key: str, **kwargs: Any) -> Any:
            issue = super().get_issue(issue_id_or_key, **kwargs)
            issue["fields"]["customfield_10071"] = {"value": "Platform"}
            return issue

    quick_sync(
        tmp_path,
        [QuickSyncProject("SAT", "customfield_10071")],
        MovingClient({"SAT-2": "2026-11-17T10:00:00.000+0000"}),
        since_minutes=7,
    )

    assert (tmp_path / "components/platform/SAT-2/issue.json").exists()
    assert not (tmp_path / "components/_unassigned/SAT-2").exists()
    manifest = read_json(tmp_path / "manifest.json")
    assert next(item for item in manifest["workItems"] if item["key"] == "SAT-2")["component"] == "platform"
    assert {c["component"]: c["workItems"] for c in manifest["components"]}["platform"] == ["SAT-2"]


def test_update_manifest_items_builds_a_full_manifest_when_none_exists(tmp_path: Path) -> None:
    from jira_workbench.sync import update_manifest_items

    _initial_sync(tmp_path)
    (tmp_path / "manifest.json").unlink()

    update_manifest_items(tmp_path, ["SAT-2"])

    assert [item["key"] for item in read_json(tmp_path / "manifest.json")["workItems"]] == ["SAT-1", "SAT-2"]


def test_sync_refreshes_native_components_before_issues_and_reports_roster_fallback(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import jira_workbench.metadata as metadata

    events: list[str] = []

    class Client(FakeJiraClient):
        def get_project_components(self, project: str) -> Any:
            events.append('components')
            return [{'id': '1', 'name': 'Example'}]

        def enhanced_jql_get_list_of_tickets(self, *args: Any, **kwargs: Any) -> Any:
            events.append('issues')
            assert (tmp_path / 'meta/SAT/components.json').exists()
            return super().enhanced_jql_get_list_of_tickets(*args, **kwargs)

    def assignees(*args: Any, **kwargs: Any) -> Any:
        events.append('assignees')
        return {'assignees': [], 'source': 'role-api-fallback'}

    def boards(*args: Any, **kwargs: Any) -> Any:
        from jira_workbench.db import list_items
        events.append('boards')
        assert len(list_items(tmp_path)) == 2
        return {'boards': []}

    monkeypatch.setattr(metadata, 'refresh_assignees_api', assignees)
    monkeypatch.setattr(metadata, 'refresh_boards_api', boards)
    messages: list[str] = []

    result = sync_project(
        SyncConfig(project='SAT', component_field='components', jira_dir=tmp_path),
        Client(), progress=messages.append,
    )

    assert events == ['assignees', 'components', 'issues', 'boards']
    assert (result.assignee_count, result.component_count, result.board_count) == (0, 1, 0)
    assert any('classic role-based API' in message for message in messages)


def test_quick_sync_indexes_completed_writes_before_later_fetch_failure(tmp_path: Path) -> None:
    from jira_workbench.db import list_items
    from jira_workbench.sync import QuickSyncProject, quick_sync
    import pytest
    _initial_sync(tmp_path)
    class Client(FakeQuickClient):
        def get_issue(self, key: str, **kwargs: Any) -> Any:
            if key == 'SAT-2':
                raise RuntimeError('second fetch failed')
            return super().get_issue(key, **kwargs)
    client = Client({'SAT-1': '2026-08-01T00:00:00Z', 'SAT-2': '2026-08-01T00:00:00Z'})
    with pytest.raises(RuntimeError, match='second fetch failed'):
        quick_sync(tmp_path, [QuickSyncProject('SAT', 'customfield_10071')], client, since_minutes=7)
    rows = {row['key']: row for row in list_items(tmp_path)}
    assert rows['SAT-1']['summary'] == 'Changed SAT-1'
    assert rows['SAT-2']['summary'] != 'Changed SAT-2'


def test_sync_lock_supports_windows_without_fcntl(tmp_path: Path, monkeypatch: Any) -> None:
    import sys
    from types import SimpleNamespace
    from jira_workbench.sync import sync_lock
    calls: list[tuple[int, int]] = []
    fake = SimpleNamespace(LK_NBLCK=1, LK_UNLCK=2,
                           locking=lambda fd, operation, length: calls.append((operation, length)))
    monkeypatch.setitem(sys.modules, 'fcntl', None)
    monkeypatch.setitem(sys.modules, 'msvcrt', fake)
    with sync_lock(tmp_path):
        assert calls == [(1, 1)]
    assert calls == [(1, 1), (2, 1)]


def test_windows_sync_lock_reports_contention_and_releases_on_error(tmp_path: Path, monkeypatch: Any) -> None:
    import sys
    import errno
    from types import SimpleNamespace
    import pytest
    from jira_workbench.sync import sync_lock, SyncLockBusy
    calls: list[int] = []
    def locking(fd: int, operation: int, length: int) -> None:
        calls.append(operation)
        if len(calls) == 1:
            raise OSError(errno.EACCES, 'locked')
    monkeypatch.setitem(sys.modules, 'fcntl', None)
    monkeypatch.setitem(sys.modules, 'msvcrt', SimpleNamespace(LK_NBLCK=1, LK_UNLCK=2, locking=locking))
    with pytest.raises(SyncLockBusy):
        with sync_lock(tmp_path, blocking=False):
            pytest.fail('contended lock entered')
    with pytest.raises(RuntimeError, match='body error'):
        with sync_lock(tmp_path):
            raise RuntimeError('body error')
    assert calls == [1, 1, 2]
