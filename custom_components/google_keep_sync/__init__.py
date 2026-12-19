"""Integration for synchronization with Google Keep."""

from __future__ import annotations

import logging
import traceback
from functools import partial

import voluptuous as vol
from homeassistant.components.todo import DOMAIN as TODO_DOMAIN
from homeassistant.components.todo import TodoListEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import service
from homeassistant.helpers.typing import ConfigType
from homeassistant.util.dt import as_timestamp, utcnow

from .api import GoogleKeepAPI, GoogleKeepConnectionError, async_remove_saved_state
from .const import DOMAIN
from .coordinator import GoogleKeepSyncCoordinator

PLATFORMS: list[Platform] = [Platform.TODO]

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


def _blank_as_none(value: str | None) -> str | None:
    """Treat an empty field, as the UI or a template can send, as left out."""
    return value or None


# An item, given by its name or its uid.
_ITEM = vol.All(cv.string, vol.Length(min=1))
_OPTIONAL_ITEM = vol.All(vol.Any(None, cv.string), _blank_as_none)

# The actions that place an item in its list, as the name of the entity
# method that handles each and the fields it takes.
PLACEMENT_SERVICES: dict[str, tuple[str, dict[vol.Marker, object]]] = {
    "move_item": (
        "async_move_item",
        {vol.Required("item"): _ITEM, vol.Optional("after"): _OPTIONAL_ITEM},
    ),
    "indent_item": (
        "async_indent_item",
        {vol.Required("item"): _ITEM, vol.Optional("under"): _OPTIONAL_ITEM},
    ),
    "unindent_item": (
        "async_unindent_item",
        {vol.Required("item"): _ITEM},
    ),
}


def _filter_unknown_node_type_warning(record: logging.LogRecord) -> bool:
    """Drop gkeepapi's noisy 'Unknown node type' warning; re-route to our DEBUG."""
    if not record.getMessage().startswith("Unknown node type:"):
        return True
    if _LOGGER.getEffectiveLevel() > logging.DEBUG:
        return False
    stack = "".join(traceback.format_stack()[:-1])
    record.name = _LOGGER.name
    record.levelno = logging.DEBUG
    record.levelname = "DEBUG"
    record.msg = (
        f"suppressed gkeepapi '{record.getMessage()}' from "
        f"{record.pathname}:{record.lineno}\nStack:\n{stack}"
    )
    record.args = None
    return True


async def async_service_request_sync(coordinator: GoogleKeepSyncCoordinator, call):
    """Handle the request_sync call."""
    sync_threshold = 55
    last_update_timestamp = as_timestamp(coordinator.last_update_success_time)
    seconds_since_update = as_timestamp(utcnow()) - last_update_timestamp

    if seconds_since_update > sync_threshold:
        _LOGGER.info("Requesting manual sync.")
        await coordinator.async_refresh()
    else:
        time_to_next_allowed_update = round(sync_threshold - seconds_since_update)
        _LOGGER.warning(
            "Requesting sync too soon after last update."
            f" Try again in {time_to_next_allowed_update} seconds."
        )


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions that work on a list entity.

    They are registered here, once, and not per config entry, so they exist
    for as long as the integration is loaded. Auto-sort would undo a move on
    the next sync, so they need the same feature as drag-to-reorder, which
    is off while auto-sort is on.
    """
    for name, (func, schema) in PLACEMENT_SERVICES.items():
        service.async_register_platform_entity_service(
            hass,
            DOMAIN,
            name,
            entity_domain=TODO_DOMAIN,
            schema=schema,
            func=func,
            required_features=[TodoListEntityFeature.MOVE_TODO_ITEM],
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Google Keep Sync from a config entry."""
    gkeepapi_logger = logging.getLogger("gkeepapi.node")
    if _filter_unknown_node_type_warning not in gkeepapi_logger.filters:
        gkeepapi_logger.addFilter(_filter_unknown_node_type_warning)

    # Create API instance
    api = GoogleKeepAPI(
        hass,
        entry.data["username"],
        entry.data.get("token"),
    )

    # Authenticate with the API. A rejected token starts the reauth flow, so
    # Home Assistant asks the user for a new one; if Google can't be reached,
    # setup is retried later instead.
    try:
        authenticated = await api.authenticate()
    except GoogleKeepConnectionError as err:
        raise ConfigEntryNotReady(f"Could not reach Google Keep: {err}") from err
    if not authenticated:
        raise ConfigEntryAuthFailed("Google rejected the token; a new one is needed")

    # Create the coordinator
    coordinator = GoogleKeepSyncCoordinator(hass, api, entry)

    # Start the data update coordinator
    await coordinator.async_config_entry_first_refresh()

    # Store the coordinator object in hass.data
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = coordinator

    # Register the request_sync service
    hass.services.async_register(
        DOMAIN, "request_sync", partial(async_service_request_sync, coordinator)
    )

    # Forward the setup to the todo platform
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id)

    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete the account's locally saved token and Keep state.

    Home Assistant calls this only when the user deletes the entry, after it is
    unloaded. Reloads and disabling go through async_unload_entry instead, so the
    saved state survives those.
    """
    await async_remove_saved_state(hass, entry.data["username"])


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate old config entry to new format."""
    version = entry.version
    data = dict(entry.data)
    unique_id = entry.unique_id
    updated = False

    # Migration 1: unique_id format
    if version == 1:
        if unique_id and not unique_id.startswith(f"{DOMAIN}."):
            new_unique_id = f"{DOMAIN}.{data['username'].lower()}"
            hass.config_entries.async_update_entry(entry, unique_id=new_unique_id)
            updated = True
        version = 2

    # Migration 2: Remove password, enforce token
    migration_version_token_required = 2
    migration_version_latest = 3
    if version == migration_version_token_required:
        if "password" in data:
            data.pop("password")
            updated = True
        token = data.get("token")
        if not token:
            # No token present, migration cannot continue
            _LOGGER.error(
                "Google Keep Sync config entry migration failed: token is required. "
                "Please update your integration to use a token."
            )
            return False
        version = migration_version_latest

    if updated or entry.version != version:
        hass.config_entries.async_update_entry(entry, data=data, version=version)
        _LOGGER.info("Migrated Google Keep Sync config entry to version %d", version)
    return True
