"""Local Web UIs: open the web UIs of local devices and sites inside Home Assistant.

A hub entry holds the global options. Each web UI is an entry of its own: a
device's web page, offered through discovery (Add or Ignore), or a URL added by
hand. Home Assistant proxies them, so they work wherever its frontend works.
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Any

from homeassistant.components import frontend
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import (
    SOURCE_IGNORE,
    SOURCE_IMPORT,
    ConfigEntry,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from .const import (
    CONF_DEVICE_ID,
    CONF_KIND,
    CONF_LINK_DEVICE_PAGES,
    CONF_LINKED_DEVICES,
    CONF_LOCAL_DOMAINS,
    CONF_PANEL_ICON,
    CONF_PANEL_TITLE,
    CONF_PREVIOUS_VIEW_ID,
    CONF_SHOW_PANEL,
    CONF_VISIT_LINK,
    DEFAULT_LOCAL_SUFFIXES,
    DEFAULT_PANEL_ICON,
    DEFAULT_SHOW_PANEL,
    DISCOVERED_PREFIX,
    DOMAIN,
    KIND_HUB,
    NAME,
    PANEL_COMPONENT,
    PANEL_URL_PATH,
    PRIVATE_USE_DOMAINS,
    STATIC_URL_PATH,
    STORAGE_KEY,
    STORAGE_VERSION,
    SUBENTRY_TYPE_VIEW,
    VISIT_DEFAULT,
    VISIT_DEVICE,
    VISIT_HERE,
)
from .hub import LocalWebUiHub, device_unique_id, own_domain
from .identity import async_register_identity_views
from .proxy import async_register_proxy
from .websocket import async_register_commands

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PANEL_FILE = Path(__file__).parent / "www" / "local-web-ui-panel.js"
DATA_MODULE_URL = f"{DOMAIN}_module_url"
# Registered panels: url path -> what they were registered with
DATA_PANELS = f"{DOMAIN}_panels"
# The module loaded on every frontend page for the dashboard card (the panel's own)
DATA_CARD_URL = f"{DOMAIN}_card_url"

type LocalWebUiConfigEntry = ConfigEntry[LocalWebUiHub]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Once per Home Assistant run: routes and commands cannot be unregistered.

    They look the hub up on every call, so they keep working across reloads.
    """
    hub = LocalWebUiHub(hass)
    hub.on_views_changed = lambda: _async_sync_panels(hass)
    await hub.async_load()
    hass.data[DOMAIN] = hub
    async_register_proxy(hass)
    async_register_identity_views(hass)
    async_register_commands(hass)
    # Versioned by content, so browsers (and HA's service worker) may cache it
    digest = await hass.async_add_executor_job(
        lambda: hashlib.sha256(PANEL_FILE.read_bytes()).hexdigest()[:12]
    )
    await hass.http.async_register_static_paths(
        [StaticPathConfig(STATIC_URL_PATH, str(PANEL_FILE.parent), True)]
    )
    hass.data[DATA_MODULE_URL] = f"{STATIC_URL_PATH}/{PANEL_FILE.name}?v={digest}"
    return True


async def async_setup_entry(hass: HomeAssistant, entry: LocalWebUiConfigEntry) -> bool:
    hub: LocalWebUiHub = hass.data[DOMAIN]
    entry.runtime_data = hub
    await hub.async_add_entry(entry)
    _async_sync_panels(hass)
    # Option changes (and renames) are applied in place: open views keep working
    entry.async_on_unload(entry.add_update_listener(_async_entry_updated))
    return True


async def _async_entry_updated(hass: HomeAssistant, entry: LocalWebUiConfigEntry) -> None:
    await entry.runtime_data.async_refresh()
    _async_sync_panels(hass)


async def async_unload_entry(hass: HomeAssistant, entry: LocalWebUiConfigEntry) -> bool:
    await entry.runtime_data.async_remove_entry(entry, gone=entry.disabled_by is not None)
    _async_sync_panels(hass)
    return True


