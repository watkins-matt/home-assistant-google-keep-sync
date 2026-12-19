"""Tests for moving and indenting items: the logic, the entity and the actions."""

from unittest.mock import AsyncMock, MagicMock

import gkeepapi
import pytest
import voluptuous as vol
from gkeepapi.node import ListItem
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceNotSupported,
    ServiceValidationError,
)
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockEntityPlatform

from custom_components.google_keep_sync.const import DOMAIN
from custom_components.google_keep_sync.item_placement import (
    ItemPlacementError,
    indent_item,
    move_item,
    unindent_item,
)
from custom_components.google_keep_sync.todo import GoogleKeepTodoListEntity

ENTITY_ID = "todo.google_keep_chores"


def build_list(layout: str) -> tuple[gkeepapi.node.List, dict[str, ListItem]]:
    """Build a real Keep list from one item per line, sub-items indented.

    "(empty)" stands for an item with no text.
    """
    keep_list = gkeepapi.node.List()
    keep_list.title = "Chores"
    items: dict[str, ListItem] = {}
    parent: ListItem | None = None
    for line in layout.strip("\n").splitlines():
        text = line.strip()
        item = keep_list.add(
            "" if text == "(empty)" else text,
            False,
            gkeepapi.node.NewListItemPlacementValue.Bottom,
        )
        items[text] = item
        if line.startswith(" "):
            assert parent is not None
            parent.indent(item)
        else:
            parent = item
    return keep_list, items


def layout_of(keep_list: gkeepapi.node.List) -> str:
    """Return a list in the format build_list takes, with no base indent."""
    return "\n".join(
        ("    " if item.indented else "") + (item.text or "(empty)")
        for item in keep_list.items
    )


def never_hidden(item: ListItem) -> bool:
    """Treat every item as shown."""
    return False


def hide_empty(item: ListItem) -> bool:
    """Hide items with no text, as the entity does without a placeholder."""
    return not item.text


CHORES = """
Garden
    Mow
    Water
Garage
    Recycle
Plumber
"""


def test_layout_helpers_round_trip():
    """Test that the helpers the other tests rely on agree with each other."""
    keep_list, _ = build_list(CHORES)
    assert layout_of(keep_list) == CHORES.strip("\n")


def assert_global_sort_matches_layout(keep_list: gkeepapi.node.List) -> None:
    """Assert that plain sort values give the same order as the grouped view.

    gkeepapi orders sub-items by their parent first. Keeping the plain sort
    values in the same order means a client that only looks at those shows
    the same list.
    """
    sorts = [item.sort for item in keep_list.items]
    assert sorts == sorted(sorts, reverse=True)
    assert len(set(sorts)) == len(sorts)


# --- move_item -------------------------------------------------------------


def test_move_top_level_item_takes_its_sub_items_with_it():
    """Test that a top-level item moves after another one with its group."""
    keep_list, items = build_list(CHORES)

    move_item(keep_list, items["Garden"].id, items["Garage"].id)

    assert layout_of(keep_list) == (
        "Garage\n    Recycle\nGarden\n    Mow\n    Water\nPlumber"
    )
    assert_global_sort_matches_layout(keep_list)


def test_move_top_level_item_without_after_goes_to_the_top_of_the_list():
    """Test that leaving out after moves a top-level item to the top."""
    keep_list, items = build_list(CHORES)

    move_item(keep_list, items["Plumber"].id, None)

    assert layout_of(keep_list) == (
        "Plumber\nGarden\n    Mow\n    Water\nGarage\n    Recycle"
    )
    assert_global_sort_matches_layout(keep_list)


def test_move_sub_item_among_its_siblings():
    """Test that a sub-item moves after a sibling and stays indented."""
    keep_list, items = build_list(CHORES)

    move_item(keep_list, items["Mow"].id, items["Water"].id)

    assert layout_of(keep_list) == (
        "Garden\n    Water\n    Mow\nGarage\n    Recycle\nPlumber"
    )
    assert items["Mow"].parent_item is items["Garden"]
    assert_global_sort_matches_layout(keep_list)


