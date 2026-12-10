from __future__ import annotations

from pathlib import Path

import pytest

from jira_workbench.cli import main
from jira_workbench.metadata import remember_field_names
from jira_workbench.shadow import add_comment, delete_comment, edit_comment, load_shadow, set_field
from jira_workbench.sync import SyncConfig, build_manifest, read_json, sync_project, write_json
from jira_workbench.view import (
    NERD_FONT_PRIORITY_ICONS,
    NERD_FONT_TYPE_ICONS,
    PILL_PALETTE,
    PRIORITY_ICONS,
    TYPE_ICONS,
    archived_component_names,
    archived_version_names,
    assignee_first_name_map,
    avatar_url,
    blocked_by_keys,
    comment_body_text,
    comments_text,
    component_counts,
    cycle_component,
    cycle_fix_version,
    cycle_swimlane,
    _directory_component_hint,
    detailed_shadow_report_lines,
    detail_field_rows,
    dev_status_indicator,
    editable_field_choices,
    editable_detail_fields,
    effective_comments_text,
    encode_edit_value,
    extract_field_names,
    filter_items,
    filter_items_for_swimlane,
    find_item_index,
    find_next_item_index,
    format_display_datetime,
    format_issue,
    format_work_item,
    full_diff_texts,
    hierarchy_section,
    item_index_by_key,
    field_label_options,
    index_item_parent_key,
    is_active_issue,
    is_active_item,
    is_archived_item,
    is_archived_version,
    is_stale_done,
    issue_link_groups,
    label_counts,
    label_options,
    label_type_fields,
    last_changed_by,
    filtered_manifest_items,
    linked_freshdesk_ticket_ids,
    linked_jira_keys,
    load_manifest_items,
    issue_parent_key,
    modified_issue_keys,
    normalize_swimlane,
    observed_field_options,
    observed_status_category_map,
    parent_options,
    parse_dev_status_summary,
    pill_color,
    pill_values,
    priority_icon,
    refresh_index_item,
    refresh_stale_index_items,
    report_field_label,
    resolve_fix_version_names,
    resolved_by,
    selectable_field_options,
    shadow_change_summary,
    side_by_side_diff_lines,
    sort_items_for_swimlane,
    swimlane_label,
    text_from_adf,
    type_icon,
    version_options,
    with_local_index_fields,
    wrap_preview_lines,
)
from test_sync import FakeJiraClient


def synced_jira_dir(tmp_path: Path) -> Path:
    sync_project(
        SyncConfig(project="SAT", component_field="customfield_10071", jira_dir=tmp_path),
        FakeJiraClient(),
        progress=None,
    )
    return tmp_path


