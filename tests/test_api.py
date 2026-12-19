"""Tests for GoogleKeepAPI."""

import secrets
from unittest.mock import AsyncMock, MagicMock, patch

import gkeepapi
import pytest

from custom_components.google_keep_sync.api import (
    GoogleKeepAPI,
    GoogleKeepAuthError,
    GoogleKeepConnectionError,
    GoogleKeepListNotFoundError,
    ListCase,
    async_remove_saved_state,
)

# Constants for testing
TEST_USERNAME = "testuser@example.com"
# Use a valid master token format: starts with 'aas_et/'
test_master_token = "aas_et/" + "x" * 216
# Use a valid OAuth token format: starts with 'oauth2_4/'
test_oauth_token = "oauth2_4/valid_oauth_token"
TEST_TOKEN = test_master_token
TEST_OAUTH_TOKEN = test_oauth_token
TEST_STATE = "test_state"
TEST_LIST_ID = "test_list_id"
TEST_ITEM_ID = "test_item_id"
TEST_ITEM_TEXT = "Test Item"


async def _run_sync(f, *args, **kwargs):
    """Run a sync function and return result as awaitable."""
    result = f(*args, **kwargs)
    # If the result is a coroutine (from AsyncMock), await it
    if hasattr(result, "__await__"):
        return await result
    return result


@pytest.fixture
def mock_hass():
    """Fixture for mocking Home Assistant."""
    mock_hass = MagicMock()
    mock_hass.async_add_executor_job.side_effect = _run_sync
    return mock_hass


@pytest.fixture
def google_keep_api(mock_hass):
    """Fixture for creating a GoogleKeepAPI instance with a mocked Keep."""
    with patch("gkeepapi.Keep", autospec=True) as mock_keep:
        api = GoogleKeepAPI(mock_hass, TEST_USERNAME, test_master_token)
        api._keep = mock_keep.return_value
        api._keep.login = AsyncMock()
        api._keep.authenticate = AsyncMock()
        api._keep.sync = AsyncMock()
        api._keep.dump = AsyncMock(return_value=TEST_STATE)
        api._keep.getMasterToken = MagicMock(return_value=TEST_TOKEN)

        mock_list = MagicMock(spec=gkeepapi.node.List)
        mock_list.id = TEST_LIST_ID
        mock_item = MagicMock()
        mock_item.id = TEST_ITEM_ID
        mock_list.items = [mock_item]
        mock_keep.get.return_value = mock_list
        return api


@pytest.fixture
def mock_store():
    """Fixture for mocking storage."""
    store = MagicMock()
    store.async_load = AsyncMock()
    store.async_save = AsyncMock()
    return store


async def test_init(google_keep_api):
    """Test constructor of GoogleKeepAPI."""
    assert google_keep_api._username == TEST_USERNAME
    assert google_keep_api._token == test_master_token
    assert google_keep_api._authenticated is False


async def test_authenticate_new_login(google_keep_api, mock_hass, mock_store):
    """Test authentication with new login."""
    # Setting up mocks
    google_keep_api._store = mock_store
    mock_store.async_load.return_value = None
    google_keep_api._keep.getMasterToken.return_value = TEST_TOKEN

    # Patch _async_save_state_and_token
    with patch.object(google_keep_api, "_async_save_state_and_token", AsyncMock()):
        result = await google_keep_api.authenticate()

        # Assertions
        assert result is True
        assert google_keep_api._authenticated is True
        assert google_keep_api._token == TEST_TOKEN
        google_keep_api._keep.authenticate.assert_called_once_with(
            TEST_USERNAME, test_master_token, None
        )
        google_keep_api._keep.getMasterToken.assert_called_once()
        google_keep_api._async_save_state_and_token.assert_called_once()


async def test_persist_state_false_defers_save(google_keep_api, mock_store):
    """With persist_state=False, sign-in saves nothing until persistence is on."""
    google_keep_api._persist_state = False
    google_keep_api._store = mock_store
    mock_store.async_load.return_value = None

    assert await google_keep_api.authenticate() is True
    mock_store.async_save.assert_not_called()

    await google_keep_api.async_enable_state_persistence()
    mock_store.async_save.assert_called_once_with(
        {"token": TEST_TOKEN, "state": TEST_STATE, "username": TEST_USERNAME}
    )


async def test_authenticate_skips_saved_state_for_other_token(
    google_keep_api, mock_store
):
    """A saved state for a different token is ignored; the entry token is used."""
    google_keep_api._store = mock_store
    mock_store.async_load.return_value = {
        "token": "aas_et/" + secrets.token_urlsafe(32),
        "state": TEST_STATE,
        "username": TEST_USERNAME,
    }

    assert await google_keep_api.authenticate() is True

    google_keep_api._keep.authenticate.assert_called_once_with(
        TEST_USERNAME, test_master_token, None
    )
    assert google_keep_api.token == TEST_TOKEN


async def test_persist_state_defaults_to_true(mock_hass):
    """A GoogleKeepAPI built without the flag saves state as before."""
    api = GoogleKeepAPI(mock_hass, TEST_USERNAME, test_master_token)
    assert api._persist_state is True
    assert (
        GoogleKeepAPI(
            mock_hass, TEST_USERNAME, test_master_token, persist_state=False
        )._persist_state
        is False
    )


async def test_async_remove_saved_state_removes_only_that_account(hass, hass_storage):
    """async_remove_saved_state deletes one account's file and no other."""
    for username in ("first@example.com", "second@example.com"):
        name = f"google_keep_sync.{username}.json"
        hass_storage[name] = {"version": 1, "key": name, "data": {}}

    await async_remove_saved_state(hass, "first@example.com")
    await async_remove_saved_state(hass, "missing@example.com")

    assert "google_keep_sync.first@example.com.json" not in hass_storage
    assert "google_keep_sync.second@example.com.json" in hass_storage