async def async_remove_entry(hass: HomeAssistant, entry: LocalWebUiConfigEntry) -> None:
    if entry.source == SOURCE_IGNORE:
        return
    if (hub := hass.data.get(DOMAIN)) is None:
        # A disabled entry may be removed before this component has been set up.
        hub = LocalWebUiHub(hass)
        await hub.async_load()
    last = not [
        e
        for e in hass.config_entries.async_entries(DOMAIN, include_ignore=False)
        if e.entry_id != entry.entry_id
    ]
    await hub.async_entry_deleted(entry, last=last)


# ---- panels ---------------------------------------------------------------------


def _panel(
    hass: HomeAssistant, title: str, icon: str, config: dict[str, Any], require_admin: bool
) -> dict[str, Any]:
    return {
        "component_name": "custom",
        "sidebar_title": title,
        "sidebar_icon": icon,
        # Panels are the same for every user: one shared with anyone but admins shows
        # for all users, and the web UIs themselves check who may open them
        "require_admin": require_admin,
        "config": {
            **config,
            "_panel_custom": {
                "name": PANEL_COMPONENT,
                "module_url": hass.data[DATA_MODULE_URL],
                "embed_iframe": False,
                "trust_external": False,
            },
        },
    }


@callback
def _async_sync_panels(hass: HomeAssistant) -> None:
    """The main panel while any entry is loaded, and the sidebar entries of web UIs.

    The main panel also serves the web UIs' own pages (device "Visit" links), so
    it stays registered even when hidden from the sidebar. While any entry is
    loaded, the dashboard card is loaded on every page of the frontend.
    """
    hub: LocalWebUiHub = hass.data[DOMAIN]
    module_url: str = hass.data[DATA_MODULE_URL]
    card_url = hass.data.get(DATA_CARD_URL)
    if hub.active and card_url != module_url:
        if card_url is not None:
            frontend.remove_extra_js_url(hass, card_url)
        frontend.add_extra_js_url(hass, module_url)
        hass.data[DATA_CARD_URL] = module_url
    elif not hub.active and card_url is not None:
        frontend.remove_extra_js_url(hass, card_url)
        del hass.data[DATA_CARD_URL]
    wanted: dict[str, tuple[dict[str, Any], bool]] = {}
    if hub.active:
        options = hub.hub_entry.options if hub.hub_entry else {}
        wanted[PANEL_URL_PATH] = (
            _panel(
                hass,
                options.get(CONF_PANEL_TITLE) or NAME,
                options.get(CONF_PANEL_ICON) or DEFAULT_PANEL_ICON,
                {},
                require_admin=not hub.shared,
            ),
            hub.hub_entry is not None and options.get(CONF_SHOW_PANEL, DEFAULT_SHOW_PANEL),
        )
        for view in hub.views.values():
            if view.show_in_sidebar:
                wanted[f"{PANEL_URL_PATH}-{view.view_id.lower()}"] = (
                    _panel(
                        hass,
                        view.name,
                        view.icon or "mdi:web",
                        {"view_id": view.view_id},
                        require_admin=not view.users,
                    ),
                    True,
                )
    current: dict[str, tuple[dict[str, Any], bool]] = hass.data.setdefault(DATA_PANELS, {})
    for path in [p for p in current if p not in wanted]:
        frontend.async_remove_panel(hass, path, warn_if_unknown=False)
        del current[path]
    for path, (panel, show) in wanted.items():
        if current.get(path) == (panel, show):
            continue
        frontend.async_register_built_in_panel(
            hass,
            frontend_url_path=path,
            show_in_sidebar=show,
            update=path in current,
            **panel,
        )
        current[path] = (panel, show)


