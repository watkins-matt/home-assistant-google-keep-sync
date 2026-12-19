"""Constants for the Google Keep Sync integration."""

DOMAIN = "google_keep_sync"

# Sync interval configuration
DEFAULT_SYNC_INTERVAL_MINUTES = 15
MIN_SYNC_INTERVAL_MINUTES = 1
MAX_SYNC_INTERVAL_MINUTES = 1440  # 24 hours

# Where an item added from Home Assistant is placed in its list
NEW_ITEM_PLACEMENT_BOTTOM = "bottom"
NEW_ITEM_PLACEMENT_TOP = "top"
DEFAULT_NEW_ITEM_PLACEMENT = NEW_ITEM_PLACEMENT_BOTTOM