async def test_authenticate_resume(google_keep_api, mock_hass, mock_store):
    """Test resuming authentication with saved credentials."""
    # Setup mock store with saved credentials
    mock_store.async_load.return_value = {
        "token": TEST_TOKEN,
        "state": TEST_STATE,
        "username": TEST_USERNAME,
    }
    google_keep_api._store = mock_store

    # Patching token save method and authenticating
    with patch.object(google_keep_api, "_async_save_state_and_token", AsyncMock()):
        result = await google_keep_api.authenticate()

        # Assertions
        assert result is True
        assert google_keep_api._authenticated is True
        assert google_keep_api._token == TEST_TOKEN


async def test_authenticate_failed_login(google_keep_api, mock_hass, mock_store):
    """Test authentication handling when login fails."""
    # Setup mock store with no saved credentials
    google_keep_api._store = mock_store
    mock_store.async_load.return_value = None
    # Simulate login failure on authenticate
    google_keep_api._keep.authenticate.side_effect = gkeepapi.exception.LoginException

    # Attempting authentication
    result = await google_keep_api.authenticate()

    # Assertions
    assert result is False
    assert google_keep_api._authenticated is False
    # Verify authenticate was invoked
    google_keep_api._keep.authenticate.assert_called_once()


async def test_authenticate_failed_resume(google_keep_api, mock_hass, mock_store):
    """Test authentication handling when resuming session fails."""
    mock_store.async_load.return_value = {
        "token": TEST_TOKEN,
        "state": TEST_STATE,
        "username": TEST_USERNAME,
    }
    google_keep_api._store = mock_store
    google_keep_api._keep.authenticate = AsyncMock(
        side_effect=gkeepapi.exception.LoginException
    )
    google_keep_api._keep.login = AsyncMock(
        side_effect=gkeepapi.exception.LoginException
    )

    result = await google_keep_api.authenticate()

    assert result is False
    assert google_keep_api._authenticated is False


async def test_async_create_todo_item(google_keep_api, mock_hass):
    """Test creating a new todo item."""
    google_keep_api._authenticated = True
    list_id = "grocery_list_id"
    item_text = "Milk"

    # Setup mocked Google Keep list and item
    mock_gkeep_list = MagicMock(spec=gkeepapi.node.List)
    mock_new_item = MagicMock(id="milk_item_id", text=item_text, checked=False)
    mock_gkeep_list.items = [mock_new_item]
    google_keep_api._keep.get.return_value = mock_gkeep_list

    # Mock the 'add' method as an async function
    async def async_add_item(text, checked, _):
        mock_gkeep_list.items.append(
            MagicMock(id="milk_item_id", text=text, checked=checked)
        )

    mock_gkeep_list.add = AsyncMock(side_effect=async_add_item)

    # Adding a new item
    await google_keep_api.async_create_todo_item(list_id, item_text)

    # Assertions
    google_keep_api._keep.get.assert_called_with(list_id)
    mock_gkeep_list.add.assert_called_with(
        item_text, False, gkeepapi.node.NewListItemPlacementValue.Bottom
    )


async def test_async_delete_todo_item(google_keep_api, mock_hass):
    """Test deleting a specific todo item."""
    google_keep_api._authenticated = True
    list_id = "grocery_list_id"
    item_id = "milk_item_id"

    # Setup mocked Google Keep list and item
    mock_gkeep_list = MagicMock(spec=gkeepapi.node.List)
    mock_target_item = MagicMock(id=item_id)
    mock_gkeep_list.items = [mock_target_item]
    google_keep_api._keep.get.return_value = mock_gkeep_list

    mock_target_item.delete = AsyncMock()

    # Deleting the item
    await google_keep_api.async_delete_todo_item(list_id, item_id)

    # Assertions
    mock_target_item.delete.assert_called_once()


async def test_async_update_todo_item(google_keep_api, mock_hass):
    """Test updating an existing todo item."""
    google_keep_api._authenticated = True
    list_id = "grocery_list_id"
    item_id = "milk_item_id"
    new_text = "Milk"

    # Setup mocked Google Keep list and item
    mock_gkeep_list = MagicMock(spec=gkeepapi.node.List)
    mock_target_item = MagicMock(id=item_id)
    mock_gkeep_list.items = [mock_target_item]
    google_keep_api._keep.get.return_value = mock_gkeep_list

    # Updating the item
    await google_keep_api.async_update_todo_item(
        list_id, item_id, new_text=new_text, checked=True
    )

    # Assertions
    assert mock_target_item.text == new_text
    assert mock_target_item.checked is True


async def test_fetch_all_lists(google_keep_api, mock_hass):
    """Test fetching all lists from Google Keep."""
    google_keep_api._authenticated = True
    mock_list = MagicMock(spec=gkeepapi.node.List)
    mock_list.id = "grocery_list_id"
    mock_list.title = "Grocery List"
    google_keep_api._keep.all.return_value = [mock_list]

    # Fetching lists
    lists = await google_keep_api.fetch_all_lists()

    # Assertions
    assert lists == [mock_list]
    google_keep_api._keep.all.assert_called_once()


