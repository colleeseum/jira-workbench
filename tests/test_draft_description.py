from pathlib import Path

import pytest

from jira_workbench.shadow import (
    load_draft,
    load_shadow,
    push_drafts,
    push_shadows,
    set_field,
)
from test_shadow import DraftJiraClient, draft, synced_jira_dir
from jira_workbench.sync import read_json, write_json


def _pending_draft_descriptions(cache):
    path = cache / "drafts" / "_descriptions.json"
    return read_json(path) if path.exists() else {}


class DescriptionClient(DraftJiraClient):
    """Model Jira storing description values, including follow-up updates."""

    reject_description = False
    ambiguous_description = False

    def issue_create(self, fields):
        result = super().issue_create(fields)
        self.refreshed_issues[result["key"]]["fields"]["description"] = fields.get("description")
        return result

    def update_issue_field(self, key, fields, notify_users=True):
        if "description" in fields and self.reject_description:
            raise RuntimeError("description rejected")
        super().update_issue_field(key, fields, notify_users)
        self.refreshed_issues[key]["fields"].update(fields)
        if "description" in fields and self.ambiguous_description:
            raise RuntimeError("connection lost after update")


def test_description_links_to_parent_are_resolved_before_creation(tmp_path: Path):
    parent = draft(tmp_path, type="Epic", summary="Parent")
    draft(tmp_path, type="Story", summary="Child", parent=parent,
          description=f"See [{parent}|https://example.atlassian.net/browse/{parent}]")
    client = DescriptionClient()
    result = push_shadows(tmp_path, [], client, progress=None)
    assert (result.pushed, result.failed, result.blocked) == (2, 0, 0)
    assert client.created[1]["description"] == (
        "See [SAT-1000|https://example.atlassian.net/browse/SAT-1000]"
    )
    assert client.update_calls == []


@pytest.mark.parametrize("push", [push_shadows, push_drafts])
def test_forward_self_and_circular_description_references(tmp_path: Path, push):
    first = draft(tmp_path, type="Story", summary="First",
                  description="DRAFT-1 links to [DRAFT-2|https://example.test/browse/DRAFT-2]")
    second = draft(tmp_path, type="Story", summary="Second", description="See DRAFT-1")
    client = DescriptionClient()
    result = push(tmp_path, [first, second], client, progress=None)
    assert (result.pushed, result.failed, result.blocked) == (2, 0, 0)
    assert client.refreshed_issues["SAT-1000"]["fields"]["description"] == (
        "SAT-1000 links to [SAT-1001|https://example.test/browse/SAT-1001]"
    )
    assert client.created[1]["description"] == "See SAT-1000"
    assert _pending_draft_descriptions(tmp_path) == {}


def test_description_uses_previous_push_mapping_without_partial_token_matches(tmp_path: Path):
    first = draft(tmp_path, type="Story", summary="First")
    client = DescriptionClient()
    push_shadows(tmp_path, [first], client, progress=None)
    second = draft(tmp_path, type="Story", summary="Second", description=(
        "DRAFT-1 [DRAFT-1] /browse/DRAFT-1?x=1 XDRAFT-1 DRAFT-1suffix DRAFT-1-more"
    ))
    result = push_shadows(tmp_path, [second], client, progress=None)
    assert result.failed == result.blocked == 0
    assert client.created[1]["description"] == (
        "SAT-1000 [SAT-1000] /browse/SAT-1000?x=1 XDRAFT-1 DRAFT-1suffix DRAFT-1-more"
    )


def test_description_replacements_preserve_longer_draft_numbers(tmp_path: Path):
    draft(tmp_path, type="Story", summary="First", description="DRAFT-1 DRAFT-10")
    client = DescriptionClient()
    result = push_shadows(tmp_path, [], client, progress=None)
    assert result.blocked == 1
    assert client.refreshed_issues["SAT-1000"]["fields"]["description"] == "SAT-1000 DRAFT-10"