def test_format_work_item_defaults_to_shadow_when_present(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    set_field(jira_dir, "SAT-1", "description", "Local description")
    add_comment(jira_dir, "SAT-1", "Local comment")

    output = format_work_item(jira_dir, "SAT-1", component_field="customfield_10071")

    assert "Local shadow" in output
    assert "Local description" in output
    assert "Comments" in output
    assert "[local working] Local comment" in output


def test_format_work_item_original_ignores_shadow(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    set_field(jira_dir, "SAT-1", "description", "Local description")

    output = format_work_item(jira_dir, "SAT-1", component_field="customfield_10071", mode="original")

    assert "Local shadow" not in output
    assert "Local description" not in output


def test_format_work_item_diff_shows_shadow_diff(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    set_field(jira_dir, "SAT-1", "description", "Local description")

    output = format_work_item(jira_dir, "SAT-1", component_field="customfield_10071", mode="diff")

    assert "SAT-1 (working)" in output
    assert "field: description" in output
    assert "+\"Local description\"" in output


def test_wrap_preview_lines_keeps_long_urls_intact() -> None:
    url = "https://knowledge.digicert.com/solution/configure-cert-manager-and-digicert-acme-service-with-kubernetes"
    lines = wrap_preview_lines(f"See {url} for details.", 100)

    assert url in lines


def test_side_by_side_diff_lines_aligns_equal_changed_added_removed() -> None:
    before = "one\ntwo\nthree\nfour"
    after = "one\nTWO\nthree\nfive"

    rows = side_by_side_diff_lines(before, after)

    assert ("equal", "one", "one") in rows
    assert ("equal", "three", "three") in rows
    assert ("changed", "two", "TWO") in rows
    assert ("changed", "four", "five") in rows


def test_side_by_side_diff_lines_pads_pure_inserts_and_deletes() -> None:
    before = "keep\nremoved"
    after = "keep\nadded\nadded again"

    rows = side_by_side_diff_lines(before, after)

    assert ("equal", "keep", "keep") in rows
    # "removed" and "added"/"added again" don't align 1:1 (2 after lines vs
    # 1 before line) so difflib treats this block as replace+insert -- the
    # important invariant is every removed-only line has a blank right side
    # and every added-only line has a blank left side.
    tags = {tag for tag, _, _ in rows}
    assert "changed" in tags or "removed" in tags
    for tag, left, right in rows:
        if tag == "removed":
            assert right == ""
        if tag == "added":
            assert left == ""


def test_effective_comments_text_reflects_edits_and_deletes(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    write_json(
        jira_dir / "components/api-team/SAT-1/comments.json",
        {
            "comments": [
                {"id": "10001", "created": "2026-01-01T00:00:00.000+0000", "body": "original one"},
                {"id": "10002", "created": "2026-01-02T00:00:00.000+0000", "body": "original two"},
            ]
        },
    )

    edit_comment(jira_dir, "SAT-1", "10001", "edited one")
    delete_comment(jira_dir, "SAT-1", "10002")
    add_comment(jira_dir, "SAT-1", "brand new comment")

    shadow = load_shadow(jira_dir, "SAT-1")
    before = comments_text(jira_dir, "SAT-1", None)
    after = effective_comments_text(jira_dir, "SAT-1", shadow)

    assert "original one" in before
    assert "original two" in before

    assert "edited one" in after
    assert "original one" not in after  # superseded by the edit
    assert "original two" not in after  # queued for deletion
    assert "brand new comment" in after


def test_full_diff_texts_shows_field_description_and_comment_changes(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    write_json(
        jira_dir / "components/api-team/SAT-1/comments.json",
        {"comments": [{"id": "10001", "created": "2026-01-01T00:00:00.000+0000", "body": "original comment"}]},
    )
    set_field(jira_dir, "SAT-1", "description", "New description")
    edit_comment(jira_dir, "SAT-1", "10001", "edited comment")

    before, after = full_diff_texts(jira_dir, "SAT-1", component_field="customfield_10071")

    assert "original comment" in before
    assert "edited comment" not in before

    assert "New description" in after
    assert "edited comment" in after
    assert "original comment" not in after


def test_cli_view_key_uses_local_shadow(tmp_path: Path, capsys) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    set_field(jira_dir, "SAT-1", "description", "Local description")

    code = main(
        [
            "--config",
            str(tmp_path / "missing.conf"),
            "view",
            "SAT-1",
            "--read-only",
            "--jira-dir",
            str(jira_dir),
            "--component-field",
            "customfield_10071",
        ]
    )

    captured = capsys.readouterr()
    assert code == 0
    assert "Local shadow" in captured.out
    assert "Local description" in captured.out


def test_cli_view_key_opens_interactive_detail_by_default(tmp_path: Path, monkeypatch) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    calls = []

    def fake_interactive_view(*args, **kwargs) -> None:
        calls.append((args, kwargs))

    monkeypatch.setattr("jira_workbench.cli.open_interactive_view", fake_interactive_view)

    code = main(
        [
            "--config",
            str(tmp_path / "missing.conf"),
            "view",
            "SAT-1",
            "--jira-dir",
            str(jira_dir),
            "--component-field",
            "customfield_10071",
        ]
    )

    assert code == 0
    assert calls[0][0][0] == jira_dir
    assert calls[0][1]["initial_key"] == "SAT-1"
    assert calls[0][1]["initial_mode"] == "shadow"


def test_cli_view_passes_swimlane(tmp_path: Path, monkeypatch) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    calls = []

    def fake_interactive_view(*args, **kwargs) -> None:
        calls.append((args, kwargs))

    monkeypatch.setattr("jira_workbench.cli.open_interactive_view", fake_interactive_view)

    code = main(
        [
            "--config",
            str(tmp_path / "missing.conf"),
            "view",
            "--jira-dir",
            str(jira_dir),
            "--component-field",
            "customfield_10071",
            "--swimlane",
            "version",
        ]
    )

    assert code == 0
    assert calls[0][1]["swimlane"] == "version"


def test_cli_view_diff_requires_key(tmp_path: Path, capsys) -> None:
    code = main(
        [
            "--config",
            str(tmp_path / "missing.conf"),
            "view",
            "--jira-dir",
            str(tmp_path / "jira"),
            "--diff",
        ]
    )

    captured = capsys.readouterr()
    assert code == 2
    assert "--diff and --original require a work item key" in captured.err


def test_text_from_adf_keeps_inline_paragraph_text_together() -> None:
    value = {
        "type": "paragraph",
        "content": [
            {"type": "text", "text": "Use "},
            {"type": "text", "text": "sd-stack"},
            {"type": "text", "text": " release"},
        ],
    }

    assert text_from_adf(value) == "Use sd-stack release"


def test_text_from_adf_simplifies_smart_link_wiki_markup() -> None:
    url = "https://knowledge.digicert.com/solution/configure-cert-manager"
    assert text_from_adf(f"See [{url}|{url}|smart-link] for details.") == f"See {url} for details."
    assert text_from_adf(f"See [{url}|smart-link] for details.") == f"See {url} for details."
    assert (
        text_from_adf(f"See [the docs|{url}|smart-link] for details.")
        == f"See the docs ({url}) for details."
    )


def test_comment_body_text_simplifies_smart_link_wiki_markup() -> None:
    url = "https://knowledge.digicert.com/solution/configure-cert-manager"
    comment = {"body": f"See [{url}|{url}|smart-link] for details."}
    assert comment_body_text(comment) == f"See {url} for details."


def test_format_issue_uses_native_components_by_default() -> None:
    issue = {
        "key": "SAT-717",
        "fields": {
            "summary": "Restart on unrelated helm upgrade",
            "issuetype": {"name": "Bug"},
            "status": {"name": "In Progress"},
            "fixVersions": [{"name": "helm-chart-sa 3.5.0"}],
            "components": [{"name": "platform"}],
            "customfield_10071": {"value": "helm-chart"},
            "assignee": {"displayName": "Serge Colle"},
            "reporter": {"displayName": "Serge Colle"},
            "updated": "2026-06-16T12:47:46.582-0400",
            "created": "2026-06-16T11:26:25.043-0400",
            "description": "Body",
        },
    }

    output = format_issue(issue)
    metadata = output.split("Description", 1)[0]

    assert "Components" in metadata
    assert "platform" in metadata


def test_format_issue_can_override_component_display_field() -> None:
    issue = {
        "key": "SAT-717",
        "fields": {
            "summary": "Restart on unrelated helm upgrade",
            "issuetype": {"name": "Bug"},
            "status": {"name": "In Progress"},
            "fixVersions": [{"name": "helm-chart-sa 3.5.0"}],
            "components": [{"name": "platform"}],
            "parent": {
                "key": "SAT-689",
                "fields": {
                    "summary": (
                        "RELEASE_V1.3.0 with a long parent summary that should span "
                        "the full metadata width"
                    )
                },
            },
            "assignee": {"displayName": "Serge Colle"},
            "reporter": {"displayName": "Serge Colle"},
            "customfield_10071": {"value": "helm-chart"},
            "updated": "2026-06-16T12:47:46.582-0400",
            "created": "2026-06-16T11:26:25.043-0400",
            "description": "Body",
        },
    }

    output = format_issue(issue, component_field="customfield_10071")
    metadata = output.split("Description", 1)[0]

    assert "Fix versions" in metadata
    assert "helm-chart-sa 3.5.0" in metadata
    assert "Components" in metadata
    assert "helm-chart" in metadata
    assert "platform" not in metadata
    assert metadata.index("Fix versions") < metadata.index("Assignee")
    assert "Other fields" not in output


def test_editable_field_choices_replace_native_components_with_override_field() -> None:
    choices = editable_field_choices("customfield_10071")

    assert ("Summary", "summary") in choices
    assert ("Components", "customfield_10071") in choices
    assert ("Components", "components") not in choices
    assert ("Parent", "parent") in choices


def test_clone_prefill_copies_fields_and_suffixes_summary(tmp_path: Path) -> None:
    from jira_workbench.view import clone_prefill

    issue = {
        "key": "SAT-1",
        "fields": {
            "summary": "Original title",
            "description": "Original body",
            "issuetype": {"name": "Task"},
            "priority": {"name": "High"},
            "components": [{"name": "helm-chart"}],
            "fixVersions": [{"name": "2026.07"}],
            "labels": ["infra", "helm"],
            "assignee": {"displayName": "Alex"},
            "parent": {"key": "SAT-100"},
        },
    }

    prefill = clone_prefill(tmp_path, issue, "components")

    assert prefill["type"] == "Task"
    assert prefill["summary"] == "Original title (clone)"
    assert prefill["description"] == "Original body"
    assert prefill["component"] == "helm-chart"
    assert prefill["version"] == "2026.07"
    assert prefill["priority"] == "High"
    assert prefill["labels"] == "infra, helm"
    assert prefill["assignee"] == "Alex"
    assert prefill["parent"] == "SAT-100"


def test_clone_prefill_uses_custom_component_field_and_handles_blank_summary(tmp_path: Path) -> None:
    from jira_workbench.view import clone_prefill

    issue = {
        "key": "SAT-2",
        "fields": {
            "summary": "",
            "issuetype": {"name": "Bug"},
            "customfield_10071": {"value": "gateway"},
            "components": [{"name": "stray-native"}],
        },
    }

    prefill = clone_prefill(tmp_path, issue, "customfield_10071")

    assert prefill["summary"] == ""  # no source summary -- nothing to suffix
    assert prefill["component"] == "gateway"
    assert prefill["description"] == ""
    assert prefill["version"] == ""
    assert prefill["labels"] == ""


def test_detail_field_rows_include_description_and_global_component_override() -> None:
    issue = {
        "key": "SAT-1",
        "fields": {
            "summary": "Editable title",
            "issuetype": {"name": "Task"},
            "status": {"name": "Open"},
            "priority": {"name": "Medium"},
            "customfield_10071": {"value": "helm-chart"},
            "description": "Body",
        },
    }

    rows = detail_field_rows(issue, "customfield_10071")

    assert ("Components", "customfield_10071", "helm-chart") in rows
    assert ("Description", "description", "Body") in rows
    assert ("Summary", "summary", "Editable title") in rows
    assert ("Priority", "priority", "Medium") in rows
    assert "description" in editable_detail_fields("customfield_10071")
    assert "summary" in editable_detail_fields("customfield_10071")
    assert "priority" in editable_detail_fields("customfield_10071")


def test_detail_field_rows_include_editable_summary() -> None:
    issue = {
        "key": "SAT-1",
        "fields": {
            "summary": "Editable title",
            "issuetype": {"name": "Story"},
            "status": {"name": "To Do"},
        },
    }

    rows = detail_field_rows(issue, "components")

    assert ("Summary", "summary", "Editable title") in rows


def test_detail_field_rows_show_parent_none_when_unset() -> None:
    issue = {
        "key": "SAT-1",
        "fields": {
            "summary": "No parent",
            "issuetype": {"name": "Story"},
            "status": {"name": "To Do"},
        },
    }

    rows = detail_field_rows(issue, "components")

    assert ("Parent", "parent", "(none)") in rows


CUSTOM_LABELS_FIELD_META = {
    "customfield_10082": {
        "name": "Customers SAT",
        "schema": {"type": "array", "custom": "com.atlassian.jira.plugin.system.customfieldtypes:labels"},
    }
}
DUE_DATE_EDIT_FIELDS = {"duedate": {"name": "Due date", "schema": {"type": "date"}}}


def test_label_type_fields_always_includes_native_labels() -> None:
    assert label_type_fields(None) == [("labels", "Labels")]
    assert label_type_fields({}) == [("labels", "Labels")]


def test_label_type_fields_discovers_custom_labels_schema_field() -> None:
    result = label_type_fields(CUSTOM_LABELS_FIELD_META)

    # Sorted by display name -- "Customers SAT" sorts before "Labels".
    assert result == [("customfield_10082", "Customers SAT"), ("labels", "Labels")]


def test_label_type_fields_ignores_non_labels_custom_fields() -> None:
    edit_fields = {
        "customfield_10071": {
            "name": "Components",
            "schema": {"type": "option", "custom": "com.atlassian.jira.plugin.system.customfieldtypes:select"},
        }
    }

    assert label_type_fields(edit_fields) == [("labels", "Labels")]


def test_field_label_options_generalizes_to_any_field(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/helm-chart/SAT-1/issue.json",
        {"key": "SAT-1", "fields": {"customfield_10082": ["acme", "globex"]}},
    )
    write_json(
        tmp_path / "components/helm-chart/SAT-2/issue.json",
        {"key": "SAT-2", "fields": {"customfield_10082": ["acme"]}},
    )

    assert field_label_options(tmp_path, "customfield_10082") == ["acme", "globex"]


def test_type_icon_defaults_to_plain_unicode_shapes() -> None:
    assert type_icon("Epic") == ("◆", "#a855f7")
    assert type_icon("Story") == ("●", "#22c55e")
    assert type_icon("Task") == ("■", "#3b82f6")
    assert type_icon("Bug") == ("▲", "#ef4444")
    assert type_icon("Sub-task") == ("▪", "#06b6d4")
    assert type_icon("Unknown type") == ("○", "dim")


def test_type_icon_colors_are_explicit_hex_not_ansi_names() -> None:
    # Bare ANSI color names (e.g. "blue") are ColorType.STANDARD in Rich --
    # their rendered color depends on the terminal's own (often themed) ANSI
    # palette rather than a fixed RGB value, unlike Textual's own chrome.
    # Regression guard: every non-default type color must be explicit hex.
    for glyph, color in TYPE_ICONS.values():
        assert color.startswith("#"), f"{glyph!r} uses a bare color name: {color!r}"
    for glyph, color in NERD_FONT_TYPE_ICONS.values():
        assert color.startswith("#"), f"{glyph!r} uses a bare color name: {color!r}"


def test_type_icon_nerd_font_uses_verified_v3_codepoints() -> None:
    assert type_icon("Epic", nerd_font=True) == ("", "#a855f7")  # oct-rocket
    assert type_icon("Story", nerd_font=True) == ("\U000f00c0", "#22c55e")  # md-bookmark
    assert type_icon("Task", nerd_font=True) == ("", "#3b82f6")  # fa-square_check
    assert type_icon("Bug", nerd_font=True) == ("", "#ef4444")  # fa-bug
    assert type_icon("Subtask", nerd_font=True) == ("\U000f060d", "#06b6d4")  # md-subdirectory_arrow_right
    assert type_icon("Unknown type", nerd_font=True) == ("", "dim")  # oct-dot_fill


def test_priority_icon_defaults_to_plain_unicode_arrows() -> None:
    assert priority_icon("Highest") == ("⇈", "#ef4444")
    assert priority_icon("High") == ("↑", "#f59e0b")
    assert priority_icon("Medium") == ("=", "#94a3b8")
    assert priority_icon("Low") == ("↓", "#06b6d4")
    assert priority_icon("Lowest") == ("⇊", "#22c55e")
    assert priority_icon("Unknown priority") == ("", "dim")


def test_priority_icon_colors_are_explicit_hex_not_ansi_names() -> None:
    # Same regression guard as test_type_icon_colors_are_explicit_hex_not_ansi_names.
    for glyph, color in PRIORITY_ICONS.values():
        assert color.startswith("#"), f"{glyph!r} uses a bare color name: {color!r}"
    for glyph, color in NERD_FONT_PRIORITY_ICONS.values():
        assert color.startswith("#"), f"{glyph!r} uses a bare color name: {color!r}"


def test_priority_icon_nerd_font_uses_verified_v3_codepoints() -> None:
    assert priority_icon("Highest", nerd_font=True) == ("\U000f013f", "#ef4444")  # md-chevron_double_up
    assert priority_icon("High", nerd_font=True) == ("\U000f0143", "#f59e0b")  # md-chevron_up
    assert priority_icon("Low", nerd_font=True) == ("\U000f0140", "#06b6d4")  # md-chevron_down
    assert priority_icon("Lowest", nerd_font=True) == ("\U000f013c", "#22c55e")  # md-chevron_double_down
    assert priority_icon("Medium", nerd_font=True) == ("\U000f01fc", "#94a3b8")  # md-equal
    assert priority_icon("Unknown priority", nerd_font=True) == ("", "dim")


def test_pill_color_is_deterministic_across_calls() -> None:
    assert pill_color("backend") == pill_color("backend")
    assert pill_color("v1.0") == pill_color("v1.0")


def test_pill_color_returns_a_palette_hex() -> None:
    assert pill_color("backend") in PILL_PALETTE
    assert pill_color("") in PILL_PALETTE


def test_pill_color_differs_for_different_names_at_least_sometimes() -> None:
    # Not a strict requirement (a palette of 10 permits collisions), but a
    # handful of distinct real-world label names landing on the same single
    # color for all of them would defeat the point of the feature.
    colors = {pill_color(name) for name in ("backend", "frontend", "urgent", "flaky", "docs")}
    assert len(colors) > 1


def test_pill_values_normalizes_lists_dicts_strings_and_none() -> None:
    assert pill_values(["urgent", "flaky"]) == ["urgent", "flaky"]
    assert pill_values([{"name": "v1.0"}, {"name": "v2.0"}]) == ["v1.0", "v2.0"]
    assert pill_values({"name": "Backend"}) == ["Backend"]
    assert pill_values("Backend") == ["Backend"]
    assert pill_values(None) == []
    assert pill_values([]) == []
    assert pill_values([{"name": ""}, None]) == []


def test_assignee_first_name_map_shortens_when_first_names_are_unique() -> None:
    names = ["Alex Epic", "Jordan Chen", "Jordan Chen", ""]

    assert assignee_first_name_map(names) == {"Alex Epic": "Alex", "Jordan Chen": "Jordan"}


def test_assignee_first_name_map_falls_back_to_full_names_on_collision() -> None:
    names = ["Alex Smith", "Alex Jones"]

    assert assignee_first_name_map(names) == {}


def test_assignee_first_name_map_ignores_blank_names() -> None:
    assert assignee_first_name_map(["", "Alex Epic"]) == {"Alex Epic": "Alex"}
    assert assignee_first_name_map([]) == {}


def test_assignee_first_name_map_single_word_name_is_its_own_first_name() -> None:
    assert assignee_first_name_map(["Cher", "Alex Epic"]) == {"Cher": "Cher", "Alex Epic": "Alex"}


def test_extract_field_names_pulls_name_from_edit_fields() -> None:
    edit_fields = {
        "customfield_10082": {"name": "Customers SAT", "schema": {"custom": "...:labels"}},
        "priority": {"name": "Priority", "schema": {}},
        "customfield_bad": {"schema": {}},  # no "name" -- skipped
    }
    assert extract_field_names(edit_fields) == {
        "customfield_10082": "Customers SAT",
        "priority": "Priority",
    }


def test_extract_field_names_handles_none_and_empty() -> None:
    assert extract_field_names(None) == {}
    assert extract_field_names({}) == {}


def test_report_field_label_prefers_system_label_then_cached_custom_name(tmp_path: Path) -> None:
    remember_field_names(tmp_path, {"customfield_10082": "Customers SAT"})

    assert report_field_label(tmp_path, "fixVersions") == "version"  # static system label wins
    assert report_field_label(tmp_path, "customfield_10082") == "Customers SAT"
    assert report_field_label(tmp_path, "customfield_unknown") == "customfield_unknown"  # falls back to raw id


def test_shadow_change_summary_shows_custom_field_display_name(tmp_path: Path) -> None:
    write_json(tmp_path / "components/_unassigned/SAT-1/issue.json", {"key": "SAT-1", "fields": {}})
    remember_field_names(tmp_path, {"customfield_10082": "Customers SAT"})
    shadow = {"fields": {"customfield_10082": ["acme"]}}

    summary = shadow_change_summary(shadow, tmp_path, "SAT-1")

    assert any("Customers SAT" in line for line in summary)
    assert not any("customfield_10082" in line for line in summary)


def test_resolve_fix_version_names_prefers_cached_current_name_over_stale_embedded_one(tmp_path: Path) -> None:
    write_json(tmp_path / "meta/SAT/versions.json", {"versions": [{"id": "10000", "name": "v1-renamed"}]})

    assert resolve_fix_version_names(tmp_path, [{"id": "10000", "name": "v1"}]) == ["v1-renamed"]


def test_resolve_fix_version_names_falls_back_to_embedded_name_when_id_not_cached(tmp_path: Path) -> None:
    assert resolve_fix_version_names(tmp_path, [{"id": "99999", "name": "v1"}]) == ["v1"]
    assert resolve_fix_version_names(tmp_path, [{"name": "no-id-at-all"}]) == ["no-id-at-all"]
    assert resolve_fix_version_names(tmp_path, None) == []


def test_resolve_fix_version_names_handles_multiple_entries(tmp_path: Path) -> None:
    write_json(tmp_path / "meta/SAT/versions.json", {"versions": [{"id": "10000", "name": "v1-renamed"}]})

    assert resolve_fix_version_names(tmp_path, [{"id": "10000", "name": "v1"}, {"id": "99999", "name": "v2"}]) == [
        "v1-renamed",
        "v2",
    ]


# Real examples of Jira's "Development" field mirror (fields.customfield_10000),
# verified live against a real synced jira_dir -- not guessed at.
DEV_STATUS_PR_RAW = (
    '{pullrequest={dataType=pullrequest, state=DRAFT, stateCount=2}, '
    'json={"cachedValue":{"errors":[],"summary":{"pullrequest":{"overall":'
    '{"count":2,"lastUpdated":"2026-04-16T10:16:17.000-0400","stateCount":2,'
    '"state":"DRAFT","dataType":"pullrequest","open":false},"byInstanceType":'
    '{"oAuth-com.github.integration.production":{"count":1,"name":"GitHub"},'
    '"GitHub":{"count":1,"name":"GitHub"}}}}},"isStale":true}}'
)
DEV_STATUS_BRANCH_RAW = (
    '{branch={count=2, dataType=branch}, json={"cachedValue":{"errors":[],'
    '"summary":{"branch":{"overall":{"count":2,"lastUpdated":'
    '"2026-05-01T11:02:40.000-0400","dataType":"branch"},"byInstanceType":'
    '{"GitHub":{"count":1,"name":"GitHub"},'
    '"oAuth-com.github.integration.production":{"count":1,"name":"GitHub"}}}}},'
    '"isStale":true}}'
)
DEV_STATUS_REPOSITORY_RAW = (
    '{repository={count=3, dataType=repository}, json={"cachedValue":{"errors":[],'
    '"summary":{"repository":{"overall":{"count":3,"lastUpdated":'
    '"2024-11-18T10:01:22.000-0500","dataType":"repository"},"byInstanceType":'
    '{"oAuth-com.github.integration.production":{"count":3,"name":"GitHub"},'
    '"GitHub":{"count":3,"name":"GitHub"}}}}},"isStale":true}}'
)


def test_parse_dev_status_summary_extracts_pullrequest_state() -> None:
    summary = parse_dev_status_summary(DEV_STATUS_PR_RAW)
    assert summary is not None
    assert summary["pullrequest"]["overall"]["state"] == "DRAFT"
    assert summary["pullrequest"]["overall"]["count"] == 2


def test_parse_dev_status_summary_extracts_branch_and_repository() -> None:
    branch_summary = parse_dev_status_summary(DEV_STATUS_BRANCH_RAW)
    assert branch_summary is not None
    assert "branch" in branch_summary

    repo_summary = parse_dev_status_summary(DEV_STATUS_REPOSITORY_RAW)
    assert repo_summary is not None
    assert "repository" in repo_summary


def test_parse_dev_status_summary_handles_empty_none_and_garbage() -> None:
    assert parse_dev_status_summary("{}") is None
    assert parse_dev_status_summary("") is None
    assert parse_dev_status_summary(None) is None
    assert parse_dev_status_summary("not even close to the real shape") is None
    assert parse_dev_status_summary("json={not valid json}}") is None


def test_dev_status_indicator_for_each_kind_and_pr_state() -> None:
    assert dev_status_indicator(None) is None
    assert dev_status_indicator({}) is None

    kind, label, color = dev_status_indicator({"pullrequest": {"overall": {"state": "OPEN"}}})
    assert (kind, label) == ("pr", "Open")
    assert color.startswith("#")

    kind, label, color = dev_status_indicator({"pullrequest": {"overall": {"state": "MERGED"}}})
    assert (kind, label) == ("pr", "Merged")
    assert color.startswith("#")

    kind, label, color = dev_status_indicator({"branch": {"overall": {"count": 1}}})
    assert (kind, label) == ("branch", "Branch")
    assert color.startswith("#")

    kind, label, color = dev_status_indicator({"repository": {"overall": {"count": 1}}})
    assert (kind, label) == ("repository", "Linked")
    assert color.startswith("#")


def test_issue_link_groups_handles_outward_inward_and_grouping() -> None:
    link_type = {"outward": "blocks", "inward": "is blocked by"}
    issue = {
        "fields": {
            "issuelinks": [
                {"type": link_type, "outwardIssue": {"key": "SAT-900"}},
                {"type": link_type, "inwardIssue": {"key": "SAT-100"}},
                {"type": link_type, "inwardIssue": {"key": "SAT-200"}},
                "not-a-dict",
                {"type": {"outward": "relates to"}},  # neither inwardIssue nor outwardIssue -- skipped
            ]
        }
    }

    assert issue_link_groups(issue) == [
        ("blocks", ["SAT-900"]),
        ("is blocked by", ["SAT-100", "SAT-200"]),
    ]


def test_blocked_by_keys_reads_only_inward_blocks_links() -> None:
    blocks = {"name": "Blocks", "outward": "blocks", "inward": "is blocked by"}
    fields = {
        "issuelinks": [
            {"type": blocks, "inwardIssue": {"key": "SAT-100"}},
            {"type": blocks, "outwardIssue": {"key": "SAT-900"}},  # this issue blocks SAT-900
            {"type": {"name": "Relates", "inward": "relates to"}, "inwardIssue": {"key": "SAT-300"}},
            # A renamed type still counts by its inward phrase.
            {"type": {"name": "Dependency", "inward": "is blocked by"}, "inwardIssue": {"key": "SAT-200"}},
            {"type": blocks, "inwardIssue": {"key": "SAT-100"}},  # duplicate
            "not-a-dict",
        ]
    }

    assert blocked_by_keys(fields) == ["SAT-100", "SAT-200"]
    assert blocked_by_keys({}) == []


def test_issue_link_groups_empty_when_no_links() -> None:
    assert issue_link_groups({"fields": {}}) == []
    assert issue_link_groups({"fields": {"issuelinks": []}}) == []


def _write_issue_with_stale_fix_version(jira_dir: Path) -> None:
    write_json(
        jira_dir / "components/_unassigned/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "summary": "Chart values",
                "issuetype": {"name": "Task"},
                "status": {"name": "To Do"},
                "fixVersions": [{"id": "10000", "name": "v1"}],
            },
        },
    )
    write_json(jira_dir / "meta/SAT/versions.json", {"versions": [{"id": "10000", "name": "v1-renamed"}]})


def test_load_manifest_items_shows_current_version_name_not_stale_embedded_one(tmp_path: Path) -> None:
    _write_issue_with_stale_fix_version(tmp_path)
    build_manifest(tmp_path)

    items = load_manifest_items(tmp_path)

    assert items[0]["fixVersion"] == "v1-renamed"


def test_load_manifest_items_builds_the_versions_map_once_not_per_item(tmp_path: Path, monkeypatch) -> None:
    # Regression: with_local_index_fields used to call
    # resolve_fix_version_names -> version_id_to_name_map -> load_all_versions
    # once per item, rebuilding (and re-sorting) the whole versions cache
    # from scratch for every single issue -- the dominant cost of loading a
    # large manifest. load_manifest_items must precompute this once and
    # thread it through instead.
    import jira_workbench.view as view_module

    for key in ("SAT-1", "SAT-2", "SAT-3"):
        write_json(
            tmp_path / f"components/_unassigned/{key}/issue.json",
            {
                "key": key,
                "fields": {
                    "summary": key,
                    "issuetype": {"name": "Task"},
                    "status": {"name": "To Do"},
                    "fixVersions": [{"id": "10000", "name": "v1"}],
                },
            },
        )
    write_json(tmp_path / "meta/SAT/versions.json", {"versions": [{"id": "10000", "name": "v1-renamed"}]})
    build_manifest(tmp_path)

    calls = []
    real_load_all_versions = view_module.load_all_versions
    monkeypatch.setattr(
        view_module, "load_all_versions", lambda *a, **k: calls.append(1) or real_load_all_versions(*a, **k)
    )

    items = load_manifest_items(tmp_path)

    assert len(calls) == 1
    assert {item["fixVersion"] for item in items} == {"v1-renamed"}


def test_format_issue_shows_current_version_name_not_stale_embedded_one(tmp_path: Path) -> None:
    _write_issue_with_stale_fix_version(tmp_path)
    issue = read_json(tmp_path / "components/_unassigned/SAT-1/issue.json")

    output = format_issue(issue, jira_dir=tmp_path)

    assert "v1-renamed" in output
    assert "v1\n" not in output


def test_detailed_shadow_report_lines_shows_current_version_name_as_before_value(tmp_path: Path) -> None:
    _write_issue_with_stale_fix_version(tmp_path)
    set_field(tmp_path, "SAT-1", "fixVersions", [{"name": "v2"}])

    report = detailed_shadow_report_lines(tmp_path, ["SAT-1"])

    assert any("v1-renamed -> v2" in line for line in report)


def test_detail_field_rows_shows_due_date_only_when_in_edit_fields() -> None:
    issue = {
        "key": "SAT-1",
        "fields": {
            "summary": "Has a due date",
            "issuetype": {"name": "Story"},
            "status": {"name": "To Do"},
            "duedate": "2026-08-01",
        },
    }

    rows_without_meta = detail_field_rows(issue, "components")
    assert not any(field == "duedate" for _, field, _ in rows_without_meta)

    rows_with_meta = detail_field_rows(issue, "components", edit_fields=DUE_DATE_EDIT_FIELDS)
    assert ("Due date", "duedate", "2026-08-01") in rows_with_meta


def test_detail_field_rows_due_date_shows_none_placeholder_when_unset() -> None:
    issue = {
        "key": "SAT-1",
        "fields": {"summary": "No due date yet", "issuetype": {"name": "Story"}, "status": {"name": "To Do"}},
    }

    rows = detail_field_rows(issue, "components", edit_fields=DUE_DATE_EDIT_FIELDS)

    assert ("Due date", "duedate", "(none)") in rows


def test_detail_field_rows_shows_custom_labels_field_from_edit_fields() -> None:
    issue = {
        "key": "SAT-1",
        "fields": {
            "summary": "Has a customer",
            "issuetype": {"name": "Story"},
            "status": {"name": "To Do"},
            "customfield_10082": ["acme"],
        },
    }

    rows_without_meta = detail_field_rows(issue, "components")
    assert not any(field == "customfield_10082" for _, field, _ in rows_without_meta)

    rows_with_meta = detail_field_rows(issue, "components", edit_fields=CUSTOM_LABELS_FIELD_META)
    assert ("Customers SAT", "customfield_10082", "acme") in rows_with_meta


def test_editable_detail_fields_includes_due_date_and_custom_labels_field_when_known() -> None:
    edit_fields = {**DUE_DATE_EDIT_FIELDS, **CUSTOM_LABELS_FIELD_META}

    fields = editable_detail_fields("components", edit_fields)

    assert "duedate" in fields
    assert "customfield_10082" in fields
    assert "labels" in fields  # still present via the always-included native fallback


def test_editable_detail_fields_without_edit_fields_excludes_dynamic_fields() -> None:
    fields = editable_detail_fields("components")

    assert "duedate" not in fields
    assert "customfield_10082" not in fields
    assert "labels" in fields


def test_issue_parent_key_reads_parent_field() -> None:
    issue = {"key": "SAT-741", "fields": {"parent": {"key": "SAT-740"}}}

    assert issue_parent_key(issue) == "SAT-740"
    assert issue_parent_key({"key": "SAT-740", "fields": {}}) == ""


def test_comments_text_shows_shadow_then_latest_synced_comments(tmp_path: Path) -> None:
    write_json(tmp_path / "components/helm-chart/SAT-741/issue.json", {"key": "SAT-741", "fields": {}})
    write_json(
        tmp_path / "components/helm-chart/SAT-741/comments.json",
        [
            {
                "created": "2026-01-01T00:00:00.000+0000",
                "author": {"displayName": "Older User"},
                "body": {"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "older"}]}]},
            },
            {
                "created": "2026-02-01T00:00:00.000+0000",
                "author": {"displayName": "Newer User"},
                "body": {"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "newer"}]}]},
            },
        ],
    )
    add_comment(tmp_path, "SAT-741", "local")

    text = comments_text(tmp_path, "SAT-741", load_shadow(tmp_path, "SAT-741"))

    assert text.index("[local working] local") < text.index("newer")
    assert text.index("newer") < text.index("older")


def test_encode_edit_value_preserves_structured_jira_fields() -> None:
    assert encode_edit_value("fixVersions", "helm-chart-sa 3.4.2, helm-chart-sa 3.4.4") == [
        {"name": "helm-chart-sa 3.4.2"},
        {"name": "helm-chart-sa 3.4.4"},
    ]
    assert encode_edit_value("components", "helm-chart") == [{"name": "helm-chart"}]
    assert encode_edit_value("labels", "one, two") == ["one", "two"]
    assert encode_edit_value("parent", "SAT-740") == {"key": "SAT-740"}
    assert encode_edit_value("parent", "SAT-740 RELEASE_V1.2.0") == {"key": "SAT-740"}
    assert encode_edit_value("parent", "(none)") is None
    assert encode_edit_value("priority", "High") == {"name": "High"}
    assert encode_edit_value("customfield_10071", "helm-chart", component_field="customfield_10071") == {
        "value": "helm-chart"
    }
    assert encode_edit_value("assignee", "(unassigned)") == ""
    assert encode_edit_value("fixVersions", "(none)") == []


def test_selectable_field_options_use_local_issue_values(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)

    assert selectable_field_options(jira_dir, "status") == ["Open"]
    assert selectable_field_options(jira_dir, "priority") == ["Medium"]
    assert selectable_field_options(jira_dir, "assignee") == ["(unassigned)", "Serge Colle"]
    assert selectable_field_options(jira_dir, "customfield_10071", "customfield_10071") == ["API Team"]


def test_observed_field_options_uses_the_sql_index_for_mapped_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # status/assignee/priority/type/resolution are all promoted db.items
    # columns -- observed_field_options must answer from a single SQL
    # query for these, not its own full issue.json rescan (the dominant
    # cost of a real Items-list page load before this).
    import jira_workbench.view as view_module
    from jira_workbench.db import reindex_items

    write_json(
        tmp_path / "components/_unassigned/SAT-1/issue.json",
        {"key": "SAT-1", "fields": {"status": {"name": "Open"}, "resolution": {"name": "Fixed"}}},
    )
    reindex_items(tmp_path)

    def fail_local_issues(jira_dir):
        raise AssertionError("observed_field_options should not fall back to a full file scan")

    monkeypatch.setattr(view_module, "local_issues", fail_local_issues)

    assert observed_field_options(tmp_path, "status") == ["Open"]
    assert observed_field_options(tmp_path, "resolution") == ["Fixed"]


def test_observed_field_options_falls_back_to_a_file_scan_for_an_unmapped_field(tmp_path: Path) -> None:
    # "reporter" (and anything else that isn't one of the fixed columns
    # DISTINCT_VALUE_COLUMNS promotes) has no dedicated column -- must
    # still work correctly, just via the slower path.
    write_json(
        tmp_path / "components/_unassigned/SAT-1/issue.json",
        {"key": "SAT-1", "fields": {"reporter": {"displayName": "Serge Colle"}}},
    )

    assert observed_field_options(tmp_path, "reporter") == ["Serge Colle"]


def test_observed_field_options_orders_priority_by_severity(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)  # SAT-1 is "Medium"
    for index, name in enumerate(("Highest", "High", "Low", "Lowest")):
        write_json(
            jira_dir / f"components/_unassigned/EXTRA-{index}/issue.json",
            {"key": f"EXTRA-{index}", "fields": {"priority": {"name": name}}},
        )
    build_manifest(jira_dir)

    assert selectable_field_options(jira_dir, "priority") == ["Highest", "High", "Medium", "Low", "Lowest"]


def test_selectable_field_options_use_cached_components_when_available(tmp_path: Path) -> None:
    jira_dir = synced_jira_dir(tmp_path)
    write_json(
        jira_dir / "meta/SAT/components.json",
        {"components": [{"name": "zeta"}, {"name": "helm-chart"}]},
    )

    assert selectable_field_options(jira_dir, "components") == ["helm-chart", "zeta"]


def test_fix_version_options_use_cached_versions(tmp_path: Path) -> None:
    write_json(
        tmp_path / "meta/SAT/versions.json",
        {
            "versions": [
                {"id": "10001", "name": "helm-chart-sa 3.4.2", "released": True},
                {"id": "10002", "name": "helm-chart-sa 3.4.4", "archived": True},
                {"id": "10003", "name": "helm-chart-sa 3.5.0", "released": False, "archived": False},
            ]
        },
    )

    # Default: unreleased and unarchived only.
    assert version_options(tmp_path) == ["(none)", "helm-chart-sa 3.5.0"]
    # include_released reveals released-but-unarchived versions too --
    # archived ones stay hidden either way (see version_options' own
    # docstring: archiving is the one unambiguous "never offer this again"
    # signal Jira gives us).
    assert version_options(tmp_path, include_released=True) == [
        "(none)",
        "helm-chart-sa 3.4.2",
        "helm-chart-sa 3.5.0",
    ]
    assert selectable_field_options(tmp_path, "fixVersions") == [
        "(none)",
        "helm-chart-sa 3.5.0",
    ]
    assert selectable_field_options(tmp_path, "fixVersions", include_released_versions=True) == [
        "(none)",
        "helm-chart-sa 3.4.2",
        "helm-chart-sa 3.5.0",
    ]


def test_version_options_never_includes_archived_even_with_include_released(tmp_path: Path) -> None:
    write_json(
        tmp_path / "meta/SAT/versions.json",
        {"versions": [{"id": "1", "name": "old-archived", "archived": True, "released": True}]},
    )

    assert version_options(tmp_path, include_released=True) == ["(none)"]


def test_is_archived_version_treats_a_version_named__archived_as_archived_regardless_of_the_flag() -> None:
    # A local convention: a version genuinely named "_archived" is treated
    # as archived everywhere is_archived_version's callers already
    # exclude archived versions, even when Jira's own flag says False --
    # e.g. it can't or hasn't actually been archived in Jira itself.
    assert is_archived_version({"name": "_archived", "archived": False}) is True
    assert is_archived_version({"name": "_ARCHIVED", "archived": False}) is True
    assert is_archived_version({"name": "kube 1.2.0", "archived": False}) is False
    assert is_archived_version({"name": "kube 1.2.0", "archived": True}) is True


def test_version_options_never_includes_a_version_named__archived(tmp_path: Path) -> None:
    write_json(
        tmp_path / "meta/SAT/versions.json",
        {"versions": [{"id": "1", "name": "_archived", "archived": False, "released": False}]},
    )

    assert version_options(tmp_path, include_released=True) == ["(none)"]


def test_version_options_scoped_to_project_excludes_other_projects_versions(tmp_path: Path) -> None:
    # A fixVersion from a different project is something Jira refuses on
    # push anyway -- the picker must not even offer it, regardless of the
    # old merged-every-project behavior.
    write_json(tmp_path / "meta/SAT/versions.json", {"versions": [{"id": "1", "name": "SAT 2026.07"}]})
    write_json(tmp_path / "meta/PLAT/versions.json", {"versions": [{"id": "2", "name": "PLAT 2026.08"}]})

    assert version_options(tmp_path, project="SAT") == ["(none)", "SAT 2026.07"]
    assert version_options(tmp_path, project="PLAT") == ["(none)", "PLAT 2026.08"]


def test_version_options_falls_back_to_every_project_when_project_unknown(tmp_path: Path) -> None:
    write_json(tmp_path / "meta/SAT/versions.json", {"versions": [{"id": "1", "name": "SAT 2026.07"}]})
    write_json(tmp_path / "meta/PLAT/versions.json", {"versions": [{"id": "2", "name": "PLAT 2026.08"}]})

    assert version_options(tmp_path) == ["(none)", "PLAT 2026.08", "SAT 2026.07"]


def test_version_options_narrows_by_configured_component_filter(tmp_path: Path) -> None:
    write_json(
        tmp_path / "meta/SAT/versions.json",
        {
            "versions": [
                {"id": "1", "name": "helm-chart-sa 3.4.0"},
                {"id": "2", "name": "terraform-infra 1.0.0"},
            ]
        },
    )

    filters = {"SAT": {"helm-chart": "helm-chart-sa"}}

    assert version_options(tmp_path, project="SAT", component="helm-chart", version_filters_by_component=filters) == [
        "(none)",
        "helm-chart-sa 3.4.0",
    ]
    # A component without a configured filter sees every version in its
    # project, unfiltered.
    assert version_options(tmp_path, project="SAT", component="terraform", version_filters_by_component=filters) == [
        "(none)",
        "helm-chart-sa 3.4.0",
        "terraform-infra 1.0.0",
    ]


def test_version_options_component_filter_is_scoped_per_project(tmp_path: Path) -> None:
    # The same component name can mean (and be versioned) completely
    # differently across two different configured projects -- a filter
    # configured for one project's "helm-chart" must never leak into
    # another project's own "helm-chart".
    write_json(tmp_path / "meta/SAT/versions.json", {"versions": [{"id": "1", "name": "helm-chart-sa 3.4.0"}]})
    write_json(tmp_path / "meta/PLAT/versions.json", {"versions": [{"id": "2", "name": "plat-helm 9.0.0"}]})

    filters = {"SAT": {"helm-chart": "helm-chart-sa"}}

    assert version_options(tmp_path, project="SAT", component="helm-chart", version_filters_by_component=filters) == [
        "(none)",
        "helm-chart-sa 3.4.0",
    ]
    # PLAT has no entry in filters at all -- falls back to unfiltered.
    assert version_options(tmp_path, project="PLAT", component="helm-chart", version_filters_by_component=filters) == [
        "(none)",
        "plat-helm 9.0.0",
    ]


def test_version_options_component_filter_lookup_is_case_insensitive(tmp_path: Path) -> None:
    write_json(
        tmp_path / "meta/SAT/versions.json",
        {"versions": [{"id": "1", "name": "helm-chart-sa 3.4.0"}, {"id": "2", "name": "other 1.0.0"}]},
    )

    filters = {"SAT": {"Helm-Chart": "helm-chart-sa"}}

    assert version_options(tmp_path, project="SAT", component="helm-chart", version_filters_by_component=filters) == [
        "(none)",
        "helm-chart-sa 3.4.0",
    ]


def test_selectable_field_options_fix_versions_derives_project_and_component_from_current_issue(
    tmp_path: Path,
) -> None:
    write_json(
        tmp_path / "meta/SAT/versions.json",
        {"versions": [{"id": "1", "name": "helm-chart-sa 3.4.0"}, {"id": "2", "name": "other 1.0.0"}]},
    )
    write_json(tmp_path / "meta/PLAT/versions.json", {"versions": [{"id": "3", "name": "PLAT 2026.08"}]})
    issue = {
        "key": "SAT-1",
        "fields": {"project": {"key": "SAT"}, "customfield_10071": {"value": "helm-chart"}},
    }

    options = selectable_field_options(
        tmp_path,
        "fixVersions",
        "customfield_10071",
        current_issue=issue,
        version_filters_by_component={"SAT": {"helm-chart": "helm-chart-sa"}},
    )

    assert options == ["(none)", "helm-chart-sa 3.4.0"]


def test_label_options_collect_distinct_labels_from_local_issues(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/helm-chart/SAT-1/issue.json",
        {"key": "SAT-1", "fields": {"labels": ["infra", "helm"]}},
    )
    write_json(
        tmp_path / "components/helm-chart/SAT-2/issue.json",
        {"key": "SAT-2", "fields": {"labels": ["helm", "k8s"]}},
    )
    write_json(
        tmp_path / "components/helm-chart/SAT-3/issue.json",
        {"key": "SAT-3", "fields": {}},
    )

    assert label_options(tmp_path) == ["helm", "infra", "k8s"]


def test_label_options_empty_when_no_labels_synced(tmp_path: Path) -> None:
    write_json(tmp_path / "components/helm-chart/SAT-1/issue.json", {"key": "SAT-1", "fields": {}})

    assert label_options(tmp_path) == []


def test_label_counts_counts_across_multi_valued_items() -> None:
    items = [
        {"key": "SAT-1", "labels": ["infra", "helm"]},
        {"key": "SAT-2", "labels": ["helm"]},
        {"key": "SAT-3", "labels": []},
        {"key": "SAT-4"},
    ]

    assert label_counts(items) == [("helm", 2), ("infra", 1)]


def test_label_counts_reflects_shadow_merged_items_not_raw_sync(tmp_path: Path) -> None:
    write_json(tmp_path / "manifest.json", {"workItems": [{"key": "SAT-1"}]})
    write_json(
        tmp_path / "components/helm-chart/SAT-1/issue.json",
        {"key": "SAT-1", "fields": {"summary": "s", "issuetype": {"name": "Task"}, "labels": ["old-label"]}},
    )
    set_field(tmp_path, "SAT-1", "labels", ["new-label"])

    items = load_manifest_items(tmp_path)

    assert label_counts(items) == [("new-label", 1)]


def test_parent_options_use_local_issue_keys(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/helm-chart/SAT-740/issue.json",
        {
            "key": "SAT-740",
            "fields": {
                "summary": "RELEASE_V1.2.0",
                "issuetype": {"name": "Epic", "hierarchyLevel": 1},
                "status": {"name": "To Do"},
            },
        },
    )
    write_json(
        tmp_path / "components/helm-chart/SAT-741/issue.json",
        {
            "key": "SAT-741",
            "fields": {
                "summary": "Chainguard Zookeeper",
                "issuetype": {"name": "Story", "hierarchyLevel": 0},
                "status": {"name": "To Do"},
            },
        },
    )
    write_json(
        tmp_path / "components/helm-chart/SAT-742/issue.json",
        {
            "key": "SAT-742",
            "fields": {
                "summary": "Closed Epic",
                "issuetype": {"name": "Epic", "hierarchyLevel": 1},
                "status": {"name": "Close"},
            },
        },
    )

    assert parent_options(tmp_path) == [
        "(none)",
        "Epic: SAT-740 RELEASE_V1.2.0",
        "Story: SAT-741 Chainguard Zookeeper",
    ]
    assert parent_options(tmp_path, active=False) == [
        "(none)",
        "Epic: SAT-740 RELEASE_V1.2.0",
        "Story: SAT-741 Chainguard Zookeeper",
        "Epic: SAT-742 Closed Epic",
    ]


def test_parent_options_for_story_only_show_active_epics(tmp_path: Path) -> None:
    story = {
        "key": "SAT-741",
        "fields": {
            "summary": "Chainguard Zookeeper",
            "issuetype": {"name": "Story", "hierarchyLevel": 0},
            "status": {"name": "To Do"},
        },
    }
    write_json(
        tmp_path / "components/helm-chart/SAT-740/issue.json",
        {
            "key": "SAT-740",
            "fields": {
                "summary": "RELEASE_V1.2.0",
                "issuetype": {"name": "Epic", "hierarchyLevel": 1},
                "status": {"name": "To Do"},
            },
        },
    )
    write_json(tmp_path / "components/helm-chart/SAT-741/issue.json", story)
    write_json(
        tmp_path / "components/helm-chart/SAT-742/issue.json",
        {
            "key": "SAT-742",
            "fields": {
                "summary": "Closed Epic",
                "issuetype": {"name": "Epic", "hierarchyLevel": 1},
                "status": {"name": "Close"},
            },
        },
    )

    assert selectable_field_options(tmp_path, "parent", current_issue=story) == [
        "(none)",
        "Epic: SAT-740 RELEASE_V1.2.0",
    ]
    assert selectable_field_options(tmp_path, "parent", current_issue=story, include_inactive_parents=True) == [
        "(none)",
        "Epic: SAT-740 RELEASE_V1.2.0",
        "Epic: SAT-742 Closed Epic",
    ]


def test_parent_options_sorts_current_issues_own_project_first(tmp_path: Path) -> None:
    # Regression: plain key-sorted, a real instance's own project's epics
    # (almost always the ones actually wanted) end up buried wherever that
    # project's key happens to fall alphabetically among every other
    # synced project's -- "AAA-1" would always crowd out "SAT-14" even
    # though the issue being edited is itself a SAT issue.
    story = {
        "key": "SAT-741",
        "fields": {"summary": "Chainguard Zookeeper", "issuetype": {"name": "Story", "hierarchyLevel": 0}},
    }
    write_json(
        tmp_path / "components/other/AAA-1/issue.json",
        {"key": "AAA-1", "fields": {"summary": "Alphabetically first", "issuetype": {"name": "Epic", "hierarchyLevel": 1}}},
    )
    write_json(
        tmp_path / "components/helm-chart/SAT-740/issue.json",
        {"key": "SAT-740", "fields": {"summary": "RELEASE_V1.2.0", "issuetype": {"name": "Epic", "hierarchyLevel": 1}}},
    )
    write_json(
        tmp_path / "components/helm-chart/SAT-14/issue.json",
        {"key": "SAT-14", "fields": {"summary": "Secret injection", "issuetype": {"name": "Epic", "hierarchyLevel": 1}}},
    )
    write_json(tmp_path / "components/helm-chart/SAT-741/issue.json", story)

    assert parent_options(tmp_path, current_issue=story) == [
        "(none)",
        "Epic: SAT-14 Secret injection",
        "Epic: SAT-740 RELEASE_V1.2.0",
        "Epic: AAA-1 Alphabetically first",
    ]


def test_parent_options_with_no_current_issue_falls_back_to_plain_key_sort(tmp_path: Path) -> None:
    # No current_issue -- no project to prioritize, so this stays exactly
    # the old plain key-sorted behavior (e.g. the New Issue page, before
    # any issue/project is known).
    write_json(
        tmp_path / "components/other/AAA-1/issue.json",
        {"key": "AAA-1", "fields": {"summary": "Alphabetically first", "issuetype": {"name": "Epic", "hierarchyLevel": 1}}},
    )
    write_json(
        tmp_path / "components/helm-chart/SAT-740/issue.json",
        {"key": "SAT-740", "fields": {"summary": "RELEASE_V1.2.0", "issuetype": {"name": "Epic", "hierarchyLevel": 1}}},
    )

    assert parent_options(tmp_path) == [
        "(none)",
        "Epic: AAA-1 Alphabetically first",
        "Epic: SAT-740 RELEASE_V1.2.0",
    ]


def test_encode_parent_value_accepts_prefixed_parent_label() -> None:
    assert encode_edit_value("parent", "Epic: SAT-740 RELEASE_V1.2.0") == {"key": "SAT-740"}


def test_format_work_item_shows_child_under_parent_hierarchy(tmp_path: Path) -> None:
    parent = {
        "key": "SAT-740",
        "fields": {
            "summary": "RELEASE_V1.2.0",
            "issuetype": {"name": "Epic"},
            "status": {"name": "To Do"},
        },
    }
    child = {
        "key": "SAT-741",
        "fields": {
            "summary": "Chainguard Zookeeper",
            "issuetype": {"name": "Improvement"},
            "status": {"name": "In Progress"},
            "parent": {"key": "SAT-740", "fields": {"summary": "RELEASE_V1.2.0"}},
        },
    }
    write_json(tmp_path / "components/helm-chart/SAT-740/issue.json", parent)
    write_json(tmp_path / "components/helm-chart/SAT-741/issue.json", child)

    output = format_work_item(tmp_path, "SAT-741")

    assert output.startswith("Epic: SAT-740 RELEASE_V1.2.0\n|- SAT-741 Chainguard Zookeeper\n\n")
    assert "Parent:" not in output


def test_format_work_item_shows_epic_children_hierarchy(tmp_path: Path) -> None:
    parent = {
        "key": "SAT-740",
        "fields": {
            "summary": "RELEASE_V1.2.0",
            "issuetype": {"name": "Epic"},
            "status": {"name": "To Do"},
        },
    }
    first_child = {
        "key": "SAT-9",
        "fields": {
            "summary": "First numeric child",
            "parent": {"key": "SAT-740", "fields": {"summary": "RELEASE_V1.2.0"}},
        },
    }
    second_child = {
        "key": "SAT-100",
        "fields": {
            "summary": "Last numeric child",
            "parent": {"key": "SAT-740", "fields": {"summary": "RELEASE_V1.2.0"}},
        },
    }
    middle_child = {
        "key": "SAT-10",
        "fields": {
            "summary": "Middle numeric child",
            "parent": {"key": "SAT-740", "fields": {"summary": "RELEASE_V1.2.0"}},
        },
    }
    write_json(tmp_path / "components/helm-chart/SAT-740/issue.json", parent)
    write_json(tmp_path / "components/helm-chart/SAT-9/issue.json", first_child)
    write_json(tmp_path / "components/helm-chart/SAT-10/issue.json", middle_child)
    write_json(tmp_path / "components/helm-chart/SAT-100/issue.json", second_child)

    output = format_work_item(tmp_path, "SAT-740")

    assert output.startswith(
        "Epic: SAT-740 RELEASE_V1.2.0\n"
        "|- SAT-9 First numeric child\n"
        "|- SAT-10 Middle numeric child\n"
        "|- SAT-100 Last numeric child\n\n"
    )


def test_hierarchy_section_with_items_finds_children_without_scanning_disk(tmp_path: Path, monkeypatch) -> None:
    # Regression: hierarchy_section used to always call child_issues, a
    # whole-tree disk scan (every synced issue's own issue.json + shadow),
    # to check for an epic's children -- even when the caller (Detail,
    # opened from an already-loaded Index) already has every item's shadow-
    # correct "epic" field sitting in memory. Passing `items` must use that
    # instead and never touch child_issues at all.
    import jira_workbench.view as view_module

    epic = {"key": "SAT-740", "fields": {"summary": "RELEASE_V1.2.0", "issuetype": {"name": "Epic"}}}
    write_json(tmp_path / "components/helm-chart/SAT-740/issue.json", epic)

    def fail_child_issues(*args, **kwargs):
        raise AssertionError("child_issues should not be called when items is provided")

    monkeypatch.setattr(view_module, "child_issues", fail_child_issues)

    items = [
        {"key": "SAT-740", "summary": "RELEASE_V1.2.0", "component": "", "epic": ""},
        {"key": "SAT-9", "summary": "First child", "component": "helm-chart", "epic": "SAT-740"},
        {"key": "SAT-10", "summary": "Second child", "component": "", "epic": "SAT-740"},
        {"key": "SAT-99", "summary": "Unrelated item", "component": "", "epic": "OTHER-1"},
    ]

    lines = hierarchy_section(tmp_path, epic, "components", items=items)

    assert lines == [
        "Epic: SAT-740 RELEASE_V1.2.0",
        "|- SAT-9 [helm-chart] First child",
        "|- SAT-10 Second child",
        "",
    ]


def test_hierarchy_section_without_items_falls_back_to_disk_scan(tmp_path: Path) -> None:
    epic = {"key": "SAT-740", "fields": {"summary": "RELEASE_V1.2.0", "issuetype": {"name": "Epic"}}}
    child = {
        "key": "SAT-9",
        "fields": {"summary": "First child", "parent": {"key": "SAT-740", "fields": {"summary": "RELEASE_V1.2.0"}}},
    }
    write_json(tmp_path / "components/helm-chart/SAT-740/issue.json", epic)
    write_json(tmp_path / "components/helm-chart/SAT-9/issue.json", child)

    lines = hierarchy_section(tmp_path, epic, "components")

    assert lines == ["Epic: SAT-740 RELEASE_V1.2.0", "|- SAT-9 First child", ""]


def test_hierarchy_section_child_issue_never_calls_child_issues_regardless_of_items(
    tmp_path: Path, monkeypatch
) -> None:
    # A non-epic issue's own hierarchy line never needs `children` at all --
    # this must short-circuit before any scan, with or without `items`.
    import jira_workbench.view as view_module

    child = {
        "key": "SAT-9",
        "fields": {
            "summary": "First child",
            "parent": {"key": "SAT-740", "fields": {"summary": "RELEASE_V1.2.0"}},
        },
    }

    def fail_child_issues(*args, **kwargs):
        raise AssertionError("child_issues should not be called for an issue that already has a parent")

    monkeypatch.setattr(view_module, "child_issues", fail_child_issues)

    lines = hierarchy_section(tmp_path, child, "components")

    assert lines == ["Epic: SAT-740 RELEASE_V1.2.0", "|- SAT-9 First child", ""]


def test_format_work_item_epic_children_show_component(tmp_path: Path) -> None:
    parent = {
        "key": "SAT-14",
        "fields": {
            "summary": "Manage Passwords in a secure manner",
            "issuetype": {"name": "Epic"},
        },
    }
    child = {
        "key": "SAT-19",
        "fields": {
            "summary": "Link with Azure Key Vault",
            "customfield_10071": {"value": "helm-chart"},
            "parent": {
                "key": "SAT-14",
                "fields": {"summary": "Manage Passwords in a secure manner"},
            },
        },
    }
    write_json(tmp_path / "components/_unassigned/SAT-14/issue.json", parent)
    write_json(tmp_path / "components/helm-chart/SAT-19/issue.json", child)

    output = format_work_item(tmp_path, "SAT-14", component_field="customfield_10071")

    assert "|- SAT-19 [helm-chart] Link with Azure Key Vault" in output


def test_format_work_item_epic_children_use_shadow_summary(tmp_path: Path) -> None:
    parent = {
        "key": "SAT-14",
        "fields": {
            "summary": "Manage Passwords in a secure manner",
            "issuetype": {"name": "Epic"},
        },
    }
    child = {
        "key": "SAT-19",
        "fields": {
            "summary": "Link with Azure Key Vault",
            "customfield_10071": {"value": "helm-chart"},
            "parent": {
                "key": "SAT-14",
                "fields": {"summary": "Manage Passwords in a secure manner"},
            },
        },
    }
    write_json(tmp_path / "components/_unassigned/SAT-14/issue.json", parent)
    write_json(tmp_path / "components/helm-chart/SAT-19/issue.json", child)
    set_field(tmp_path, "SAT-19", "summary", "Support CSI-injected secrets from Azure Key Vault")

    output = format_work_item(tmp_path, "SAT-14", component_field="customfield_10071")

    assert "|- SAT-19 [helm-chart] Support CSI-injected secrets from Azure Key Vault" in output
    assert "Link with Azure Key Vault" not in output.split("\n\n", 1)[0]


def test_format_work_item_epic_children_use_shadow_parent(tmp_path: Path) -> None:
    parent = {
        "key": "SAT-522",
        "fields": {
            "summary": "Helm chart SSO/OIDC provider integrations",
            "issuetype": {"name": "Epic"},
        },
    }
    google = {
        "key": "SAT-368",
        "fields": {
            "summary": "Google SSO",
            "customfield_10071": {"value": "helm-chart"},
            "parent": {
                "key": "SAT-522",
                "fields": {"summary": "Helm chart SSO/OIDC provider integrations"},
            },
        },
    }
    rollout = {
        "key": "SAT-386",
        "fields": {
            "summary": "Add rollout capability",
            "customfield_10071": {"value": "helm-chart"},
            "parent": {
                "key": "SAT-522",
                "fields": {"summary": "Helm chart SSO/OIDC provider integrations"},
            },
        },
    }
    write_json(tmp_path / "components/_unassigned/SAT-522/issue.json", parent)
    write_json(tmp_path / "components/helm-chart/SAT-368/issue.json", google)
    write_json(tmp_path / "components/helm-chart/SAT-386/issue.json", rollout)
    set_field(tmp_path, "SAT-386", "parent", None)

    output = format_work_item(tmp_path, "SAT-522", component_field="customfield_10071")

    assert "|- SAT-368 [helm-chart] Google SSO" in output
    assert "SAT-386" not in output.split("\n\n", 1)[0]


def test_filter_items_filters_component_and_active_status() -> None:
    items = [
        {"key": "SAT-1", "component": "helm-chart", "status": "In Progress"},
        {"key": "SAT-2", "component": "helm-chart", "status": "Done"},
        {"key": "SAT-3", "component": "terraform", "status": "Open"},
        {"key": "SAT-4", "component": "helm-chart", "status": "Closed"},
        {"key": "SAT-5", "component": "helm-chart", "status": "Close"},
    ]

    filtered = filter_items(items, field_filters={"component": ["helm-chart"]})

    assert [item["key"] for item in filtered] == ["SAT-1"]


def test_filter_items_can_include_closed_items() -> None:
    items = [
        {"key": "SAT-1", "component": "helm-chart", "status": "In Progress"},
        {"key": "SAT-2", "component": "helm-chart", "status": "Done"},
    ]

    filtered = filter_items(items, field_filters={"component": ["helm-chart"]}, active=False)

    assert [item["key"] for item in filtered] == ["SAT-1", "SAT-2"]


def test_filter_items_hides_archived_items_by_default() -> None:
    items = [
        {"key": "SAT-1", "project": "SAT", "fixVersions": ["kube 1.1.0"], "status": "Open"},
        {"key": "SAT-2", "project": "SAT", "fixVersions": ["kube 1.3.0"], "status": "Open"},
    ]
    archived_by_project = {"SAT": {"kube 1.1.0"}}

    assert [item["key"] for item in filter_items(items, archived_names_by_project=archived_by_project)] == ["SAT-2"]
    assert [
        item["key"]
        for item in filter_items(items, show_archived=True, archived_names_by_project=archived_by_project)
    ] == ["SAT-1", "SAT-2"]
    # No archived_names_by_project at all (the default) never hides
    # anything -- a caller that doesn't pass it shouldn't see items vanish.
    assert [item["key"] for item in filter_items(items)] == ["SAT-1", "SAT-2"]


def test_filter_items_hides_items_with_an_archived_component_by_default() -> None:
    items = [
        {"key": "SAT-1", "project": "SAT", "component": "helm-chart", "status": "Open"},
        {"key": "SAT-2", "project": "SAT", "component": "terraform", "status": "Open"},
    ]
    archived_components = {"SAT": {"helm-chart"}}

    assert [
        item["key"]
        for item in filter_items(items, archived_component_names_by_project=archived_components)
    ] == ["SAT-2"]
    assert [
        item["key"]
        for item in filter_items(items, show_archived=True, archived_component_names_by_project=archived_components)
    ] == ["SAT-1", "SAT-2"]


def test_filter_items_matches_text_pattern() -> None:
    items = [
        {"key": "SAT-1", "summary": "Prometheus support", "component": "helm-chart", "status": "Open"},
        {"key": "SAT-2", "summary": "Terraform support", "component": "terraform", "status": "Open"},
        {"key": "SAT-3", "summary": "Gateway docs", "component": "helm-chart", "status": "Done"},
    ]

    filtered = filter_items(items, field_filters={"component": ["helm-chart"]}, pattern="prom")

    assert [item["key"] for item in filtered] == ["SAT-1"]


def test_filter_items_matches_fix_version_including_none() -> None:
    items = [
        {"key": "SAT-1", "fixVersion": "helm-chart-sa 3.4.4", "status": "Open"},
        {"key": "SAT-2", "fixVersion": "", "status": "Open"},
        {"key": "SAT-3", "status": "Open"},
    ]

    assert [item["key"] for item in filter_items(items, field_filters={"fixVersion": ["helm-chart-sa 3.4.4"]})] == [
        "SAT-1"
    ]
    assert [item["key"] for item in filter_items(items, field_filters={"fixVersion": ["(none)"]})] == [
        "SAT-2",
        "SAT-3",
    ]


def test_matches_field_and_field_value_work_generically() -> None:
    from jira_workbench.view import field_value, matches_field

    item_with_assignee = {"assignee": "Jane Doe"}
    item_unassigned = {"assignee": ""}

    assert field_value(item_with_assignee, "assignee") == "Jane Doe"
    assert matches_field(item_with_assignee, "assignee", ["jane doe"]) is True
    assert matches_field(item_with_assignee, "assignee", ["Someone Else"]) is False
    assert matches_field(item_with_assignee, "assignee", None) is True
    assert matches_field(item_with_assignee, "assignee", []) is True
    assert matches_field(item_unassigned, "assignee", ["(none)"]) is True
    assert matches_field(item_with_assignee, "assignee", ["(none)"]) is False
    # multi-select: matches if the item's value is ANY of the selected ones
    assert matches_field(item_with_assignee, "assignee", ["Someone Else", "Jane Doe"]) is True


def test_distinct_field_values_counts_and_buckets_missing() -> None:
    from jira_workbench.view import distinct_field_values

    items = [
        {"assignee": "Jane Doe"},
        {"assignee": "Jane Doe"},
        {"assignee": ""},
        {"assignee": "Bob Roe"},
    ]

    assert distinct_field_values(items, "assignee") == [
        ("(none)", 1),
        ("Bob Roe", 1),
        ("Jane Doe", 2),
    ]
    assert distinct_field_values(items, "assignee", empty_bucket="_unassigned") == [
        ("_unassigned", 1),
        ("Bob Roe", 1),
        ("Jane Doe", 2),
    ]


def test_filter_items_can_show_only_modified_items() -> None:
    items = [
        {"key": "SAT-1", "summary": "Modified", "component": "helm-chart", "status": "Open"},
        {"key": "SAT-2", "summary": "Plain", "component": "helm-chart", "status": "Open"},
    ]

    filtered = filter_items(items, modified_keys={"SAT-1"}, modified_only=True)

    assert [item["key"] for item in filtered] == ["SAT-1"]


def test_filter_items_modified_only_combines_with_component_filter() -> None:
    # Modified is just another filter dimension: picking a specific
    # component while Modified is on narrows to that component's modified
    # items; an empty/"(any)" component filter (no entry in field_filters)
    # shows every modified item, since matches_field is a no-op when unset.
    items = [
        {"key": "SAT-1", "component": "helm-chart", "status": "Open"},
        {"key": "SAT-2", "component": "terraform", "status": "Open"},
        {"key": "SAT-3", "component": "helm-chart", "status": "Open"},
    ]
    modified_keys = {"SAT-1", "SAT-2"}

    narrowed = filter_items(
        items, field_filters={"component": ["helm-chart"]}, modified_keys=modified_keys, modified_only=True
    )
    assert [item["key"] for item in narrowed] == ["SAT-1"]

    unfiltered = filter_items(items, field_filters={}, modified_keys=modified_keys, modified_only=True)
    assert [item["key"] for item in unfiltered] == ["SAT-1", "SAT-2"]


def test_find_item_index_prefers_exact_key_then_text_match() -> None:
    items = [
        {"key": "SAT-61", "summary": "Old item", "component": "helm-chart"},
        {"key": "SAT-612", "summary": "Create k8s-centric okta documentation", "component": "helm-chart"},
        {"key": "SAT-700", "summary": "Gateway docs", "component": "helm-chart"},
    ]

    assert find_item_index(items, "SAT-612") == 1
    assert find_item_index(items, "gateway") == 2
    assert find_item_index(items, "missing") is None


def test_item_index_by_key_matches_exact_key_only() -> None:
    items = [
        {"key": "SAT-61", "summary": "mentions SAT-612"},
        {"key": "SAT-612", "summary": "Create k8s-centric okta documentation"},
    ]

    assert item_index_by_key(items, "sat-612") == 1
    assert item_index_by_key(items, "SAT-999") is None


def test_find_next_item_index_wraps_forward_and_backward() -> None:
    items = [
        {"key": "SAT-1", "summary": "Gateway first"},
        {"key": "SAT-2", "summary": "Other"},
        {"key": "SAT-3", "summary": "Gateway second"},
    ]

    assert find_next_item_index(items, "gateway", 0) == 2
    assert find_next_item_index(items, "gateway", 2) == 0
    assert find_next_item_index(items, "gateway", 0, direction=-1) == 2


def test_component_counts_and_cycle_component() -> None:
    items = [
        {"key": "SAT-1", "component": "helm-chart"},
        {"key": "SAT-2", "component": "terraform"},
        {"key": "SAT-3", "component": "helm-chart"},
    ]

    assert component_counts(items) == [("helm-chart", 2), ("terraform", 1)]
    assert cycle_component(items, None, 1) == "helm-chart"
    assert cycle_component(items, "helm-chart", 1) == "terraform"
    assert cycle_component(items, "terraform", 1) is None


def test_cycle_fix_version_includes_none() -> None:
    items = [
        {"key": "SAT-1", "fixVersion": "helm-chart-sa 3.4.4"},
        {"key": "SAT-2"},
    ]

    assert cycle_fix_version(items, None, 1) == "(none)"
    assert cycle_fix_version(items, "(none)", 1) == "helm-chart-sa 3.4.4"


def test_swimlane_label_uses_virtual_none() -> None:
    item = {"key": "SAT-1", "epic": "", "fixVersion": "", "component": "_unassigned"}

    assert swimlane_label(item, "epic") == "(none)"
    assert swimlane_label(item, "version") == "(none)"
    assert swimlane_label(item, "component") == "(none)"
    assert swimlane_label(item, "none") is None


def test_swimlane_label_assignee_mode() -> None:
    assert swimlane_label({"key": "SAT-1", "assignee": "Serge Colle"}, "assignee") == "Serge Colle"
    assert swimlane_label({"key": "SAT-2", "assignee": ""}, "assignee") == "(none)"
    assert swimlane_label({"key": "SAT-3"}, "assignee") == "(none)"


def test_normalize_swimlane_accepts_assignee() -> None:
    assert normalize_swimlane("assignee") == "assignee"
    assert normalize_swimlane("Assignee") == "assignee"


def test_cycle_swimlane() -> None:
    assert cycle_swimlane("none") == "epic"
    assert cycle_swimlane("epic") == "version"
    assert cycle_swimlane("version") == "component"
    assert cycle_swimlane("component") == "board"
    assert cycle_swimlane("board") == "assignee"
    assert cycle_swimlane("assignee") == "none"


def test_sort_items_for_swimlane_groups_virtual_none_first() -> None:
    items = [
        {"key": "SAT-12", "epic": "SAT-10", "epicSummary": "Parent"},
        {"key": "SAT-2", "epic": "", "epicSummary": ""},
        {"key": "SAT-11", "epic": "SAT-10", "epicSummary": "Parent"},
    ]

    ordered = sort_items_for_swimlane(items, "epic")

    assert [item["key"] for item in ordered] == ["SAT-2", "SAT-11", "SAT-12"]


def test_sort_items_for_swimlane_by_column_click_when_ungrouped() -> None:
    items = [
        {"key": "SAT-1", "priority": "Medium", "assignee": "Bob"},
        {"key": "SAT-2", "priority": "Highest", "assignee": "Alice"},
        {"key": "SAT-3", "priority": "Lowest", "assignee": "Carol"},
    ]

    by_priority = sort_items_for_swimlane(items, "none", sort_field="priority")
    assert [item["key"] for item in by_priority] == ["SAT-2", "SAT-1", "SAT-3"]

    by_priority_reversed = sort_items_for_swimlane(items, "none", sort_field="priority", reverse=True)
    assert [item["key"] for item in by_priority_reversed] == ["SAT-3", "SAT-1", "SAT-2"]

    by_assignee = sort_items_for_swimlane(items, "none", sort_field="assignee")
    assert [item["key"] for item in by_assignee] == ["SAT-2", "SAT-1", "SAT-3"]


def test_sort_items_for_swimlane_by_column_click_within_epic_lane() -> None:
    # Sorting by a column must not scatter the epic-swimlane grouping --
    # the epic itself still heads its lane, only its children reorder.
    items = [
        {"key": "SAT-100", "type": "Epic", "summary": "Epic"},
        {"key": "SAT-1", "type": "Task", "epic": "SAT-100", "priority": "Low"},
        {"key": "SAT-2", "type": "Task", "epic": "SAT-100", "priority": "Highest"},
    ]

    ordered = sort_items_for_swimlane(items, "epic", sort_field="priority")

    assert [item["key"] for item in ordered] == ["SAT-100", "SAT-2", "SAT-1"]


def test_epic_swimlane_keeps_epic_items_as_lane_headers() -> None:
    items = [
        {"key": "SAT-742", "type": "Epic", "summary": "FluxCD Starter Foundation"},
        {"key": "SAT-743", "type": "Improvement", "epic": "SAT-742"},
        {"key": "SAT-999", "type": "Improvement", "summary": "No parent"},
    ]

    filtered = filter_items_for_swimlane(items, "epic")
    ordered = sort_items_for_swimlane(filtered, "epic")

    assert [item["key"] for item in filtered] == ["SAT-742", "SAT-743", "SAT-999"]
    assert [item["key"] for item in ordered] == ["SAT-999", "SAT-742", "SAT-743"]
    assert swimlane_label(items[0], "epic") == "SAT-742 FluxCD Starter Foundation"


def test_non_epic_swimlane_keeps_epic_items() -> None:
    items = [
        {"key": "SAT-742", "type": "Epic", "component": "iac-fluxcd"},
        {"key": "SAT-743", "type": "Improvement", "component": "iac-fluxcd"},
    ]

    assert filter_items_for_swimlane(items, "component") == items
    assert filter_items_for_swimlane(items, "version") == items


def test_index_item_parent_key_reads_cached_epic() -> None:
    assert index_item_parent_key({"key": "SAT-741", "epic": "SAT-740"}) == "SAT-740"
    assert index_item_parent_key({"key": "SAT-740"}) == ""


def test_modified_issue_keys_reads_local_shadows(tmp_path: Path) -> None:
    write_json(tmp_path / "components/helm-chart/SAT-741/issue.json", {"key": "SAT-741", "fields": {}})
    set_field(tmp_path, "SAT-741", "summary", "Changed")

    assert modified_issue_keys(tmp_path) == {"SAT-741"}


def test_load_manifest_items_sorts_existing_manifest_by_issue_number(tmp_path: Path) -> None:
    write_json(
        tmp_path / "manifest.json",
        {
            "workItems": [
                {"key": "SAT-595"},
                {"key": "SAT-612"},
                {"key": "SAT-62"},
            ]
        },
    )

    assert [item["key"] for item in load_manifest_items(tmp_path)] == ["SAT-62", "SAT-595", "SAT-612"]


def test_load_manifest_items_enriches_missing_fix_version_from_issue_json(tmp_path: Path) -> None:
    write_json(tmp_path / "manifest.json", {"workItems": [{"key": "SAT-1"}]})
    write_json(
        tmp_path / "components/helm-chart/SAT-1/issue.json",
        {"key": "SAT-1", "fields": {"fixVersions": [{"name": "helm-chart-sa 3.4.4"}]}},
    )

    assert load_manifest_items(tmp_path)[0]["fixVersion"] == "helm-chart-sa 3.4.4"


def test_load_manifest_items_reflects_a_fix_version_rename_without_a_reindex(tmp_path: Path) -> None:
    # Regression: db.reindex_items used to bake the *resolved* fix version
    # name into the SQL index at reindex time. Renaming a version updates
    # meta/<PROJECT>/versions.json immediately (see VersionsScreen's
    # rename action) but doesn't touch the issue itself, so a name baked
    # in at the last reindex went stale until the next full reindex --
    # this must instead re-resolve against the current versions cache on
    # every read, same as resolve_fix_version_names always promised.
    from jira_workbench.db import reindex_items

    write_json(tmp_path / "meta/SAT/versions.json", {"versions": [{"id": "10000", "name": "v1"}]})
    write_json(
        tmp_path / "components/helm-chart/SAT-1/issue.json",
        {"key": "SAT-1", "fields": {"fixVersions": [{"id": "10000", "name": "v1"}]}},
    )
    write_json(tmp_path / "manifest.json", {"workItems": [{"key": "SAT-1"}]})
    reindex_items(tmp_path, "customfield_10071")

    assert load_manifest_items(tmp_path, component_field="customfield_10071")[0]["fixVersion"] == "v1"

    write_json(tmp_path / "meta/SAT/versions.json", {"versions": [{"id": "10000", "name": "v1-renamed"}]})

    assert load_manifest_items(tmp_path, component_field="customfield_10071")[0]["fixVersion"] == "v1-renamed"


def test_directory_component_hint_parses_the_stored_local_path() -> None:
    assert _directory_component_hint("components/api-team/SAT-1") == "api-team"
    assert _directory_component_hint("components/_unassigned/SAT-1") == "_unassigned"
    assert _directory_component_hint(None) is None
    assert _directory_component_hint("") is None


def test_load_manifest_items_uses_the_directory_path_as_the_shadow_hint_not_the_enriched_component(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Regression: db.items.component is hierarchy_component's *display*
    # value ("API Team"), which commonly differs from the actual on-disk
    # directory an issue synced into ("api-team") -- component_slug and
    # hierarchy_component don't apply the same casing/hyphenation. Passing
    # the display value as load_shadow's component_hint made every such
    # item (the majority of a real dataset) miss the hint and fall back to
    # a full directory glob per item, on every single load_manifest_items
    # call -- silently as slow as the pre-SQL-index code it was meant to
    # replace, just relocated. The hint must come from the item's own
    # stored path instead.
    import jira_workbench.view as view_module
    from jira_workbench.db import reindex_items
    from jira_workbench.shadow import save_shadow

    write_json(
        tmp_path / "components/api-team/SAT-1/issue.json",
        {"key": "SAT-1", "fields": {"summary": "s", "customfield_10071": {"value": "API Team"}}},
    )
    write_json(tmp_path / "manifest.json", {"workItems": [{"key": "SAT-1"}]})
    reindex_items(tmp_path, "customfield_10071")
    indexed_component = load_manifest_items(tmp_path, component_field="customfield_10071")[0]["component"]
    assert indexed_component == "API Team"  # confirms the mismatch the bug relied on actually exists

    # A shadow is what actually triggers a load_shadow call with a
    # component_hint in load_manifest_items now (has_shadow=false items
    # skip the file check entirely) -- so this needs one to exercise the
    # hint-selection logic at all.
    save_shadow(tmp_path, "SAT-1", {"key": "SAT-1", "fields": {"summary": "shadow summary"}})

    seen_hints = []
    real_load_shadow = view_module.load_shadow

    def spying_load_shadow(jira_dir, key, *, component_hint=None):
        seen_hints.append(component_hint)
        return real_load_shadow(jira_dir, key, component_hint=component_hint)

    monkeypatch.setattr(view_module, "load_shadow", spying_load_shadow)

    load_manifest_items(tmp_path, component_field="customfield_10071")

    assert seen_hints == ["api-team"]


def test_load_manifest_items_never_calls_load_shadow_for_an_item_without_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The whole point of items.has_shadow: a plain column read replaces a
    # filesystem check for every item that doesn't have a shadow (the vast
    # majority on a real dataset) -- load_shadow (a real path.exists()
    # call) should only ever run for the few that do.
    import jira_workbench.view as view_module
    from jira_workbench.db import reindex_items

    write_json(tmp_path / "components/helm-chart/SAT-1/issue.json", {"key": "SAT-1", "fields": {"summary": "s"}})
    write_json(tmp_path / "components/helm-chart/SAT-2/issue.json", {"key": "SAT-2", "fields": {"summary": "s"}})
    write_json(tmp_path / "manifest.json", {"workItems": [{"key": "SAT-1"}, {"key": "SAT-2"}]})
    reindex_items(tmp_path)

    def fail_load_shadow(jira_dir, key, *, component_hint=None):
        raise AssertionError(f"load_shadow should not be called for {key} -- it has no shadow")

    monkeypatch.setattr(view_module, "load_shadow", fail_load_shadow)

    load_manifest_items(tmp_path)


def test_filtered_manifest_items_matches_load_manifest_items_filtered_in_python(tmp_path: Path) -> None:
    # filtered_manifest_items pushes field_filters/board into SQL as a
    # narrowing optimization only -- for any given filter, its result must
    # be identical to running the exact same filter_items call against
    # load_manifest_items' full, unfiltered output.
    write_json(
        tmp_path / "components/helm-chart/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "summary": "one",
                "status": {"name": "Open"},
                "assignee": {"displayName": "Serge Colle"},
                "customfield_10071": {"value": "helm-chart"},
            },
        },
    )
    write_json(
        tmp_path / "components/other/SAT-2/issue.json",
        {
            "key": "SAT-2",
            "fields": {"summary": "two", "status": {"name": "Done"}, "customfield_10071": {"value": "other"}},
        },
    )
    write_json(
        tmp_path / "components/other/PLAT-1/issue.json",
        {"key": "PLAT-1", "fields": {"summary": "three", "status": {"name": "Open"}}},
    )
    build_manifest(tmp_path, "customfield_10071")

    for field_filters in (
        {},
        {"project": ["SAT"]},
        {"status": ["Open"]},
        {"assignee": ["(none)"]},
        {"component": ["helm-chart"]},
        {"project": ["SAT"], "status": ["Done"]},
    ):
        expected = filter_items(load_manifest_items(tmp_path, "customfield_10071"), field_filters=field_filters, active=False)
        actual = filter_items(
            filtered_manifest_items(tmp_path, "customfield_10071", field_filters=field_filters),
            field_filters=field_filters,
            active=False,
        )
        assert sorted(item["key"] for item in actual) == sorted(item["key"] for item in expected), field_filters


def test_filtered_manifest_items_board_matches_load_manifest_items_filtered_in_python(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/helm-chart/SAT-1/issue.json",
        {"key": "SAT-1", "fields": {"summary": "one", "customfield_10071": {"value": "helm-chart"}}},
    )
    write_json(
        tmp_path / "components/other/SAT-2/issue.json",
        {"key": "SAT-2", "fields": {"summary": "two", "customfield_10071": {"value": "other"}}},
    )
    write_json(
        tmp_path / "meta/SAT/boards.json",
        {
            "project": "SAT",
            "boards": [{"id": 1, "name": "Helm board", "predicate": {"op": "eq", "field": "component", "value": "helm-chart"}}],
        },
    )
    build_manifest(tmp_path, "customfield_10071")

    expected = filter_items(load_manifest_items(tmp_path, "customfield_10071"), board="Helm board", active=False)
    actual = filter_items(
        filtered_manifest_items(tmp_path, "customfield_10071", board="Helm board"), board="Helm board", active=False
    )
    assert sorted(item["key"] for item in actual) == sorted(item["key"] for item in expected) == ["SAT-1"]


def test_filtered_manifest_items_still_reflects_a_shadow_edit(tmp_path: Path) -> None:
    # A shadow item must never be silently dropped by the SQL narrowing
    # even when its *stored* column doesn't match the filter.
    from jira_workbench.db import reindex_items
    from jira_workbench.shadow import set_field

    write_json(
        tmp_path / "components/helm-chart/SAT-1/issue.json",
        {"key": "SAT-1", "fields": {"summary": "one", "assignee": {"displayName": "Serge Colle"}}},
    )
    reindex_items(tmp_path)
    set_field(tmp_path, "SAT-1", "assignee", {"displayName": "Craig Oberg"})

    items = filtered_manifest_items(tmp_path, field_filters={"assignee": ["Craig Oberg"]})
    filtered = filter_items(items, field_filters={"assignee": ["Craig Oberg"]}, active=False)

    assert [item["key"] for item in filtered] == ["SAT-1"]


def test_refresh_index_item_applies_shadow_fix_version(tmp_path: Path) -> None:
    write_json(
        tmp_path / "manifest.json",
        {"workItems": [{"key": "SAT-1", "fixVersion": "old-version"}]},
    )
    write_json(
        tmp_path / "components/helm-chart/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "assignee": {"displayName": "Serge Colle"},
                "fixVersions": [{"name": "old-version"}],
            },
        },
    )
    items = load_manifest_items(tmp_path)

    set_field(tmp_path, "SAT-1", "fixVersions", [{"name": "new-version"}])
    refresh_index_item(tmp_path, items, "SAT-1")

    assert items[0]["fixVersion"] == "new-version"
    assert items[0]["assignee"] == "Serge Colle"


def test_refresh_stale_index_items_updates_changed_fix_version(tmp_path: Path) -> None:
    write_json(
        tmp_path / "manifest.json",
        {"workItems": [{"key": "SAT-1", "fixVersion": "old-version"}]},
    )
    write_json(
        tmp_path / "components/helm-chart/SAT-1/issue.json",
        {"key": "SAT-1", "fields": {"fixVersions": [{"name": "old-version"}]}},
    )
    items = load_manifest_items(tmp_path)
    stale_keys = {"SAT-1"}

    set_field(tmp_path, "SAT-1", "fixVersions", [{"name": "new-version"}])
    refresh_stale_index_items(tmp_path, items, stale_keys)

    assert items[0]["fixVersion"] == "new-version"
    assert stale_keys == set()


def test_load_manifest_items_applies_shadow_summary_to_list(tmp_path: Path) -> None:
    write_json(
        tmp_path / "manifest.json",
        {"workItems": [{"key": "SAT-19", "summary": "Link with Azure Key Vault"}]},
    )
    write_json(
        tmp_path / "components/helm-chart/SAT-19/issue.json",
        {"key": "SAT-19", "fields": {"summary": "Link with Azure Key Vault"}},
    )
    set_field(tmp_path, "SAT-19", "summary", "Support CSI-injected secrets from Azure Key Vault")

    item = load_manifest_items(tmp_path)[0]

    assert item["summary"] == "Support CSI-injected secrets from Azure Key Vault"


def test_load_manifest_items_applies_shadow_component_override_to_list(tmp_path: Path) -> None:
    write_json(
        tmp_path / "manifest.json",
        {"workItems": [{"key": "SAT-19", "component": "helm-chart"}]},
    )
    write_json(
        tmp_path / "components/helm-chart/SAT-19/issue.json",
        {
            "key": "SAT-19",
            "fields": {
                "summary": "Support CSI-injected secrets from Azure Key Vault",
                "customfield_10071": {"value": "helm-chart"},
            },
        },
    )
    set_field(tmp_path, "SAT-19", "customfield_10071", {"value": "security"})

    item = load_manifest_items(tmp_path, component_field="customfield_10071")[0]

    assert item["component"] == "security"


def test_refresh_index_item_applies_shadow_component_override(tmp_path: Path) -> None:
    write_json(
        tmp_path / "manifest.json",
        {"workItems": [{"key": "SAT-19", "component": "helm-chart"}]},
    )
    write_json(
        tmp_path / "components/helm-chart/SAT-19/issue.json",
        {
            "key": "SAT-19",
            "fields": {
                "summary": "Support CSI-injected secrets from Azure Key Vault",
                "customfield_10071": {"value": "helm-chart"},
            },
        },
    )
    items = load_manifest_items(tmp_path, component_field="customfield_10071")

    set_field(tmp_path, "SAT-19", "customfield_10071", {"value": "security"})
    refresh_index_item(tmp_path, items, "SAT-19", component_field="customfield_10071")

    assert items[0]["component"] == "security"


def _write_board_issue(tmp_path: Path, key: str, component: str, labels: list[str] | None = None) -> None:
    manifest_file = tmp_path / "manifest.json"
    manifest = read_json(manifest_file) if manifest_file.exists() else {"workItems": []}
    manifest["workItems"] = [item for item in manifest["workItems"] if item["key"] != key]
    manifest["workItems"].append({"key": key, "component": component})
    write_json(manifest_file, manifest)
    write_json(
        tmp_path / f"components/{component}/{key}/issue.json",
        {
            "key": key,
            "fields": {
                "summary": "summary",
                "customfield_10071": {"value": component},
                "labels": labels or [],
            },
        },
    )


def _write_boards_cache(tmp_path: Path, boards: list[dict]) -> None:
    write_json(tmp_path / "meta" / "SAT" / "boards.json", {"project": "SAT", "fetchedAt": "now", "boards": boards})


def test_load_manifest_items_includes_labels(tmp_path: Path) -> None:
    _write_board_issue(tmp_path, "SAT-1", "helm-chart", labels=["k8s_sprints"])

    item = load_manifest_items(tmp_path, component_field="customfield_10071")[0]

    assert item["labels"] == ["k8s_sprints"]


def test_load_manifest_items_computes_board_membership_from_predicate(tmp_path: Path) -> None:
    _write_board_issue(tmp_path, "SAT-1", "helm-chart")
    _write_board_issue(tmp_path, "SAT-2", "other")
    _write_boards_cache(
        tmp_path,
        [{"id": 36, "name": "PS Tools", "type": "scrum", "predicate": {"op": "eq", "field": "component", "value": "helm-chart"}}],
    )

    items = load_manifest_items(tmp_path, component_field="customfield_10071")
    by_key = {item["key"]: item for item in items}

    assert by_key["SAT-1"]["boards"] == ["PS Tools"]
    assert by_key["SAT-2"]["boards"] == []


def test_load_manifest_items_board_membership_is_scoped_to_the_boards_own_project(tmp_path: Path) -> None:
    # Regression: a board's real JQL filter is usually "project = X AND
    # ...". A PLAT issue sharing the same component as a SAT issue must not
    # show up as a member of a board whose predicate is scoped to SAT, now
    # that more than one project can be synced into the same jira_dir.
    _write_board_issue(tmp_path, "SAT-1", "helm-chart")
    _write_board_issue(tmp_path, "PLAT-1", "helm-chart")
    _write_boards_cache(
        tmp_path,
        [
            {
                "id": 36,
                "name": "SAT board",
                "type": "simple",
                "predicate": {
                    "op": "and",
                    "clauses": [
                        {"op": "eq", "field": "project", "value": "SAT"},
                        {"op": "eq", "field": "component", "value": "helm-chart"},
                    ],
                },
            }
        ],
    )

    items = load_manifest_items(tmp_path, component_field="customfield_10071")
    by_key = {item["key"]: item for item in items}

    assert by_key["SAT-1"]["boards"] == ["SAT board"]
    assert by_key["PLAT-1"]["boards"] == []


def test_load_manifest_items_computes_membership_for_a_local_board(tmp_path: Path) -> None:
    from jira_workbench.metadata import add_local_board

    _write_board_issue(tmp_path, "SAT-1", "helm-chart")
    _write_board_issue(tmp_path, "SAT-2", "other")
    add_local_board(tmp_path, "My Helm Filter", {"component": ["helm-chart"]}, None)

    items = load_manifest_items(tmp_path, component_field="customfield_10071")
    by_key = {item["key"]: item for item in items}

    assert by_key["SAT-1"]["boards"] == ["My Helm Filter"]
    assert by_key["SAT-2"]["boards"] == []


def test_load_manifest_items_local_board_matches_by_pattern_too(tmp_path: Path) -> None:
    from jira_workbench.metadata import add_local_board

    _write_board_issue(tmp_path, "SAT-1", "helm-chart")
    add_local_board(tmp_path, "My Filter", {}, "summary")

    items = load_manifest_items(tmp_path, component_field="customfield_10071")
    by_key = {item["key"]: item for item in items}

    assert by_key["SAT-1"]["boards"] == ["My Filter"]


def test_load_manifest_items_local_board_membership_ignores_active_flag(tmp_path: Path) -> None:
    # Active is a purely local, picker-visibility switch -- it must never
    # affect whether a board a user has already selected still matches.
    from jira_workbench.metadata import add_local_board, set_board_active

    _write_board_issue(tmp_path, "SAT-1", "helm-chart")
    add_local_board(tmp_path, "My Helm Filter", {"component": ["helm-chart"]}, None)
    set_board_active(tmp_path, "local", "My Helm Filter", False)

    items = load_manifest_items(tmp_path, component_field="customfield_10071")
    by_key = {item["key"]: item for item in items}

    assert by_key["SAT-1"]["boards"] == ["My Helm Filter"]


def test_load_manifest_items_computes_board_status_active_vs_backlog(tmp_path: Path) -> None:
    _write_board_issue(tmp_path, "SAT-1", "helm-chart")
    _write_board_issue(tmp_path, "SAT-2", "helm-chart")
    _write_boards_cache(
        tmp_path,
        [
            {
                "id": 32,
                "name": "SAT board",
                "type": "simple",
                "predicate": {"op": "eq", "field": "component", "value": "helm-chart"},
                "backlogKeys": ["SAT-2"],
            }
        ],
    )

    items = load_manifest_items(tmp_path, component_field="customfield_10071")
    by_key = {item["key"]: item for item in items}

    assert by_key["SAT-1"]["boardStatus"] == {"SAT board": "active"}
    assert by_key["SAT-2"]["boardStatus"] == {"SAT board": "backlog"}


def test_load_manifest_items_local_board_active_filter_splits_active_vs_backlog(tmp_path: Path) -> None:
    from jira_workbench.metadata import add_local_board

    write_json(
        tmp_path / "components/helm-chart/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "summary": "One",
                "issuetype": {"name": "Task"},
                "status": {"name": "In Progress"},
                "components": [{"name": "helm-chart"}],
            },
        },
    )
    write_json(
        tmp_path / "components/helm-chart/SAT-2/issue.json",
        {
            "key": "SAT-2",
            "fields": {
                "summary": "Two",
                "issuetype": {"name": "Task"},
                "status": {"name": "Done"},
                "components": [{"name": "helm-chart"}],
            },
        },
    )
    build_manifest(tmp_path)
    add_local_board(
        tmp_path,
        "My Helm Filter",
        {"component": ["helm-chart"]},
        None,
        active_filter={"fieldFilters": {"status": ["In Progress"]}, "pattern": None},
    )

    items = load_manifest_items(tmp_path, component_field="components")
    by_key = {item["key"]: item for item in items}

    assert by_key["SAT-1"]["boardStatus"] == {"My Helm Filter": "active"}
    assert by_key["SAT-2"]["boardStatus"] == {"My Helm Filter": "backlog"}


