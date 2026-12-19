"""Config flow for Google Keep Sync integration."""

import logging
import re
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import AbortFlow, FlowResult
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import selector

from .api import GoogleKeepAPI, GoogleKeepConnectionError, ListCase
from .const import (
    DEFAULT_NEW_ITEM_PLACEMENT,
    DEFAULT_SYNC_INTERVAL_MINUTES,
    DOMAIN,
    MAX_SYNC_INTERVAL_MINUTES,
    MIN_SYNC_INTERVAL_MINUTES,
    NEW_ITEM_PLACEMENT_BOTTOM,
    NEW_ITEM_PLACEMENT_TOP,
)

_LOGGER = logging.getLogger(__name__)

# Links in the setup and reauth forms. Home Assistant doesn't allow URLs in
# strings.json, so they are passed in as placeholders.
DESCRIPTION_PLACEHOLDERS = {
    "embedded_setup_url": "https://accounts.google.com/EmbeddedSetup",
    "token_help_url": (
        "https://github.com/watkins-matt/home-assistant-google-keep-sync"
        "?tab=readme-ov-file#getting-a-token"
    ),
}

SCHEMA_USER_DATA_STEP = vol.Schema(
    {
        vol.Required("username"): str,
        vol.Required("token"): str,
    }
)

SCHEMA_REAUTH = vol.Schema(
    {
        vol.Required("token"): str,
    }
)

# The labels are the selector.new_item_placement.options strings.
NEW_ITEM_PLACEMENT_SELECTOR = selector.SelectSelector(
    selector.SelectSelectorConfig(
        options=[NEW_ITEM_PLACEMENT_BOTTOM, NEW_ITEM_PLACEMENT_TOP],
        translation_key="new_item_placement",
        mode=selector.SelectSelectorMode.DROPDOWN,
    )
)


def _new_item_placement(user_input: dict[str, Any], auto_sort: bool) -> str:
    """Return the placement to save for items added from Home Assistant.

    Auto-sort decides where every item goes, so the choice is reset to the
    default while it is on.
    """
    if auto_sort:
        return DEFAULT_NEW_ITEM_PLACEMENT
    return user_input.get("new_item_placement", DEFAULT_NEW_ITEM_PLACEMENT)


CHOICES_LIST_CASE = {
    "no_change": "Do not change",
    "upper": "UPPERCASE",
    "lower": "lowercase",
    "sentence": "Sentence case",
    "title": "Title Case",
}


