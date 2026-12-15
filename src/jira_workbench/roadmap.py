"""A lightweight roadmap: the order to work on a board's issues.

Not a reproduction of Jira's own (timeline) roadmap. It answers one
question -- "what do I pick up next?" -- from data already in the local
cache:

1. the board's Jira rank order (cached `boardKeys`, then `backlogKeys`,
   refreshed by `jira-wb meta refresh --boards`);
2. adjusted for open blockers and numeric release order within each version
   prefix (for example kube 1.5.0 before kube 1.6.0);
3. shown in numbered work order, with Epic/parent context on each row.

Pure functions over already-enriched item dicts (see
`server.all_items`): no I/O, no Jira calls, read-only.
"""

from __future__ import annotations

import heapq
import re
from dataclasses import dataclass, field
from typing import Any

from .jql import evaluate_predicate
from .view import VIRTUAL_NONE, display_name, is_epic_item, issue_key_sort_key


@dataclass(frozen=True)
class Blocker:
    key: str
    # None when the blocking issue isn't synced locally (its state is
    # unknown, so it's treated as still open).
    status: str | None
    summary: str = ""


@dataclass
class RoadmapNode:
    item: dict[str, Any]
    # 1-based place in the work order; None for epics (group headers) and
    # for context-only ancestors.
    position: int | None = None
    blockers: list[Blocker] = field(default_factory=list)
    children: list[RoadmapNode] = field(default_factory=list)
    # True when the item isn't itself on the roadmap (not on the board, or
    # done while done items are hidden) and is shown only as the parent of
    # issues that are.
    context: bool = False
    # True when this issue sits in a blocker/version cycle, so its place falls
    # back to plain rank order.
    in_cycle: bool = False

    @property
    def key(self) -> str:
        return display_name(self.item.get("key"))


@dataclass
class Roadmap:
    roots: list[RoadmapNode]
    # Number of numbered (work) issues on the roadmap.
    count: int


def is_done(item: dict[str, Any]) -> bool:
    return item.get("statusCategory") == "done"


def board_rank_order(items: list[dict[str, Any]], board: dict[str, Any]) -> list[dict[str, Any]]:
    """The board's Jira issues in its cached rank order: Active section
    first (`boardKeys`), then Backlog (`backlogKeys`), the same layout as
    the Items page's board sections. Issues on the board but missing from
    the cached order (created or moved since the last board refresh) go
    after their section's ranked issues, by key."""
    name = str(board.get("name") or "")
    order = {
        "active": {key: index for index, key in enumerate(k for k in board.get("boardKeys") or [] if isinstance(k, str))},
        "backlog": {
            key: index for index, key in enumerate(k for k in board.get("backlogKeys") or [] if isinstance(k, str))
        },
    }

    def scope(item: dict[str, Any]) -> str:
        if isinstance(board.get("backlogKeys"), list):
            return "backlog" if item.get("key") in order["backlog"] else "active"
        return "backlog" if (item.get("boardStatus") or {}).get(name) == "backlog" else "active"

    def sort_key(item: dict[str, Any]) -> tuple[Any, ...]:
        section = scope(item)
        ranks = order[section]
        key = display_name(item.get("key"))
        return (0 if section == "active" else 1, ranks.get(key, len(ranks)), issue_key_sort_key(key))

    def member(item: dict[str, Any]) -> bool:
        if item.get("source", "jira") != "jira":
            return False
        predicate = board.get("predicate")
        if predicate:
            return evaluate_predicate(
                predicate, component=item.get("component") or None,
                labels=item.get("labels") or [], project=item.get("project"),
            )
        if "predicate" in board:
            # Unsupported board filters can still show explicitly cached members.
            return item.get("key") in order["active"] or item.get("key") in order["backlog"]
        return name in (item.get("boards") or [])

    members = [item for item in items if member(item)]
    return sorted(members, key=sort_key)