def test_load_manifest_items_local_board_without_active_filter_has_no_board_status(tmp_path: Path) -> None:
    from jira_workbench.metadata import add_local_board

    _write_board_issue(tmp_path, "SAT-1", "helm-chart")
    add_local_board(tmp_path, "My Helm Filter", {"component": ["helm-chart"]}, None)

    items = load_manifest_items(tmp_path, component_field="customfield_10071")

    assert items[0]["boardStatus"] == {}


def test_board_membership_reflects_shadow_edit_immediately(tmp_path: Path) -> None:
    _write_board_issue(tmp_path, "SAT-1", "helm-chart")
    _write_boards_cache(
        tmp_path,
        [{"id": 36, "name": "PS Tools", "type": "scrum", "predicate": {"op": "eq", "field": "component", "value": "helm-chart"}}],
    )
    items = load_manifest_items(tmp_path, component_field="customfield_10071")
    assert items[0]["boards"] == ["PS Tools"]

    set_field(tmp_path, "SAT-1", "customfield_10071", {"value": "unrelated"})
    refresh_index_item(tmp_path, items, "SAT-1", component_field="customfield_10071")

    assert items[0]["boards"] == []


def test_swimlane_label_board_mode() -> None:
    from jira_workbench.view import VIRTUAL_NONE, swimlane_label

    assert swimlane_label({"boards": ["PS Tools", "SAT board"]}, "board") == "PS Tools, SAT board"
    assert swimlane_label({"boards": []}, "board") == VIRTUAL_NONE