# ---- migration --------------------------------------------------------------------


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """0.3: the one entry becomes the hub, and each web UI an entry of its own.

    2.2 (0.3.6): the domain of Home Assistant's own address is no longer treated as
    local on its own; it moves into the local domains option.
    """
    if entry.version > 2:
        return False
    if entry.version == 1:
        stored = await Store[dict[str, Any]](hass, STORAGE_VERSION, STORAGE_KEY).async_load() or {}
        overrides: dict[str, bool] = stored.get("link_overrides", {})
        migrated: set[str] = set()
        for subentry in list(entry.subentries.values()):
            if subentry.subentry_type != SUBENTRY_TYPE_VIEW:
                continue
            options = dict(subentry.data)
            device_id = options.pop(CONF_DEVICE_ID, None)
            if device_id is not None:
                migrated.add(device_id)
            if device_id in overrides:
                options[CONF_VISIT_LINK] = VISIT_HERE if overrides[device_id] else VISIT_DEVICE
            _async_start_flow(
                hass,
                {"source": SOURCE_IMPORT},
                {
                    "title": subentry.title,
                    CONF_DEVICE_ID: device_id,
                    CONF_PREVIOUS_VIEW_ID: subentry.subentry_id,
                    "options": options,
                },
            )
            hass.config_entries.async_remove_subentry(entry, subentry.subentry_id)
        # Hidden device web UIs become ignored discoveries
        registry = dr.async_get(hass)
        for view_id in stored.get("hidden", []):
            if view_id.startswith(DISCOVERED_PREFIX):
                device_id = view_id[len(DISCOVERED_PREFIX) :]
                if device_id in migrated:
                    continue  # It has a web UI of its own, which wins
                device = registry.async_get(device_id)
                title = getattr(device, "name_by_user", None) or getattr(device, "name", None)
                _async_start_flow(
                    hass,
                    {"source": SOURCE_IGNORE},
                    {"unique_id": device_unique_id(device_id), "title": title or device_id},
                )
        options = {k: v for k, v in entry.options.items() if k != CONF_LINKED_DEVICES}
        hass.config_entries.async_update_entry(
            entry,
            data={CONF_KIND: KIND_HUB},
            options=options,
            unique_id="hub",
            version=2,
        )
        _LOGGER.info("Local Web UIs: web UIs moved to entries of their own")
    if entry.minor_version < 3:
        options = dict(entry.options)
        if (
            entry.minor_version < 2
            and entry.data.get(CONF_KIND) == KIND_HUB
            and CONF_LOCAL_DOMAINS not in options
            and (domain := own_domain(hass)) is not None
            and f".{domain}" not in DEFAULT_LOCAL_SUFFIXES
        ):
            if "." in domain or domain in PRIVATE_USE_DOMAINS:
                options[CONF_LOCAL_DOMAINS] = domain
                _LOGGER.info(
                    "Local Web UIs: devices in %s, the domain of Home Assistant's own "
                    "address, are now discovered through the local domains option",
                    domain,
                )
            else:
                _LOGGER.warning(
                    "Local Web UIs: devices in %s, the domain of Home Assistant's own "
                    "address, are no longer discovered, since it is a public domain. "
                    "Add it to the local domains option if they should be",
                    domain,
                )
        if entry.data.get(CONF_KIND) == KIND_HUB:
            # The previous default was on. Preserve the existing effective setting.
            options.setdefault(CONF_LINK_DEVICE_PAGES, True)
        elif (
            entry.data.get(CONF_DEVICE_ID)
            and options.get(CONF_VISIT_LINK, VISIT_DEFAULT) == VISIT_DEFAULT
            and not any(
                other.data.get(CONF_KIND) == KIND_HUB and other.disabled_by is None
                for other in hass.config_entries.async_entries(DOMAIN, include_ignore=False)
            )
        ):
            # A legacy standalone device view also inherited the old "on" default.
            options[CONF_VISIT_LINK] = VISIT_HERE
        hass.config_entries.async_update_entry(entry, options=options, minor_version=3)
    return True


@callback
def _async_start_flow(hass: HomeAssistant, context: dict[str, Any], data: dict[str, Any]) -> None:
    hass.async_create_task(
        hass.config_entries.flow.async_init(DOMAIN, context=context, data=data),
        eager_start=False,
    )