def test_unselected_drafts_and_existing_shadows_are_rewritten_locally(tmp_path: Path):
    cache = synced_jira_dir(tmp_path)
    first = draft(cache, type="Epic", summary="First")
    second = draft(cache, type="Story", summary="Second", description="See DRAFT-1")
    set_field(cache, "SAT-1", "description", "Link /browse/DRAFT-1")
    client = DescriptionClient()
    result = push_shadows(cache, [first], client, progress=None)
    assert result.pushed == 1
    assert load_draft(cache, second)["fields"]["description"] == "See SAT-1000"
    assert load_shadow(cache, "SAT-1")["fields"]["description"] == "Link /browse/SAT-1000"
    assert client.update_calls == []


def test_dry_run_does_not_change_descriptions_or_files(tmp_path: Path):
    draft(tmp_path, type="Story", summary="First", description="DRAFT-1 DRAFT-2")
    draft(tmp_path, type="Story", summary="Second", description="DRAFT-1")
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    client = DescriptionClient()
    result = push_shadows(tmp_path, [], client, dry_run=True, progress=None)
    assert (result.pushed, result.failed) == (2, 0)
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before
    assert client.created == client.update_calls == []


@pytest.mark.parametrize("ambiguous", [False, True])
def test_failed_description_update_retries_without_recreating_issue(tmp_path: Path, ambiguous):
    draft(tmp_path, type="Story", summary="First", description="See DRAFT-1")
    client = DescriptionClient()
    client.reject_description = not ambiguous
    client.ambiguous_description = ambiguous
    result = push_shadows(tmp_path, [], client, progress=None)
    assert (result.pushed, result.failed) == (1, 1)
    assert "kept for retry" in result.errors[0]
    assert "SAT-1000" in _pending_draft_descriptions(tmp_path)
    client.reject_description = client.ambiguous_description = False
    result = push_shadows(tmp_path, [], client, progress=None)
    assert (result.pushed, result.failed, result.blocked) == (1, 0, 0)
    assert len(client.created) == 1
    assert len(client.update_calls) == 1
    assert _pending_draft_descriptions(tmp_path) == {}


def test_pending_description_does_not_overwrite_remote_edits(tmp_path: Path):
    draft(tmp_path, type="Story", summary="First", description="See DRAFT-1")
    client = DescriptionClient()
    client.reject_description = True
    push_shadows(tmp_path, [], client, progress=None)
    client.reject_description = False
    client.refreshed_issues["SAT-1000"]["fields"]["description"] = "Edited in Jira"
    result = push_shadows(tmp_path, [], client, progress=None)
    assert result.failed == 1
    assert "description changed in Jira" in result.errors[0]
    assert client.update_calls == []
    assert _pending_draft_descriptions(tmp_path)


def test_unselected_pending_description_is_not_pushed(tmp_path: Path):
    draft(tmp_path, type="Story", summary="First", description="See DRAFT-1")
    client = DescriptionClient()
    client.reject_description = True
    push_shadows(tmp_path, [], client, progress=None)
    client.reject_description = False
    second = draft(tmp_path, type="Story", summary="Second")
    push_shadows(tmp_path, [second], client, progress=None)
    assert client.update_calls == []
    assert _pending_draft_descriptions(tmp_path)


def test_missing_reference_resolves_when_draft_is_pushed_later(tmp_path: Path):
    first = draft(tmp_path, type="Story", summary="First", description="See DRAFT-2")
    second = draft(tmp_path, type="Story", summary="Second")
    client = DescriptionClient()
    result = push_shadows(tmp_path, [first], client, progress=None)
    assert result.blocked == 1
    result = push_shadows(tmp_path, [], client, progress=None)
    assert (result.pushed, result.failed, result.blocked) == (2, 0, 0)
    assert len(client.created) == 2
    assert client.created[1]["summary"] == "Second"
    assert client.refreshed_issues["SAT-1000"]["fields"]["description"] == "See SAT-1001"
    assert load_draft(tmp_path, second) is None