def test_matches_board_membership_and_scope() -> None:
    from jira_workbench.view import matches_board

    item = {"boards": ["PS Tools"], "boardStatus": {"PS Tools": "backlog"}}

    assert matches_board(item, None, None) is True
    assert matches_board(item, "PS Tools", None) is True
    assert matches_board(item, "SAT board", None) is False
    assert matches_board(item, "PS Tools", "backlog") is True
    assert matches_board(item, "PS Tools", "active") is False
    assert matches_board(item, "PS Tools", "any") is True


def test_is_stale_done() -> None:
    from datetime import UTC, datetime, timedelta

    from jira_workbench.view import is_stale_done

    recent = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    old = (datetime.now(UTC) - timedelta(days=30)).isoformat()

    assert is_stale_done({"status": "Done", "statusCategoryChangeDate": old}, max_age_days=7) is True
    assert is_stale_done({"status": "Done", "statusCategoryChangeDate": recent}, max_age_days=7) is False
    assert is_stale_done({"status": "In Progress", "statusCategoryChangeDate": old}, max_age_days=7) is False
    assert is_stale_done({"status": "Done", "statusCategoryChangeDate": None}, max_age_days=7) is False


def test_is_active_item_uses_real_status_category_not_hardcoded_names() -> None:
    # Regression: a custom workflow status ("Solved") that Jira classifies
    # as Done must be treated as done, even though its *name* isn't one of
    # the hardcoded English words the old code guessed from.
    assert is_active_item({"status": "Solved", "statusCategory": "done"}) is False
    assert is_active_item({"status": "Solved", "statusCategory": "indeterminate"}) is True
    # No statusCategory at all (e.g. a manifest synced before this existed)
    # -- falls back to the old hardcoded name list rather than crashing or
    # always assuming active.
    assert is_active_item({"status": "Done"}) is False
    assert is_active_item({"status": "Solved"}) is True  # unrecognized name, no category -- assumed active