def test_move_sub_item_without_after_goes_to_the_top_of_its_group():
    """Test that leaving out after makes a sub-item its parent's first one."""
    keep_list, items = build_list(CHORES)

    move_item(keep_list, items["Water"].id, None)

    assert layout_of(keep_list) == (
        "Garden\n    Water\n    Mow\nGarage\n    Recycle\nPlumber"
    )
    assert items["Water"].parent_item is items["Garden"]


def test_move_to_where_the_item_already_is_changes_nothing():
    """Test that a move that keeps the order doesn't touch any sort value."""
    keep_list, items = build_list(CHORES)
    sorts = {text: item.sort for text, item in items.items()}

    move_item(keep_list, items["Garage"].id, items["Garden"].id)
    move_item(keep_list, items["Mow"].id, None)

    assert {text: item.sort for text, item in items.items()} == sorts


@pytest.mark.parametrize(
    ("item", "after"),
    [
        # A top-level item after a sub-item
        ("Plumber", "Mow"),
        # A sub-item after a top-level item, even its own parent
        ("Mow", "Garage"),
        ("Mow", "Garden"),
        # A sub-item after a sub-item of another parent
        ("Mow", "Recycle"),
    ],
)
def test_move_after_an_item_of_another_group_is_rejected(item, after):
    """Test that moving across groups raises and leaves the list alone."""
    keep_list, items = build_list(CHORES)

    with pytest.raises(ItemPlacementError) as error:
        move_item(keep_list, items[item].id, items[after].id)

    assert error.value.key == "move_different_group"
    assert error.value.placeholders == {"item": item, "after": after}
    assert layout_of(keep_list) == CHORES.strip("\n")


def test_move_after_itself_is_rejected():
    """Test that an item can't be moved after itself."""
    keep_list, items = build_list(CHORES)

    with pytest.raises(ItemPlacementError) as error:
        move_item(keep_list, items["Plumber"].id, items["Plumber"].id)

    assert error.value.key == "same_item"
    assert error.value.placeholders == {"item": "Plumber"}


@pytest.mark.parametrize(("item", "after"), [("gone", None), ("Plumber", "gone")])
def test_move_with_an_unknown_item_is_rejected(item, after):
    """Test that an id that isn't in the list raises item_not_found."""
    keep_list, items = build_list(CHORES)
    ids = {text: listed.id for text, listed in items.items()}

    with pytest.raises(ItemPlacementError) as error:
        move_item(keep_list, ids.get(item, item), after and ids.get(after, after))

    assert error.value.key == "item_not_found"
    assert error.value.placeholders == {"item": "gone"}


# --- indent_item -----------------------------------------------------------


def test_indent_under_makes_the_item_the_parents_last_sub_item():
    """Test that indenting under a parent appends to its sub-items."""
    keep_list, items = build_list(CHORES)

    indent_item(keep_list, items["Plumber"].id, items["Garden"].id, never_hidden)

    assert layout_of(keep_list) == (
        "Garden\n    Mow\n    Water\n    Plumber\nGarage\n    Recycle"
    )
    assert items["Plumber"].parent_item is items["Garden"]
    assert items["Plumber"].super_list_item_id == items["Garden"].id
    assert_global_sort_matches_layout(keep_list)


def test_indent_under_a_parent_below_the_item():
    """Test that the parent can be anywhere in the list, also further down."""
    keep_list, items = build_list("Plumber\nGarden\n    Mow")

    indent_item(keep_list, items["Plumber"].id, items["Garden"].id, never_hidden)

    assert layout_of(keep_list) == "Garden\n    Mow\n    Plumber"
    assert_global_sort_matches_layout(keep_list)


def test_indent_under_another_parent_moves_a_sub_item_between_groups():
    """Test that a sub-item can be indented under a different parent."""
    keep_list, items = build_list(CHORES)

    indent_item(keep_list, items["Mow"].id, items["Garage"].id, never_hidden)

    assert layout_of(keep_list) == (
        "Garden\n    Water\nGarage\n    Recycle\n    Mow\nPlumber"
    )
    assert items["Mow"].parent_item is items["Garage"]
    assert items["Garden"].subitems == [items["Water"]]
    assert_global_sort_matches_layout(keep_list)