def test_pending_description_survives_initial_cache_refresh_failure(tmp_path: Path, monkeypatch):
    from jira_workbench import shadow

    draft(tmp_path, type="Story", summary="First", description="See DRAFT-1")
    client = DescriptionClient()
    client.reject_description = True
    refresh = shadow.refresh_local_issue_after_push

    def fail_refresh(*args, **kwargs):
        raise shadow.ShadowError("refresh unavailable")

    monkeypatch.setattr(shadow, "refresh_local_issue_after_push", fail_refresh)
    assert push_shadows(tmp_path, [], client, progress=None).failed == 1
    monkeypatch.setattr(shadow, "refresh_local_issue_after_push", refresh)
    client.reject_description = False
    result = push_shadows(tmp_path, ["SAT-1000"], client, progress=None)
    assert (result.pushed, result.failed) == (1, 0)
    assert len(client.created) == 1
    assert list(tmp_path.glob("components/*/SAT-1000/issue.json"))


def test_pending_description_dry_run_is_read_only(tmp_path: Path):
    draft(tmp_path, type="Story", summary="First", description="See DRAFT-1")
    client = DescriptionClient()
    client.reject_description = True
    push_shadows(tmp_path, [], client, progress=None)
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    result = push_shadows(tmp_path, [], client, dry_run=True, progress=None)
    assert (result.pushed, result.failed) == (1, 0)
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before
    assert client.update_calls == []


def test_pending_description_respects_project_read_only(tmp_path: Path):
    from jira_workbench.config import ProjectSettings
    from jira_workbench.metadata import write_project_registry

    draft(tmp_path, type="Story", summary="First", description="See DRAFT-1")
    client = DescriptionClient()
    client.reject_description = True
    push_shadows(tmp_path, [], client, progress=None)
    write_project_registry(tmp_path, [ProjectSettings(key="SAT", read_only=True)])
    client.reject_description = False
    result = push_shadows(tmp_path, [], client, progress=None)
    assert (result.pushed, result.blocked) == (0, 1)
    assert client.update_calls == []
    assert _pending_draft_descriptions(tmp_path)


@pytest.mark.parametrize("remote_edit", [False, True])
def test_ambiguous_partial_update_can_retry_after_more_drafts_are_created(tmp_path: Path, remote_edit: bool):
    first = draft(tmp_path, type="Story", summary="First", description="DRAFT-1 DRAFT-2")
    second = draft(tmp_path, type="Story", summary="Second")
    client = DescriptionClient()
    client.ambiguous_description = True
    initial = push_shadows(tmp_path, [first], client, progress=None)
    assert initial.failed == 1
    assert client.refreshed_issues["SAT-1000"]["fields"]["description"] == "SAT-1000 DRAFT-2"
    client.ambiguous_description = False
    if remote_edit:
        client.refreshed_issues["SAT-1000"]["fields"]["description"] = "Changed by someone else"
    push_shadows(tmp_path, [second], client, progress=None)
    result = push_shadows(tmp_path, ["SAT-1000"], client, progress=None)
    if remote_edit:
        assert result.failed == 1
        assert "description changed in Jira" in result.errors[0]
        assert client.refreshed_issues["SAT-1000"]["fields"]["description"] == "Changed by someone else"
        assert len(client.update_calls) == 1
    else:
        assert (result.pushed, result.failed, result.blocked) == (1, 0, 0)
        assert client.refreshed_issues["SAT-1000"]["fields"]["description"] == "SAT-1000 SAT-1001"
        assert not _pending_draft_descriptions(tmp_path)
    assert len(client.created) == 2


@pytest.mark.parametrize("historical_mapping", [False, True])
def test_description_link_to_synced_draft_project_issue_is_not_pending(tmp_path: Path, historical_mapping: bool):
    write_json(tmp_path / "components/_unassigned/DRAFT-1/issue.json", {
        "key": "DRAFT-1", "fields": {"summary": "Real issue", "project": {"key": "DRAFT"}},
    })
    if historical_mapping:
        write_json(tmp_path / "drafts/_pushed.json", {"DRAFT-1": "SAT-900"})
    key = draft(tmp_path, type="Story", summary="Local draft", description="See /browse/DRAFT-1")
    assert key == "DRAFT-2"
    client = DescriptionClient()
    result = push_shadows(tmp_path, [key], client, progress=None)
    assert (result.pushed, result.failed, result.blocked) == (1, 0, 0)
    assert client.created[0]["description"] == "See /browse/DRAFT-1"
    assert client.update_calls == []
    assert not _pending_draft_descriptions(tmp_path)
    assert push_shadows(tmp_path, [], client, progress=None).blocked == 0