def test_archived_version_names_only_returns_versions_marked_archived(tmp_path: Path) -> None:
    write_json(
        tmp_path / "meta/SAT/versions.json",
        {
            "versions": [
                {"id": "1", "name": "kube 1.1.0", "released": True, "archived": True},
                {"id": "2", "name": "kube 1.3.0", "released": False, "archived": False},
                {"id": "3", "name": "kube 1.2.0", "released": True, "archived": False},
            ]
        },
    )

    assert archived_version_names(tmp_path, "SAT") == {"kube 1.1.0"}


def test_archived_version_names_includes_a_version_named__archived_even_unflagged(tmp_path: Path) -> None:
    write_json(
        tmp_path / "meta/SAT/versions.json",
        {"versions": [{"id": "1", "name": "_archived", "released": False, "archived": False}]},
    )

    assert archived_version_names(tmp_path, "SAT") == {"_archived"}


def test_is_archived_item_checks_fix_versions_against_the_archived_set() -> None:
    archived_by_project = {"SAT": {"kube 1.1.0"}}

    assert is_archived_item({"project": "SAT", "fixVersions": ["kube 1.1.0"]}, archived_by_project) is True
    assert is_archived_item({"project": "SAT", "fixVersions": ["kube 1.3.0"]}, archived_by_project) is False
    # No fix version at all, or a project with no known archived versions --
    # never counts as archived (with no archived_component_names_by_project
    # given either, see the dedicated component tests below).
    assert is_archived_item({"project": "SAT"}, archived_by_project) is False
    assert is_archived_item({"project": "PLAT", "fixVersions": ["kube 1.1.0"]}, archived_by_project) is False
    # A multi-valued fixVersions list only needs one match.
    assert is_archived_item({"project": "SAT", "fixVersions": ["kube 1.3.0", "kube 1.1.0"]}, archived_by_project) is True