async def test_async_sync_data(google_keep_api, mock_hass):
    """Test synchronizing data with Google Keep."""
    google_keep_api._authenticated = True
    mock_list = MagicMock(spec=gkeepapi.node.List)
    mock_list.id = "grocery_list_id"
    mock_list.title = "Grocery List"
    mock_item = MagicMock(id="milk_item_id", text="Milk", checked=False)
    mock_list.items = [mock_item]

    # Side effect to return the mock list
    def get_side_effect(list_id):
        if list_id == "grocery_list_id":
            return mock_list

    google_keep_api._keep.get = AsyncMock(side_effect=get_side_effect)

    # Syncing data
    lists, _ = await google_keep_api.async_sync_data(["grocery_list_id"])
    lists: list[gkeepapi.node.List]

    # Expected data structure
    expected_lists = [
        {
            "id": "grocery_list_id",
            "title": "Grocery List",
            "items": [{"id": "milk_item_id", "text": "Milk", "checked": False}],
        }
    ]
    # Assertions
    # assert lists == [expected_lists]
    assert lists[0].id == expected_lists[0]["id"]
    assert lists[0].title == expected_lists[0]["title"]
    assert lists[0].items[0].id == expected_lists[0]["items"][0]["id"]
    assert lists[0].items[0].text == expected_lists[0]["items"][0]["text"]
    assert lists[0].items[0].checked == expected_lists[0]["items"][0]["checked"]

    google_keep_api._keep.sync.assert_called_once()
    google_keep_api._keep.get.assert_called_once()


async def test_async_sync_data_saves_state(google_keep_api, mock_hass, mock_store):
    """Test that a successful sync persists the current state."""
    google_keep_api._authenticated = True
    google_keep_api._store = mock_store
    mock_list = MagicMock(spec=gkeepapi.node.List)
    mock_list.id = TEST_LIST_ID
    mock_list.title = "List"
    google_keep_api._keep.get = MagicMock(return_value=mock_list)

    await google_keep_api.async_sync_data([TEST_LIST_ID])

    mock_store.async_save.assert_called_once_with(
        {"token": TEST_TOKEN, "state": TEST_STATE, "username": TEST_USERNAME}
    )


async def test_async_sync_data_reports_rejected_token(google_keep_api, mock_store):
    """A token rejected during sync raises GoogleKeepAuthError, not stale data."""
    google_keep_api._authenticated = True
    google_keep_api._store = mock_store
    google_keep_api._keep.get = MagicMock(
        side_effect=gkeepapi.exception.LoginException("BadAuthentication")
    )

    with pytest.raises(GoogleKeepAuthError):
        await google_keep_api.async_sync_data([TEST_LIST_ID])

    mock_store.async_save.assert_not_called()


async def test_authenticate_network_failure_on_resume(google_keep_api, mock_store):
    """A network failure while resuming raises instead of reporting a bad token."""
    google_keep_api._store = mock_store
    mock_store.async_load.return_value = {
        "token": test_master_token,
        "state": TEST_STATE,
        "username": TEST_USERNAME,
    }
    google_keep_api._keep.authenticate.side_effect = ConnectionError("unreachable")

    with pytest.raises(GoogleKeepConnectionError):
        await google_keep_api.authenticate()

    assert google_keep_api._authenticated is False


async def test_async_sync_data_save_state_failure(
    google_keep_api, mock_hass, mock_store
):
    """Test that failing to persist state does not fail the sync."""
    google_keep_api._authenticated = True
    google_keep_api._store = mock_store
    mock_store.async_save.side_effect = OSError("disk full")
    mock_list = MagicMock(spec=gkeepapi.node.List)
    mock_list.id = TEST_LIST_ID
    mock_list.title = "List"
    google_keep_api._keep.get = MagicMock(return_value=mock_list)

    lists, deleted = await google_keep_api.async_sync_data([TEST_LIST_ID])

    assert lists == [mock_list]
    assert deleted == []
    assert google_keep_api._last_synced == [mock_list]


async def test_async_sync_data_sort_unchecked(google_keep_api, mock_hass):
    """Test synchronizing and sorting data with Google Keep."""
    google_keep_api._authenticated = True

    # Creating a mock list with unsorted unchecked items
    mock_list = MagicMock(spec=gkeepapi.node.List)
    mock_list.id = "todo_list_id"
    mock_list.title = "Todo List"
    mock_item1 = MagicMock(id="milk_item_id", text="Milk", checked=False)
    mock_item2 = MagicMock(id="apple_item_id", text="apple", checked=False)
    mock_list.items = [mock_item1, mock_item2]
    mock_list.unchecked = [mock_item1, mock_item2]

    # Mocking sort_items method
    mock_list.sort_items = AsyncMock()

    # Side effect to return the mock list
    google_keep_api._keep.get = AsyncMock(return_value=mock_list)

    # Mocking the is_list_sorted method
    google_keep_api.is_list_sorted = MagicMock(return_value=False)

    # Syncing data with sort_lists=True
    lists, _ = await google_keep_api.async_sync_data(["todo_list_id"], sort_lists=True)

    # Assertions to ensure sorting logic was called correctly
    google_keep_api.is_list_sorted.assert_called_once_with([mock_item1, mock_item2])
    mock_list.sort_items.assert_called_once()

    # Ensure the list is in the returned lists and has been sorted
    assert lists[0].id == "todo_list_id"
    assert lists[0].title == "Todo List"
    assert lists[0].items == [mock_item1, mock_item2]

    # Check if sync was called twice, once at the beginning and once after sorting
    expected_sync_call_count = 2
    assert google_keep_api._keep.sync.call_count == expected_sync_call_count


async def test_is_list_sorted(google_keep_api, mock_hass):
    """Tests whether is_list_sorted works as expected."""
    # Create mock items
    item1 = gkeepapi.node.ListItem()
    item1.text = "Apple"
    item2 = gkeepapi.node.ListItem()
    item2.text = "banana"
    item3 = gkeepapi.node.ListItem()
    item3.text = "Cherry"

    # List is sorted
    sorted_list = [item1, item2, item3]
    assert (
        google_keep_api.is_list_sorted(sorted_list) is True
    ), "The list should be identified as sorted"

    # List is not sorted
    not_sorted_list = [item3, item1, item2]
    assert (
        google_keep_api.is_list_sorted(not_sorted_list) is False
    ), "The list should be identified as not sorted"