def test_indent_under_its_own_parent_makes_the_item_the_last_sub_item():
    """Test that naming the current parent moves the item to the group's end."""
    keep_list, items = build_list(CHORES)

    indent_item(keep_list, items["Mow"].id, items["Garden"].id, never_hidden)

    assert layout_of(keep_list) == (
        "Garden\n    Water\n    Mow\nGarage\n    Recycle\nPlumber"
    )
    assert items["Mow"].parent_item is items["Garden"]


def test_indent_without_under_uses_the_top_level_item_above():
    """Test that leaving out under indents under the item right above."""
    keep_list, items = build_list("Garden\nPlumber\nGarage")

    indent_item(keep_list, items["Plumber"].id, None, never_hidden)

    assert layout_of(keep_list) == "Garden\n    Plumber\nGarage"


def test_indent_without_under_joins_the_group_of_the_sub_item_above():
    """Test that an item below a sub-item gets that sub-item's parent."""
    keep_list, items = build_list(CHORES)

    indent_item(keep_list, items["Plumber"].id, None, never_hidden)

    assert layout_of(keep_list) == (
        "Garden\n    Mow\n    Water\nGarage\n    Recycle\n    Plumber"
    )


def test_indent_without_under_skips_hidden_items():
    """Test that an item the entity hides is never picked as the parent."""
    keep_list, items = build_list("Garden\n(empty)\nPlumber")

    indent_item(keep_list, items["Plumber"].id, None, hide_empty)

    assert layout_of(keep_list) == "Garden\n    Plumber\n(empty)"
    assert_global_sort_matches_layout(keep_list)


def test_indent_without_under_leaves_an_indented_item_as_it_is():
    """Test that indenting a sub-item again does nothing, like Tab in Keep."""
    keep_list, items = build_list(CHORES)
    sorts = {text: item.sort for text, item in items.items()}

    indent_item(keep_list, items["Mow"].id, None, never_hidden)

    assert layout_of(keep_list) == CHORES.strip("\n")
    assert {text: item.sort for text, item in items.items()} == sorts


@pytest.mark.parametrize("hidden", [never_hidden, hide_empty])
def test_indent_without_under_needs_an_item_above(hidden):
    """Test that the first shown item can't be indented without under."""
    keep_list, items = build_list("(empty)\nPlumber\nBills")
    first = "(empty)" if hidden is never_hidden else "Plumber"

    with pytest.raises(ItemPlacementError) as error:
        indent_item(keep_list, items[first].id, None, hidden)

    assert error.value.key == "indent_no_item_above"
    assert layout_of(keep_list) == "(empty)\nPlumber\nBills"


def test_indent_under_a_sub_item_is_rejected():
    """Test that Keep's single level of indentation is enforced."""
    keep_list, items = build_list(CHORES)

    with pytest.raises(ItemPlacementError) as error:
        indent_item(
            keep_list,
            items["Plumber"].id,
            items["Mow"].id,
            never_hidden,
        )

    assert error.value.key == "indent_under_subitem"
    assert error.value.placeholders == {
        "item": "Plumber",
        "under": "Mow",
    }
    assert layout_of(keep_list) == CHORES.strip("\n")


@pytest.mark.parametrize("under", ["Plumber", None])
def test_indent_an_item_with_sub_items_is_rejected(under):
    """Test that an item that has sub-items can't be indented."""
    keep_list, items = build_list(CHORES)

    with pytest.raises(ItemPlacementError) as error:
        indent_item(
            keep_list, items["Garage"].id, under and items[under].id, never_hidden
        )

    assert error.value.key == "indent_has_subitems"
    assert error.value.placeholders == {"item": "Garage"}
    assert layout_of(keep_list) == CHORES.strip("\n")