def test_archived_component_names_reads_the_local_component_settings_file(tmp_path: Path) -> None:
    write_json(tmp_path / "meta/component_settings.json", {"archivedComponents": {"SAT": ["Helm-Chart"]}})

    assert archived_component_names(tmp_path, "SAT") == {"helm-chart"}
    # A project with no archived components at all -- never in the file --
    # is just as empty as one that IS in the file with an empty list.
    assert archived_component_names(tmp_path, "PLAT") == set()


def test_is_archived_item_checks_component_against_the_archived_set_too() -> None:
    archived_components = {"SAT": {"helm-chart"}}

    assert is_archived_item({"project": "SAT", "component": "helm-chart"}, {}, archived_components) is True
    assert is_archived_item({"project": "SAT", "component": "terraform"}, {}, archived_components) is False
    # A native multi-valued component is one comma-joined display string --
    # any one archived name in it is enough.
    assert (
        is_archived_item({"project": "SAT", "component": "terraform, helm-chart"}, {}, archived_components) is True
    )
    assert is_archived_item({"project": "SAT"}, {}, archived_components) is False
    assert is_archived_item({"project": "PLAT", "component": "helm-chart"}, {}, archived_components) is False
    # A fix-version match and a component match are independently
    # sufficient -- either one alone is enough to count as archived.
    assert (
        is_archived_item(
            {"project": "SAT", "fixVersions": ["kube 1.1.0"], "component": "terraform"},
            {"SAT": {"kube 1.1.0"}},
            archived_components,
        )
        is True
    )


