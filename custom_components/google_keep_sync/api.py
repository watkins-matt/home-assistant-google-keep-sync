"""API for synchronization with Google Keep."""

import functools
import logging
import time
from collections.abc import Callable
from enum import StrEnum

import gkeepapi
import gpsoauth
from gkeepapi.exception import ResyncRequiredException
from homeassistant.core import HomeAssistant
from homeassistant.helpers import storage

from .exponential_backoff import exponential_backoff

STORAGE_KEY = "google_keep_sync"
STORAGE_VERSION = 1
ANDROID_ID = "0123456789abcdef"  # Default Android ID, used for OAuth token exchange

_LOGGER = logging.getLogger(__name__)


class GoogleKeepAuthError(Exception):
    """Google rejected the token, so the user has to provide a new one."""


class GoogleKeepConnectionError(Exception):
    """Google Keep gave no verdict on the token (network or server trouble).

    Only a LoginException from gkeepapi means the token was rejected. Any other
    failure is reported with this error, so it is retried and never treated as
    a reason to ask for a new token.
    """


class GoogleKeepListNotFoundError(Exception):
    """The list to change is no longer in Google Keep."""


def _saved_state_store(hass: HomeAssistant, username: str) -> storage.Store:
    """Return the store that holds one account's saved token and Keep state."""
    return storage.Store(hass, STORAGE_VERSION, f"{STORAGE_KEY}.{username}.json")


async def async_remove_saved_state(hass: HomeAssistant, username: str) -> None:
    """Delete one account's saved token and Keep state from local storage.

    Only the local file is removed; nothing in Google Keep is touched. A file
    that is already gone is not an error.
    """
    await _saved_state_store(hass, username).async_remove()


class ListCase(StrEnum):
    """Enumeration for different list case options."""

    NO_CHANGE = "no_change"
    UPPER = "upper"
    LOWER = "lower"
    SENTENCE = "sentence"
    TITLE = "title"