class OptionsFlowHandler(config_entries.OptionsFlow):
    """Handle options for the Google Keep Sync integration."""

    def __init__(self, entry_id: str) -> None:
        """Initialize options flow."""
        _LOGGER.debug("Initializing OptionsFlowHandler for %s", entry_id)

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Manage the options."""
        _LOGGER.debug("Starting async_step_init in OptionsFlowHandler")
        errors = {}
        lists = []

        if user_input is not None:
            _LOGGER.debug("Processing user input in OptionsFlowHandler")
            # Update the config entry with new data
            auto_sort = user_input.get("list_auto_sort", False)
            # Clear placeholder if auto_sort is enabled (incompatible features)
            placeholder = (
                ""
                if auto_sort
                else user_input.get("empty_item_placeholder", "").strip()
            )
            updated_data = {
                **self.config_entry.data,
                **user_input,
                "list_auto_sort": auto_sort,
                "list_item_case": user_input.get(
                    "list_item_case", ListCase.NO_CHANGE.value
                ),
                "sync_interval": user_input.get(
                    "sync_interval", DEFAULT_SYNC_INTERVAL_MINUTES
                ),
                "empty_item_placeholder": placeholder,
                "new_item_placement": _new_item_placement(user_input, auto_sort),
            }
            self.hass.config_entries.async_update_entry(
                self.config_entry, data=updated_data
            )
            _LOGGER.debug("Updated config entry with new data")
            # Reload the integration to apply new settings
            await self.hass.config_entries.async_reload(self.config_entry.entry_id)
            _LOGGER.debug("Reloaded integration with new settings")
            return self.async_create_entry(title="", data=user_input)

        try:
            _LOGGER.debug("Authenticating with Google Keep API")
            api = GoogleKeepAPI(
                self.hass,
                self.config_entry.data["username"],
                self.config_entry.data.get("token"),
            )

            if not await api.authenticate():
                _LOGGER.warning("Authentication failed, reauth required")
                # Tell Home Assistant to start the reauth flow for this entry
                self.config_entry.async_start_reauth(self.hass)
                # Abort the options flow so the UI returns to the integrations page
                return self.async_abort(reason="reauth_required")

            _LOGGER.debug("Fetching all lists from Google Keep API")
            all_lists = await api.fetch_all_lists()
            _LOGGER.info(
                "Fetched %d lists for user %s",
                len(all_lists),
                api.redact_username(self.config_entry.data["username"]),
            )

            visible_lists = [
                keep_list
                for keep_list in all_lists
                if not keep_list.deleted
                and not keep_list.trashed
                and not keep_list.archived
            ]
            hidden_lists = [
                keep_list
                for keep_list in all_lists
                if keep_list.deleted or keep_list.trashed or keep_list.archived
            ]

            if hidden_lists:
                _LOGGER.info(
                    "Showing %d lists that are not hidden, trashed, or archived. "
                    "%d lists are hidden/trashed/archived and not shown. "
                    "These must be untrashed/unhidden/unarchived to show.",
                    len(visible_lists),
                    len(hidden_lists),
                )
            else:
                _LOGGER.info("Showing %d lists", len(visible_lists))

            # Hidden lists are filtered below, keeping any that are already
            # selected so the form's default stays valid
            lists = all_lists

        except Exception:
            _LOGGER.exception("Error fetching lists: %s")
            errors["base"] = "list_fetch_error"

        # Retrieve existing values
        existing_lists = self.config_entry.data.get("lists_to_sync", [])
        list_prefix = self.config_entry.data.get("list_prefix", "")
        auto_sort = self.config_entry.data.get("list_auto_sort", False)
        list_item_case = self.config_entry.data.get(
            "list_item_case", ListCase.NO_CHANGE.value
        )
        sync_interval = self.config_entry.data.get(
            "sync_interval", DEFAULT_SYNC_INTERVAL_MINUTES
        )
        empty_item_placeholder = self.config_entry.data.get(
            "empty_item_placeholder", ""
        )
        new_item_placement = self.config_entry.data.get(
            "new_item_placement", DEFAULT_NEW_ITEM_PLACEMENT
        )

        # Create a set of existing_lists for quick lookup
        existing_list_set = set(existing_lists)

        # Select all lists that are not deleted, trashed or archived. Keep
        # lists if we already had them selected previously
        lists = [
            keep_list
            for keep_list in lists
            if (
                not keep_list.deleted
                and not keep_list.trashed
                and not keep_list.archived
            )
            or keep_list.id in existing_list_set
        ]

        # Sort the lists by name
        lists.sort(key=lambda x: x.title)

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "lists_to_sync", default=existing_lists
                    ): cv.multi_select(
                        {keep_list.id: keep_list.title for keep_list in lists}
                    ),
                    vol.Optional(
                        "list_item_case", default=list_item_case
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                selector.SelectOptionDict(value=key, label=value)
                                for key, value in CHOICES_LIST_CASE.items()
                            ],
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional("list_prefix", default=list_prefix): str,
                    vol.Optional("list_auto_sort", default=auto_sort): bool,
                    vol.Optional(
                        "new_item_placement", default=new_item_placement
                    ): NEW_ITEM_PLACEMENT_SELECTOR,
                    vol.Optional(
                        "sync_interval", default=sync_interval
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=MIN_SYNC_INTERVAL_MINUTES,
                            max=MAX_SYNC_INTERVAL_MINUTES,
                            mode=selector.NumberSelectorMode.BOX,
                            unit_of_measurement="minutes",
                        )
                    ),
                    vol.Optional(
                        "empty_item_placeholder", default=empty_item_placeholder
                    ): str,
                }
            ),
            errors=errors,
        )


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):  # type: ignore[call-arg]
    """Handle a config flow for Google Keep Sync."""

    VERSION = 1

    def __init__(self):
        """Initialize the config flow."""
        super().__init__()
        self.api = None
        self.user_data = {}
        _LOGGER.debug("Initializing ConfigFlow for Google Keep Sync.")

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> FlowResult:
        """Handle reauth upon authentication error."""
        _LOGGER.debug("Starting reauth process")
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Confirm re-authentication with Google Keep."""
        _LOGGER.debug("Confirming reauth")
        errors = {}
        # Ensure the entry exists, abort if not found
        try:
            entry = self._get_reauth_entry()
        except config_entries.UnknownEntry:
            _LOGGER.error("Configuration entry not found")
            return self.async_abort(reason="config_entry_not_found")

        if user_input:
            # Perform authentication with provided token only
            username = entry.data["username"]
            token = user_input.get("token", "")
            _LOGGER.debug("Attempting reauth authenticate for user %s", username)
            if not GoogleKeepAPI.validate_token(token):
                _LOGGER.warning("Invalid token format during reauth")
                errors["base"] = "invalid_token_format"
            else:
                # Check the submitted token itself; the saved state holds the
                # old token and would succeed without testing the new one.
                # Nothing is saved here: setup saves state for the new token
                # when the entry reloads.
                api = GoogleKeepAPI(self.hass, username, token, persist_state=False)
                try:
                    success = await api.async_login_with_token()
                except (CannotConnectError, GoogleKeepConnectionError):
                    _LOGGER.warning(
                        "Cannot connect during reauth for user %s", username
                    )
                    errors["base"] = "cannot_connect"
                else:
                    if success:
                        _LOGGER.debug("Reauth successful, updating entry")
                        # Store the new token and reload, so the running
                        # integration stops using the old one.
                        return self.async_update_reload_and_abort(
                            entry,
                            data={**entry.data, "token": api.token},
                            reason="reauth_successful",
                        )
                    _LOGGER.warning(
                        "Reauth authentication failed for user %s", username
                    )
                    errors["base"] = "invalid_auth"

        # Show reauthentication form
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=SCHEMA_REAUTH,
            errors=errors,
            description_placeholders=DESCRIPTION_PLACEHOLDERS,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Create the options flow."""
        return OptionsFlowHandler(config_entry.entry_id)

    async def validate_input(self, hass: HomeAssistant, data: dict[str, Any]) -> None:
        """Validate the user input allows us to connect."""
        _LOGGER.debug("Validating user input")
        username = data.get("username", "").strip()
        token = data.get("token", "").strip()

        # Check for blank username
        if not username:
            raise BlankUsernameError

        # Validate email address
        if not re.match(r"[^@]+@[^@]+\.[^@]+", username):
            raise InvalidEmailError

        # Check if token is provided
        if not token:
            raise MissingTokenError

        if not GoogleKeepAPI.validate_token(token):
            raise InvalidTokenFormatError

        # Create API instance with the provided credentials. Nothing is saved
        # to storage until the entry is created, so canceling the flow at list
        # selection leaves no token behind.
        self.api = GoogleKeepAPI(hass, username, token, persist_state=False)

        # Sign in with the submitted token itself, never a saved state. Both
        # master tokens and OAuth tokens are handled by the API here.
        success = await self.api.async_login_with_token()

        if not success:
            raise InvalidAuthError

        # Note that the user may have provided an oauth token, so we need to use
        # self.api.token master token that it was exchanged for
        self.user_data = {"username": username, "token": self.api.token}

    async def handle_user_input(self, user_input: dict[str, Any]) -> dict[str, str]:
        """Handle user input, checking for any errors."""
        _LOGGER.debug("Checking user input for any errors")
        errors = {}
        try:
            await self.validate_input(self.hass, user_input)
        except InvalidAuthError:
            _LOGGER.warning("Invalid authentication")
            errors["base"] = "invalid_auth"
        except (CannotConnectError, GoogleKeepConnectionError):
            _LOGGER.warning("Cannot connect to Google Keep")
            errors["base"] = "cannot_connect"
        except BlankUsernameError:
            _LOGGER.warning("Blank username provided")
            errors["base"] = "blank_username"
        except InvalidEmailError:
            _LOGGER.warning("Invalid email format")
            errors["base"] = "invalid_email"
        except MissingTokenError:
            _LOGGER.warning("Token not provided")
            errors["base"] = "missing_token"
        except InvalidTokenFormatError:
            _LOGGER.warning("Invalid token format")
            errors["base"] = "invalid_token_format"
        except Exception:
            _LOGGER.exception("Unexpected exception: %s")
            errors["base"] = "unknown"
        return errors

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the initial step for the user to enter their credentials."""
        _LOGGER.debug("Starting async_step_user")
        errors = {}
        if user_input:
            # Check to see if the same username has already been configured
            try:
                _LOGGER.debug("Checking for existing configuration")
                unique_id = f"{DOMAIN}.{user_input['username']}".lower()
                await self.async_set_unique_id(unique_id, raise_on_progress=False)
                self._abort_if_unique_id_configured()

            # Show an error if the same username has already been configured
            except AbortFlow as abort:
                _LOGGER.warning("Configuration already exists for this username")
                errors["base"] = abort.reason
                return self.async_show_form(
                    step_id="user",
                    data_schema=SCHEMA_USER_DATA_STEP,
                    errors=errors,
                    description_placeholders=DESCRIPTION_PLACEHOLDERS,
                )

            # Validate the user input for any issues
            errors = await self.handle_user_input(user_input)

            # No errors, so proceed to the next step
            if not errors:
                _LOGGER.debug("User input validated, proceeding to options step")
                return await self.async_step_options()

        return self.async_show_form(
            step_id="user",
            data_schema=SCHEMA_USER_DATA_STEP,
            errors=errors,
            description_placeholders=DESCRIPTION_PLACEHOLDERS,
        )

    async def async_step_options(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the options step."""
        _LOGGER.debug("Starting async_step_options")
        errors: dict[str, str] = {}

        if user_input is not None:
            _LOGGER.debug("Processing user input in async_step_options")
            auto_sort = user_input.get("list_auto_sort", False)
            # Clear placeholder if auto_sort is enabled (incompatible features)
            placeholder = (
                ""
                if auto_sort
                else user_input.get("empty_item_placeholder", "").strip()
            )
            entry_data = {
                **self.user_data,
                "lists_to_sync": user_input.get("lists_to_sync", []),
                "list_prefix": user_input.get("list_prefix", ""),
                "list_auto_sort": auto_sort,
                "list_item_case": user_input.get(
                    "list_item_case", ListCase.NO_CHANGE.value
                ),
                "sync_interval": user_input.get(
                    "sync_interval", DEFAULT_SYNC_INTERVAL_MINUTES
                ),
                "empty_item_placeholder": placeholder,
                "new_item_placement": _new_item_placement(user_input, auto_sort),
            }
            _LOGGER.info(
                "Creating config entry for user %s", self.user_data["username"]
            )
            # Save the state from sign-in so setup can resume from it. If this
            # fails, setup signs in with the token in the entry instead.
            try:
                await self.api.async_enable_state_persistence()
            except Exception:
                _LOGGER.warning(
                    "Could not save Google Keep state; setup will sign in again",
                    exc_info=True,
                )
            return self.async_create_entry(
                title=self.user_data["username"].lower(), data=entry_data
            )

        # Get existing configuration options
        existing_lists = self.user_data.get("lists_to_sync", [])
        list_prefix = self.user_data.get("list_prefix", "")
        auto_sort = self.user_data.get("list_auto_sort", False)
        list_item_case = self.user_data.get("list_item_case", ListCase.NO_CHANGE.value)
        sync_interval = self.user_data.get(
            "sync_interval", DEFAULT_SYNC_INTERVAL_MINUTES
        )
        empty_item_placeholder = self.user_data.get("empty_item_placeholder", "")
        new_item_placement = self.user_data.get(
            "new_item_placement", DEFAULT_NEW_ITEM_PLACEMENT
        )

        try:
            # Fetch all lists from Google Keep to display as options
            _LOGGER.debug("Fetching all lists from Google Keep API")
            all_lists = await self.api.fetch_all_lists()
            _LOGGER.info(
                "Fetched %d lists for user %s",
                len(all_lists),
                self.user_data["username"],
            )

            # Create a set of existing_lists for quick lookup
            existing_list_set = set(existing_lists)

            # Select all lists that are not deleted, trashed or archived
            visible_lists = [
                keep_list
                for keep_list in all_lists
                if (
                    not keep_list.deleted
                    and not keep_list.trashed
                    and not keep_list.archived
                )
                or keep_list.id in existing_list_set
            ]
            hidden_lists = [
                keep_list
                for keep_list in all_lists
                if keep_list.deleted or keep_list.trashed or keep_list.archived
            ]

            _LOGGER.info(
                "Showing %d lists that are not hidden, trashed, or archived. "
                "%d lists are hidden/trashed/archived and not shown. "
                "These must be untrashed/unhidden/unarchived to show.",
                len(visible_lists),
                len(hidden_lists),
            )

            # Sort the lists by name
            visible_lists.sort(key=lambda x: x.title)

            options_schema = vol.Schema(
                {
                    vol.Required(
                        "lists_to_sync", default=existing_lists
                    ): cv.multi_select(
                        {keep_list.id: keep_list.title for keep_list in visible_lists}
                    ),
                    vol.Optional(
                        "list_item_case", default=list_item_case
                    ): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                selector.SelectOptionDict(value=key, label=value)
                                for key, value in CHOICES_LIST_CASE.items()
                            ],
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional("list_prefix", default=list_prefix): str,
                    vol.Optional("list_auto_sort", default=auto_sort): bool,
                    vol.Optional(
                        "new_item_placement", default=new_item_placement
                    ): NEW_ITEM_PLACEMENT_SELECTOR,
                    vol.Optional(
                        "sync_interval", default=sync_interval
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=MIN_SYNC_INTERVAL_MINUTES,
                            max=MAX_SYNC_INTERVAL_MINUTES,
                            mode=selector.NumberSelectorMode.BOX,
                            unit_of_measurement="minutes",
                        )
                    ),
                    vol.Optional(
                        "empty_item_placeholder", default=empty_item_placeholder
                    ): str,
                }
            )

            return self.async_show_form(
                step_id="options",
                data_schema=options_schema,
                errors=errors,
            )

        except Exception:
            _LOGGER.exception("Error fetching lists: %s")
            errors["base"] = "list_fetch_error"
            return self.async_show_form(
                step_id="options",
                data_schema=vol.Schema(
                    {}
                ),  # Empty schema as we couldn't fetch the lists
                errors=errors,
            )


class CannotConnectError(HomeAssistantError):
    """Error to indicate we cannot connect."""


class InvalidAuthError(HomeAssistantError):
    """Error to indicate there is invalid auth."""


class BlankUsernameError(HomeAssistantError):
    """Exception raised when the username is blank."""


class InvalidEmailError(HomeAssistantError):
    """Exception raised when the username is not a valid email."""


class InvalidTokenFormatError(HomeAssistantError):
    """Exception raised when the token format is invalid."""


class MissingTokenError(HomeAssistantError):
    """Exception raised when the token is missing."""