def test_is_stale_done_uses_real_status_category() -> None:
    from datetime import UTC, datetime, timedelta

    old = (datetime.now(UTC) - timedelta(days=30)).isoformat()

    assert is_stale_done(
        {"status": "Solved", "statusCategory": "done", "statusCategoryChangeDate": old}, max_age_days=7
    ) is True
    assert is_stale_done(
        {"status": "Solved", "statusCategory": "indeterminate", "statusCategoryChangeDate": old}, max_age_days=7
    ) is False


def test_format_display_datetime_reads_jiras_own_timestamp_format() -> None:
    assert format_display_datetime("2025-08-19T14:57:06.203-0400") == "2025-08-19 14:57"
    assert format_display_datetime("2025-11-12T09:29:10.037Z") == "2025-11-12 09:29"


def test_format_display_datetime_handles_missing_or_invalid_values() -> None:
    assert format_display_datetime(None) == ""
    assert format_display_datetime("") == ""
    assert format_display_datetime("not a date") == "not a date"


def _issue_with_changelog(histories: list[dict]) -> dict:
    return {
        "key": "SAT-1",
        "fields": {},
        "changelog": {"startAt": 0, "maxResults": 100, "total": len(histories), "histories": histories},
    }


def test_last_changed_by_reads_the_most_recent_historys_author() -> None:
    issue = _issue_with_changelog(
        [
            {"author": {"displayName": "Ada Lovelace"}, "items": [{"field": "priority"}]},
            {"author": {"displayName": "Grace Hopper"}, "items": [{"field": "assignee"}]},
        ]
    )

    assert last_changed_by(issue) == "Grace Hopper"


def test_last_changed_by_empty_when_no_changelog_at_all() -> None:
    # A pre-expand="changelog" synced issue, or one with genuinely no
    # history -- either way, nothing to report, not a guess.
    assert last_changed_by({"key": "SAT-1", "fields": {}}) == ""


def test_last_changed_by_refuses_to_guess_from_a_truncated_changelog() -> None:
    # total > maxResults -- the embedded page is oldest-first and doesn't
    # include the real most recent change, so reporting histories[-1]'s
    # author here would be actively wrong, not just incomplete.
    issue = {
        "key": "SAT-1",
        "fields": {},
        "changelog": {
            "startAt": 0,
            "maxResults": 1,
            "total": 2,
            "histories": [{"author": {"displayName": "Ada Lovelace"}, "items": []}],
        },
    }

    assert last_changed_by(issue) == ""


def test_resolved_by_finds_the_author_of_the_resolution_setting_change() -> None:
    issue = _issue_with_changelog(
        [
            {"author": {"displayName": "Ada Lovelace"}, "items": [{"field": "priority"}]},
            {
                "author": {"displayName": "Grace Hopper"},
                "items": [{"field": "resolution", "from": None, "to": "10000", "toString": "Fixed"}],
            },
            {"author": {"displayName": "Katherine Johnson"}, "items": [{"field": "assignee"}]},
        ]
    )

    assert resolved_by(issue) == "Grace Hopper"


