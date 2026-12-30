"""Constants for Local Web UIs."""

from typing import Final

DOMAIN: Final = "local_web_ui"
NAME: Final = "Local Web UIs"

# Proxied views live at <prefix>/<view_id>/<session token>/<path>
PROXY_URL_PREFIX: Final = "/api/local_web_ui"
PANEL_URL_PATH: Final = "local-web-ui"
STATIC_URL_PATH: Final = "/local_web_ui_static"
PANEL_COMPONENT: Final = "local-web-ui-panel"
# Device pages link here: homeassistant://local-web-ui/<view_id>
DEVICE_LINK_PREFIX: Final = f"homeassistant://{PANEL_URL_PATH}/"

# Issuer of identity tokens: discovery and keys under <Home Assistant URL><this>
IDENTITY_PATH: Final = f"{PROXY_URL_PREFIX}/identity"
# Identity tokens live this long, and are signed anew when less than the margin is left
IDENTITY_LIFETIME: Final = 300
IDENTITY_REUSE_MARGIN: Final = 90

# Paths under a view that the proxy answers itself instead of forwarding
INTERNAL_PATH_PREFIX: Final = "__lwu/"

# Config entries: one hub (global options) and one per web UI
CONF_KIND: Final = "kind"
KIND_HUB: Final = "hub"
KIND_VIEW: Final = "view"
HUB_UNIQUE_ID: Final = "hub"
# Before 0.3: web UIs were subentries of the one entry, discovered ones "d_<device id>"
SUBENTRY_TYPE_VIEW: Final = "view"
DISCOVERED_PREFIX: Final = "d_"
CONF_PREVIOUS_VIEW_ID: Final = "previous_view_id"

CONF_URL: Final = "url"
CONF_MODE: Final = "mode"
CONF_VERIFY_SSL: Final = "verify_ssl"
CONF_USERNAME: Final = "username"
CONF_PASSWORD: Final = "password"
CONF_TOKEN: Final = "token"
CONF_TOKEN_HEADER: Final = "token_header"
# How a token is sent: one of these, or the name of a header of its own
TOKEN_NONE: Final = "none"
TOKEN_BEARER: Final = "bearer"
TOKEN_X_API_KEY: Final = "x-api-key"
TOKEN_CHOICES: Final = (TOKEN_NONE, TOKEN_BEARER, TOKEN_X_API_KEY)
# Who is viewing, as a signed OpenID token (identity.py): how it is sent, and to whom
CONF_IDENTITY: Final = "identity"
CONF_AUDIENCE: Final = "audience"
IDENTITY_NONE: Final = "none"
IDENTITY_BEARER: Final = "bearer"
IDENTITY_CHOICES: Final = (IDENTITY_NONE, IDENTITY_BEARER)
# Users other than admins who may open a web UI (admins can open every one)
CONF_USERS: Final = "users"
CONF_SHOW_IN_SIDEBAR: Final = "show_in_sidebar"
CONF_ICON: Final = "icon"
CONF_DEVICE_ID: Final = "device_id"
CONF_TRUSTED_ACK: Final = "trusted_acknowledged"

CONF_DISCOVERY: Final = "discovery"
CONF_LINK_DEVICE_PAGES: Final = "link_device_pages"
CONF_LINKED_DEVICES: Final = "linked_devices"  # Before 0.3: every web UI has its device now
CONF_SHOW_PANEL: Final = "show_panel"
# What a device's own "Visit" button does: follow the hub's option, or not
CONF_VISIT_LINK: Final = "visit_link"
VISIT_DEFAULT: Final = "default"
VISIT_HERE: Final = "here"
VISIT_DEVICE: Final = "device"
VISIT_CHOICES: Final = (VISIT_DEFAULT, VISIT_HERE, VISIT_DEVICE)
CONF_PANEL_TITLE: Final = "panel_title"
CONF_PANEL_ICON: Final = "panel_icon"
CONF_LOCAL_DOMAINS: Final = "local_domains"
# Home Assistant's address as identity verifiers reach it (default: its internal URL)
CONF_IDENTITY_URL: Final = "identity_url"
# Extra claims per user: {user id or login username: {claim: value}}
CONF_IDENTITY_CLAIMS: Final = "identity_claims"
DEFAULT_PANEL_ICON: Final = "mdi:web-box"
DEFAULT_DISCOVERY: Final = True
DEFAULT_LINK_DEVICE_PAGES: Final = False
DEFAULT_SHOW_PANEL: Final = True
DEFAULT_LOCAL_SUFFIXES: Final = (".local", ".home.arpa")
# Top-level names used on home networks that no one can register publicly
PRIVATE_USE_DOMAINS: Final = frozenset(
    {"lan", "home", "internal", "localdomain", "intranet", "corp", "private"}
)

MODE_ISOLATED: Final = "isolated"
MODE_TRUSTED: Final = "trusted"
MODES: Final = (MODE_ISOLATED, MODE_TRUSTED)

# A session expires this long after its last proxied request or panel keepalive,
# and in any case this long after it was created
SESSION_TTL: Final = 300.0
SESSION_MAX_AGE: Final = 12 * 3600.0
# Open WebSockets per session (a page typically needs one or two)
MAX_WEBSOCKETS_PER_SESSION: Final = 8

STORAGE_VERSION: Final = 1
STORAGE_KEY: Final = DOMAIN
STORAGE_KEY_JAR: Final = f"{DOMAIN}.jar"
STORAGE_KEY_IDENTITY: Final = f"{DOMAIN}.identity"
# Per (user, view) caps for what a site can make Home Assistant store
MAX_SHIM_STORAGE_BYTES: Final = 1024 * 1024
MAX_SHIM_STORAGE_KEYS: Final = 1000
MAX_COOKIES_PER_SITE: Final = 50
MAX_COOKIE_BYTES: Final = 4096
# Concurrent upstream requests per site; small device web servers have few sockets.
# Streams (downloads, server-sent events, WebSockets) do not hold a slot.
MAX_REQUESTS_PER_SITE: Final = 6
# How long a page load waits for the previous page's last storage write
STORAGE_WRITE_WAIT: Final = 2.0