async def test_async_login_with_token(google_keep_api, mock_hass):
    """Test logging in to Google Keep using the saved token."""
    google_keep_api._authenticated = False
    google_keep_api._username = TEST_USERNAME
    google_keep_api._token = TEST_TOKEN
    with patch.object(google_keep_api, "_async_save_state_and_token", AsyncMock()):
        result = await google_keep_api.async_login_with_token()
        assert result is True
        assert google_keep_api._authenticated is True
        assert google_keep_api._token == google_keep_api._keep.getMasterToken()
        google_keep_api._keep.authenticate.assert_called_once_with(
            TEST_USERNAME, TEST_TOKEN, None
        )
        google_keep_api._async_save_state_and_token.assert_called_once()


async def test_async_login_with_token_no_username(google_keep_api, mock_hass):
    """Test logging in to Google Keep using the saved token without a username."""
    google_keep_api._authenticated = False
    google_keep_api._username = None
    google_keep_api._token = TEST_TOKEN

    result = await google_keep_api.async_login_with_token()

    assert result is False
    assert google_keep_api._authenticated is False


async def test_async_login_with_token_no_token(google_keep_api, mock_hass):
    """Test logging in to Google Keep using the saved token without a token."""
    google_keep_api._authenticated = False
    google_keep_api._username = TEST_USERNAME
    google_keep_api._token = None

    result = await google_keep_api.async_login_with_token()

    assert result is False
    assert google_keep_api._authenticated is False


async def test_async_login_with_token_failed_login(google_keep_api, mock_hass):
    """Test logging in to Google Keep using the saved token with a failed login."""
    google_keep_api._authenticated = False
    google_keep_api._username = TEST_USERNAME
    google_keep_api._token = TEST_TOKEN
    google_keep_api._keep.authenticate.side_effect = gkeepapi.exception.LoginException
    google_keep_api._async_save_state_and_token = AsyncMock()

    result = await google_keep_api.async_login_with_token()

    assert result is False
    assert google_keep_api._authenticated is False
    google_keep_api._keep.authenticate.assert_called_once_with(
        TEST_USERNAME, TEST_TOKEN, None
    )
    google_keep_api._async_save_state_and_token.assert_not_called()


async def test_username(google_keep_api, mock_hass):
    """Test username."""
    google_keep_api._username = TEST_USERNAME
    assert google_keep_api.username == TEST_USERNAME


async def test_token(google_keep_api, mock_hass):
    """Test token."""
    google_keep_api._token = TEST_TOKEN
    assert google_keep_api.token == TEST_TOKEN


async def test_async_save_state_and_token(google_keep_api, mock_hass, mock_store):
    """Test saving the state, token, and username of Google Keep."""
    google_keep_api._authenticated = True
    google_keep_api._token = TEST_TOKEN
    google_keep_api._store = mock_store

    # Mock the dump method as an async function
    async def async_dump_state():
        return TEST_STATE

    google_keep_api._keep.dump = AsyncMock(side_effect=async_dump_state)

    # Saving the state and token
    await google_keep_api._async_save_state_and_token()

    # Assertions
    google_keep_api._keep.dump.assert_called_once()
    google_keep_api._keep.getMasterToken.assert_not_called()
    mock_store.async_save.assert_called_once_with(
        {"token": TEST_TOKEN, "state": TEST_STATE, "username": TEST_USERNAME}
    )


async def test_change_list_case(google_keep_api, mock_hass):
    """Test changing the case of list items."""
    # Create a list with items
    mock_list = MagicMock(spec=gkeepapi.node.List)
    mock_list.id = "todo_list_id"
    mock_list.title = "Todo List"
    mock_item1 = MagicMock(id="milk_item_id", text="Milk", checked=False)
    mock_item2 = MagicMock(id="apple_item_id", text="apple", checked=False)
    mock_list.items = [mock_item1, mock_item2]

    # Check upper case
    google_keep_api.change_list_case(mock_list.items, ListCase.UPPER)
    assert mock_item1.text == "MILK"
    assert mock_item2.text == "APPLE"

    # Check lower case
    google_keep_api.change_list_case(mock_list.items, ListCase.LOWER)
    assert mock_item1.text == "milk"
    assert mock_item2.text == "apple"

    # Check no change
    google_keep_api.change_list_case(mock_list.items, ListCase.NO_CHANGE)
    assert mock_item1.text == "milk"
    assert mock_item2.text == "apple"

    # Check title case
    google_keep_api.change_list_case(mock_list.items, ListCase.TITLE)
    assert mock_item1.text == "Milk"
    assert mock_item2.text == "Apple"

    # Check sentence case
    google_keep_api.change_list_case(mock_list.items, ListCase.SENTENCE)
    assert mock_item1.text == "Milk"
    assert mock_item2.text == "Apple"


async def test_change_case(google_keep_api, mock_hass):
    """Test changing the case of individual strings."""
    assert google_keep_api.change_case("milk", ListCase.UPPER) == "MILK"
    assert google_keep_api.change_case("milk", ListCase.LOWER) == "milk"
    assert google_keep_api.change_case("milk", ListCase.NO_CHANGE) == "milk"
    assert (
        google_keep_api.change_case("chocolate milk", ListCase.TITLE)
        == "Chocolate Milk"
    )
    assert (
        google_keep_api.change_case("chocolate milk", ListCase.SENTENCE)
        == "Chocolate milk"
    )