def test_indent_an_item_whose_only_sub_item_was_deleted_is_rejected():
    """Test that sub-items gkeepapi still tracks block the indent.

    gkeepapi would silently ignore the indent, so it has to be an error.
    """
    keep_list, items = build_list("Garden\nGarage\n    Recycle")
    items["Recycle"].delete()

    with pytest.raises(ItemPlacementError) as error:
        indent_item(keep_list, items["Garage"].id, items["Garden"].id, never_hidden)

    assert error.value.key == "indent_has_subitems"


def test_indent_under_itself_is_rejected():
    """Test that an item can't be indented under itself."""
    keep_list, items = build_list(CHORES)

    with pytest.raises(ItemPlacementError) as error:
        indent_item(
            keep_list,
            items["Plumber"].id,
            items["Plumber"].id,
            never_hidden,
        )

    assert error.value.key == "same_item"


@pytest.mark.parametrize(("item", "under"), [("gone", "Plumber"), ("Plumber", "gone")])
def test_indent_with_an_unknown_item_is_rejected(item, under):
    """Test that an id that isn't in the list raises item_not_found."""
    keep_list, items = build_list(CHORES)
    ids = {text: listed.id for text, listed in items.items()}

    with pytest.raises(ItemPlacementError) as error:
        indent_item(keep_list, ids.get(item, item), ids.get(under, under), never_hidden)

    assert error.value.key == "item_not_found"


# --- unindent_item ---------------------------------------------------------


def test_unindent_places_the_item_after_its_old_parents_sub_items():
    """Test that an un-indented item follows what is left of its group."""
    keep_list, items = build_list(CHORES)

    unindent_item(keep_list, items["Mow"].id)

    assert layout_of(keep_list) == (
        "Garden\n    Water\nMow\nGarage\n    Recycle\nPlumber"
    )
    assert items["Mow"].parent_item is None
    assert not items["Mow"].super_list_item_id
    assert_global_sort_matches_layout(keep_list)


def test_unindent_a_top_level_item_changes_nothing():
    """Test that un-indenting an item that isn't indented does nothing."""
    keep_list, items = build_list(CHORES)
    sorts = {text: item.sort for text, item in items.items()}

    unindent_item(keep_list, items["Plumber"].id)

    assert layout_of(keep_list) == CHORES.strip("\n")
    assert {text: item.sort for text, item in items.items()} == sorts


def test_unindent_an_unknown_item_is_rejected():
    """Test that an id that isn't in the list raises item_not_found."""
    keep_list, _ = build_list(CHORES)

    with pytest.raises(ItemPlacementError) as error:
        unindent_item(keep_list, "gone")

    assert error.value.key == "item_not_found"


def test_item_under_a_deleted_parent_counts_as_top_level():
    """Test that an item whose parent left the list can be moved as top-level."""
    keep_list, items = build_list("Garden\n    Mow\nPlumber")
    items["Garden"].delete()

    move_item(keep_list, items["Mow"].id, items["Plumber"].id)

    assert [item.text for item in keep_list.items] == [
        "Plumber",
        "Mow",
    ]
    assert items["Mow"].parent_item is None


# --- the entity and the actions --------------------------------------------


class FakeApi:
    """Stands in for GoogleKeepAPI: applies changes straight to the list."""

    def __init__(self, keep_list: gkeepapi.node.List) -> None:
        """Initialize with the list the changes are made to."""
        self.keep_list = keep_list
        self.changes = 0
        self.error: Exception | None = None

    async def async_change_list(self, list_id, change) -> None:
        """Apply the change, or fail the way the real API would."""
        assert list_id == self.keep_list.id
        if self.error:
            raise self.error
        change(self.keep_list)
        self.changes += 1


def make_entity(
    layout: str = CHORES, **options
) -> tuple[GoogleKeepTodoListEntity, FakeApi, dict[str, ListItem]]:
    """Create a list entity on a real Keep list and a fake API."""
    keep_list, items = build_list(layout)
    api = FakeApi(keep_list)
    coordinator = MagicMock()
    coordinator.api = api
    coordinator.async_refresh = AsyncMock()
    entity = GoogleKeepTodoListEntity(coordinator, keep_list, "", **options)
    return entity, api, items


