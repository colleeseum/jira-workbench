"""A lightweight roadmap: the order to work on a board's issues.

Not a reproduction of Jira's own (timeline) roadmap. It answers one
question -- "what do I pick up next?" -- from data already in the local
cache:

1. the board's Jira rank order (cached `boardKeys`, then `backlogKeys`,
   refreshed by `jira-wb meta refresh --boards`);
2. adjusted so an issue never comes before an open issue that blocks it
   (Jira "Blocks" links, stored as each item's `blockedBy`);
3. shown as a parent -> children tree (Epic -> Story -> ...), every
   non-epic issue numbered by its place in that work order.

Pure functions over already-enriched item dicts (see
`server.all_items`): no I/O, no Jira calls, read-only.
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass, field
from typing import Any

from .view import display_name, is_epic_item, issue_key_sort_key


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
    # True when this issue sits in a blocking cycle, so its place falls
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
        return "backlog" if (item.get("boardStatus") or {}).get(name) == "backlog" else "active"

    def sort_key(item: dict[str, Any]) -> tuple[Any, ...]:
        section = scope(item)
        ranks = order[section]
        key = display_name(item.get("key"))
        return (0 if section == "active" else 1, ranks.get(key, len(ranks)), issue_key_sort_key(key))

    members = [item for item in items if item.get("source", "jira") == "jira" and name in (item.get("boards") or [])]
    return sorted(members, key=sort_key)


def work_order(ranked: list[dict[str, Any]], by_key: dict[str, dict[str, Any]]) -> tuple[list[dict[str, Any]], set[str]]:
    """`ranked` reordered so each issue comes after every open issue in
    `ranked` that blocks it, otherwise keeping rank order (a stable
    topological sort, ties broken by rank). Blockers not in `ranked` don't
    move anything -- they're only reported. Returns the new order and the
    keys of issues caught in a blocking cycle, which are released in rank
    order instead."""
    index = {display_name(item.get("key")): position for position, item in enumerate(ranked)}
    waiting_on: dict[str, set[str]] = {}
    unblocks: dict[str, list[str]] = {key: [] for key in index}
    for key, position in index.items():
        blockers = {
            blocker
            for blocker in ranked[position].get("blockedBy") or []
            if blocker in index and blocker != key and not is_done(by_key.get(blocker, ranked[index[blocker]]))
        }
        waiting_on[key] = blockers
        for blocker in blockers:
            unblocks[blocker].append(key)

    ready = [index[key] for key, blockers in waiting_on.items() if not blockers]
    heapq.heapify(ready)
    released: set[str] = set()
    result: list[dict[str, Any]] = []
    cycle: set[str] = set()

    def release(position: int) -> None:
        key = display_name(ranked[position].get("key"))
        released.add(key)
        result.append(ranked[position])
        for waiter in unblocks[key]:
            waiting_on[waiter].discard(key)
            if not waiting_on[waiter] and waiter not in released:
                heapq.heappush(ready, index[waiter])

    while len(result) < len(ranked):
        while ready:
            position = heapq.heappop(ready)
            if display_name(ranked[position].get("key")) not in released:
                release(position)
        if len(result) < len(ranked):
            # Everything left is waiting on something: a cycle. Release the
            # best-ranked remaining issue to break it.
            position = min(index[key] for key in index if key not in released)
            cycle.add(display_name(ranked[position].get("key")))
            release(position)
    return result, cycle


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


def build_roadmap(
    all_items: list[dict[str, Any]], board: dict[str, Any], *, include_done: bool = False
) -> Roadmap:
    """The roadmap tree for one cached Jira board. `all_items` is every
    synced item (used to find the board's issues, their parents, and the
    state of blockers that aren't on the board)."""
    by_key = {display_name(item.get("key")): item for item in all_items if item.get("source", "jira") == "jira"}
    ranked = [item for item in board_rank_order(all_items, board) if include_done or not is_done(item)]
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

    # Order siblings by the earliest work position found beneath each, so
    # the tree reads top to bottom in (roughly) the order work happens.
    def first_position(node: RoadmapNode) -> float:
        positions = [first_position(child) for child in node.children]
        if node.position is not None:
            positions.append(node.position)
        return min(positions, default=float("inf"))

    def sort_tree(siblings: list[RoadmapNode]) -> None:
        siblings.sort(key=first_position)
        for sibling in siblings:
            sort_tree(sibling.children)

    sort_tree(roots)
    return Roadmap(roots=roots, count=position)