@pytest.mark.parametrize(
    "input_username,expected",
    [
        ("", "Unknown"),
        ("username", "u*******"),
        ("username@example.com", "u*******@.com"),
        ("username@localhost", "u*******@"),
        ("username@sub.example.com", "u*******@.com"),
        ("username@example.net", "u*******@.net"),
    ],
)
def test_redact_username(google_keep_api, input_username: str, expected) -> None:
    """Test _redact_username returns correct redaction."""
    result = google_keep_api.redact_username(input_username)
    assert result == expected


async def test_api_caching_on_failure(mock_hass):
    """Test that the API caches and returns last known data on failure."""
    api = GoogleKeepAPI(mock_hass, "test@example.com", test_master_token)
    api._authenticated = True

    # Create mock list
    mock_list = AsyncMock()
    mock_list.id = "list1"
    mock_list.title = "Shopping"
    mock_list.items = []

    # Mock Keep API to succeed first then fail
    api._keep.sync = AsyncMock(
        side_effect=[
            None,  # First sync succeeds
            Exception("Sync failed"),  # Second sync fails
        ]
    )

    api._sync_with_google_keep = AsyncMock()
    api._keep.get = AsyncMock(return_value=mock_list)

    # First sync - should succeed and cache data
    lists, deleted = await api.async_sync_data(["list1"])
    assert len(lists) == 1
    assert lists[0].id == "list1"
    assert deleted == []

    # Second sync - should fail but return cached data
    lists, deleted = await api.async_sync_data(["list1"])
    assert len(lists) == 1
    assert lists[0].id == "list1"
    assert deleted == []


async def test_validate_token(mock_hass):
    """Test token validation checks only the token prefix."""
    assert GoogleKeepAPI.validate_token("") is False
    assert GoogleKeepAPI.validate_token(None) is False
    assert GoogleKeepAPI.validate_token(test_oauth_token) is True
    assert GoogleKeepAPI.validate_token(test_master_token) is True
    # Master tokens of any length are accepted (Google changed 223 -> 243 chars)
    assert GoogleKeepAPI.validate_token("aas_et/" + "x" * 236) is True
    assert GoogleKeepAPI.validate_token("aas_et/short") is True
    assert GoogleKeepAPI.validate_token("invalid_prefix_token") is False

    with pytest.raises(ValueError, match="Invalid token format") as exc_info:
        GoogleKeepAPI(mock_hass, TEST_USERNAME, "invalid_prefix_token")
    # The error message must not include any part of the token
    assert "invalid_pref" not in str(exc_info.value)


async def test_is_oauth_token(google_keep_api):
    """Test the is_oauth_token method correctly identifies different token types."""
    # Test empty token
    assert google_keep_api.is_oauth_token("") is False
    assert google_keep_api.is_oauth_token(None) is False

    # Master tokens (start with "aas_et/") are never exchanged, whatever the length
    assert google_keep_api.is_oauth_token(test_master_token) is False
    assert google_keep_api.is_oauth_token("aas_et/" + "x" * 236) is False
    assert google_keep_api.is_oauth_token("aas_et/short") is False

    # OAuth tokens start with "oauth2_4/"
    assert google_keep_api.is_oauth_token(test_oauth_token) is True

    # Unknown prefixes are not OAuth tokens
    assert google_keep_api.is_oauth_token("invalid_prefix_token") is False


async def test_async_login_with_token_success(google_keep_api, mock_hass):
    """Test successful OAuth token login."""
    google_keep_api._username = TEST_USERNAME
    google_keep_api._token = TEST_OAUTH_TOKEN

    async def executor_job_mock(func, *args, **kwargs):
        # First call is token exchange, return token string
        if func is not google_keep_api._keep.authenticate:
            return "master_token_123"
        # For authenticate call, simulate sync behavior
        return None

    mock_hass.async_add_executor_job = AsyncMock(side_effect=executor_job_mock)

    # Patch _async_save_state_and_token
    with patch.object(google_keep_api, "_async_save_state_and_token", AsyncMock()):
        result = await google_keep_api.async_login_with_token()

        assert result is True
        assert google_keep_api._authenticated is True
        assert google_keep_api._token == "master_token_123"
        # Ensure async_add_executor_job was called for authenticate
        calls = mock_hass.async_add_executor_job.call_args_list
        assert calls[1][0][0] == google_keep_api._keep.authenticate
        assert calls[1][0][1:] == (TEST_USERNAME, "master_token_123", None)
        google_keep_api._async_save_state_and_token.assert_called_once()


async def test_async_login_with_token_no_credentials(google_keep_api):
    """Test OAuth token login with no credentials."""
    google_keep_api._username = ""
    google_keep_api._token = None

    result = await google_keep_api.async_login_with_token()

    assert result is False
    assert google_keep_api._authenticated is False


async def test_async_login_with_token_exchange_failed(google_keep_api, mock_hass):
    """Test OAuth token login with failed token exchange."""
    google_keep_api._username = TEST_USERNAME
    google_keep_api._token = TEST_OAUTH_TOKEN

    # Mock gpsoauth.exchange_token to return error
    with patch("gpsoauth.exchange_token", return_value={"Error": "Invalid token"}):
        result = await google_keep_api.async_login_with_token()

        assert result is False
        assert google_keep_api._authenticated is False


async def test_async_login_with_token_exception(google_keep_api, mock_hass):
    """Test OAuth token login handling exceptions."""
    google_keep_api._username = TEST_USERNAME
    google_keep_api._token = TEST_OAUTH_TOKEN

    # A network failure gives no verdict on the token, so it is not a False
    with (
        patch("gpsoauth.exchange_token", side_effect=Exception("Connection error")),
        pytest.raises(GoogleKeepConnectionError),
    ):
        await google_keep_api.async_login_with_token()

    assert google_keep_api._authenticated is False


