"""Platform for creating to do list entries based on Google Keep lists."""

import logging
from collections.abc import Callable
from functools import partial

import gkeepapi
from homeassistant.components.todo import (
    TodoItem,
    TodoItemStatus,
    TodoListEntity,
    TodoListEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
)
from homeassistant.util import slugify

from .const import DOMAIN, NEW_ITEM_PLACEMENT_TOP
from .coordinator import GoogleKeepSyncCoordinator
from .item_placement import (
    ItemPlacementError,
    indent_item,
    move_item,
    unindent_item,
)

_LOGGER = logging.getLogger(__name__)

ATTR_ITEM_CHILDREN = "item_children"


class GoogleKeepTodoListEntity(
    CoordinatorEntity[GoogleKeepSyncCoordinator], TodoListEntity
):
    """A To-do List representation of a Google Keep List."""

    _attr_has_entity_name = True
    # The map changes with every indent and grows with the list, so keep it
    # out of the recorder's history.
    _unrecorded_attributes = frozenset({ATTR_ITEM_CHILDREN})

    def __init__(
        self,
        coordinator: DataUpdateCoordinator,
        gkeep_list: gkeepapi.node.List,
        list_prefix: str,
        auto_sort: bool = False,
        empty_item_placeholder: str = "",
    ):
        """Initialize the Google Keep Todo List Entity."""
        super().__init__(coordinator)
        self.api = coordinator.api
        self._gkeep_list = gkeep_list
        self._gkeep_list_id = gkeep_list.id
        self._auto_sort = auto_sort
        self._empty_item_placeholder = empty_item_placeholder
        self._new_items_at_top = self._config_new_items_at_top()
        self._attr_name = (
            f"{list_prefix} " if list_prefix else ""
        ) + f"{gkeep_list.title}"
        self._attr_unique_id = f"{DOMAIN}.list.{gkeep_list.id}"

        # Set the default entity ID based on the list title.
        # We use a prefix to avoid conflicts with todo entities from other
        # integrations, and so the entities specific to this integration
        # can be filtered easily in developer tools.
        self.entity_id = self._get_default_entity_id(gkeep_list.title)

        _LOGGER.debug(
            "Initialized GoogleKeepTodoListEntity: name='%s', unique_id='%s', "
            "entity_id='%s'",
            self._attr_name,
            self._attr_unique_id,
            self.entity_id,
        )

    def _config_new_items_at_top(self) -> bool:
        """Return whether the options say to add new items at the top.

        Anything but "top", a missing option included, means the bottom.
        """
        placement = self.coordinator.config_entry.data.get("new_item_placement")
        return bool(placement == NEW_ITEM_PLACEMENT_TOP)

    def _get_default_entity_id(self, title: str) -> str:
        """Return the entity ID for the given title."""
        entity_id = f"todo.google_keep_{slugify(title)}"
        _LOGGER.debug("Generated entity ID: '%s' for title: '%s'", entity_id, title)
        return entity_id

    @property
    def supported_features(self) -> TodoListEntityFeature:
        """Return supported features.

        Move is only supported when auto-sort is disabled, since auto-sort
        would override any manual reordering on the next sync.
        """
        features = (
            TodoListEntityFeature.CREATE_TODO_ITEM
            | TodoListEntityFeature.UPDATE_TODO_ITEM
            | TodoListEntityFeature.DELETE_TODO_ITEM
        )
        if not self._auto_sort:
            features |= TodoListEntityFeature.MOVE_TODO_ITEM
        return features

    async def async_delete_todo_items(self, uids: list[str]) -> None:
        """Delete todo items from Google Keep."""
        _LOGGER.debug(
            "Deleting todo items: %s from list: %s", uids, self._gkeep_list_id
        )
        list_id = self._gkeep_list_id

        # Perform deletion in Google Keep API for each item
        for item_id in uids:
            try:
                await self.api.async_delete_todo_item(list_id, item_id)
                _LOGGER.debug("Item %s deleted from Google Keep", item_id)
            except Exception as e:
                _LOGGER.error(
                    "Failed to delete item %s from Google Keep: %s", item_id, e
                )

        # Resync data with Google Keep
        await self.coordinator.async_refresh()
        _LOGGER.debug("Requested data refresh after deletions.")

    async def async_update_todo_item(self, item: TodoItem) -> None:
        """Update a todo item in Google Keep."""
        _LOGGER.debug(
            "Updating todo item: %s in list: %s", item.uid, self._gkeep_list_id
        )
        try:
            list_id = self._gkeep_list_id
            item_id = item.uid
            new_text = item.summary

            # Convert placeholder to empty string for Google Keep
            # Only if auto_sort is disabled (placeholder incompatible with auto_sort)
            placeholder = self._empty_item_placeholder
            if not self._auto_sort and placeholder.strip() and new_text == placeholder:
                new_text = ""

            checked = item.status == TodoItemStatus.COMPLETED

            # Update Google Keep in the background
            await self.api.async_update_todo_item(list_id, item_id, new_text, checked)
            _LOGGER.debug("Successfully updated item %s in Google Keep.", item_id)

        except Exception as e:
            _LOGGER.error("Failed to update item %s in Google Keep: %s", item.uid, e)

        finally:
            # Resync data with Google Keep
            await self.coordinator.async_refresh()
            _LOGGER.debug("Requested data refresh after update.")

    async def async_create_todo_item(self, item: TodoItem) -> None:
        """Create a new todo item in Google Keep."""
        _LOGGER.debug("Creating new todo item in list: %s", self._gkeep_list_id)
        list_id = self._gkeep_list_id
        text = item.summary

        # Convert placeholder to empty string for Google Keep
        # Only if auto_sort is disabled (placeholder incompatible with auto_sort)
        placeholder = self._empty_item_placeholder
        if not self._auto_sort and placeholder.strip() and text == placeholder:
            text = ""

        try:
            # Create the new item in the specified list
            await self.api.async_create_todo_item(
                list_id, text, at_top=self._new_items_at_top
            )
            _LOGGER.debug("Successfully created new item '%s' in Google Keep.", text)

        except Exception as e:
            _LOGGER.error("Failed to create new item '%s' in Google Keep: %s", text, e)

        finally:
            # Request refresh to synchronize with Google Keep
            await self.coordinator.async_refresh()
            _LOGGER.debug("Requested data refresh after item creation.")

    async def async_move_todo_item(
        self, uid: str, previous_uid: str | None = None
    ) -> None:
        """Move a todo item to a new position in Google Keep."""
        _LOGGER.debug(
            "Moving todo item: %s to position after: %s in list: %s",
            uid,
            previous_uid,
            self._gkeep_list_id,
        )
        list_id = self._gkeep_list_id

        try:
            # Move the item in Google Keep
            await self.api.async_move_todo_item(list_id, uid, previous_uid)
            _LOGGER.debug(
                "Successfully moved item %s to position after %s in Google Keep.",
                uid,
                previous_uid,
            )

        except Exception as e:
            _LOGGER.error("Failed to move item %s in Google Keep: %s", uid, e)

        finally:
            # Resync data with Google Keep
            await self.coordinator.async_refresh()
            _LOGGER.debug("Requested data refresh after move.")

    def _find_item_uid(self, value: str) -> str:
        """Return the uid of the to-do item with the given uid or name.

        Matches the way todo.update_item does: the first item whose uid or
        summary is exactly the value. Only items the entity shows are found.
        """
        for item in self.todo_items:
            if item.uid and value in (item.uid, item.summary):
                return item.uid
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="item_not_found",
            translation_placeholders={"item": value},
        )

    async def _async_change_placement(
        self, change: Callable[[gkeepapi.node.List], None]
    ) -> None:
        """Make a move or indent in Google Keep, then refresh from it."""
        try:
            await self.api.async_change_list(self._gkeep_list_id, change)
        except ItemPlacementError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key=err.key,
                translation_placeholders=err.placeholders,
            ) from err
        except Exception as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="keep_update_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        finally:
            await self.coordinator.async_refresh()

    async def async_move_item(self, item: str, after: str | None = None) -> None:
        """Handle the move_item action: reorder an item within its group."""
        item_uid = self._find_item_uid(item)
        after_uid = self._find_item_uid(after) if after is not None else None
        await self._async_change_placement(
            partial(move_item, item_id=item_uid, after_id=after_uid)
        )

    async def async_indent_item(self, item: str, under: str | None = None) -> None:
        """Handle the indent_item action: make an item a sub-item."""
        item_uid = self._find_item_uid(item)
        under_uid = self._find_item_uid(under) if under is not None else None
        await self._async_change_placement(
            partial(
                indent_item,
                item_id=item_uid,
                under_id=under_uid,
                is_hidden=self._is_hidden,
            )
        )

    async def async_unindent_item(self, item: str) -> None:
        """Handle the unindent_item action: move a sub-item to the top level."""
        item_uid = self._find_item_uid(item)
        await self._async_change_placement(partial(unindent_item, item_id=item_uid))

    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        # Sync config-driven settings so options flow changes take effect
        # without requiring a full reload.
        self._auto_sort = self.coordinator.config_entry.data.get(
            "list_auto_sort", False
        )
        self._empty_item_placeholder = self.coordinator.config_entry.data.get(
            "empty_item_placeholder", ""
        )
        self._new_items_at_top = self._config_new_items_at_top()

        # Explicitly set _attr_supported_features to bust HA's
        # CachedProperties cache for supported_features.
        features = (
            TodoListEntityFeature.CREATE_TODO_ITEM
            | TodoListEntityFeature.UPDATE_TODO_ITEM
            | TodoListEntityFeature.DELETE_TODO_ITEM
        )
        if not self._auto_sort:
            features |= TodoListEntityFeature.MOVE_TODO_ITEM
        self._attr_supported_features = features

        for gkeep_list in self.coordinator.data:
            if gkeep_list.id == self._gkeep_list_id:
                self._gkeep_list = gkeep_list
                list_prefix = self.coordinator.config_entry.data.get("list_prefix", "")
                new_name = f"{list_prefix} {gkeep_list.title}".strip()
                if self._attr_name != new_name:
                    self._attr_name = new_name
                break
        super()._handle_coordinator_update()

    def _is_hidden(self, item: gkeepapi.node.ListItem) -> bool:
        """Return whether an item is left out of the entity's to-do items.

        Empty items are hidden unless the placeholder is enabled. The
        placeholder is disabled when auto-sort is on or its text is empty.
        """
        if item.text and item.text.strip():
            return False
        return self._auto_sort or not self._empty_item_placeholder.strip()

    @property
    def extra_state_attributes(self) -> dict[str, dict[str, list[str]]]:
        """Return which items are indented under which in Google Keep.

        Home Assistant to-do items have no parent field, so the nesting is
        exposed as a map from each parent's uid to the uids of the items
        indented under it, in list order. Only items the entity shows are
        included, on both sides of the map.
        """
        visible: set[str] = set()
        children: dict[str, list[str]] = {}
        for item in self._gkeep_list.items:
            if self._is_hidden(item):
                continue
            visible.add(item.id)
            if item.parent_item is not None:
                children.setdefault(item.parent_item.id, []).append(item.id)

        return {
            ATTR_ITEM_CHILDREN: {
                parent_uid: child_uids
                for parent_uid, child_uids in children.items()
                if parent_uid in visible
            }
        }

    @property
    def todo_items(self) -> list[TodoItem]:
        """Get the current set of To-do items.

        Empty entries are converted to placeholders if the feature is enabled.
        Placeholder is disabled when auto_sort is enabled (incompatible features).
        """
        items = []
        # Placeholder is disabled if auto_sort is on or placeholder text is empty
        placeholder_enabled = not self._auto_sort and bool(
            self._empty_item_placeholder.strip()
        )
        empty_count = 0

        for item in self._gkeep_list.items:
            is_empty = not item.text or not item.text.strip()

            if is_empty:
                empty_count += 1
                if not placeholder_enabled:
                    continue  # Filter out empty items when placeholder is disabled
                summary = self._empty_item_placeholder
            else:
                summary = item.text

            items.append(
                TodoItem(
                    summary=summary,
                    uid=item.id,
                    status=(
                        TodoItemStatus.COMPLETED
                        if item.checked
                        else TodoItemStatus.NEEDS_ACTION
                    ),
                )
            )

        _LOGGER.debug(
            "Retrieved %d todo items for list: %s",
            len(items),
            self._gkeep_list_id,
        )
        if empty_count > 0:
            if placeholder_enabled:
                _LOGGER.debug(
                    "Converted %d empty items to placeholder '%s' in list: %s",
                    empty_count,
                    self._empty_item_placeholder,
                    self._gkeep_list_id,
                )
            else:
                _LOGGER.debug(
                    "Filtered out %d empty items from list: %s",
                    empty_count,
                    self._gkeep_list_id,
                )
        return items


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the Google Keep todo platform."""
    _LOGGER.debug("Setting up Google Keep todo platform for entry: %s", entry.entry_id)
    coordinator: GoogleKeepSyncCoordinator = hass.data[DOMAIN][entry.entry_id]

    # Retrieve user-selected lists from the configuration
    selected_lists = entry.data.get("lists_to_sync", [])
    list_prefix = entry.data.get("list_prefix", "")
    auto_sort = entry.data.get("list_auto_sort", False)
    empty_item_placeholder = entry.data.get("empty_item_placeholder", "")
    _LOGGER.debug(
        "User selected %d lists to sync with prefix: '%s', auto_sort: %s",
        len(selected_lists),
        list_prefix,
        auto_sort,
    )

    # Filter Google Keep lists based on user selection
    all_lists = await coordinator.api.fetch_all_lists()
    _LOGGER.debug("Fetched %d total lists from Google Keep", len(all_lists))

    lists_to_sync = [lst for lst in all_lists if lst.id in selected_lists]
    _LOGGER.debug("Filtered %d lists for syncing", len(lists_to_sync))

    entities = [
        GoogleKeepTodoListEntity(
            coordinator, gkeep_list, list_prefix, auto_sort, empty_item_placeholder
        )
        for gkeep_list in lists_to_sync
    ]
    _LOGGER.debug("Created %d GoogleKeepTodoListEntity instances", len(entities))

    async_add_entities(entities)
    _LOGGER.debug("Added %d entities to Home Assistant", len(entities))
