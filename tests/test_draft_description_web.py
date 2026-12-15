from pathlib import Path

import pytest

import jira_workbench.service
from jira_workbench.shadow import issue_path, push_shadows, set_field
from jira_workbench.sync import read_json
from test_draft_description import DescriptionClient, _pending_draft_descriptions
from test_server import _pushable_config, _synced_client
from test_shadow import draft


def test_web_review_and_push_retry_pending_description(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    web = _synced_client(tmp_path, _pushable_config())
    draft(tmp_path, type="Story", summary="First", description="See /browse/DRAFT-1 <script>")
    jira = DescriptionClient()
    jira.reject_description = True
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: jira)
    result = web.post("/items/push-all", follow_redirects=False)
    assert "flash_kind=error" in result.headers["location"]
    assert _pending_draft_descriptions(tmp_path)

    review = web.get("/items/push-review")
    assert "SAT-1000" in review.text
    assert "Pending description correction" in review.text
    assert "See /browse/SAT-1000 &lt;script&gt;" in review.text
    assert "Push 1 to Jira" in review.text
    assert "1 description correction" in web.get("/").text

    jira.reject_description = False
    retry = web.post("/items/push-all", follow_redirects=False)
    assert "1+pushed" in retry.headers["location"]
    assert "flash_kind=success" in retry.headers["location"]
    assert len(jira.created) == 1
    assert jira.refreshed_issues["SAT-1000"]["fields"]["description"] == "See /browse/SAT-1000 <script>"
    assert not _pending_draft_descriptions(tmp_path)
    assert "Pending description correction" not in web.get("/items/push-review").text


def test_web_push_resolves_existing_issue_description_before_sending(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    web = _synced_client(tmp_path, _pushable_config())
    first = draft(tmp_path, type="Story", summary="First")
    base = read_json(issue_path(tmp_path, "SAT-1"))
    set_field(tmp_path, "SAT-1", "description", f"See /browse/{first}")
    jira = DescriptionClient(updated=base["fields"]["updated"])
    jira.refreshed_issues["SAT-1"] = base
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: jira)

    result = web.post("/items/push-all", follow_redirects=False)

    assert "2+pushed" in result.headers["location"]
    assert "flash_kind=success" in result.headers["location"]
    assert jira.refreshed_issues["SAT-1"]["fields"]["description"] == "See /browse/SAT-1000"
    assert jira.update_calls == [("SAT-1", {"description": "See /browse/SAT-1000"}, False)]


def test_web_push_includes_pending_reference_and_its_remaining_draft(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    web = _synced_client(tmp_path, _pushable_config())
    first = draft(tmp_path, type="Story", summary="First", description="See DRAFT-2")
    draft(tmp_path, type="Story", summary="Second")
    jira = DescriptionClient()
    assert push_shadows(tmp_path, [first], jira, progress=None).blocked == 1
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: jira)
    assert "Push 2 to Jira" in web.get("/items/push-review").text
    result = web.post("/items/push-all", follow_redirects=False)
    assert "2+pushed" in result.headers["location"]
    assert "flash_kind=success" in result.headers["location"]
    assert not _pending_draft_descriptions(tmp_path)
    assert jira.refreshed_issues["SAT-1000"]["fields"]["description"] == "See SAT-1001"


def test_web_can_retry_pending_description_without_cached_created_issue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from jira_workbench import shadow

    web = _synced_client(tmp_path, _pushable_config())
    draft(tmp_path, type="Story", summary="First", description="See DRAFT-1")
    jira = DescriptionClient()
    jira.reject_description = True
    refresh = shadow.refresh_local_issue_after_push

    def fail_refresh(*args, **kwargs):
        raise shadow.ShadowError("refresh unavailable")

    monkeypatch.setattr(shadow, "refresh_local_issue_after_push", fail_refresh)
    assert push_shadows(tmp_path, [], jira, progress=None).failed == 1
    monkeypatch.setattr(shadow, "refresh_local_issue_after_push", refresh)
    monkeypatch.setattr(jira_workbench.service, "jira_api_client", lambda _config: jira)
    assert "SAT-1000" in web.get("/items/push-review").text
    jira.reject_description = False
    result = web.post("/items/push-all", follow_redirects=False)
    assert "1+pushed" in result.headers["location"]
    assert not _pending_draft_descriptions(tmp_path)
    assert len(jira.created) == 1