async def test_sync_with_google_keep_retry(google_keep_api, mock_hass):
    """Test the _sync_with_google_keep method with retries."""
    # Set up mocks
    google_keep_api._authenticated = True

    # First call raises exception, second succeeds
    google_keep_api._keep.sync.side_effect = [
        Exception("Network error"),
        None,  # Success on retry
    ]

    # Call the method
    await google_keep_api._sync_with_google_keep()

    # Verify sync was called twice (initial attempt + retry)
    expected_call_count = 2
    assert google_keep_api._keep.sync.call_count == expected_call_count


async def test_async_move_todo_item_to_beginning(google_keep_api, mock_hass):
    """Test moving a todo item to the beginning of the list."""
    google_keep_api._authenticated = True
    list_id = "grocery_list_id"
    item_id = "item_3"

    # Create mock items with sort values
    item1 = MagicMock(id="item_1", sort=1000000)
    item2 = MagicMock(id="item_2", sort=2000000)
    item3 = MagicMock(id="item_3", sort=3000000)

    # Setup mocked Google Keep list
    mock_gkeep_list = MagicMock(spec=gkeepapi.node.List)
    mock_gkeep_list.items = [item1, item2, item3]
    google_keep_api._keep.get.return_value = mock_gkeep_list

    # Move item_3 to the beginning (previous_uid=None)
    await google_keep_api.async_move_todo_item(list_id, item_id, previous_uid=None)

    # Verify sort values are set correctly
    # item_3 (moved to beginning) should have the highest sort value
    # Google Keep sorts in descending order, so highest sort = first position
    assert item3.sort > item1.sort
    assert item3.sort > item2.sort
    # Other items maintain relative order
    assert item1.sort > item2.sort or item2.sort > item1.sort

    # Verify sync was called
    google_keep_api._keep.sync.assert_called()


async def test_async_move_todo_item_after_another(google_keep_api, mock_hass):
    """Test moving a todo item to after another item."""
    google_keep_api._authenticated = True
    list_id = "grocery_list_id"
    item_id = "item_1"
    previous_uid = "item_3"

    # Create mock items with sort values
    item1 = MagicMock(id="item_1", sort=1000000)
    item2 = MagicMock(id="item_2", sort=2000000)
    item3 = MagicMock(id="item_3", sort=3000000)

    # Setup mocked Google Keep list
    mock_gkeep_list = MagicMock(spec=gkeepapi.node.List)
    mock_gkeep_list.items = [item1, item2, item3]
    google_keep_api._keep.get.return_value = mock_gkeep_list

    # Move item_1 to after item_3
    await google_keep_api.async_move_todo_item(
        list_id, item_id, previous_uid=previous_uid
    )

    # Verify sort values are set correctly
    # item_3 should have higher sort than item_1 (item_3 comes before item_1)
    # item_1 should have lower sort than item_3 (item_1 comes after item_3)
    assert item3.sort > item1.sort

    # Verify sync was called
    google_keep_api._keep.sync.assert_called()


async def test_async_move_todo_item_not_found(google_keep_api, mock_hass):
    """Test moving a todo item that doesn't exist."""
    google_keep_api._authenticated = True
    list_id = "grocery_list_id"
    item_id = "nonexistent_item"

    # Create mock items
    item1 = MagicMock(id="item_1", sort=1000000)
    item2 = MagicMock(id="item_2", sort=2000000)

    # Setup mocked Google Keep list
    mock_gkeep_list = MagicMock(spec=gkeepapi.node.List)
    mock_gkeep_list.items = [item1, item2]
    google_keep_api._keep.get.return_value = mock_gkeep_list

    # Try to move nonexistent item
    await google_keep_api.async_move_todo_item(list_id, item_id, previous_uid=None)

    # Verify items are unchanged
    expected_item_count = 2
    assert len(mock_gkeep_list.items) == expected_item_count
    assert mock_gkeep_list.items[0].id == "item_1"
    assert mock_gkeep_list.items[1].id == "item_2"

    # Only the pre-move sync ran; nothing was pushed since the move was aborted
    google_keep_api._keep.sync.assert_called_once_with()


async def test_async_move_todo_item_previous_not_found(google_keep_api, mock_hass):
    """Test moving a todo item after a previous item that doesn't exist."""
    google_keep_api._authenticated = True
    list_id = "grocery_list_id"
    item_id = "item_1"
    previous_uid = "nonexistent_item"

    # Create mock items
    item1 = MagicMock(id="item_1", sort=1000000)
    item2 = MagicMock(id="item_2", sort=2000000)

    # Setup mocked Google Keep list
    mock_gkeep_list = MagicMock(spec=gkeepapi.node.List)
    mock_gkeep_list.items = [item1, item2]
    google_keep_api._keep.get.return_value = mock_gkeep_list

    # Try to move item_1 after nonexistent item
    await google_keep_api.async_move_todo_item(
        list_id, item_id, previous_uid=previous_uid
    )

    # Verify items are unchanged
    expected_item_count = 2
    assert len(mock_gkeep_list.items) == expected_item_count
    assert mock_gkeep_list.items[0].id == "item_1"
    assert mock_gkeep_list.items[1].id == "item_2"

    # Only the pre-move sync ran; nothing was pushed since the move was aborted
    google_keep_api._keep.sync.assert_called_once_with()


async def test_async_move_todo_item_list_not_found(google_keep_api, mock_hass):
    """Test moving a todo item in a list that doesn't exist."""
    google_keep_api._authenticated = True
    list_id = "nonexistent_list"
    item_id = "item_1"

    # Setup mocked Google Keep to return None (list not found)
    google_keep_api._keep.get.return_value = None

    # Try to move item in nonexistent list
    await google_keep_api.async_move_todo_item(list_id, item_id, previous_uid=None)

    # Only the pre-move sync ran; nothing was pushed since the move was aborted
    google_keep_api._keep.sync.assert_called_once_with()


