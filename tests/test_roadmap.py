from __future__ import annotations

from typing import Any

import pytest

from jira_workbench.roadmap import Blocker, board_rank_order, build_roadmap, work_order

BOARD = "Team board"


def _item(
    key: str,
    *,
    scope: str = "active",
    blocked_by: list[str] | None = None,
    parent: str = "",
    type_: str = "Task",
    done: bool = False,
    on_board: bool = True,
    source: str = "jira",
) -> dict[str, Any]:
    return {
        "key": key,
        "summary": f"Summary {key}",
        "type": type_,
        "status": "Done" if done else "To Do",
        "statusCategory": "done" if done else "new",
        "epic": parent,
        "boards": [BOARD] if on_board else [],
        "boardStatus": {BOARD: scope} if on_board else {},
        "blockedBy": blocked_by or [],
        "source": source,
    }


def _board(active: list[str], backlog: list[str] | None = None) -> dict[str, Any]:
    return {"id": 1, "name": BOARD, "kind": "jira", "boardKeys": active, "backlogKeys": backlog or []}


def _keys(items: list[dict[str, Any]]) -> list[str]:
    return [item["key"] for item in items]


def _flatten(roadmap) -> list[tuple[int, str, int | None]]:
    rows: list[tuple[int, str, int | None]] = []

    def walk(nodes, depth: int) -> None:
        for node in nodes:
            rows.append((depth, node.key, node.position))
            walk(node.children, depth + 1)

    walk(roadmap.roots, 0)
    return rows


def test_board_rank_order_puts_active_before_backlog_and_unranked_last_by_key() -> None:
    items = [
        _item("SAT-5", scope="backlog"),
        _item("SAT-10"),  # on the board but not in the cached rank yet
        _item("SAT-3"),
        _item("SAT-4", scope="backlog"),
        _item("SAT-9"),  # unranked too: SAT-9 sorts before SAT-10 by key number
        _item("SAT-7", on_board=False),
        _item("SAT-8", source="freshdesk"),
        _item("SAT-1"),
    ]

    ordered = board_rank_order(items, _board(["SAT-3", "SAT-1"], ["SAT-4", "SAT-5"]))

    assert _keys(ordered) == ["SAT-3", "SAT-1", "SAT-9", "SAT-10", "SAT-4", "SAT-5"]


def test_work_order_moves_an_issue_after_its_open_blocker_and_keeps_rank_otherwise() -> None:
    ranked = [_item("A", blocked_by=["C"]), _item("B"), _item("C"), _item("D")]

    ordered, cycle = work_order(ranked, {item["key"]: item for item in ranked})

    assert _keys(ordered) == ["B", "C", "A", "D"]
    assert cycle == set()


def test_work_order_ignores_done_and_off_list_blockers() -> None:
    done_blocker = _item("DONE", done=True)
    ranked = [_item("A", blocked_by=["DONE", "ELSEWHERE"]), done_blocker, _item("B")]
    by_key = {item["key"]: item for item in ranked} | {"ELSEWHERE": _item("ELSEWHERE", on_board=False)}

    ordered, _ = work_order(ranked, by_key)

    assert _keys(ordered) == ["A", "DONE", "B"]


def test_work_order_breaks_a_blocking_cycle_in_rank_order() -> None:
    ranked = [_item("A", blocked_by=["B"]), _item("B", blocked_by=["A"]), _item("C")]

    ordered, cycle = work_order(ranked, {item["key"]: item for item in ranked})

    assert _keys(ordered) == ["C", "A", "B"]
    assert cycle == {"A", "B"}


def test_build_roadmap_groups_under_epics_numbers_work_items_and_orders_groups_by_first_item() -> None:
    items = [
        _item("E1", type_="Epic"),
        _item("E2", type_="Epic", on_board=False),  # parent only: context node
        _item("S1", parent="E1"),
        _item("S2", parent="E2"),
        _item("S3", parent="E1"),
        _item("T1"),
    ]

    roadmap = build_roadmap(items, _board(["E1", "S2", "T1", "S1", "S3"]))

    assert _flatten(roadmap) == [
        (0, "E2", None),
        (1, "S2", 1),
        (0, "T1", 2),
        (0, "E1", None),
        (1, "S1", 3),
        (1, "S3", 4),
    ]
    assert roadmap.count == 4
    assert roadmap.roots[0].context is True
    assert roadmap.roots[2].context is False