def test_resolved_by_ignores_a_change_that_cleared_the_resolution() -> None:
    # item.to is falsy -- the resolution was cleared (reopened), not set --
    # this shouldn't count as "who resolved it".
    issue = _issue_with_changelog(
        [{"author": {"displayName": "Ada Lovelace"}, "items": [{"field": "resolution", "from": "10000", "to": None}]}]
    )

    assert resolved_by(issue) == ""


def test_resolved_by_uses_the_latest_resolution_setting_change_if_resolved_more_than_once() -> None:
    issue = _issue_with_changelog(
        [
            {"author": {"displayName": "Ada Lovelace"}, "items": [{"field": "resolution", "to": "10000"}]},
            {"author": {"displayName": "Grace Hopper"}, "items": [{"field": "resolution", "to": None}]},
            {"author": {"displayName": "Katherine Johnson"}, "items": [{"field": "resolution", "to": "10001"}]},
        ]
    )

    assert resolved_by(issue) == "Katherine Johnson"


def test_is_active_issue_uses_real_status_category() -> None:
    solved = {"fields": {"status": {"name": "Solved", "statusCategory": {"key": "done"}}}}
    in_review = {"fields": {"status": {"name": "In Review", "statusCategory": {"key": "indeterminate"}}}}

    assert is_active_issue(solved) is False
    assert is_active_issue(in_review) is True


def test_observed_status_category_map_scans_local_issues(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/_unassigned/SAT-1/issue.json",
        {"key": "SAT-1", "fields": {"status": {"name": "Solved", "statusCategory": {"key": "done"}}}},
    )
    write_json(
        tmp_path / "components/_unassigned/SAT-2/issue.json",
        {"key": "SAT-2", "fields": {"status": {"name": "In Review", "statusCategory": {"key": "indeterminate"}}}},
    )

    assert observed_status_category_map(tmp_path) == {"Solved": "done", "In Review": "indeterminate"}


def test_observed_status_category_map_uses_the_sql_index_when_populated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Regression: this used to unconditionally re-scan every issue.json on
    # every call regardless of the SQL index existing -- on a large synced
    # dataset that single call dominated load_manifest_items' total time
    # even after items itself moved to SQL, since this ran once per
    # load_manifest_items call independent of item count optimizations.
    import jira_workbench.view as view_module
    from jira_workbench.db import reindex_items

    write_json(
        tmp_path / "components/_unassigned/SAT-1/issue.json",
        {"key": "SAT-1", "fields": {"status": {"name": "Solved", "statusCategory": {"key": "done"}}}},
    )
    reindex_items(tmp_path)

    def fail_local_issues(jira_dir):
        raise AssertionError("observed_status_category_map should not fall back to a full file scan")

    monkeypatch.setattr(view_module, "local_issues", fail_local_issues)

    assert observed_status_category_map(tmp_path) == {"Solved": "done"}


@pytest.mark.parametrize("indexed", [False, True])
def test_observed_status_category_map_is_scoped_to_one_project(tmp_path: Path, indexed: bool) -> None:
    # Regression (#53 review): the map was global, so a status name shared by
    # two projects' workflows got whichever project's category won.
    from jira_workbench.db import reindex_items

    for key, category in (("SAT-1", "done"), ("OTH-1", "indeterminate")):
        write_json(
            tmp_path / f"components/_unassigned/{key}/issue.json",
            {
                "key": key,
                "fields": {
                    "project": {"key": key.split("-")[0]},
                    "status": {"name": "Review", "statusCategory": {"key": category}},
                },
            },
        )
    if indexed:
        reindex_items(tmp_path)

    assert observed_status_category_map(tmp_path, "SAT") == {"Review": "done"}
    assert observed_status_category_map(tmp_path, "OTH") == {"Review": "indeterminate"}


def test_with_local_index_fields_resolves_shadow_changed_status_category(tmp_path: Path) -> None:
    from jira_workbench.shadow import set_field

    # SAT-1 currently "To Do"; SAT-2 has already been observed with the
    # custom "Solved" status (a status Jira classifies as Done). Shadow-
    # editing SAT-1's status to "Solved" leaves no statusCategory on SAT-1's
    # own (shadow-overwritten) status field -- it must be resolved via
    # SAT-2's already-observed category instead.
    write_json(
        tmp_path / "components/_unassigned/SAT-1/issue.json",
        {"key": "SAT-1", "fields": {"summary": "One", "status": {"name": "To Do", "statusCategory": {"key": "new"}}}},
    )
    write_json(
        tmp_path / "components/_unassigned/SAT-2/issue.json",
        {"key": "SAT-2", "fields": {"summary": "Two", "status": {"name": "Solved", "statusCategory": {"key": "done"}}}},
    )
    set_field(tmp_path, "SAT-1", "status", "Solved")

    enriched = with_local_index_fields(tmp_path, {"key": "SAT-1"}, "components")

    assert enriched["status"] == "Solved"
    assert enriched["statusCategory"] == "done"


def test_with_local_index_fields_extracts_the_assignees_avatar_url(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/_unassigned/SAT-1/issue.json",
        {
            "key": "SAT-1",
            "fields": {
                "summary": "One",
                "assignee": {
                    "displayName": "Serge Colle",
                    "avatarUrls": {"48x48": "https://example.com/48.png", "32x32": "https://example.com/32.png"},
                },
            },
        },
    )

    enriched = with_local_index_fields(tmp_path, {"key": "SAT-1"}, "components")

    assert enriched["assigneeAvatarUrl"] == "https://example.com/32.png"


def test_with_local_index_fields_assignee_avatar_url_blank_when_unassigned(tmp_path: Path) -> None:
    write_json(
        tmp_path / "components/_unassigned/SAT-1/issue.json",
        {"key": "SAT-1", "fields": {"summary": "One"}},
    )

    enriched = with_local_index_fields(tmp_path, {"key": "SAT-1"}, "components")

    assert enriched["assigneeAvatarUrl"] == ""


def test_avatar_url_prefers_32x32_then_falls_back_by_size() -> None:
    assert avatar_url({"avatarUrls": {"48x48": "big", "32x32": "mid"}}) == "mid"
    assert avatar_url({"avatarUrls": {"48x48": "big"}}) == "big"
    assert avatar_url({"avatarUrls": {"16x16": "small"}}) == "small"


def test_avatar_url_blank_for_non_dict_or_missing_avatar_urls() -> None:
    assert avatar_url(None) == ""
    assert avatar_url("Serge Colle") == ""
    assert avatar_url({"displayName": "Serge Colle"}) == ""


def test_filter_items_max_done_age_days() -> None:
    from datetime import UTC, datetime, timedelta

    from jira_workbench.view import filter_items

    old = (datetime.now(UTC) - timedelta(days=30)).isoformat()
    items = [
        {"key": "SAT-1", "status": "Done", "statusCategoryChangeDate": old},
        {"key": "SAT-2", "status": "To Do", "statusCategoryChangeDate": old},
    ]

    result = filter_items(items, active=False, max_done_age_days=7)

    assert [item["key"] for item in result] == ["SAT-2"]


def test_cli_view_help_mentions_filters(capsys) -> None:
    try:
        main(["view", "--help"])
    except SystemExit as exc:
        assert exc.code == 0

    captured = capsys.readouterr()
    assert "--component" in captured.out
    assert "--components" in captured.out
    assert "--all" in captured.out


def test_linked_jira_keys_finds_a_tag_shaped_like_a_known_project_key() -> None:
    ticket = {"tags": ["escalated_to_eng", "PLAT-8618"], "description": ""}

    assert linked_jira_keys(ticket, [], {"PLAT", "SAT"}) == ["PLAT-8618"]


def test_linked_jira_keys_ignores_a_tag_from_an_unknown_project() -> None:
    # Confirmed against this project's own real data: Craft.io idea-board
    # ids ("STA-1234") look exactly like a Jira key but aren't one --
    # known_projects (the locally-synced project keys) is what excludes
    # them, not a blocklist.
    ticket = {"tags": ["STA-1036"], "description": ""}

    assert linked_jira_keys(ticket, [], {"PLAT", "SAT"}) == []


def test_linked_jira_keys_finds_a_mention_in_the_description() -> None:
    ticket = {"tags": [], "description_text": "I created PLAT-6212 for this."}

    assert linked_jira_keys(ticket, [], {"PLAT"}) == ["PLAT-6212"]


def test_linked_jira_keys_finds_a_mention_in_a_conversation_reply() -> None:
    ticket = {"tags": [], "description": ""}
    conversations = [{"body_text": "escalated as SAT-883, will follow up"}]

    assert linked_jira_keys(ticket, conversations, {"SAT"}) == ["SAT-883"]


def test_linked_jira_keys_deduplicates_and_sorts_by_issue_number() -> None:
    ticket = {"tags": ["PLAT-100"], "description_text": "see PLAT-100 and PLAT-5"}

    assert linked_jira_keys(ticket, [], {"PLAT"}) == ["PLAT-5", "PLAT-100"]


def test_linked_jira_keys_empty_when_nothing_matches() -> None:
    ticket = {"tags": [], "description": "nothing relevant here"}

    assert linked_jira_keys(ticket, [], {"PLAT"}) == []


def test_linked_freshdesk_ticket_ids_finds_the_bot_comment_mirror_phrasing() -> None:
    comment_text = "Ticket ID: 956 Note Added by Muneet Dohil in Freshdesk: Hi Stephen"

    assert linked_freshdesk_ticket_ids("", comment_text) == ["956"]


def test_linked_freshdesk_ticket_ids_finds_a_support_portal_url() -> None:
    text = "duplicate of https://support.stardog.com/support/tickets/1840"

    assert linked_freshdesk_ticket_ids(text, "") == ["1840"]


def test_linked_freshdesk_ticket_ids_finds_the_underlying_freshdesk_com_url() -> None:
    text = "see stardog.freshdesk.com/a/tickets/1215 for context"

    assert linked_freshdesk_ticket_ids(text, "") == ["1215"]


def test_linked_freshdesk_ticket_ids_deduplicates_and_sorts_numerically() -> None:
    text = "Ticket ID: 200 and also Ticket ID: 50 and Ticket ID: 200 again"

    assert linked_freshdesk_ticket_ids(text, "") == ["50", "200"]


def test_linked_freshdesk_ticket_ids_empty_when_nothing_matches() -> None:
    assert linked_freshdesk_ticket_ids("nothing here", "nor here") == []


def test_is_subtask_item_prefers_jira_flag_and_falls_back_to_type_name() -> None:
    from jira_workbench.view import is_subtask_item

    # Jira's own flag wins, even over a renamed sub-task type.
    assert is_subtask_item({"type": "Technical step", "isSubtask": True})
    assert not is_subtask_item({"type": "Sub-task", "isSubtask": False})
    # Rows indexed before the flag existed carry None: fall back to the name.
    assert is_subtask_item({"type": "Sub-task", "isSubtask": None})
    assert is_subtask_item({"type": "Subtask"})
    assert not is_subtask_item({"type": "Story"})


def test_group_subtasks_under_parents_keeps_sort_order_and_orphans() -> None:
    from jira_workbench.view import group_subtasks_under_parents

    items = [
        {"key": "SAT-14", "type": "Sub-task", "epic": "SAT-10"},
        {"key": "SAT-13", "type": "Task"},
        {"key": "SAT-12", "type": "Sub-task", "epic": "SAT-10"},
        {"key": "SAT-11", "type": "Sub-task", "epic": "SAT-99"},  # parent not listed
        {"key": "SAT-10", "type": "Story", "epic": "SAT-1"},  # Story under an unlisted Epic
    ]

    grouped = group_subtasks_under_parents(items)

    assert [(item["key"], parent and parent["key"]) for item, parent in grouped] == [
        ("SAT-13", None),
        ("SAT-11", None),
        ("SAT-10", None),
        ("SAT-14", "SAT-10"),
        ("SAT-12", "SAT-10"),
    ]


def test_group_subtasks_under_parents_does_not_nest_epic_children() -> None:
    from jira_workbench.view import group_subtasks_under_parents

    items = [
        {"key": "SAT-2", "type": "Story", "epic": "SAT-1", "isSubtask": False},
        {"key": "SAT-1", "type": "Epic"},
    ]

    assert [parent for _, parent in group_subtasks_under_parents(items)] == [None, None]



@pytest.mark.parametrize('shadowed', [False, True])
def test_indexed_reads_honor_custom_development_status_field(tmp_path: Path, shadowed: bool) -> None:
    write_json(tmp_path / 'components/example/SAT-1/issue.json', {
        'key': 'SAT-1', 'fields': {'summary': 'Example', 'customfield_10999': DEV_STATUS_PR_RAW},
    })
    build_manifest(tmp_path)
    if shadowed:
        set_field(tmp_path, 'SAT-1', 'summary', 'Local')
    item = load_manifest_items(tmp_path, dev_status_field='customfield_10999')[0]
    assert item['devStatus'] == parse_dev_status_summary(DEV_STATUS_PR_RAW)


def test_version_rename_refreshes_board_membership_and_active_scope(tmp_path: Path) -> None:
    from jira_workbench.metadata import cache_versions, add_local_board
    from jira_workbench.db import list_items, recompute_board_membership
    write_json(tmp_path / 'components/example/SAT-1/issue.json', {
        'key': 'SAT-1', 'fields': {'summary': 'Example', 'fixVersions': [{'id': '1', 'name': 'Old'}]},
    })
    cache_versions(tmp_path, 'SAT', [{'id': '1', 'name': 'Old'}])
    build_manifest(tmp_path)
    add_local_board(tmp_path, 'New versions', {'fixVersion': ['New']}, None)
    add_local_board(tmp_path, 'All versions', {}, None,
                    active_filter={'fieldFilters': {'fixVersion': ['New']}, 'pattern': None})
    cache_versions(tmp_path, 'SAT', [{'id': '1', 'name': 'New'}])
    item = list_items(tmp_path)[0]
    assert 'New versions' in item['boards']
    assert item['boardStatus']['All versions'] == 'active'
    recompute_board_membership(tmp_path)
    assert 'New versions' in list_items(tmp_path)[0]['boards']


def test_matching_indexed_development_field_needs_no_raw_issue_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from jira_workbench.db import reindex_items
    import jira_workbench.view as view
    write_json(tmp_path / 'components/example/SAT-1/issue.json', {
        'key': 'SAT-1', 'fields': {'customfield_10999': DEV_STATUS_PR_RAW},
    })
    build_manifest(tmp_path)
    reindex_items(tmp_path, dev_status_field='customfield_10999')
    monkeypatch.setattr(view, 'load_issue', lambda *args, **kwargs: pytest.fail('unnecessary raw issue read'))
    assert load_manifest_items(tmp_path, dev_status_field='customfield_10999')[0]['devStatus'] is not None


@pytest.mark.parametrize("direction,arrow", [("outward", "->"), ("inward", "<-")])
def test_tui_push_review_summary_and_diff_include_staged_links(tmp_path: Path, direction: str, arrow: str) -> None:
    from jira_workbench.shadow import add_link, load_shadow

    jira_dir = synced_jira_dir(tmp_path)
    add_link(jira_dir, "SAT-1", "Blocks", "SAT-2", direction=direction)
    shadow = load_shadow(jira_dir, "SAT-1")
    summary = "\n".join(shadow_change_summary(shadow, jira_dir, "SAT-1"))
    before, after = full_diff_texts(jira_dir, "SAT-1")

    expected = f"Blocks {arrow} SAT-2"
    assert expected in summary
    assert expected not in before
    assert expected in after
    assert before != after