async def test_async_move_todo_item_sort_values_descending(google_keep_api, mock_hass):
    """Test that sort values are assigned in descending order."""
    google_keep_api._authenticated = True
    list_id = "grocery_list_id"
    item_id = "item_2"

    # Create mock items with existing sort values
    item1 = MagicMock(id="item_1", sort=5000000)
    item2 = MagicMock(id="item_2", sort=6000000)
    item3 = MagicMock(id="item_3", sort=7000000)

    # Setup mocked Google Keep list
    mock_gkeep_list = MagicMock(spec=gkeepapi.node.List)
    mock_gkeep_list.items = [item1, item2, item3]
    google_keep_api._keep.get.return_value = mock_gkeep_list

    # Move item_2 to the beginning
    await google_keep_api.async_move_todo_item(list_id, item_id, previous_uid=None)

    # Verify sort values are in descending order (first item has highest)
    # The base_sort should be max(existing_sorts) = 7000000
    # item_2 (moved to beginning) should have highest sort value
    assert item2.sort >= item1.sort
    assert item2.sort >= item3.sort
    assert item2.sort > min(item1.sort, item3.sort)


async def test_async_move_todo_item_resync_required(google_keep_api, mock_hass):
    """Test moving a todo item when ResyncRequiredException is raised."""
    google_keep_api._authenticated = True
    list_id = "grocery_list_id"
    item_id = "item_2"

    # Create mock items
    item1 = MagicMock(id="item_1", sort=1000000)
    item2 = MagicMock(id="item_2", sort=2000000)
    item3 = MagicMock(id="item_3", sort=3000000)

    # Setup mocked Google Keep list
    mock_gkeep_list = MagicMock(spec=gkeepapi.node.List)
    mock_gkeep_list.items = [item1, item2, item3]
    google_keep_api._keep.get.return_value = mock_gkeep_list

    # The pre-move sync succeeds; the post-move sync raises
    # ResyncRequiredException and the full resync then succeeds.
    google_keep_api._keep.sync.side_effect = [
        None,  # Pre-move sync
        gkeepapi.exception.ResyncRequiredException(),
        None,  # Success on full resync
    ]

    # Move item_2 to the beginning
    await google_keep_api.async_move_todo_item(list_id, item_id, previous_uid=None)

    # Verify sync was called three times (pre-move + post-move + full resync)
    expected_sync_calls = 3
    assert google_keep_api._keep.sync.call_count == expected_sync_calls
    # Verify the last call was a full resync (sync(True))
    google_keep_api._keep.sync.assert_any_call(True)


async def test_async_move_todo_item_syncs_before_reordering(google_keep_api, mock_hass):
    """Test that the list is synced before sort values are rewritten.

    An item deleted remotely since the last sync must not be touched, so a
    stale copy of it isn't re-uploaded.
    """
    google_keep_api._authenticated = True
    list_id = "grocery_list_id"

    deleted_item_sort = 1000000
    item1 = MagicMock(id="item_1", sort=3000000)
    item2 = MagicMock(id="item_2", sort=2000000)
    deleted_remotely = MagicMock(id="deleted_item", sort=deleted_item_sort)

    mock_gkeep_list = MagicMock(spec=gkeepapi.node.List)
    # Stale local state still includes the remotely deleted item.
    mock_gkeep_list.items = [item1, item2, deleted_remotely]
    google_keep_api._keep.get.return_value = mock_gkeep_list

    def drop_deleted_item(*args):
        mock_gkeep_list.items = [item1, item2]

    google_keep_api._keep.sync.side_effect = drop_deleted_item

    await google_keep_api.async_move_todo_item(list_id, "item_2", previous_uid=None)

    # The remotely deleted item must be left untouched.
    assert deleted_remotely.sort == deleted_item_sort
    # The moved item is now first.
    assert item2.sort > item1.sort
    # Sync happened before the reorder and again afterwards.
    expected_sync_calls = 2
    assert google_keep_api._keep.sync.call_count == expected_sync_calls


async def test_sync_with_google_keep_resync_required(google_keep_api, mock_hass):
    """Test the _sync_with_google_keep method with ResyncRequiredException."""
    google_keep_api._authenticated = True

    # First call raises ResyncRequiredException
    google_keep_api._keep.sync.side_effect = [
        gkeepapi.exception.ResyncRequiredException(),
        None,  # Success on full resync
    ]

    # Call the method
    await google_keep_api._sync_with_google_keep()

    # Verify sync was called twice (first attempt + full resync)
    expected_call_count = 2
    assert google_keep_api._keep.sync.call_count == expected_call_count
    # Verify the second call was a full resync
    google_keep_api._keep.sync.assert_called_with(True)


async def test_async_sync_data_with_deleted_lists(google_keep_api, mock_hass):
    """Test synchronizing data with deleted lists."""
    google_keep_api._authenticated = True

    # First list exists
    mock_list1 = MagicMock(spec=gkeepapi.node.List)
    mock_list1.id = "list1_id"
    mock_list1.title = "List 1"

    # Define a get_side_effect that returns None for list2_id (deleted list)
    def get_side_effect(list_id):
        if list_id == "list1_id":
            return mock_list1
        return None  # list2_id not found

    # Mock _sync_with_google_keep properly
    with patch.object(google_keep_api, "_sync_with_google_keep", AsyncMock()):
        # Mock the _keep.get method
        def async_get(list_id):
            return get_side_effect(list_id)

        # We need to properly configure the side effect as an async method
        google_keep_api._keep.get = AsyncMock(side_effect=async_get)

        # Set the last_synced property so we have something to return on error
        google_keep_api._last_synced = [mock_list1]

        # Call with both lists
        lists, deleted = await google_keep_api.async_sync_data(["list1_id", "list2_id"])

        # Verify results
        assert len(lists) == 1
        assert lists[0].id == "list1_id"
        assert "list2_id" in deleted


