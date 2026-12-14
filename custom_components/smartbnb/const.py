"""Constants for the SmartBNB bridge integration."""

DOMAIN = "smartbnb"

CONF_CLOUD_URL = "cloud_url"
CONF_BRIDGE_TOKEN = "bridge_token"
CONF_LISTING_ID = "listing_id"
CONF_LISTING_NAME = "listing_name"
CONF_ALLOW_LOCKS = "allow_locks"
# Entities the host picked in Home Assistant for SmartBNB to see and control. Nothing else is ever reported or
# controlled, whatever the cloud asks for.
CONF_GUEST_ENTITIES = "guest_entities"
# Locks that get a keypad code for each stay, and the lock user-code slot SmartBNB owns on them.
CONF_KEYPAD_LOCKS = "keypad_locks"
CONF_KEYPAD_SLOT = "keypad_slot"
# Opt-in: send unexpected integration errors to SmartBNB.
CONF_REPORT_ERRORS = "report_errors"

DEFAULT_CLOUD_URL = "https://api.smartbnb.app"
DEFAULT_ALLOW_LOCKS = False
DEFAULT_KEYPAD_SLOT = 10
MIN_KEYPAD_SLOT = 1
MAX_KEYPAD_SLOT = 250
DEFAULT_REPORT_ERRORS = False

# Fired whenever a stay's keypad code should be put on (or taken off) a lock, so hosts whose locks are not on
# Z-Wave JS can do it with an automation.
EVENT_KEYPAD_CODE = "smartbnb_keypad_code"
ZWAVE_JS_DOMAIN = "zwave_js"

STORAGE_VERSION = 1

ALLOWED_DOMAINS = {"light", "switch", "climate", "cover", "scene", "fan"}
LOCK_DOMAIN = "lock"

ALLOWED_SERVICES: dict[str, set[str]] = {
    "light": {"turn_on", "turn_off", "toggle"},
    "switch": {"turn_on", "turn_off", "toggle"},
    "climate": {"set_temperature", "set_hvac_mode", "turn_on", "turn_off"},
    "cover": {"open_cover", "close_cover", "stop_cover", "set_cover_position"},
    "scene": {"turn_on"},
    "fan": {"turn_on", "turn_off", "set_percentage", "toggle"},
}

LOCK_ALLOWED_SERVICES: set[str] = {"lock", "unlock"}

ALLOWED_SERVICE_DATA: dict[tuple[str, str], set[str]] = {
    ("light", "turn_on"): {"brightness", "brightness_pct"},
    ("climate", "set_temperature"): {"temperature", "target_temp_low", "target_temp_high"},
    ("climate", "set_hvac_mode"): {"hvac_mode"},
    ("fan", "turn_on"): {"percentage"},
    ("fan", "set_percentage"): {"percentage"},
    ("cover", "set_cover_position"): {"position"},
}