class GoogleKeepAPI:
    """Class to authenticate and interact with Google Keep."""

    @staticmethod
    def validate_token(token: str) -> bool:
        """Validate that the token has an OAuth or master token prefix."""
        return bool(token) and token.startswith(("oauth2_4/", "aas_et/"))

    def __init__(
        self,
        hass: HomeAssistant,
        username: str,
        token: str | None = None,
        *,
        persist_state: bool = True,
    ):
        """Initialize the API.

        With persist_state=False the token and Keep state stay in memory until
        async_enable_state_persistence() is called, so a config flow that is
        abandoned leaves nothing in storage.
        """
        if token and not self.validate_token(token):
            raise ValueError(
                "Invalid token format. Must start with 'oauth2_4/' (OAuth) or "
                "'aas_et/' (master)."
            )
        self._keep = gkeepapi.Keep()

        self._hass = hass
        self._username = username
        self._username_redacted = self.redact_username(username)
        self._store = _saved_state_store(hass, username)
        self._persist_state = persist_state
        self._authenticated = False
        self._token = token if token else None
        self._last_synced: list[gkeepapi.node.List] = []
        _LOGGER.debug("GoogleKeepAPI initialized for user: %s", self._username_redacted)

    def redact_username(self, username: str) -> str:
        """Return a redacted version of the username for logging."""
        if not username:
            return "Unknown"

        if "@" in username:
            local, domain = username.split("@", 1)
            # Redact the local part: keep only the first character
            redacted_local = local[0] + "*" * (len(local) - 1) if local else ""
            # Extract the TLD from the domain if possible
            if "." in domain:
                tld = domain.split(".")[-1]
                return f"{redacted_local}@.{tld}"
            return f"{redacted_local}@"

        return username[0] + "*" * (len(username) - 1)

    @staticmethod
    def is_oauth_token(token: str) -> bool:
        """Return True if the token is an OAuth token that must be exchanged."""
        return bool(token) and token.startswith("oauth2_4/")

    async def async_login_with_token(self) -> bool:
        """Log in to Google Keep using the current token (OAuth or master)."""
        _LOGGER.debug(
            "Attempting login with token for user: %s", self._username_redacted
        )
        # Track the final token used for login entirely by token_to_use
        if not self._username or not self._token:
            _LOGGER.debug("No username or token provided for token login")
            return False

        try:
            # Prepare token for authentication, exchange if OAuth
            orig_token = self._token
            token_to_use = orig_token
            is_oauth = self.is_oauth_token(orig_token)
            if is_oauth:

                def exchange_token():
                    master_response = gpsoauth.exchange_token(
                        self._username, orig_token, ANDROID_ID
                    )
                    if "Token" not in master_response:
                        _LOGGER.error(
                            "Failed to exchange OAuth token: %s",
                            master_response.get("Error", "Unknown error"),
                        )
                        return None
                    return master_response["Token"]

                master_token = await self._hass.async_add_executor_job(exchange_token)
                if not master_token:
                    return False
                token_to_use = master_token
                self._token = master_token
            # token_to_use updated

            await self._hass.async_add_executor_job(
                self._keep.authenticate, self._username, token_to_use, None
            )
            # Set token to what was used (exchanged or original)
            self._token = token_to_use
            # For master token flows, override with token returned by Keep
            if not is_oauth:
                self._token = self._keep.getMasterToken()
            await self._async_save_state_and_token()
            _LOGGER.debug(
                "Successfully logged in with token for user: %s",
                self._username_redacted,
            )
        except gkeepapi.exception.LoginException as e:
            _LOGGER.error(
                "Failed to resume Google Keep with token for user %s: %s",
                self._username_redacted,
                e,
            )
            return False
        except Exception as e:
            _LOGGER.warning(
                "Could not reach Google Keep to check the token for user %s: %s",
                self._username_redacted,
                e,
            )
            raise GoogleKeepConnectionError(str(e)) from e

        self._authenticated = True
        # Token already set to token_to_use above
        return True

    async def authenticate(self) -> bool:
        """Log in to Google Keep.

        Returns False if Google rejected the token. Raises
        GoogleKeepConnectionError if Google could not be reached to check it.
        """
        _LOGGER.debug(
            "Starting authentication process for user: %s", self._username_redacted
        )
        try:
            resumed = await self.async_login_with_saved_state()
        except Exception as e:
            # A rejected saved token returns False above; anything that escapes
            # is network or server trouble.
            _LOGGER.warning(
                "Could not reach Google Keep to resume for user %s: %s",
                self._username_redacted,
                e,
            )
            raise GoogleKeepConnectionError(str(e)) from e
        if not resumed:
            if not await self.async_login_with_token():
                _LOGGER.error(
                    "All authentication methods failed for user: %s",
                    self._username_redacted,
                )
                return False

        _LOGGER.debug("Authentication successful for user: %s", self._username_redacted)
        return True

    async def async_login_with_saved_state(self) -> bool:
        """Log in to Google Keep using the saved state and token."""
        _LOGGER.debug(
            "Attempting login with saved state for user: %s", self._username_redacted
        )
        # Load the saved token and state
        (
            saved_token,
            saved_state,
            saved_username,
        ) = await self._async_load_state_and_token()

        # The token in the config entry is authoritative. A saved state for a
        # different token (an older one replaced by reauth, or a file left from
        # an earlier install) must not be used in its place.
        if saved_token and self._token and saved_token != self._token:
            _LOGGER.debug(
                "Saved state is for a different token; not using it for user: %s",
                self._username_redacted,
            )
            return False

        if saved_token and saved_state and saved_username:
            try:
                await self._hass.async_add_executor_job(
                    self._keep.authenticate, self._username, saved_token, saved_state
                )
                self._token = saved_token  # Use the saved token
                _LOGGER.debug(
                    "Successfully logged in with saved state for user %s",
                    self._username_redacted,
                )
            except gkeepapi.exception.LoginException as e:
                _LOGGER.error(
                    "Failed to resume Google Keep with token and state for user %s: %s",
                    self._username_redacted,
                    e,
                )
                return False
            except gkeepapi.exception.ResyncRequiredException:
                _LOGGER.warning(
                    "Full resync required for user %s", self._username_redacted
                )
                try:
                    await self._hass.async_add_executor_job(self._keep.sync, True)
                    await self._async_save_state_and_token()

                    await self._hass.async_add_executor_job(
                        self._keep.authenticate,
                        self._username,
                        saved_token,
                        None,
                        True,
                    )
                    self._authenticated = True
                    return True
                except gkeepapi.exception.LoginException as e:
                    _LOGGER.error(
                        "Failed to login to Google Keep with token for user %s: %s",
                        self._username_redacted,
                        e,
                    )
                    return False
        else:
            _LOGGER.debug("No saved state found for user: %s", self._username_redacted)
            return False

        self._authenticated = True
        return True

    @property
    def username(self) -> str:
        """Return the username."""
        return self._username

    @property
    def token(self) -> str | None:
        """Return the stored token."""
        return self._token

    @staticmethod
    def authenticated_required(func):
        """Ensure the user is authenticated before calling the function."""

        @functools.wraps(func)
        async def wrapper(api_instance, *args, **kwargs):
            if not api_instance._authenticated:
                _LOGGER.error(
                    "Attempted to call %s without authentication for user: %s",
                    func.__name__,
                    api_instance._username_redacted,
                )
                raise Exception(
                    "Not authenticated with Google Keep. Please authenticate first."
                )
            return await func(api_instance, *args, **kwargs)

        return wrapper

    @authenticated_required
    async def async_create_todo_item(
        self, list_id: str, text: str, at_top: bool = False
    ) -> None:
        """Create a new item at the bottom, or the top, of a list in Google Keep."""
        placement = (
            gkeepapi.node.NewListItemPlacementValue.Top
            if at_top
            else gkeepapi.node.NewListItemPlacementValue.Bottom
        )
        _LOGGER.debug("Creating new todo item in list %s: %s", list_id, text)
        keep_list = self._keep.get(list_id)
        if keep_list and isinstance(keep_list, gkeepapi.node.List):
            await self._hass.async_add_executor_job(
                keep_list.add,
                text,
                False,
                placement,
            )
            _LOGGER.debug("Successfully created new todo item in list %s", list_id)
            _LOGGER.debug(
                "Last item: %s, Sort Value: %s",
                keep_list.children[-1].text,
                keep_list.items[-1].sort,
            )
            _LOGGER.debug(
                "First item: %s, Sort Value: %s",
                keep_list.children[0],
                keep_list.items[0].sort,
            )
        else:
            _LOGGER.error(
                "List with ID %s not found in Google Keep for user: %s",
                list_id,
                self._username_redacted,
            )
            raise Exception(f"List with ID {list_id} not found in Google Keep.")

    async def async_enable_state_persistence(self) -> None:
        """Start saving the token and Keep state, and save them now."""
        self._persist_state = True
        await self._async_save_state_and_token()

    async def _async_save_state_and_token(self) -> None:
        """Save the current state, token, and username of Google Keep."""
        if not self._persist_state:
            _LOGGER.debug("Not saving state yet for user: %s", self._username_redacted)
            return
        _LOGGER.debug("Saving state and token for user: %s", self._username_redacted)
        state = await self._hass.async_add_executor_job(self._keep.dump)

        if not self._token:
            self._token = self._keep.getMasterToken()

        await self._store.async_save(
            {"token": self._token, "state": state, "username": self._username}
        )
        _LOGGER.debug("State and token saved for user: %s", self._username_redacted)

    async def _async_clear_token(self) -> None:
        """Clear the saved token."""
        _LOGGER.debug("Clearing token for user: %s", self._username_redacted)
        await self._store.async_save({"token": None, "username": None})
        _LOGGER.debug("Token cleared for user: %s", self._username_redacted)

    async def _async_load_state_and_token(
        self,
    ) -> tuple[str | None, str | None, str | None]:
        """Load the saved state and token of Google Keep."""
        _LOGGER.debug("Loading state and token for user: %s", self._username_redacted)
        data = await self._store.async_load()
        if not data:
            _LOGGER.debug(
                "No saved state or token found for user: %s", self._username_redacted
            )
            return None, None, None

        state = data.get("state")
        token = data.get("token")
        saved_username = data.get("username")
        _LOGGER.debug("Loaded state and token for user: %s", self._username_redacted)
        return token, state, saved_username

    @authenticated_required
    async def async_delete_todo_item(self, list_id: str, item_id: str) -> None:
        """Delete a specific item from a Google Keep list."""
        _LOGGER.debug("Deleting todo item %s from list %s", item_id, list_id)
        keep_list = self._keep.get(list_id)
        if keep_list and isinstance(keep_list, gkeepapi.node.List):
            item_to_delete = next(
                (item for item in keep_list.items if item.id == item_id), None
            )
            if item_to_delete:
                # Delete the item using the delete method on the ListItem object
                await self._hass.async_add_executor_job(item_to_delete.delete)
                _LOGGER.debug(
                    "Item %s deleted from list %s in Google Keep", item_id, list_id
                )
            else:
                _LOGGER.warning("Item %s not found in list %s", item_id, list_id)
        else:
            _LOGGER.error("List %s not found in Google Keep", list_id)

    @authenticated_required
    async def async_update_todo_item(
        self,
        list_id: str,
        item_id: str,
        new_text: str | None = None,
        checked: bool = False,
    ) -> None:
        """Update an existing item within a list in Google Keep."""
        _LOGGER.debug("Updating todo item %s in list %s", item_id, list_id)
        keep_list = self._keep.get(list_id)
        if keep_list and isinstance(keep_list, gkeepapi.node.List):
            for item in keep_list.items:
                if item.id == item_id:
                    if new_text is not None:
                        item.text = new_text
                    if checked is not None:
                        item.checked = checked
                    _LOGGER.debug(
                        "Successfully updated item %s in list %s", item_id, list_id
                    )
                    break
            else:
                _LOGGER.warning("Item %s not found in list %s", item_id, list_id)
        else:
            _LOGGER.error("List %s not found in Google Keep", list_id)

    @authenticated_required
    async def async_move_todo_item(
        self,
        list_id: str,
        item_id: str,
        previous_uid: str | None = None,
    ) -> None:
        """Move a todo item to a new position in a Google Keep list."""
        _LOGGER.debug(
            "Moving todo item %s to position after %s in list %s",
            item_id,
            previous_uid,
            list_id,
        )
        # Pull the latest server state first, so the reorder works on the
        # current items and doesn't re-upload stale copies of items that were
        # changed or deleted remotely since the last sync.
        await self._sync_with_google_keep()

        keep_list = self._keep.get(list_id)
        if keep_list and isinstance(keep_list, gkeepapi.node.List):
            # Find the item to move
            item_to_move = next(
                (item for item in keep_list.items if item.id == item_id), None
            )
            if not item_to_move:
                _LOGGER.warning("Item %s not found in list %s", item_id, list_id)
                return

            # Get all items in order
            all_items = list(keep_list.items)

            # Find the index of the item to move
            move_index = next(
                (i for i, item in enumerate(all_items) if item.id == item_id), None
            )
            if move_index is None:
                _LOGGER.warning("Item %s not found in list %s", item_id, list_id)
                return

            # Remove the item from its current position
            item_to_move = all_items.pop(move_index)

            # Find the target position (after previous_uid)
            if previous_uid is None:
                # Move to the beginning
                target_index = 0
            else:
                # Find the index of the previous item
                target_index = next(
                    (i for i, item in enumerate(all_items) if item.id == previous_uid),
                    -1,
                )
                if target_index == -1:
                    _LOGGER.warning(
                        "Previous item %s not found in list %s", previous_uid, list_id
                    )
                    return
                # Insert after the previous item
                target_index += 1

            # Insert the item at the target position
            all_items.insert(target_index, item_to_move)

            # Reorder items in Google Keep by updating their sort values.
            # The changes are synced when we call sync() below.
            await self._hass.async_add_executor_job(self.assign_sort_values, all_items)

            # Sync the changes to Google Keep
            try:
                await self._hass.async_add_executor_job(self._keep.sync)
                _LOGGER.debug(
                    "Successfully moved item %s to position after %s in list %s",
                    item_id,
                    previous_uid,
                    list_id,
                )
            except ResyncRequiredException:
                _LOGGER.warning(
                    "Resync required after moving item, performing full resync"
                )
                await self._hass.async_add_executor_job(self._keep.sync, True)
        else:
            _LOGGER.error("List %s not found in Google Keep", list_id)

    def _change_list(
        self, list_id: str, change: Callable[[gkeepapi.node.List], None]
    ) -> None:
        """Run a change on a list. Blocking; raises if the list is gone."""
        keep_list = self._keep.get(list_id)
        if not isinstance(keep_list, gkeepapi.node.List):
            raise GoogleKeepListNotFoundError(
                f"List with ID {list_id} not found in Google Keep."
            )
        change(keep_list)

    @authenticated_required
    async def async_change_list(
        self, list_id: str, change: Callable[[gkeepapi.node.List], None]
    ) -> None:
        """Apply a change to a list's items and upload it to Google Keep.

        change is called with the list, in the executor, and modifies its
        items. Errors it raises, and errors from Google Keep, are passed on:
        when this returns, the change has been uploaded.
        """
        # Pull the latest server state first, so the change is checked and
        # made against the current items.
        await self._sync_with_google_keep()
        await self._hass.async_add_executor_job(self._change_list, list_id, change)

        try:
            await self._hass.async_add_executor_job(self._keep.sync)
        except ResyncRequiredException:
            # A full resync discards local changes, this one included, so
            # make it again on the fresh state and upload that.
            _LOGGER.warning(
                "Resync required while changing list %s, performing a full "
                "resync and applying the change again",
                list_id,
            )
            await self._hass.async_add_executor_job(self._keep.sync, True)
            await self._hass.async_add_executor_job(self._change_list, list_id, change)
            await self._hass.async_add_executor_job(self._keep.sync)
        _LOGGER.debug("Uploaded a change to list %s", list_id)

    @authenticated_required
    async def fetch_all_lists(self) -> list[gkeepapi.node.List]:
        """Fetch all lists from Google Keep."""
        _LOGGER.debug("Fetching all lists from Google Keep")

        # Ensure the API is synced
        try:
            await self._hass.async_add_executor_job(self._keep.sync)
        except ResyncRequiredException as e:
            _LOGGER.exception("Resync required, performing full resync: %s", e)
            await self._hass.async_add_executor_job(self._keep.sync, True)

        # Retrieve all lists
        lists = [
            note for note in self._keep.all() if isinstance(note, gkeepapi.node.List)
        ]
        _LOGGER.debug("Fetched %d lists from Google Keep", len(lists))
        return lists

    @exponential_backoff(
        max_retries=5,
        base_delay=1.0,
        backoff_factor=3.0,
        exceptions=(Exception,),
        # Google's answer on a revoked token won't change on retry, and
        # gkeepapi has already retried once by refreshing the access token
        no_retry=(gkeepapi.exception.LoginException,),
    )
    async def _sync_with_google_keep(self):
        """Sync with Google Keep using exponential backoff for retry."""
        try:
            await self._hass.async_add_executor_job(self._keep.sync)
            _LOGGER.debug("Successfully synced with Google Keep")
        except ResyncRequiredException as e:
            _LOGGER.exception("Resync required, performing full resync: %s", e)
            await self._hass.async_add_executor_job(self._keep.sync, True)

    async def _async_apply_list_options(
        self,
        keep_list: gkeepapi.node.List,
        sort_lists: bool,
        change_case: ListCase,
    ) -> bool:
        """Apply the case and auto-sort options to one list.

        Returns True if the list was changed and needs to be synced back.
        """
        list_changed = False

        # Change the case of the list items if necessary
        if change_case != ListCase.NO_CHANGE:
            if await self._hass.async_add_executor_job(
                self.change_list_case, keep_list.items, change_case
            ):
                list_changed = True
                _LOGGER.debug("Case changed for list: %s", keep_list.title)

        # Sort the lists if the option is enabled
        if sort_lists:
            unchecked: list[gkeepapi.node.ListItem] = keep_list.unchecked

            # Don't sort the list if it's already sorted
            if not self.is_list_sorted(unchecked):
                # Sort the items, case-insensitive by default
                await self._hass.async_add_executor_job(
                    keep_list.sort_items, lambda item: item.text.lower()
                )
                list_changed = True
                _LOGGER.debug("List sorted: %s", keep_list.title)

        return list_changed

    @authenticated_required
    async def async_sync_data(
        self,
        lists_to_sync: list[str],
        sort_lists=False,
        change_case: ListCase = ListCase.NO_CHANGE,
    ) -> tuple[list[gkeepapi.node.List], list[str]]:
        """Synchronize data only from configured lists with Google Keep."""
        _LOGGER.debug("Starting sync for %d lists", len(lists_to_sync))
        lists_changed: bool = False
        deleted_list_ids: list[str] = []
        synced_lists: list[gkeepapi.node.List] = []

        try:
            await self._sync_with_google_keep()

            # Only get the lists that are configured to sync
            for list_id in lists_to_sync:
                keep_list: gkeepapi.node.List | None = (
                    await self._hass.async_add_executor_job(self._keep.get, list_id)
                )
                if keep_list is None:
                    _LOGGER.warning(
                        f"List with ID {list_id} not found. It may have been deleted."
                    )
                    deleted_list_ids.append(list_id)
                    continue

                _LOGGER.debug("Processing list: %s", keep_list.title)
                if await self._async_apply_list_options(
                    keep_list, sort_lists, change_case
                ):
                    lists_changed = True

                synced_lists.append(keep_list)

            # If we made changes, we need to force an immediate resync
            # to ensure that the user's changes are not overwritten on
            # the next global sync interval
            if lists_changed:
                await self._hass.async_add_executor_job(self._keep.sync)
                _LOGGER.debug("Lists were modified, forced immediate resync completed")

            _LOGGER.debug("Sync completed, returning %d lists", len(synced_lists))

            # Persist the freshly synced state. Otherwise a restart restores
            # the snapshot from the last login, which can bring back items
            # that were deleted remotely since then.
            try:
                await self._async_save_state_and_token()
            except Exception as e:
                _LOGGER.warning("Failed to save Google Keep state: %s", e)

            self._last_synced = synced_lists
            return synced_lists, deleted_list_ids

        except gkeepapi.exception.LoginException as e:
            # The token was revoked or expired while running. Report it so the
            # user is asked for a new one, instead of serving stale lists.
            _LOGGER.error(
                "Google rejected the token for user %s: %s",
                self._username_redacted,
                e,
            )
            raise GoogleKeepAuthError(str(e)) from e
        except Exception as e:
            _LOGGER.error("Failed to sync with Google Keep: %s", e)
            return (self._last_synced, [])

    @staticmethod
    def assign_sort_values(items: list[gkeepapi.node.ListItem]) -> None:
        """Assign sort values so that the items keep the given order in Keep.

        Google Keep uses sort values (timestamps) to determine order and sorts
        in DESCENDING order, so the first item gets the highest value. Items
        whose sort value is already correct are left untouched so they aren't
        marked dirty and re-uploaded.
        """
        # Use the maximum existing sort value as a base to stay above the rest.
        existing_sorts = [
            item.sort for item in items if hasattr(item, "sort") and item.sort
        ]
        if existing_sorts:
            base_sort = max(existing_sorts)
        else:
            # If no sort values exist, use current time in microseconds
            base_sort = int(time.time() * 1000000)

        # Decrement by 1000 microseconds (1 millisecond) per position.
        for i, item in enumerate(items):
            new_sort = base_sort - (i * 1000)
            if item.sort != new_sort:
                item.sort = new_sort

    @staticmethod
    def is_list_sorted(items: list[gkeepapi.node.ListItem]) -> bool:
        """Check if a list is sorted, case-insensitive by default."""
        return all(
            items[i].text.lower() <= items[i + 1].text.lower()
            for i in range(len(items) - 1)
        )

    @staticmethod
    def change_list_case(
        items: list[gkeepapi.node.ListItem], case_type: ListCase
    ) -> bool:
        """Change the case of all items in a list based on the specified case type."""
        list_changed = False

        for item in items:
            original_text = item.text
            new_text = GoogleKeepAPI.change_case(item.text, case_type)

            if original_text != new_text:
                item.text = new_text
                list_changed = True

        return list_changed

    @staticmethod
    def change_case(text: str, case_type: ListCase) -> str:
        """Change the case of the given text based on the specified case type."""
        if case_type == ListCase.UPPER:
            return text.upper()
        if case_type == ListCase.LOWER:
            return text.lower()
        if case_type == ListCase.SENTENCE:
            return text.capitalize()
        if case_type == ListCase.TITLE:
            return text.title()
        return text