async def test_async_clear_token(google_keep_api, mock_hass, mock_store):
    """Test clearing the saved token."""
    google_keep_api._store = mock_store
    google_keep_api._username = TEST_USERNAME

    await google_keep_api._async_clear_token()

    mock_store.async_save.assert_called_once_with({"token": None, "username": None})


async def test_authenticated_required_decorator(google_keep_api, mock_hass):
    """Test the authenticated_required decorator."""
    google_keep_api._authenticated = False

    # Try to call a method with the decorator when not authenticated
    with pytest.raises(Exception, match="Not authenticated with Google Keep"):
        await google_keep_api.async_create_todo_item("list_id", "test item")


def _authenticated_with_list(api: GoogleKeepAPI) -> MagicMock:
    """Mark the API as authenticated and return the list its Keep finds."""
    api._authenticated = True
    keep_list = MagicMock(spec=gkeepapi.node.List)
    api._keep.get.return_value = keep_list
    return keep_list


async def test_async_change_list_applies_and_uploads(google_keep_api, mock_hass):
    """Test that a change is made on fresh state and then uploaded."""
    keep_list = _authenticated_with_list(google_keep_api)
    calls = []
    google_keep_api._keep.sync.side_effect = lambda *args: calls.append(("sync", args))

    await google_keep_api.async_change_list(
        TEST_LIST_ID, lambda changed: calls.append(("change", changed))
    )

    assert calls == [("sync", ()), ("change", keep_list), ("sync", ())]


async def test_async_change_list_applies_the_change_again_after_a_resync(
    google_keep_api, mock_hass
):
    """Test that a change dropped by a full resync is made and uploaded again."""
    _authenticated_with_list(google_keep_api)
    calls = []
    outcomes = iter([None, gkeepapi.exception.ResyncRequiredException(), None, None])

    def sync(*args):
        calls.append(("sync", args))
        outcome = next(outcomes)
        if outcome:
            raise outcome

    google_keep_api._keep.sync.side_effect = sync

    await google_keep_api.async_change_list(
        TEST_LIST_ID, lambda changed: calls.append("change")
    )

    assert calls == [
        ("sync", ()),
        "change",
        ("sync", ()),  # refused: a full resync is required
        ("sync", (True,)),  # the full resync, which discards the change
        "change",
        ("sync", ()),
    ]


async def test_async_change_list_raises_if_the_upload_fails_after_a_resync(
    google_keep_api, mock_hass
):
    """Test that a change that can't be uploaded is not reported as made."""
    _authenticated_with_list(google_keep_api)
    google_keep_api._keep.sync.side_effect = [
        None,
        gkeepapi.exception.ResyncRequiredException(),
        None,
        gkeepapi.exception.ResyncRequiredException(),
    ]

    with pytest.raises(gkeepapi.exception.ResyncRequiredException):
        await google_keep_api.async_change_list(TEST_LIST_ID, lambda changed: None)


async def test_async_change_list_does_not_upload_a_rejected_change(
    google_keep_api, mock_hass
):
    """Test that an error from the change is passed on and nothing is uploaded."""
    _authenticated_with_list(google_keep_api)

    def change(changed):
        raise ValueError("not possible")

    with pytest.raises(ValueError, match="not possible"):
        await google_keep_api.async_change_list(TEST_LIST_ID, change)

    # Only the sync that pulls the latest state ran.
    assert google_keep_api._keep.sync.call_count == 1


async def test_async_change_list_raises_if_the_list_is_gone(google_keep_api, mock_hass):
    """Test that a list that is no longer in Keep is an error."""
    google_keep_api._authenticated = True
    google_keep_api._keep.get.return_value = None
    change = MagicMock()

    with pytest.raises(GoogleKeepListNotFoundError):
        await google_keep_api.async_change_list(TEST_LIST_ID, change)

    change.assert_not_called()


async def test_async_change_list_requires_authentication(google_keep_api, mock_hass):
    """Test that a change is refused before the API is authenticated."""
    google_keep_api._authenticated = False

    with pytest.raises(Exception, match="Not authenticated"):
        await google_keep_api.async_change_list(TEST_LIST_ID, MagicMock())


@pytest.mark.parametrize(
    ("kwargs", "placement"),
    [
        ({}, gkeepapi.node.NewListItemPlacementValue.Bottom),
        ({"at_top": False}, gkeepapi.node.NewListItemPlacementValue.Bottom),
        ({"at_top": True}, gkeepapi.node.NewListItemPlacementValue.Top),
    ],
)
async def test_async_create_todo_item_placement(
    google_keep_api, mock_hass, kwargs, placement
):
    """Test that a new item is added at the bottom unless the top is asked for."""
    keep_list = _authenticated_with_list(google_keep_api)
    keep_list.children = [MagicMock()]
    keep_list.items = [MagicMock()]

    await google_keep_api.async_create_todo_item(TEST_LIST_ID, "Stamps", **kwargs)

    keep_list.add.assert_called_once_with("Stamps", False, placement)


def test_new_item_placement_puts_the_item_first_or_last_in_keep():
    """Test, on a real Keep list, what the two placements do to the order."""
    keep_list = gkeepapi.node.List()
    for text in ("Stamps", "Envelopes"):
        keep_list.add(text, False, gkeepapi.node.NewListItemPlacementValue.Bottom)

    keep_list.add("Last", False, gkeepapi.node.NewListItemPlacementValue.Bottom)
    keep_list.add("First", False, gkeepapi.node.NewListItemPlacementValue.Top)

    assert [item.text for item in keep_list.items] == [
        "First",
        "Stamps",
        "Envelopes",
        "Last",
    ]