def test_build_roadmap_uses_the_items_epic_summary_for_an_unsynced_parent() -> None:
    child = _item("S1", parent="SAT-100") | {"epicSummary": "Feature Epic"}

    roadmap = build_roadmap([child], _board(["S1"]))

    parent = roadmap.roots[0]
    assert (parent.key, parent.item["summary"], parent.context) == ("SAT-100", "Feature Epic", True)
    assert [node.key for node in parent.children] == ["S1"]


def test_build_roadmap_hides_done_unless_asked_and_reports_open_blockers() -> None:
    items = [
        _item("A", blocked_by=["B", "GONE", "OLD"]),
        _item("B"),
        _item("OLD", done=True),
        _item("C", done=True),
    ]

    hidden = build_roadmap(items, _board(["A", "B", "C", "OLD"]))
    shown = build_roadmap(items, _board(["A", "B", "C", "OLD"]), include_done=True)

    assert [key for _, key, _ in _flatten(hidden)] == ["B", "A"]
    assert [key for _, key, _ in _flatten(shown)] == ["B", "A", "C", "OLD"]
    node_a = next(node for node in hidden.roots if node.key == "A")
    assert node_a.blockers == [Blocker(key="B", status="To Do", summary="Summary B"), Blocker(key="GONE", status=None)]


def test_build_roadmap_flags_cycle_members() -> None:
    items = [_item("A", blocked_by=["B"]), _item("B", blocked_by=["A"])]

    roadmap = build_roadmap(items, _board(["A", "B"]))

    assert {node.key: node.in_cycle for node in roadmap.roots} == {"A": True, "B": True}


def test_build_roadmap_survives_a_parent_loop() -> None:
    items = [_item("A", parent="B"), _item("B", parent="A")]

    roadmap = build_roadmap(items, _board(["A", "B"]))

    assert sorted(key for _, key, _ in _flatten(roadmap)) == ["A", "B"]


def test_cycle_does_not_release_or_flag_downstream_tasks() -> None:
    ranked = [_item("DOWN", blocked_by=["A"]), _item("A", blocked_by=["B"]), _item("B", blocked_by=["A"])]
    ordered, cycle = work_order(ranked, {item["key"]: item for item in ranked})
    assert _keys(ordered) == ["A", "B", "DOWN"]
    assert cycle == {"A", "B"}


def test_self_link_is_flagged_as_cycle() -> None:
    items = [_item("A", blocked_by=["A"])]
    assert work_order(items, {"A": items[0]})[1] == {"A"}


def test_work_order_survives_a_large_dependency_chain() -> None:
    items = [_item(f"T-{i}", blocked_by=[f"T-{i+1}"] if i < 1199 else []) for i in range(1200)]
    ordered, cycle = work_order(items, {item["key"]: item for item in items})
    assert _keys(ordered) == list(reversed(_keys(items)))
    assert cycle == set()


def test_parent_context_does_not_reorder_interleaved_work() -> None:
    from jira_workbench.roadmap import ordered_work

    items = [_item("A", parent="E1"), _item("B", parent="E2"), _item("C", parent="E1", blocked_by=["B"])]
    rows = ordered_work(build_roadmap(items, _board(["A", "B", "C"])))
    assert [node.key for _, node in rows] == ["A", "B", "C"]
    assert [[p.key for p in parents] for parents, _ in rows] == [["E1"], ["E2"], ["E1"]]


def test_roadmap_uses_selected_board_predicate_and_backlog_when_names_collide() -> None:
    board = _board(["SAT-1"], ["SAT-2"])
    board["predicate"] = {"op": "eq", "field": "project", "value": "SAT"}
    items = [
        _item("SAT-1", scope="backlog") | {"project": "SAT"},
        _item("SAT-2", scope="active") | {"project": "SAT"},
        _item("OTHER-1") | {"project": "OTHER"},
    ]
    assert _keys(board_rank_order(items, board)) == ["SAT-1", "SAT-2"]


def test_unsupported_board_filter_shows_only_explicit_cached_members() -> None:
    board = _board(["SAT-1"])
    board["predicate"] = None
    assert _keys(board_rank_order([_item("SAT-1", on_board=False), _item("SAT-2")], board)) == ["SAT-1"]