async def test_entity_move_item_accepts_names_and_uids():
    """Test that item and after are each matched by name or by uid."""
    entity, api, items = make_entity()

    await entity.async_move_item("Garden", after=items["Garage"].id)

    assert layout_of(api.keep_list).startswith("Garage\n    Recycle\nGarden")
    entity.coordinator.async_refresh.assert_awaited_once()

    await entity.async_move_item(items["Plumber"].id)

    assert layout_of(api.keep_list).startswith("Plumber\nGarage")


async def test_entity_indent_and_unindent_item():
    """Test the indent and un-indent handlers, with and without under."""
    entity, api, items = make_entity()

    await entity.async_indent_item("Plumber", under="Garden")
    assert items["Plumber"].parent_item is items["Garden"]

    await entity.async_unindent_item("Plumber")
    assert items["Plumber"].parent_item is None

    await entity.async_indent_item("Plumber")
    assert items["Plumber"].parent_item is items["Garden"]


async def test_entity_first_matching_name_wins():
    """Test that with duplicate names the first item is the one found."""
    entity, api, _ = make_entity("Garden\nPlumber\nGarage\nPlumber")
    first_match, second_match = (
        item for item in api.keep_list.items if item.text == "Plumber"
    )

    await entity.async_indent_item("Plumber", under="Garage")

    assert first_match.parent_item is not None
    assert second_match.parent_item is None


async def test_entity_indent_without_under_skips_items_it_hides():
    """Test that the entity passes on which items it hides."""
    entity, api, items = make_entity("Garden\n(empty)\nPlumber")

    await entity.async_indent_item("Plumber")

    assert items["Plumber"].parent_item is items["Garden"]


async def test_entity_only_finds_items_it_shows():
    """Test that a hidden empty item can't be named, not even by its uid."""
    entity, api, items = make_entity("Garden\n(empty)\nPlumber")

    with pytest.raises(ServiceValidationError) as error:
        await entity.async_move_item(items["(empty)"].id)

    assert error.value.translation_key == "item_not_found"
    assert api.changes == 0
    entity.coordinator.async_refresh.assert_not_awaited()


async def test_entity_finds_placeholder_items_by_the_placeholder():
    """Test that an empty item shown as a placeholder is found by that text."""
    entity, api, items = make_entity(
        "Garden\n(empty)\nPlumber", empty_item_placeholder="---"
    )

    await entity.async_indent_item("---", under="Garden")

    assert items["(empty)"].parent_item is items["Garden"]


@pytest.mark.parametrize(
    ("call", "placeholders"),
    [
        (("async_move_item", "Nope", None), {"item": "Nope"}),
        (("async_move_item", "Plumber", "Nope"), {"item": "Nope"}),
        (("async_indent_item", "Plumber", "Nope"), {"item": "Nope"}),
        (("async_unindent_item", "Nope"), {"item": "Nope"}),
    ],
)
async def test_entity_unknown_item_raises_validation_error(call, placeholders):
    """Test that a name that matches nothing is a validation error."""
    entity, api, _ = make_entity()
    method, *args = call

    with pytest.raises(ServiceValidationError) as error:
        await getattr(entity, method)(*args)

    assert error.value.translation_domain == DOMAIN
    assert error.value.translation_key == "item_not_found"
    assert error.value.translation_placeholders == placeholders
    assert api.changes == 0


async def test_entity_turns_placement_errors_into_validation_errors():
    """Test that a rejected request reaches the user with its message key."""
    entity, api, _ = make_entity()

    with pytest.raises(ServiceValidationError) as error:
        await entity.async_move_item("Plumber", after="Mow")

    assert error.value.translation_domain == DOMAIN
    assert error.value.translation_key == "move_different_group"
    assert error.value.translation_placeholders == {
        "item": "Plumber",
        "after": "Mow",
    }
    # The API synced before it rejected the request, so show that state.
    entity.coordinator.async_refresh.assert_awaited_once()