def _work_dependencies(
    ranked: list[dict[str, Any]], by_key: dict[str, dict[str, Any]],
) -> dict[int, set[int]]:
    """Task positions plus shared release barriers; no task-to-task expansion."""
    index = {display_name(item.get("key")): position for position, item in enumerate(ranked)}
    blockers = {
        position: {index[b] for b in item.get("blockedBy") or []
                   if b in index and not is_done(by_key.get(b, ranked[index[b]]))}
        for position, item in enumerate(ranked)
    }
    # Release order is a prerequisite alongside explicit Blocks links. Families
    # are independent; rank still chooses among tasks whose prerequisites are met.
    families: dict[str, dict[tuple[int, ...], set[int]]] = {}
    for position, item in enumerate(ranked):
        if is_done(item) or is_epic_item(item):
            continue
        earliest: dict[str, tuple[int, ...]] = {}
        for name in item_versions(item):
            match = re.fullmatch(r"(.+?)\s+([0-9]+(?:\.[0-9]+)*)", name)
            if match is None:
                continue
            prefix = match[1].strip().casefold()
            number = tuple(int(part) for part in match[2].split("."))
            # Treat 1.0 and 1.0.0 as the same release.
            while len(number) > 1 and number[-1] == 0:
                number = number[:-1]
            earliest[prefix] = min(earliest.get(prefix, number), number)
        for prefix, number in earliest.items():
            families.setdefault(prefix, {}).setdefault(number, set()).add(position)
    for releases in families.values():
        previous: set[int] = set()
        for number in sorted(releases):
            current = releases[number]
            if previous:
                barrier = len(blockers)
                blockers[barrier] = previous
                for key in current:
                    blockers[key].add(barrier)
            previous = current
    return blockers


def work_order(ranked: list[dict[str, Any]], by_key: dict[str, dict[str, Any]]) -> tuple[list[dict[str, Any]], set[str]]:
    """Stable dependency order; cyclic components fall back to rank internally.

    Shared release barriers keep the graph linear in version memberships and
    explicit blocker links. Condensing strongly connected components preserves
    dependencies into and out of cycles. Barriers never appear in the result.
    """
    blockers = _work_dependencies(ranked, by_key)
    unblocks: dict[int, list[int]] = {key: [] for key in blockers}
    for key, dependencies in blockers.items():
        for dependency in sorted(dependencies):
            unblocks[dependency].append(key)

    visited: set[int] = set()
    finished: list[int] = []
    for start in blockers:
        if start in visited:
            continue
        visited.add(start)
        stack = [(start, iter(sorted(blockers[start])))]
        while stack:
            key, neighbors = stack[-1]
            neighbor = next(neighbors, None)
            if neighbor is None:
                finished.append(key)
                stack.pop()
            elif neighbor not in visited:
                visited.add(neighbor)
                stack.append((neighbor, iter(sorted(blockers[neighbor]))))

    component_for: dict[int, int] = {}
    components: list[list[int]] = []
    for start in reversed(finished):
        if start in component_for:
            continue
        component = len(components)
        members: list[int] = []
        pending = [start]
        component_for[start] = component
        while pending:
            key = pending.pop()
            members.append(key)
            for neighbor in unblocks[key]:
                if neighbor not in component_for:
                    component_for[neighbor] = component
                    pending.append(neighbor)
        components.append(sorted(members))

    cycle = {key for members in components for key in members if len(members) > 1 or key in blockers[key]}
    waiting = [set() for _ in components]
    dependents = [set() for _ in components]
    for key, dependencies in blockers.items():
        owner = component_for[key]
        for dependency in dependencies:
            other = component_for[dependency]
            if owner != other:
                waiting[owner].add(other)
                dependents[other].add(owner)

    def priority(component: int) -> tuple[bool, int, int]:
        tasks = [key for key in components[component] if key < len(ranked)]
        # Drain ready barriers immediately so newly eligible tasks compete by
        # their own Jira rank, rather than by a synthetic node's position.
        return (tasks[0] in cycle, tasks[0], component) if tasks else (False, -1, component)

    ready = [priority(c) for c, dependencies in enumerate(waiting) if not dependencies]
    heapq.heapify(ready)
    result: list[dict[str, Any]] = []
    while ready:
        _, _, component = heapq.heappop(ready)
        result.extend(ranked[key] for key in components[component] if key < len(ranked))
        for dependent in dependents[component]:
            waiting[dependent].remove(component)
            if not waiting[dependent]:
                heapq.heappush(ready, priority(dependent))
    return result, {display_name(ranked[key].get("key")) for key in cycle if key < len(ranked)}


def _open_blockers(item: dict[str, Any], by_key: dict[str, dict[str, Any]]) -> list[Blocker]:
    blockers = []
    for key in item.get("blockedBy") or []:
        blocker = by_key.get(key)
        if blocker is None:
            blockers.append(Blocker(key=key, status=None))
        elif not is_done(blocker):
            blockers.append(
                Blocker(key=key, status=display_name(blocker.get("status")), summary=display_name(blocker.get("summary")))
            )
    return blockers