def test_deep_parent_context_does_not_hit_python_recursion_limit() -> None:
    from jira_workbench.roadmap import ordered_work

    items = [_item(f"T-{i}", parent=f"T-{i+1}" if i < 1199 else "", on_board=i == 0) for i in range(1200)]
    rows = ordered_work(build_roadmap(items, _board(["T-0"])))
    assert len(rows) == 1
    parents, task = rows[0]
    assert len(parents) == 1199
    assert task.key == "T-0"


@pytest.mark.parametrize("selected,expected", [
    (["v1"], ["A", "C"]), (["v2"], ["B", "C"]),
    (["v1", "v2"], ["A", "B", "C"]), ([], ["A", "B", "C", "D"]),
    (["(none)"], ["D"]), (["missing"], []), (["V2"], ["B", "C"]),
])
def test_version_selection_matches_any_assigned_version_once(selected: list[str], expected: list[str]) -> None:
    from jira_workbench.roadmap import ordered_work

    items = [_item("A") | {"fixVersions": ["v1"]}, _item("B") | {"fixVersion": "v2"},
             _item("C") | {"fixVersions": ["v1", "v2"], "fixVersion": "v1"}, _item("D")]
    roadmap = build_roadmap(items, _board(["A", "B", "C", "D"]), versions=selected)
    assert [node.key for _, node in ordered_work(roadmap)] == expected
    assert roadmap.count == len(expected)


def test_version_scope_preserves_parent_and_external_blocker_context() -> None:
    from jira_workbench.roadmap import ordered_work

    items = [_item("E", type_="Epic") | {"fixVersions": ["later"]},
             _item("A", parent="E", blocked_by=["B"]) | {"fixVersions": ["v1"]},
             _item("B") | {"fixVersions": ["v2"]}]
    rows = ordered_work(build_roadmap(items, _board(["A", "B", "E"]), versions=["v1"]))
    assert len(rows) == 1
    parents, node = rows[0]
    assert [(p.key, p.context) for p in parents] == [("E", True)]
    assert node.key == "A" and node.position == 1
    assert [b.key for b in node.blockers] == ["B"]


def test_version_filter_keeps_dependency_order_and_show_done_behavior() -> None:
    from jira_workbench.roadmap import ordered_work

    items = [_item("A", blocked_by=["B"]) | {"fixVersions": ["v1", "v2"]},
             _item("B") | {"fixVersions": ["v2"]}, _item("C", done=True) | {"fixVersions": ["v1"]}]
    board = _board(["A", "C", "B"])
    assert [n.key for _, n in ordered_work(build_roadmap(items, board, versions=["v2"]))] == ["B", "A"]
    assert [n.key for _, n in ordered_work(build_roadmap(items, board, versions=["v1"], include_done=True))] == ["A", "C"]


def test_numeric_release_order_overrides_rank_with_independent_prefixes() -> None:
    ranked = [_item("K-LATE") | {"fixVersion": "kube 1.6.0"},
              _item("E-LATE") | {"fixVersion": "envctl-gsk 1.1"},
              _item("E-EARLY") | {"fixVersion": "envctl-gsk 1.0"},
              _item("K-EARLY") | {"fixVersion": "kube 1.5.0"}]
    ordered, cycle = work_order(ranked, {item["key"]: item for item in ranked})
    assert _keys(ordered) == ["E-EARLY", "E-LATE", "K-EARLY", "K-LATE"]
    assert cycle == set()


@pytest.mark.parametrize("early,late", [
    ("kube 1.9.0", "kube 1.10.0"),
    ("kube 1.5.9", "kube 1.5.10"),
    ("kube 1.99", "kube 2.0"),
    ("KUBE 1.0", "kube 1.1"),
])
def test_release_numbers_are_compared_numerically(early: str, late: str) -> None:
    ranked = [_item("LATE") | {"fixVersion": late}, _item("EARLY") | {"fixVersion": early}]
    assert _keys(work_order(ranked, {i["key"]: i for i in ranked})[0]) == ["EARLY", "LATE"]


def test_every_task_in_an_earlier_release_precedes_the_next_release() -> None:
    ranked = [_item("LATE") | {"fixVersion": "kube 1.6"},
              _item("A") | {"fixVersion": "kube 1.5"},
              _item("B") | {"fixVersion": "kube 1.5"}]
    assert _keys(work_order(ranked, {i["key"]: i for i in ranked})[0]) == ["A", "B", "LATE"]