async def test_entity_reports_a_failed_upload():
    """Test that a failure in Google Keep is an error, not a silent success."""
    entity, api, _ = make_entity()
    api.error = RuntimeError("Keep is down")

    with pytest.raises(HomeAssistantError) as error:
        await entity.async_unindent_item("Mow")

    assert not isinstance(error.value, ServiceValidationError)
    assert error.value.translation_key == "keep_update_failed"
    assert error.value.translation_placeholders == {"error": "Keep is down"}
    entity.coordinator.async_refresh.assert_awaited_once()


async def setup_actions(
    hass: HomeAssistant, **options
) -> tuple[FakeApi, dict[str, ListItem]]:
    """Load the integration's actions and add one list entity."""
    assert await async_setup_component(hass, DOMAIN, {})
    entity, api, items = make_entity(**options)
    platform = MockEntityPlatform(hass, domain="todo", platform_name=DOMAIN)
    await platform.async_add_entities([entity])
    assert entity.entity_id == ENTITY_ID
    return api, items


async def call(hass: HomeAssistant, action: str, **data) -> None:
    """Call one of the integration's actions on the list entity."""
    await hass.services.async_call(
        DOMAIN, action, {"entity_id": ENTITY_ID, **data}, blocking=True
    )


async def test_actions_are_registered_without_a_config_entry(hass: HomeAssistant):
    """Test that the actions exist as soon as the integration is loaded."""
    assert await async_setup_component(hass, DOMAIN, {})

    for action in ("move_item", "indent_item", "unindent_item"):
        assert hass.services.has_service(DOMAIN, action)


async def test_actions_reach_the_entity(hass: HomeAssistant):
    """Test each action end to end, by item name."""
    api, items = await setup_actions(hass)

    await call(hass, "move_item", item="Water")
    assert layout_of(api.keep_list).startswith("Garden\n    Water\n")

    await call(hass, "move_item", item="Garage", after="Plumber")
    assert layout_of(api.keep_list).endswith("Plumber\nGarage\n    Recycle")

    await call(hass, "indent_item", item="Plumber", under="Garage")
    assert items["Plumber"].parent_item is items["Garage"]

    await call(hass, "unindent_item", item="Plumber")
    assert items["Plumber"].parent_item is None

    await call(hass, "indent_item", item="Plumber")
    assert items["Plumber"].parent_item is items["Garage"]


@pytest.mark.parametrize("blank", ["", None])
async def test_actions_treat_blank_optional_fields_as_left_out(
    hass: HomeAssistant, blank
):
    """Test that an empty after or under means the same as leaving it out."""
    api, items = await setup_actions(hass)

    await call(hass, "move_item", item="Plumber", after=blank)
    assert layout_of(api.keep_list).startswith("Plumber\nGarden")

    await call(hass, "unindent_item", item="Recycle")
    await call(hass, "indent_item", item="Recycle", under=blank)
    assert items["Recycle"].parent_item is items["Garage"]


async def test_actions_require_an_item(hass: HomeAssistant):
    """Test that item can't be left out or empty."""
    await setup_actions(hass)

    for data in ({}, {"item": ""}):
        with pytest.raises(vol.Invalid):
            await call(hass, "unindent_item", **data)


async def test_actions_raise_validation_errors(hass: HomeAssistant):
    """Test that a rejected request fails the action call."""
    api, _ = await setup_actions(hass)

    with pytest.raises(ServiceValidationError):
        await call(hass, "indent_item", item="Plumber", under="Mow")
    with pytest.raises(ServiceValidationError):
        await call(hass, "move_item", item="Nope")

    assert api.changes == 0


@pytest.mark.parametrize("action", ["move_item", "indent_item", "unindent_item"])
async def test_actions_are_refused_while_auto_sort_is_on(hass: HomeAssistant, action):
    """Test that auto-sort, which would undo the change, turns the actions off."""
    api, _ = await setup_actions(hass, auto_sort=True)

    with pytest.raises(ServiceNotSupported):
        await call(hass, action, item="Mow")

    assert api.changes == 0
    assert layout_of(api.keep_list) == CHORES.strip("\n")