def item_versions(item: dict[str, Any]) -> list[str]:
    """All effective fix versions, including the single-value cache fallback."""
    values = item.get("fixVersions")
    names = [display_name(value).strip() for value in values] if isinstance(values, list) else []
    if not any(names):
        names = [display_name(item.get("fixVersion")).strip()]
    return list(dict.fromkeys(name for name in names if name))



def build_roadmap(
    all_items: list[dict[str, Any]], board: dict[str, Any], *, include_done: bool = False,
    versions: list[str] | None = None,
) -> Roadmap:
    """The roadmap tree for one cached Jira board. `all_items` is every
    synced item (used to find the board's issues, their parents, and the
    state of blockers that aren't on the board)."""
    by_key = {display_name(item.get("key")): item for item in all_items if item.get("source", "jira") == "jira"}
    selected_versions = {version.strip().casefold() for version in versions or [] if version.strip()}

    def matches_versions(item: dict[str, Any]) -> bool:
        actual = {name.casefold() for name in item_versions(item)}
        return (
            not selected_versions or bool(actual & selected_versions)
            or (not actual and VIRTUAL_NONE.casefold() in selected_versions)
        )

    ranked = [item for item in board_rank_order(all_items, board)
              if (include_done or not is_done(item)) and matches_versions(item)]
    ordered, cycle = work_order(ranked, by_key)

    nodes: dict[str, RoadmapNode] = {}
    position = 0
    for item in ordered:
        key = display_name(item.get("key"))
        node = RoadmapNode(item=item, blockers=_open_blockers(item, by_key), in_cycle=key in cycle)
        if not is_epic_item(item):
            position += 1
            node.position = position
        nodes[key] = node

    # Resolve each node's parent, pulling in context-only ancestors (an epic
    # not on the board, or done) so grouping survives.
    parent_of: dict[str, str | None] = {}
    for key in list(nodes):
        child = key
        while child not in parent_of:
            parent_key = display_name(nodes[child].item.get("epic")).strip()
            if not parent_key or parent_key == child:
                parent_of[child] = None
                break
            parent_of[child] = parent_key
            if parent_key not in nodes:
                fallback = {"key": parent_key, "summary": nodes[child].item.get("epicSummary") or ""}
                nodes[parent_key] = RoadmapNode(item=by_key.get(parent_key) or fallback, context=True)
            child = parent_key

    # Bad data can make parents loop (A under B under A): cut each loop
    # where it is first re-entered, so every node still reaches a root.
    state: dict[str, str] = {}
    for start in parent_of:
        path: list[str] = []
        current: str | None = start
        while current is not None and current not in state:
            state[current] = "visiting"
            path.append(current)
            current = parent_of.get(current)
        if current is not None and state[current] == "visiting":
            parent_of[current] = None
        for visited in path:
            state[visited] = "done"

    roots: list[RoadmapNode] = []
    for key, node in nodes.items():
        parent_key = parent_of.get(key)
        if parent_key is None:
            roots.append(node)
        else:
            nodes[parent_key].children.append(node)

    # Parent grouping is context; work order is recovered by ordered_work below.
    # Compute group positions bottom-up without recursively walking deep parents.
    first: dict[str, float] = {}
    pending = [(root, False) for root in roots]
    while pending:
        node, expanded = pending.pop()
        if not expanded:
            pending.append((node, True))
            pending.extend((child, False) for child in node.children)
            continue
        first[node.key] = min(
            [float(node.position) if node.position is not None else float("inf"),
             *(first[child.key] for child in node.children)]
        )
        node.children.sort(key=lambda child: first[child.key])
    roots.sort(key=lambda node: first[node.key])
    return Roadmap(roots=roots, count=position)


def ordered_work(roadmap: Roadmap) -> list[tuple[list[RoadmapNode], RoadmapNode]]:
    """Numbered tasks in strict work order, with their ancestor context.

    Grouping whole subtrees cannot preserve interleaved tasks across epics.
    Keep ancestors as row context rather than reordering tasks for indentation.
    """
    rows = []
    pending = [([], root) for root in reversed(roadmap.roots)]
    while pending:
        parents, node = pending.pop()
        if node.position is not None:
            rows.append((parents, node))
        pending.extend(([*parents, node], child) for child in reversed(node.children))
    return sorted(rows, key=lambda row: row[1].position or 0)