def test_same_release_unversioned_and_unrecognized_versions_keep_rank() -> None:
    ranked = [_item("A") | {"fixVersion": "kube 1.0.0"}, _item("B"),
              _item("C") | {"fixVersion": "kube 1.0"},
              _item("D") | {"fixVersion": "next release"}]
    assert _keys(work_order(ranked, {i["key"]: i for i in ranked})[0]) == _keys(ranked)


def test_multi_version_issue_uses_earliest_release_in_each_family_without_self_cycles() -> None:
    ranked = [_item("LATE") | {"fixVersion": "kube 1.6"},
              _item("MULTI") | {"fixVersions": ["kube 1.5", "kube 1.6", "envctl-gsk 1.1"]},
              _item("ENV") | {"fixVersion": "envctl-gsk 1.0"}]
    ordered, cycle = work_order(ranked, {i["key"]: i for i in ranked})
    assert _keys(ordered) == ["ENV", "MULTI", "LATE"]
    assert cycle == set()


def test_done_work_and_epic_context_do_not_hold_back_a_later_release() -> None:
    ranked = [_item("LATE") | {"fixVersion": "kube 1.6"},
              _item("DONE", done=True) | {"fixVersion": "kube 1.5"},
              _item("EPIC", type_="Epic") | {"fixVersion": "kube 1.4"}]
    assert _keys(work_order(ranked, {i["key"]: i for i in ranked})[0]) == _keys(ranked)


def test_blocker_against_release_order_flags_conflicting_tasks_and_keeps_downstream_after_them() -> None:
    ranked = [_item("DOWN") | {"fixVersion": "kube 1.7"},
              _item("EARLY", blocked_by=["LATE"]) | {"fixVersion": "kube 1.5"},
              _item("LATE") | {"fixVersion": "kube 1.6"}]
    ordered, cycle = work_order(ranked, {i["key"]: i for i in ranked})
    assert _keys(ordered) == ["EARLY", "LATE", "DOWN"]
    assert cycle == {"EARLY", "LATE"}


def test_roadmap_version_order_preserves_selected_scope_and_parent_context() -> None:
    from jira_workbench.roadmap import ordered_work

    items = [_item("LATE", parent="E") | {"fixVersion": "kube 1.6"},
             _item("EARLY", parent="F", scope="backlog") | {"fixVersion": "kube 1.5"}]
    board = _board(["LATE"], ["EARLY"])
    rows = ordered_work(build_roadmap(items, board))
    assert [node.key for _, node in rows] == ["EARLY", "LATE"]
    assert [[p.key for p in parents] for parents, _ in rows] == [["F"], ["E"]]
    assert [n.key for _, n in ordered_work(build_roadmap(items, board, versions=["kube 1.6"]))] == ["LATE"]


@pytest.mark.parametrize("release_count", [2, 10])
def test_large_release_groups_have_linear_dependency_graph(release_count: int) -> None:
    from jira_workbench.roadmap import _work_dependencies

    items = [_item(f"T-{i}") | {"fixVersion": f"kube {i % release_count}.0"} for i in range(3000)]
    by_key = {item["key"]: item for item in items}
    dependencies = _work_dependencies(items, by_key)
    assert len(dependencies) <= len(items) + release_count
    assert sum(map(len, dependencies.values())) <= 2 * len(items)
    ordered, cycles = work_order(items, by_key)
    assert _keys(ordered) == [f"T-{i}" for release in range(release_count)
                              for i in range(release, len(items), release_count)]
    assert cycles == set()


def test_ready_release_barrier_preserves_rank_against_independent_work() -> None:
    items = [_item("LATE") | {"fixVersion": "kube 2"},
             _item("EARLY") | {"fixVersion": "kube 1"}, _item("OTHER")]
    ordered, cycles = work_order(items, {item["key"]: item for item in items})
    assert _keys(ordered) == ["EARLY", "LATE", "OTHER"]
    assert cycles == set()


def test_shared_release_barrier_flags_only_actual_cycle_tasks() -> None:
    items = [_item("DOWN") | {"fixVersion": "kube 3"},
             _item("EARLY", blocked_by=["LATE"]) | {"fixVersion": "kube 1"},
             _item("PEER") | {"fixVersion": "kube 1"},
             _item("LATE") | {"fixVersion": "kube 2"}]
    ordered, cycles = work_order(items, {item["key"]: item for item in items})
    assert _keys(ordered) == ["PEER", "EARLY", "LATE", "DOWN"]
    assert cycles == {"EARLY", "LATE"}
