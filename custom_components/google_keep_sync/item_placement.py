"""Reordering and indenting the items of a Google Keep list.

Google Keep has one level of indentation: a top-level item can have
sub-items, and a sub-item can't have its own. The functions here see a list
as groups, each a top-level item followed by its sub-items, change the
groups, and write the result back as indentation links and sort values.

Each function checks the whole request before it changes anything, so a
rejected request leaves the list untouched.
"""

from collections.abc import Callable

from gkeepapi.node import List as KeepList
from gkeepapi.node import ListItem

from .api import GoogleKeepAPI

# A top-level item followed by its sub-items, in list order.
Group = list[ListItem]


class ItemPlacementError(Exception):
    """A requested move or indent isn't possible in the list as it is now.

    key names the reason and is the translation key of the message shown to
    the user; placeholders are the values that message needs.
    """

    def __init__(self, key: str, **placeholders: str) -> None:
        """Initialize with the reason's key and its message placeholders."""
        super().__init__(f"{key}: {placeholders}")
        self.key = key
        self.placeholders = placeholders


def _groups(items: list[ListItem]) -> list[Group]:
    """Split a list's items into groups, keeping the order of the list.

    An item whose parent is no longer in the list counts as top-level.
    """
    by_id = {item.id: item for item in items}
    groups: dict[str, Group] = {}
    sub_items: list[ListItem] = []
    for item in items:
        parent = item.parent_item
        if parent is not None and parent.id in by_id:
            sub_items.append(item)
        else:
            groups[item.id] = [item]
    for item in sub_items:
        groups[item.parent_item.id].append(item)
    return list(groups.values())


def _locate(groups: list[Group], item_id: str) -> tuple[int, int]:
    """Return the index of an item's group and its index in that group."""
    for group_index, group in enumerate(groups):
        for index, item in enumerate(group):
            if item.id == item_id:
                return group_index, index
    raise ItemPlacementError("item_not_found", item=item_id)


def _apply_order(before: list[ListItem], groups: list[Group]) -> None:
    """Give the items sort values that put them in the order of the groups."""
    for group in groups:
        # gkeepapi orders an item by its parent's sort value first, also when
        # that parent has left the list. Drop such a link, or the item would
        # stay where its old parent was.
        orphan = group[0]
        if orphan.parent_item is not None:
            orphan.parent_item.dedent(orphan)

    after = [item for group in groups for item in group]
    if [item.id for item in after] != [item.id for item in before]:
        GoogleKeepAPI.assign_sort_values(after)


def move_item(keep_list: KeepList, item_id: str, after_id: str | None) -> None:
    """Move an item within its group, keeping its indentation.

    A top-level item moves among the top-level items and takes its sub-items
    with it; a sub-item moves among the sub-items of its parent. The item is
    placed after the item after_id, or first in its group without one.
    """
    items = keep_list.items
    groups = _groups(items)
    group_index, index = _locate(groups, item_id)
    group = groups[group_index]
    item = group[index]

    after: ListItem | None = None
    after_group: Group | None = None
    after_is_top_level = False
    if after_id is not None:
        after_group_index, after_index = _locate(groups, after_id)
        after_group = groups[after_group_index]
        after = after_group[after_index]
        after_is_top_level = after_index == 0
        if after is item:
            raise ItemPlacementError("same_item", item=item.text)

    is_top_level = index == 0
    if after is not None and (
        is_top_level != after_is_top_level
        or (not is_top_level and after_group is not group)
    ):
        raise ItemPlacementError(
            "move_different_group", item=item.text, after=after.text
        )

    if is_top_level:
        del groups[group_index]
        target = 0
        if after_group is not None:
            target = next(i for i, g in enumerate(groups) if g is after_group) + 1
        groups.insert(target, group)
    else:
        del group[index]
        target = 1
        if after is not None:
            target = next(i for i, other in enumerate(group) if other is after) + 1
        group.insert(target, item)

    _apply_order(items, groups)


def indent_item(
    keep_list: KeepList,
    item_id: str,
    under_id: str | None,
    is_hidden: Callable[[ListItem], bool],
) -> None:
    """Indent an item, making it the last sub-item of a top-level item.

    The parent is the item under_id. Without one it is the nearest top-level
    item above the item that isn't hidden, which is what pressing Tab does
    in Keep; an item that is already indented is then left as it is.
    """
    items = keep_list.items
    groups = _groups(items)
    group_index, index = _locate(groups, item_id)
    group = groups[group_index]
    item = group[index]
    is_sub_item = index > 0

    if under_id is None:
        if is_sub_item:
            return
        above = [g for g in groups[:group_index] if not is_hidden(g[0])]
        if not above:
            raise ItemPlacementError("indent_no_item_above", item=item.text)
        target = above[-1]
    else:
        target_index, under_index = _locate(groups, under_id)
        target = groups[target_index]
        under = target[under_index]
        if under is item:
            raise ItemPlacementError("same_item", item=item.text)
        if under_index > 0:
            raise ItemPlacementError(
                "indent_under_subitem", item=item.text, under=under.text
            )

    # gkeepapi silently ignores an indent of an item it has sub-items for,
    # so ask it too: it may still track ones the list no longer shows.
    if not is_sub_item and (len(group) > 1 or item.subitems):
        raise ItemPlacementError("indent_has_subitems", item=item.text)

    if is_sub_item:
        del group[index]
        if target is not group:
            group[0].dedent(item)
    else:
        del groups[group_index]
    if item.parent_item is not target[0]:
        target[0].indent(item)
    target.append(item)

    _apply_order(items, groups)


def unindent_item(keep_list: KeepList, item_id: str) -> None:
    """Move a sub-item back to the top level, after its old parent's group.

    An item that is already at the top level is left as it is.
    """
    items = keep_list.items
    groups = _groups(items)
    group_index, index = _locate(groups, item_id)
    if index == 0:
        return

    group = groups[group_index]
    item = group.pop(index)
    group[0].dedent(item)
    groups.insert(group_index + 1, [item])

    _apply_order(items, groups)
