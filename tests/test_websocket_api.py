"""Websocket API, diagnostics and WebSocket relaying through the proxy."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, field
from datetime import timedelta
import json
import re
from typing import Any

import aiohttp
from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer
from homeassistant.auth.const import GROUP_ID_ADMIN, GROUP_ID_USER
from homeassistant.auth.models import Credentials, RefreshToken
from homeassistant.config_entries import (
    SOURCE_IGNORE,
    SOURCE_INTEGRATION_DISCOVERY,
    SOURCE_USER,
    ConfigEntryDisabler,
    ConfigEntryState,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import area_registry as ar, device_registry as dr
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    CLIENT_ID,
    MockConfigEntry,
    MockUser,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
)
from pytest_homeassistant_custom_component.typing import (
    ClientSessionGenerator,
    MockHAClientWebSocket,
    WebSocketGenerator,
)

from custom_components.local_web_ui import hub as hub_module
from custom_components.local_web_ui.config_flow import HUB_DEFAULTS
from custom_components.local_web_ui.const import (
    CONF_DEVICE_ID,
    CONF_DISCOVERY,
    CONF_ICON,
    CONF_KIND,
    CONF_LINK_DEVICE_PAGES,
    CONF_MODE,
    CONF_PASSWORD,
    CONF_SHOW_IN_SIDEBAR,
    CONF_TOKEN,
    CONF_TOKEN_HEADER,
    CONF_URL,
    CONF_USERNAME,
    CONF_USERS,
    CONF_VERIFY_SSL,
    CONF_VISIT_LINK,
    DOMAIN,
    HUB_UNIQUE_ID,
    IDENTITY_PATH,
    KIND_HUB,
    KIND_VIEW,
    MAX_WEBSOCKETS_PER_SESSION,
    MODE_ISOLATED,
    MODE_TRUSTED,
    SESSION_MAX_AGE,
    SESSION_TTL,
    VISIT_DEFAULT,
    VISIT_DEVICE,
    VISIT_HERE,
)
from custom_components.local_web_ui.hub import LocalWebUiHub, device_unique_id

OWNER_DOMAIN = "fake_ws_devices"
PORCH_URL = "http://192.168.1.50/"
GARAGE_URL = "http://192.168.1.70/"
KITCHEN_URL = "http://wled-kitchen.local/settings?page=1"
PRINTER_URL = "http://192.168.1.60:8080/"
ROUTER_URL = "http://192.168.1.1:8080/admin?tab=wifi"
KITCHEN_MAC = "aa:bb:cc:dd:ee:01"

# Web UI entries: the view id is the entry id
ROUTER_ID = "router"
PRINTER_VIEW_ID = "printer"
KITCHEN_VIEW_ID = "kitchen"
HUB_ID = "hub_entry"

VIEW_KEYS = {
    "view_id",
    "entry_id",
    "name",
    "subtitle",
    "url",
    "mode",
    "source",
    "device_id",
    "area",
    "icon",
    "show_in_sidebar",
    "device_link",
    "linked_device_id",
    "users",
}

ALL_COMMANDS: list[dict[str, Any]] = [
    {"type": f"{DOMAIN}/views"},
    {"type": f"{DOMAIN}/session", "view_id": ROUTER_ID},
    {"type": f"{DOMAIN}/clear_site_data", "view_id": ROUTER_ID},
]
COMMAND_IDS = [c["type"].split("/", 1)[1] for c in ALL_COMMANDS]

TOKEN_URL = re.compile(
    r"^/api/local_web_ui/(?P<view>[^/]+)/(?P<token>[A-Za-z0-9_-]{43})(?P<rest>/.*)$"
)

# What a browser may hold for Home Assistant's own origin: a reverse proxy's Basic
# auth and an SSO cookie. Neither may ever reach a device.
BROWSER_CREDENTIALS = {
    "Authorization": "Basic cmV2ZXJzZTpwcm94eQ==",
    "Cookie": "ha_sso=browser-secret",
}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def link_for(view_id: str) -> str:
    return f"homeassistant://local-web-ui/{view_id}"


def link_state(enabled: bool, active: bool, choice: str = VISIT_DEFAULT) -> dict[str, Any]:
    """The device_link part of a view, as the panel gets it."""
    return {"enabled": enabled, "choice": choice, "active": active}


def hub_config_entry(options: dict[str, Any] | None = None) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        version=2,
        minor_version=3,
        entry_id=HUB_ID,
        title="Local Web UIs",
        data={CONF_KIND: KIND_HUB},
        options={**HUB_DEFAULTS, **(options or {})},
        unique_id=HUB_UNIQUE_ID,
    )


def manual_entry(entry_id: str, title: str, url: str, **options: Any) -> MockConfigEntry:
    """A web UI added by URL."""
    return MockConfigEntry(
        domain=DOMAIN,
        version=2,
        minor_version=3,
        entry_id=entry_id,
        title=title,
        data={CONF_KIND: KIND_VIEW},
        options={
            CONF_URL: url,
            CONF_MODE: MODE_ISOLATED,
            CONF_VERIFY_SSL: True,
            CONF_SHOW_IN_SIDEBAR: False,
            **options,
        },
    )


def device_entry(
    entry_id: str, title: str, device: dr.DeviceEntry, **options: Any
) -> MockConfigEntry:
    """The web UI of a device, as added from a discovery."""
    return MockConfigEntry(
        domain=DOMAIN,
        version=2,
        minor_version=3,
        entry_id=entry_id,
        title=title,
        source=SOURCE_INTEGRATION_DISCOVERY,
        unique_id=device_unique_id(device.id),
        data={CONF_KIND: KIND_VIEW, CONF_DEVICE_ID: device.id},
        options={CONF_MODE: MODE_ISOLATED, CONF_VERIFY_SSL: False, **options},
    )


@pytest.fixture
async def http(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, "http", {})


@pytest.fixture
def owner(hass: HomeAssistant) -> MockConfigEntry:
    """Config entry of the integration that owns the devices (think ESPHome)."""
    entry = MockConfigEntry(domain=OWNER_DOMAIN, title="Fake devices")
    entry.add_to_hass(hass)
    return entry


def add_device(
    hass: HomeAssistant,
    owner: MockConfigEntry,
    key: str,
    url: str | None,
    name: str,
    **kwargs: Any,
) -> dr.DeviceEntry:
    return dr.async_get(hass).async_get_or_create(
        config_entry_id=owner.entry_id,
        identifiers={(OWNER_DOMAIN, key)},
        name=name,
        configuration_url=url,
        **kwargs,
    )


def url_of(hass: HomeAssistant, device_id: str) -> str | None:
    device = dr.async_get(hass).async_get(device_id)
    assert device is not None
    return device.configuration_url


async def setup_entries(hass: HomeAssistant, *entries: MockConfigEntry) -> None:
    """Set up entries; the first call sets up the integration with all added ones."""
    for entry in entries:
        entry.add_to_hass(hass)
    if DOMAIN not in hass.config.components:
        assert await async_setup_component(hass, DOMAIN, {})
    else:
        for entry in entries:
            assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    for entry in entries:
        assert entry.state is ConfigEntryState.LOADED, entry.title


async def unload_all(hass: HomeAssistant) -> None:
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


def hub_of(hass: HomeAssistant) -> LocalWebUiHub:
    return hass.data[DOMAIN]


def discovery_flows(hass: HomeAssistant) -> list[dict[str, Any]]:
    return list(
        hass.config_entries.flow.async_progress_by_handler(
            DOMAIN, match_context={"source": SOURCE_INTEGRATION_DISCOVERY}
        )
    )


def flow_for(hass: HomeAssistant, device_id: str) -> dict[str, Any]:
    return next(
        flow
        for flow in discovery_flows(hass)
        if flow["context"]["unique_id"] == device_unique_id(device_id)
    )


async def ws_call(client: MockHAClientWebSocket, **msg: Any) -> dict[str, Any]:
    await client.send_json_auto_id(msg)
    response = await client.receive_json()
    assert response["type"] == "result"
    return response


async def ws_ok(client: MockHAClientWebSocket, **msg: Any) -> Any:
    response = await ws_call(client, **msg)
    assert response["success"], response
    return response["result"]


async def ws_error(client: MockHAClientWebSocket, **msg: Any) -> dict[str, Any]:
    response = await ws_call(client, **msg)
    assert not response["success"], response
    return response["error"]


async def list_views(client: MockHAClientWebSocket) -> dict[str, dict[str, Any]]:
    result = await ws_ok(client, type=f"{DOMAIN}/views")
    return {view["view_id"]: view for view in result["views"]}


@dataclass
class Login:
    """A Home Assistant login: a user, its refresh token and an access token."""

    user: MockUser
    refresh_token: RefreshToken
    access_token: str


async def create_admin_login(hass: HomeAssistant, name: str) -> Login:
    """A second admin user with a login of its own."""
    group = await hass.auth.async_get_group(GROUP_ID_ADMIN)
    user = MockUser(name=name, groups=[group]).add_to_hass(hass)
    credential = Credentials(
        id=f"mock-{name}-credential-id",
        auth_provider_type="homeassistant",
        auth_provider_id=None,
        data={"username": name},
        is_new=False,
    )
    user.credentials.append(credential)
    refresh_token = await hass.auth.async_create_refresh_token(
        user, CLIENT_ID, credential=credential
    )
    return Login(user, refresh_token, hass.auth.async_create_access_token(refresh_token))


async def wait_until(condition: Callable[[], bool]) -> None:
    """Let the event loop run until condition holds, for at most 5 seconds."""
    for _ in range(500):
        if condition():
            return
        await asyncio.sleep(0.01)
    pytest.fail("Condition not reached within 5 seconds")


class FakeClock:
    """Stands in for the time module inside hub.py (sessions use monotonic time)."""

    def __init__(self) -> None:
        self.now = 10_000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock()
    monkeypatch.setattr(hub_module, "time", fake)
    return fake


@dataclass
class Home:
    """Devices, an area, the hub entry and three web UI entries.

    Router: added by URL. Printer and kitchen: web UIs of devices. Porch and
    garage: local web pages still offered through discovery. Cloud: not local.
    """

    hub: MockConfigEntry
    router: MockConfigEntry
    printer_entry: MockConfigEntry
    kitchen_entry: MockConfigEntry
    porch: dr.DeviceEntry
    garage: dr.DeviceEntry
    kitchen: dr.DeviceEntry
    printer: dr.DeviceEntry
    cloud: dr.DeviceEntry
    bare: dr.DeviceEntry


async def build_home(
    hass: HomeAssistant,
    owner: MockConfigEntry,
    hub_options: dict[str, Any] | None = None,
    *,
    with_hub: bool = True,
) -> Home:
    registry = dr.async_get(hass)
    porch = add_device(hass, owner, "porch", PORCH_URL, "Porch light")
    area = ar.async_get(hass).async_create("Porch")
    registry.async_update_device(porch.id, area_id=area.id)
    garage = add_device(hass, owner, "garage", GARAGE_URL, "Garage door")
    kitchen = add_device(
        hass,
        owner,
        "kitchen",
        KITCHEN_URL,
        "Kitchen WLED",
        connections={(dr.CONNECTION_NETWORK_MAC, KITCHEN_MAC)},
    )
    printer = add_device(hass, owner, "printer", PRINTER_URL, "Printer")
    office = ar.async_get(hass).async_create("Office")
    registry.async_update_device(printer.id, area_id=office.id)
    cloud = add_device(hass, owner, "cloud", "https://example.com/device", "Cloud thing")
    bare = add_device(hass, owner, "bare", None, "No UI")

    hub = hub_config_entry(hub_options)
    router = manual_entry(
        ROUTER_ID,
        "Router",
        ROUTER_URL,
        **{
            CONF_MODE: MODE_TRUSTED,
            CONF_VERIFY_SSL: False,
            CONF_SHOW_IN_SIDEBAR: True,
            CONF_ICON: "mdi:router-wireless",
            CONF_USERNAME: "rootuser",
            CONF_PASSWORD: "hunter2",
            CONF_TOKEN_HEADER: "X-Auth-Token",
            CONF_TOKEN: "tok3n-secret",
        },
    )
    printer_entry = device_entry(PRINTER_VIEW_ID, "Office printer", printer)
    kitchen_entry = device_entry(KITCHEN_VIEW_ID, "Kitchen WLED", kitchen)
    entries = [router, printer_entry, kitchen_entry]
    await setup_entries(hass, *([hub, *entries] if with_hub else entries))
    return Home(
        hub,
        router,
        printer_entry,
        kitchen_entry,
        porch,
        garage,
        registry.async_get(kitchen.id) or kitchen,
        registry.async_get(printer.id) or printer,
        cloud,
        bare,
    )


@pytest.fixture
async def home(hass: HomeAssistant, http: None, owner: MockConfigEntry) -> Home:
    return await build_home(hass, owner, {CONF_LINK_DEVICE_PAGES: True})


@pytest.fixture
async def ws(home: Home, hass_ws_client: WebSocketGenerator) -> MockHAClientWebSocket:
    return await hass_ws_client()


# ---------------------------------------------------------------------------
# local_web_ui/views
# ---------------------------------------------------------------------------


async def test_views_json(hass: HomeAssistant, home: Home, ws: MockHAClientWebSocket) -> None:
    result = await ws_ok(ws, type=f"{DOMAIN}/views")
    assert set(result) == {
        "views",
        "discovered",
        "discovery",
        "link_device_pages",
        "hub_entry_id",
    }
    assert result["discovery"] is True
    assert result["link_device_pages"] is True
    assert result["hub_entry_id"] == HUB_ID
    # The porch and the garage wait to be added; the cloud device is not local, and
    # the printer and kitchen have entries
    assert result["discovered"] == 2
    assert {flow["context"]["unique_id"] for flow in discovery_flows(hass)} == {
        device_unique_id(home.porch.id),
        device_unique_id(home.garage.id),
    }

    views = {view["view_id"]: view for view in result["views"]}
    # Only web UI entries are views: not the hub, not discovered devices
    assert set(views) == {ROUTER_ID, PRINTER_VIEW_ID, KITCHEN_VIEW_ID}
    for view in views.values():
        assert set(view) == VIEW_KEYS

    hub = hub_of(hass)
    assert views[ROUTER_ID] == {
        "view_id": ROUTER_ID,
        "entry_id": ROUTER_ID,
        "name": "Router",
        "subtitle": "192.168.1.1",
        "url": ROUTER_URL,
        "mode": MODE_TRUSTED,
        "source": "manual",
        "device_id": None,
        "area": None,
        "icon": "mdi:router-wireless",
        "show_in_sidebar": True,
        "device_link": None,
        "linked_device_id": hub.linked_device_id(ROUTER_ID),
        "users": [],
    }
    assert views[ROUTER_ID]["linked_device_id"] is not None
    # Credentials never reach the panel
    assert "hunter2" not in json.dumps(result)
    assert "rootuser" not in json.dumps(result)

    assert views[PRINTER_VIEW_ID] == {
        "view_id": PRINTER_VIEW_ID,
        "entry_id": PRINTER_VIEW_ID,
        "name": "Office printer",
        "subtitle": "192.168.1.60",
        "url": PRINTER_URL,
        "mode": MODE_ISOLATED,
        "source": "device",
        "device_id": home.printer.id,
        "area": "Office",
        "icon": None,
        "show_in_sidebar": False,
        "device_link": link_state(enabled=True, active=True),
        "linked_device_id": hub.linked_device_id(PRINTER_VIEW_ID),
        "users": [],
    }
    assert url_of(hass, home.printer.id) == link_for(PRINTER_VIEW_ID)

    kitchen = views[KITCHEN_VIEW_ID]
    assert kitchen["url"] == KITCHEN_URL
    assert kitchen["area"] is None
    assert kitchen["subtitle"] == "wled-kitchen.local"
    assert kitchen["source"] == "device"
    assert kitchen["device_link"] == link_state(enabled=True, active=True)


async def test_views_linked_device_is_the_entrys_own_device(
    hass: HomeAssistant, home: Home, ws: MockHAClientWebSocket
) -> None:
    registry = dr.async_get(hass)
    views = await list_views(ws)
    targets = {
        ROUTER_ID: None,
        PRINTER_VIEW_ID: home.printer.id,
        KITCHEN_VIEW_ID: home.kitchen.id,
    }
    titles = {
        ROUTER_ID: "Router",
        PRINTER_VIEW_ID: "Office printer",
        KITCHEN_VIEW_ID: "Kitchen WLED",
    }
    linked_ids = set()
    for view_id, target in targets.items():
        linked_id = views[view_id]["linked_device_id"]
        assert linked_id is not None
        assert linked_id != target
        linked_ids.add(linked_id)
        device = registry.async_get(linked_id)
        assert device is not None
        assert device.config_entries == {view_id}
        assert (DOMAIN, view_id) in device.identifiers
        assert device.name == f"{titles[view_id]} web UI"
        assert device.configuration_url == link_for(view_id)
    assert len(linked_ids) == 3
    # The target devices are untouched apart from their "Visit" link
    printer = registry.async_get(home.printer.id)
    assert printer is not None
    assert printer.name == "Printer"
    assert printer.config_entries == {home.printer.primary_config_entry}


@pytest.mark.parametrize(
    ("options", "discovery", "link", "discovered"),
    [
        ({}, True, False, 2),
        ({CONF_DISCOVERY: True, CONF_LINK_DEVICE_PAGES: False}, True, False, 2),
        ({CONF_DISCOVERY: False, CONF_LINK_DEVICE_PAGES: True}, False, True, 0),
        ({CONF_DISCOVERY: False, CONF_LINK_DEVICE_PAGES: False}, False, False, 0),
    ],
)
async def test_views_reports_hub_options(
    hass: HomeAssistant,
    http: None,
    owner: MockConfigEntry,
    hass_ws_client: WebSocketGenerator,
    options: dict[str, Any],
    discovery: bool,
    link: bool,
    discovered: int,
) -> None:
    home = await build_home(hass, owner, options)
    ws = await hass_ws_client()
    result = await ws_ok(ws, type=f"{DOMAIN}/views")
    assert result["discovery"] is discovery
    assert result["link_device_pages"] is link
    assert result["discovered"] == discovered
    assert result["hub_entry_id"] == HUB_ID

    views = {view["view_id"]: view for view in result["views"]}
    assert set(views) == {ROUTER_ID, PRINTER_VIEW_ID, KITCHEN_VIEW_ID}
    assert views[PRINTER_VIEW_ID]["device_link"] == link_state(enabled=link, active=link)
    assert url_of(hass, home.printer.id) == (link_for(PRINTER_VIEW_ID) if link else PRINTER_URL)


async def test_views_follow_hub_option_changes(
    hass: HomeAssistant, home: Home, ws: MockHAClientWebSocket
) -> None:
    hub = hub_of(hass)
    hass.config_entries.async_update_entry(
        home.hub,
        options={**home.hub.options, CONF_DISCOVERY: False, CONF_LINK_DEVICE_PAGES: False},
    )
    await hass.async_block_till_done()
    assert hub_of(hass) is hub
    result = await ws_ok(ws, type=f"{DOMAIN}/views")
    # Turning discovery off drops the pending discoveries
    assert result["discovery"] is False
    assert result["discovered"] == 0
    assert result["link_device_pages"] is False
    views = {view["view_id"]: view for view in result["views"]}
    assert views[PRINTER_VIEW_ID]["device_link"] == link_state(enabled=False, active=False)
    assert url_of(hass, home.printer.id) == PRINTER_URL

    hass.config_entries.async_update_entry(
        home.hub,
        options={**home.hub.options, CONF_DISCOVERY: True, CONF_LINK_DEVICE_PAGES: True},
    )
    await hass.async_block_till_done()
    result = await ws_ok(ws, type=f"{DOMAIN}/views")
    assert result["discovered"] == 2
    views = {view["view_id"]: view for view in result["views"]}
    assert views[PRINTER_VIEW_ID]["device_link"] == link_state(enabled=True, active=True)
    assert url_of(hass, home.printer.id) == link_for(PRINTER_VIEW_ID)


async def test_views_discovered_counts_pending_discoveries(
    hass: HomeAssistant, home: Home, ws: MockHAClientWebSocket
) -> None:
    """Adding or ignoring a discovered device takes it off the count."""
    assert (await ws_ok(ws, type=f"{DOMAIN}/views"))["discovered"] == 2

    result = await hass.config_entries.flow.async_configure(
        flow_for(hass, home.porch.id)["flow_id"], {}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    porch_entry = result["result"]
    result = await ws_ok(ws, type=f"{DOMAIN}/views")
    assert result["discovered"] == 1
    views = {view["view_id"]: view for view in result["views"]}
    # The view id is the new entry's id
    porch = views[porch_entry.entry_id]
    assert porch["entry_id"] == porch_entry.entry_id
    assert porch["name"] == "Porch light"
    assert porch["source"] == "device"
    assert porch["device_id"] == home.porch.id
    assert porch["url"] == PORCH_URL
    assert porch["area"] == "Porch"
    assert porch["mode"] == MODE_ISOLATED
    assert porch["device_link"] == link_state(enabled=True, active=True)
    assert url_of(hass, home.porch.id) == link_for(porch_entry.entry_id)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_IGNORE},
        data={"unique_id": device_unique_id(home.garage.id), "title": "Garage door"},
    )
    await hass.async_block_till_done()
    result = await ws_ok(ws, type=f"{DOMAIN}/views")
    assert result["discovered"] == 0
    # An ignored discovery is not a web UI
    assert len(result["views"]) == 4
    assert home.garage.id not in {view["device_id"] for view in result["views"]}


async def test_views_include_manual_entries_added_by_flow(
    hass: HomeAssistant, home: Home, ws: MockHAClientWebSocket
) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["step_id"] == "web_ui"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            "name": "NAS",
            CONF_URL: "http://192.168.1.5:5000/",
            CONF_MODE: MODE_ISOLATED,
            "trusted_acknowledged": False,
            CONF_VERIFY_SSL: True,
            CONF_SHOW_IN_SIDEBAR: False,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    entry_id = result["result"].entry_id
    views = await list_views(ws)
    assert views[entry_id] == {
        "view_id": entry_id,
        "entry_id": entry_id,
        "name": "NAS",
        "subtitle": "192.168.1.5",
        "url": "http://192.168.1.5:5000/",
        "mode": MODE_ISOLATED,
        "source": "manual",
        "device_id": None,
        "area": None,
        "icon": None,
        "show_in_sidebar": False,
        "device_link": None,
        "linked_device_id": hub_of(hass).linked_device_id(entry_id),
        "users": [],
    }


async def test_views_follow_entry_changes_in_place(
    hass: HomeAssistant, home: Home, ws: MockHAClientWebSocket
) -> None:
    hub = hub_of(hass)
    first = await ws_ok(ws, type=f"{DOMAIN}/session", view_id=ROUTER_ID)
    hass.config_entries.async_update_entry(
        home.router,
        title="Main router",
        options={**home.router.options, CONF_MODE: MODE_ISOLATED, CONF_ICON: "mdi:wifi"},
    )
    await hass.async_block_till_done()
    assert hub_of(hass) is hub
    router = (await list_views(ws))[ROUTER_ID]
    assert router["name"] == "Main router"
    assert router["mode"] == MODE_ISOLATED
    assert router["icon"] == "mdi:wifi"
    device = dr.async_get(hass).async_get(router["linked_device_id"])
    assert device is not None
    assert device.name == "Main router web UI"
    # Applied without a reload: the open session keeps working
    again = await ws_ok(ws, type=f"{DOMAIN}/session", view_id=ROUTER_ID, token=first["token"])
    assert again["token"] == first["token"]
    assert again["view"]["name"] == "Main router"


@pytest.mark.parametrize("link_default", [True, False])
@pytest.mark.parametrize("visit_link", [None, VISIT_DEFAULT, VISIT_DEVICE, VISIT_HERE])
async def test_views_device_link_follows_visit_link_option(
    hass: HomeAssistant,
    http: None,
    owner: MockConfigEntry,
    hass_ws_client: WebSocketGenerator,
    link_default: bool,
    visit_link: str | None,
) -> None:
    home = await build_home(hass, owner, {CONF_LINK_DEVICE_PAGES: link_default})
    ws = await hass_ws_client()
    options = dict(home.printer_entry.options)
    if visit_link is not None:
        options[CONF_VISIT_LINK] = visit_link
    hass.config_entries.async_update_entry(home.printer_entry, options=options)
    await hass.async_block_till_done()

    effective = visit_link == VISIT_HERE or (link_default and visit_link != VISIT_DEVICE)
    views = await list_views(ws)
    assert views[PRINTER_VIEW_ID]["device_link"] == link_state(
        enabled=effective, active=effective, choice=visit_link or VISIT_DEFAULT
    )
    assert url_of(hass, home.printer.id) == (
        link_for(PRINTER_VIEW_ID) if effective else PRINTER_URL
    )
    # Other web UIs keep following the hub's option
    assert views[KITCHEN_VIEW_ID]["device_link"] == link_state(
        enabled=link_default, active=link_default
    )
    assert views[ROUTER_ID]["device_link"] is None


async def test_views_device_link_inactive_when_device_url_changed(
    hass: HomeAssistant, home: Home, ws: MockHAClientWebSocket
) -> None:
    """active tells whether the device's link really points here right now."""
    hub = hub_of(hass)
    # Written behind the hub's back, as if the registry event were not handled yet
    hub._writing += 1
    try:
        dr.async_get(hass).async_update_device(home.printer.id, configuration_url=PRINTER_URL)
        views = await list_views(ws)
    finally:
        hub._writing -= 1
    assert views[PRINTER_VIEW_ID]["device_link"] == link_state(enabled=True, active=False)


async def test_views_skip_web_uis_whose_device_has_no_local_page(
    hass: HomeAssistant, home: Home, ws: MockHAClientWebSocket
) -> None:
    registry = dr.async_get(hass)
    registry.async_update_device(home.kitchen.id, disabled_by=dr.DeviceEntryDisabler.USER)
    await hass.async_block_till_done()
    views = await list_views(ws)
    # The entry stays, but there is nothing to open
    assert home.kitchen_entry.state is ConfigEntryState.LOADED
    assert KITCHEN_VIEW_ID not in views
    assert PRINTER_VIEW_ID in views
    error = await ws_error(ws, type=f"{DOMAIN}/session", view_id=KITCHEN_VIEW_ID)
    assert error["code"] == "not_found"

    registry.async_update_device(home.kitchen.id, disabled_by=None)
    await hass.async_block_till_done()
    assert KITCHEN_VIEW_ID in await list_views(ws)

    registry.async_update_device(home.printer.id, configuration_url="https://example.com/p")
    await hass.async_block_till_done()
    assert PRINTER_VIEW_ID not in await list_views(ws)


async def test_views_without_hub_entry(
    hass: HomeAssistant,
    http: None,
    owner: MockConfigEntry,
    hass_ws_client: WebSocketGenerator,
) -> None:
    home = await build_home(hass, owner, with_hub=False)
    ws = await hass_ws_client()
    result = await ws_ok(ws, type=f"{DOMAIN}/views")
    assert result["hub_entry_id"] is None
    assert result["discovery"] is False
    assert result["discovered"] == 0
    assert result["link_device_pages"] is False
    views = {view["view_id"]: view for view in result["views"]}
    assert set(views) == {ROUTER_ID, PRINTER_VIEW_ID, KITCHEN_VIEW_ID}
    assert views[PRINTER_VIEW_ID]["device_link"] == link_state(enabled=False, active=False)
    assert url_of(hass, home.printer.id) == PRINTER_URL


async def test_views_not_loaded_before_any_entry(
    hass: HomeAssistant, http: None, hass_ws_client: WebSocketGenerator
) -> None:
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()
    ws = await hass_ws_client()
    for command in ALL_COMMANDS:
        error = await ws_error(ws, **command)
        assert error["code"] == "not_loaded", command


async def test_views_until_the_last_entry_is_unloaded(
    hass: HomeAssistant, home: Home, ws: MockHAClientWebSocket
) -> None:
    config_entries = hass.config_entries
    assert await config_entries.async_unload(home.hub.entry_id)
    await hass.async_block_till_done()
    # Web UI entries alone keep it working, with the hub's defaults
    result = await ws_ok(ws, type=f"{DOMAIN}/views")
    assert result["hub_entry_id"] is None
    assert result["discovery"] is False
    assert result["discovered"] == 0
    assert len(result["views"]) == 3

    assert await config_entries.async_unload(home.router.entry_id)
    await hass.async_block_till_done()
    assert set(await list_views(ws)) == {PRINTER_VIEW_ID, KITCHEN_VIEW_ID}
    assert await config_entries.async_unload(home.printer_entry.entry_id)
    await hass.async_block_till_done()
    assert set(await list_views(ws)) == {KITCHEN_VIEW_ID}

    assert await config_entries.async_unload(home.kitchen_entry.entry_id)
    await hass.async_block_till_done()
    error = await ws_error(ws, type=f"{DOMAIN}/views")
    assert error["code"] == "not_loaded"

    # And back
    assert await config_entries.async_setup(home.router.entry_id)
    await hass.async_block_till_done()
    result = await ws_ok(ws, type=f"{DOMAIN}/views")
    assert [view["view_id"] for view in result["views"]] == [ROUTER_ID]
    assert result["hub_entry_id"] is None


# ---------------------------------------------------------------------------
# local_web_ui/session
# ---------------------------------------------------------------------------


async def test_session_create(hass: HomeAssistant, home: Home, ws: MockHAClientWebSocket) -> None:
    result = await ws_ok(ws, type=f"{DOMAIN}/session", view_id=ROUTER_ID)
    assert set(result) == {"token", "url", "view", "expires_in"}
    token = result["token"]
    assert result["url"] == f"/api/local_web_ui/{ROUTER_ID}/{token}/admin?tab=wifi"
    match = TOKEN_URL.match(result["url"])
    assert match is not None
    assert match["view"] == ROUTER_ID
    assert match["token"] == token
    assert result["expires_in"] == SESSION_TTL
    # The same JSON as in the list
    assert result["view"] == (await list_views(ws))[ROUTER_ID]

    # Each call without a token makes a new session
    again = await ws_ok(ws, type=f"{DOMAIN}/session", view_id=ROUTER_ID)
    assert again["token"] != token


async def test_session_url_for_device_web_ui_keeps_entry_path_and_query(
    hass: HomeAssistant, home: Home, ws: MockHAClientWebSocket
) -> None:
    result = await ws_ok(ws, type=f"{DOMAIN}/session", view_id=KITCHEN_VIEW_ID)
    assert result["url"] == f"/api/local_web_ui/{KITCHEN_VIEW_ID}/{result['token']}/settings?page=1"
    assert result["view"]["source"] == "device"

    result = await ws_ok(ws, type=f"{DOMAIN}/session", view_id=PRINTER_VIEW_ID)
    assert result["url"] == f"/api/local_web_ui/{PRINTER_VIEW_ID}/{result['token']}/"


async def test_session_extend_returns_same_token(
    hass: HomeAssistant, home: Home, ws: MockHAClientWebSocket, clock: FakeClock
) -> None:
    first = await ws_ok(ws, type=f"{DOMAIN}/session", view_id=ROUTER_ID)
    token = first["token"]

    # Keepalives well within the TTL extend the same session...
    for _ in range(3):
        clock.now += SESSION_TTL * 0.8
        result = await ws_ok(ws, type=f"{DOMAIN}/session", view_id=ROUTER_ID, token=token)
        assert result["token"] == token
        assert result["url"] == first["url"]
        assert result["expires_in"] == SESSION_TTL
    # ...which by now has lived far longer than a single TTL
    session = hub_of(hass).sessions.touch(token, ROUTER_ID)
    assert session is not None

    # Once expired, the token is not revived: a fresh session replaces it
    clock.now += SESSION_TTL + 1
    result = await ws_ok(ws, type=f"{DOMAIN}/session", view_id=ROUTER_ID, token=token)
    assert result["token"] != token
    assert hub_of(hass).sessions.touch(token, ROUTER_ID) is None


async def test_session_has_an_absolute_lifetime(
    hass: HomeAssistant, home: Home, ws: MockHAClientWebSocket, clock: FakeClock
) -> None:
    """Keepalives extend a session, but never past SESSION_MAX_AGE after it was created."""
    first = await ws_ok(ws, type=f"{DOMAIN}/session", view_id=ROUTER_ID)
    token = first["token"]
    sessions = hub_of(hass).sessions
    session = sessions.get(token)
    assert session is not None
    end = session.created + SESSION_MAX_AGE

    step = SESSION_TTL * 0.9
    while clock.now + step < end - 10:
        clock.now += step
        result = await ws_ok(ws, type=f"{DOMAIN}/session", view_id=ROUTER_ID, token=token)
        assert result["token"] == token
    # The last keepalive cannot move the end past the absolute limit
    clock.now = end - 10
    result = await ws_ok(ws, type=f"{DOMAIN}/session", view_id=ROUTER_ID, token=token)
    assert result["token"] == token
    assert session.expires == end

    clock.now = end + 1
    assert sessions.touch(token, ROUTER_ID) is None
    result = await ws_ok(ws, type=f"{DOMAIN}/session", view_id=ROUTER_ID, token=token)
    assert result["token"] != token
    assert sessions.get(token) is None


async def test_session_survives_entry_reload(
    hass: HomeAssistant, home: Home, ws: MockHAClientWebSocket
) -> None:
    """Open views keep working when their entry or the hub reloads."""
    first = await ws_ok(ws, type=f"{DOMAIN}/session", view_id=ROUTER_ID)
    for entry in (home.router, home.hub):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        result = await ws_ok(ws, type=f"{DOMAIN}/session", view_id=ROUTER_ID, token=first["token"])
        assert result["token"] == first["token"]


@pytest.mark.parametrize("how", ["disable", "remove"])
async def test_session_ends_when_its_entry_is_disabled_or_removed(
    hass: HomeAssistant, home: Home, ws: MockHAClientWebSocket, how: str
) -> None:
    router = await ws_ok(ws, type=f"{DOMAIN}/session", view_id=ROUTER_ID)
    printer = await ws_ok(ws, type=f"{DOMAIN}/session", view_id=PRINTER_VIEW_ID)
    sessions = hub_of(hass).sessions
    if how == "disable":
        assert await hass.config_entries.async_set_disabled_by(ROUTER_ID, ConfigEntryDisabler.USER)
    else:
        assert await hass.config_entries.async_remove(ROUTER_ID)
    await hass.async_block_till_done()
    assert sessions.get(router["token"]) is None
    error = await ws_error(ws, type=f"{DOMAIN}/session", view_id=ROUTER_ID)
    assert error["code"] == "not_found"
    # Other web UIs are not affected
    assert sessions.get(printer["token"]) is not None
    again = await ws_ok(
        ws, type=f"{DOMAIN}/session", view_id=PRINTER_VIEW_ID, token=printer["token"]
    )
    assert again["token"] == printer["token"]


async def test_session_unknown_token_creates_new_session(
    hass: HomeAssistant, home: Home, ws: MockHAClientWebSocket
) -> None:
    result = await ws_ok(ws, type=f"{DOMAIN}/session", view_id=ROUTER_ID, token="made-up")
    assert result["token"] != "made-up"
    assert TOKEN_URL.match(result["url"])


async def test_session_token_of_other_view_is_not_reused(
    hass: HomeAssistant, home: Home, ws: MockHAClientWebSocket
) -> None:
    router = await ws_ok(ws, type=f"{DOMAIN}/session", view_id=ROUTER_ID)
    printer = await ws_ok(
        ws, type=f"{DOMAIN}/session", view_id=PRINTER_VIEW_ID, token=router["token"]
    )
    assert printer["token"] != router["token"]
    assert printer["url"] == f"/api/local_web_ui/{PRINTER_VIEW_ID}/{printer['token']}/"
    sessions = hub_of(hass).sessions
    # The new session is bound to the printer, and the router's is left alone
    assert sessions.touch(printer["token"], PRINTER_VIEW_ID) is not None
    assert sessions.touch(printer["token"], ROUTER_ID) is None
    assert sessions.touch(router["token"], ROUTER_ID) is not None
    assert sessions.touch(router["token"], PRINTER_VIEW_ID) is None


async def test_session_token_of_other_user_is_not_reused(
    hass: HomeAssistant,
    home: Home,
    ws: MockHAClientWebSocket,
    hass_ws_client: WebSocketGenerator,
    hass_admin_user: MockUser,
    clock: FakeClock,
) -> None:
    mine = await ws_ok(ws, type=f"{DOMAIN}/session", view_id=ROUTER_ID)
    sessions = hub_of(hass).sessions
    my_session = sessions.get(mine["token"])
    assert my_session is not None
    expires = my_session.expires

    other = await create_admin_login(hass, "other")
    other_ws = await hass_ws_client(access_token=other.access_token)
    clock.now += SESSION_TTL * 0.8
    theirs = await ws_ok(other_ws, type=f"{DOMAIN}/session", view_id=ROUTER_ID, token=mine["token"])
    assert theirs["token"] != mine["token"]

    # Presenting someone else's token neither takes it over nor keeps it alive
    assert sessions.get(mine["token"]) is my_session
    assert my_session.user_id == hass_admin_user.id
    assert my_session.expires == expires
    fresh = sessions.get(theirs["token"])
    assert fresh is not None
    assert fresh.user_id == other.user.id
    assert fresh.refresh_token_id == other.refresh_token.id

    # And the other way round
    their_expires = fresh.expires
    back = await ws_ok(ws, type=f"{DOMAIN}/session", view_id=ROUTER_ID, token=theirs["token"])
    assert back["token"] not in (theirs["token"], mine["token"])
    assert fresh.expires == their_expires

    # My session was not extended by the other user's request: it runs out on time
    clock.now += SESSION_TTL * 0.3
    assert sessions.touch(mine["token"], ROUTER_ID) is None
    assert sessions.touch(theirs["token"], ROUTER_ID) is not None


async def test_session_ends_when_its_login_is_revoked(
    hass: HomeAssistant,
    home: Home,
    ws: MockHAClientWebSocket,
    hass_ws_client: WebSocketGenerator,
) -> None:
    """Logging out (removing the refresh token) ends the sessions made with that login."""
    other = await create_admin_login(hass, "other")
    other_ws = await hass_ws_client(access_token=other.access_token)
    theirs = [
        (await ws_ok(other_ws, type=f"{DOMAIN}/session", view_id=view_id))["token"]
        for view_id in (ROUTER_ID, PRINTER_VIEW_ID)
    ]
    # Sessions outlive the panel connection that asked for them
    await other_ws.close()
    mine = await ws_ok(ws, type=f"{DOMAIN}/session", view_id=ROUTER_ID)
    sessions = hub_of(hass).sessions
    assert all(sessions.get(token) is not None for token in theirs)

    hass.auth.async_remove_refresh_token(other.refresh_token)
    await hass.async_block_till_done()

    assert [sessions.get(token) for token in theirs] == [None, None]
    assert sessions.touch(theirs[0], ROUTER_ID) is None
    # Other logins are not affected
    assert sessions.touch(mine["token"], ROUTER_ID) is not None
    result = await ws_ok(ws, type=f"{DOMAIN}/session", view_id=ROUTER_ID, token=mine["token"])
    assert result["token"] == mine["token"]


@pytest.mark.parametrize("view_id", ["nope", "d_nope", "", HUB_ID])
async def test_session_unknown_view(
    hass: HomeAssistant, home: Home, ws: MockHAClientWebSocket, view_id: str
) -> None:
    error = await ws_error(ws, type=f"{DOMAIN}/session", view_id=view_id)
    assert error["code"] == "not_found"


async def test_session_for_devices_without_web_ui_entry_is_not_found(
    hass: HomeAssistant, home: Home, ws: MockHAClientWebSocket
) -> None:
    """Discovered devices, by any id, have no view until they are added."""
    for device in (home.porch, home.cloud, home.printer):
        for view_id in (device.id, f"d_{device.id}", device_unique_id(device.id)):
            error = await ws_error(ws, type=f"{DOMAIN}/session", view_id=view_id)
            assert error["code"] == "not_found", view_id


# ---------------------------------------------------------------------------
# admin only, not loaded
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("command", ALL_COMMANDS, ids=COMMAND_IDS)
async def test_commands_open_nothing_not_shared_with_the_user(
    hass: HomeAssistant,
    home: Home,
    hass_ws_client: WebSocketGenerator,
    hass_read_only_access_token: str,
    hass_read_only_user: MockUser,
    command: dict[str, Any],
) -> None:
    hub = hub_of(hass)
    view = hub.get_view(ROUTER_ID)
    assert view is not None
    hub.async_store_cookies(hass_read_only_user.id, view, ["sid=kept"], view.origin)
    entries = {e.entry_id: (e.title, dict(e.options)) for e in hass.config_entries.async_entries()}
    ws = await hass_ws_client(access_token=hass_read_only_access_token)
    if command["type"] == f"{DOMAIN}/views":
        assert await ws_ok(ws, **command) == {"views": []}
    else:
        error = await ws_error(ws, **command)
        assert error == {"code": "not_found", "message": "This web UI is not available to you"}
    await hass.async_block_till_done()
    # Nothing changed
    assert hub_of(hass) is hub
    assert not hub.sessions._sessions
    assert [m.value for m in hub.cookie_jar(hass_read_only_user.id, view)] == ["kept"]
    assert {
        e.entry_id: (e.title, dict(e.options)) for e in hass.config_entries.async_entries()
    } == entries


async def test_commands_open_nothing_for_a_plain_user_without_shares(
    hass: HomeAssistant,
    home: Home,
    hass_ws_client: WebSocketGenerator,
) -> None:
    """A regular (non-admin, non-read-only) user too, while nothing is shared with them."""
    group = await hass.auth.async_get_group(GROUP_ID_USER)
    assert group is not None
    user = MockUser(name="plain", groups=[group]).add_to_hass(hass)
    credential = Credentials(
        id="mock-plain-credential-id",
        auth_provider_type="homeassistant",
        auth_provider_id=None,
        data={"username": "plain"},
        is_new=False,
    )
    user.credentials.append(credential)
    refresh_token = await hass.auth.async_create_refresh_token(
        user, CLIENT_ID, credential=credential
    )
    assert not user.is_admin
    ws = await hass_ws_client(access_token=hass.auth.async_create_access_token(refresh_token))
    assert await ws_ok(ws, type=f"{DOMAIN}/views") == {"views": []}
    for command in ALL_COMMANDS[1:]:
        error = await ws_error(ws, **dict(command))
        assert error["code"] == "not_found", command
    assert not hub_of(hass).sessions._sessions


@pytest.mark.parametrize(
    "command",
    [
        {"type": f"{DOMAIN}/pin", "view_id": ROUTER_ID},
        {"type": f"{DOMAIN}/set_hidden", "view_id": "d_abc", "hidden": True},
        {"type": f"{DOMAIN}/set_device_link", "device_id": "abc", "enabled": False},
    ],
    ids=["pin", "set_hidden", "set_device_link"],
)
async def test_removed_commands_are_unknown(
    hass: HomeAssistant, home: Home, ws: MockHAClientWebSocket, command: dict[str, Any]
) -> None:
    error = await ws_error(ws, **command)
    assert error["code"] == "unknown_command"


@pytest.mark.parametrize("command", ALL_COMMANDS, ids=COMMAND_IDS)
async def test_commands_not_loaded(
    hass: HomeAssistant,
    home: Home,
    hass_ws_client: WebSocketGenerator,
    command: dict[str, Any],
) -> None:
    await unload_all(hass)
    assert not hub_of(hass).active
    ws = await hass_ws_client()
    error = await ws_error(ws, **command)
    assert error["code"] == "not_loaded"


async def test_commands_work_again_after_reload(
    hass: HomeAssistant, home: Home, ws: MockHAClientWebSocket
) -> None:
    await unload_all(hass)
    error = await ws_error(ws, type=f"{DOMAIN}/views")
    assert error["code"] == "not_loaded"
    for entry in (home.hub, home.router, home.printer_entry, home.kitchen_entry):
        assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    result = await ws_ok(ws, type=f"{DOMAIN}/views")
    assert {view["view_id"] for view in result["views"]} == {
        ROUTER_ID,
        PRINTER_VIEW_ID,
        KITCHEN_VIEW_ID,
    }
    assert result["hub_entry_id"] == HUB_ID
    assert result["discovered"] == 2
    await ws_ok(ws, type=f"{DOMAIN}/session", view_id=ROUTER_ID)


# ---------------------------------------------------------------------------
# diagnostics
# ---------------------------------------------------------------------------


async def test_diagnostics_hub_entry(
    hass: HomeAssistant, home: Home, hass_client: ClientSessionGenerator
) -> None:
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, home.hub)
    assert diagnostics == {
        "data": {CONF_KIND: KIND_HUB},
        "options": HUB_DEFAULTS | {CONF_LINK_DEVICE_PAGES: True},
        "web_uis": 3,
        # The devices whose "Visit" link points here now
        "device_page_links": sorted([home.printer.id, home.kitchen.id]),
        "identity_issuer": f"http://10.10.10.10:8123{IDENTITY_PATH}",
    }
    dumped = json.dumps(diagnostics)
    assert "hunter2" not in dumped
    assert "rootuser" not in dumped

    options = dict(home.printer_entry.options)
    options[CONF_VISIT_LINK] = VISIT_DEVICE
    hass.config_entries.async_update_entry(home.printer_entry, options=options)
    await hass.async_block_till_done()
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, home.hub)
    assert diagnostics["device_page_links"] == [home.kitchen.id]


async def test_diagnostics_manual_web_ui_redacts_credentials_and_query(
    hass: HomeAssistant, home: Home, hass_client: ClientSessionGenerator
) -> None:
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, home.router)
    dumped = json.dumps(diagnostics)
    assert "hunter2" not in dumped
    assert "rootuser" not in dumped
    assert "tok3n-secret" not in dumped
    assert "tab=wifi" not in dumped
    redacted_url = ROUTER_URL.partition("?")[0] + "?**REDACTED**"
    assert diagnostics["data"] == {CONF_KIND: KIND_VIEW}
    assert diagnostics["options"] == {
        CONF_URL: redacted_url,
        CONF_MODE: MODE_TRUSTED,
        CONF_VERIFY_SSL: False,
        CONF_SHOW_IN_SIDEBAR: True,
        CONF_ICON: "mdi:router-wireless",
        CONF_USERNAME: "**REDACTED**",
        CONF_PASSWORD: "**REDACTED**",
        CONF_TOKEN_HEADER: "X-Auth-Token",
        CONF_TOKEN: "**REDACTED**",
    }
    view = diagnostics["view"]
    assert view["url"] == redacted_url
    assert view["source"] == "manual"
    assert view["mode"] == MODE_TRUSTED
    assert set(view) == {
        "url",
        "source",
        "mode",
        "device_page_link",
        "identity_header",
        "identity_audience",
        "shared_with_users",
    }


async def test_diagnostics_manual_web_ui_has_no_device_page_link(
    hass: HomeAssistant, home: Home, hass_client: ClientSessionGenerator
) -> None:
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, home.router)
    assert diagnostics["view"]["device_page_link"] is None


async def test_diagnostics_device_web_ui(
    hass: HomeAssistant, home: Home, hass_client: ClientSessionGenerator
) -> None:
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, home.printer_entry)
    assert diagnostics == {
        "data": {CONF_KIND: KIND_VIEW, CONF_DEVICE_ID: home.printer.id},
        "options": {CONF_MODE: MODE_ISOLATED, CONF_VERIFY_SSL: False},
        "view": {
            "url": PRINTER_URL,
            "source": "device",
            "mode": MODE_ISOLATED,
            "device_page_link": True,
            "identity_header": None,
            "identity_audience": None,
            "shared_with_users": 0,
        },
    }

    # Credentials of a device web UI, and the query of its device's URL
    options = {
        **home.kitchen_entry.options,
        CONF_USERNAME: "admin",
        CONF_PASSWORD: "p4ssw0rd",
        CONF_VISIT_LINK: VISIT_DEVICE,
    }
    hass.config_entries.async_update_entry(home.kitchen_entry, options=options)
    await hass.async_block_till_done()
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, home.kitchen_entry)
    dumped = json.dumps(diagnostics)
    assert "p4ssw0rd" not in dumped
    assert "page=1" not in dumped
    assert diagnostics["options"][CONF_USERNAME] == "**REDACTED**"
    assert diagnostics["options"][CONF_PASSWORD] == "**REDACTED**"
    assert diagnostics["options"][CONF_VISIT_LINK] == VISIT_DEVICE
    assert diagnostics["view"] == {
        "url": "http://wled-kitchen.local/settings?**REDACTED**",
        "source": "device",
        "mode": MODE_ISOLATED,
        "device_page_link": False,
        "identity_header": None,
        "identity_audience": None,
        "shared_with_users": 0,
    }


async def test_diagnostics_device_web_ui_without_local_page(
    hass: HomeAssistant, home: Home, hass_client: ClientSessionGenerator
) -> None:
    dr.async_get(hass).async_update_device(home.printer.id, disabled_by=dr.DeviceEntryDisabler.USER)
    await hass.async_block_till_done()
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, home.printer_entry)
    assert diagnostics["view"] is None
    assert diagnostics["data"] == {CONF_KIND: KIND_VIEW, CONF_DEVICE_ID: home.printer.id}


async def test_diagnostics_never_contain_session_tokens_or_site_data(
    hass: HomeAssistant,
    home: Home,
    hass_client: ClientSessionGenerator,
    hass_ws_client: WebSocketGenerator,
    hass_admin_user: MockUser,
) -> None:
    ws = await hass_ws_client()
    session = await ws_ok(ws, type=f"{DOMAIN}/session", view_id=ROUTER_ID)
    hub = hub_of(hass)
    assert hub.async_apply_storage_write(
        hass_admin_user.id, PRINTER_VIEW_ID, "write-1", {"secret": "s3cr3t"}, clear=False
    )
    router = hub.get_view(ROUTER_ID)
    assert router is not None
    hub.async_store_cookies(
        hass_admin_user.id, router, ["sid=c00kie-value; HttpOnly"], router.origin
    )
    for entry in (home.hub, home.router, home.printer_entry, home.kitchen_entry):
        diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)
        dumped = json.dumps(diagnostics)
        assert session["token"] not in dumped
        assert "s3cr3t" not in dumped
        assert "c00kie-value" not in dumped
        assert "write-1" not in dumped


# ---------------------------------------------------------------------------
# local_web_ui/clear_site_data (end to end through the proxy)
# ---------------------------------------------------------------------------
# The relay fixture and the fake device are defined with the WebSocket tests below.


def prefix_of(url: str) -> str:
    """The proxy prefix (/api/local_web_ui/<view>/<token>) of a session URL."""
    match = TOKEN_URL.match(url)
    assert match is not None
    return f"/api/local_web_ui/{match['view']}/{match['token']}"


@pytest.mark.parametrize("view_id", ["echo", "echo_trusted"])
async def test_clear_site_data_forgets_cookies_and_storage(
    relay: Relay, hass_admin_user: MockUser, view_id: str
) -> None:
    """Site cookies live server side in both modes, so both can be cleared."""
    hub = hub_of(relay.hass)
    user_id = hass_admin_user.id
    other_view = "echo_trusted" if view_id == "echo" else "echo"
    prefixes = {v: prefix_of(await relay.session_url(v)) for v in (view_id, other_view)}
    for prefix in prefixes.values():
        response = await relay.client.get(prefix + "/login")
        assert response.status == 200
        # The browser never gets the device's cookie
        assert "Set-Cookie" not in response.headers
    assert await relay.whoami(prefixes[view_id]) == "sid=device-session"
    isolated = view_id == "echo"
    if isolated:
        response = await relay.client.post(
            prefixes[view_id] + "/__lwu/storage",
            json={"w": "w1", "set": {"theme": "dark"}, "clear": False},
        )
        assert response.status == 204
        assert hub.shim_storage(user_id, view_id) == {"theme": "dark"}
    # Another user's cookies for the same web UI
    view = hub.get_view(view_id)
    assert view is not None
    hub.async_store_cookies("someone-else", view, ["sid=theirs"], view.origin)

    assert await ws_ok(relay.ws, type=f"{DOMAIN}/clear_site_data", view_id=view_id) is None

    assert await relay.whoami(prefixes[view_id]) is None
    assert hub.shim_storage(user_id, view_id) == {}
    assert hub.applied_writes(user_id, view_id) == []
    # The script injected into the next page sees no cookies either
    assert not list(hub.cookie_jar(user_id, view))
    # Only this user and this web UI
    assert await relay.whoami(prefixes[other_view]) == "sid=device-session"
    assert [m.value for m in hub.cookie_jar("someone-else", view)] == ["theirs"]
    # The session itself stays valid
    assert (await relay.client.get(prefixes[view_id] + "/whoami")).status == 200


@pytest.mark.parametrize("view_id", ["nope", "", HUB_ID])
async def test_clear_site_data_unknown_view_is_harmless(
    hass: HomeAssistant, home: Home, ws: MockHAClientWebSocket, view_id: str
) -> None:
    assert await ws_ok(ws, type=f"{DOMAIN}/clear_site_data", view_id=view_id) is None
    assert set(await list_views(ws)) == {ROUTER_ID, PRINTER_VIEW_ID, KITCHEN_VIEW_ID}


async def test_clear_site_data_of_web_ui_without_view(
    hass: HomeAssistant,
    home: Home,
    ws: MockHAClientWebSocket,
    hass_admin_user: MockUser,
) -> None:
    """Data of a device web UI can be cleared while its device has no local page."""
    hub = hub_of(hass)
    assert hub.async_apply_storage_write(
        hass_admin_user.id, KITCHEN_VIEW_ID, "w1", {"a": "1"}, clear=False
    )
    dr.async_get(hass).async_update_device(home.kitchen.id, disabled_by=dr.DeviceEntryDisabler.USER)
    await hass.async_block_till_done()
    assert hub.get_view(KITCHEN_VIEW_ID) is None
    await ws_ok(ws, type=f"{DOMAIN}/clear_site_data", view_id=KITCHEN_VIEW_ID)
    assert hub.shim_storage(hass_admin_user.id, KITCHEN_VIEW_ID) == {}


# ---------------------------------------------------------------------------
# WebSocket relaying through the proxy
# ---------------------------------------------------------------------------


@dataclass
class Upstream:
    """A fake device UI with a WebSocket echo endpoint."""

    server: TestServer
    connected: asyncio.Event = field(default_factory=asyncio.Event)
    closed: asyncio.Event = field(default_factory=asyncio.Event)
    requests: list[dict[str, Any]] = field(default_factory=list)
    close_codes: list[int | None] = field(default_factory=list)
    open_sockets: int = 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.port}/"


UPSTREAM_KEY: web.AppKey[Upstream] = web.AppKey("upstream", Upstream)


async def _ws_echo(request: web.Request) -> web.StreamResponse:
    upstream = request.app[UPSTREAM_KEY]
    ws = web.WebSocketResponse(protocols=("chat", "superchat"))
    await ws.prepare(request)
    upstream.requests.append(
        {"headers": dict(request.headers), "path_qs": request.path_qs, "protocol": ws.ws_protocol}
    )
    upstream.connected.set()
    upstream.open_sockets += 1
    try:
        while True:
            msg = await ws.receive()
            if msg.type is WSMsgType.TEXT:
                if msg.data.startswith("close:"):
                    await ws.close(code=int(msg.data[6:]), message=b"bye")
                    upstream.close_codes.append(ws.close_code)
                    break
                if msg.data == "drop":
                    assert request.transport is not None
                    request.transport.abort()
                    break
                if msg.data == "protocol?":
                    await ws.send_str(str(ws.ws_protocol))
                    continue
                await ws.send_str(msg.data)
            elif msg.type is WSMsgType.BINARY:
                await ws.send_bytes(msg.data)
            else:
                if msg.type is WSMsgType.CLOSE:
                    upstream.close_codes.append(msg.data)
                break
    finally:
        upstream.open_sockets -= 1
    upstream.closed.set()
    return ws


async def _not_websocket(request: web.Request) -> web.Response:
    return web.Response(text="no websockets here")


async def _forbidden(request: web.Request) -> web.Response:
    return web.Response(status=403, text="go away")


async def _login(request: web.Request) -> web.Response:
    response = web.Response(text="welcome")
    response.set_cookie("sid", "device-session", path="/", httponly=True)
    return response


async def _whoami(request: web.Request) -> web.Response:
    return web.json_response(
        {
            "cookie": request.headers.get("Cookie"),
            "authorization": request.headers.get("Authorization"),
        }
    )


@pytest.fixture
async def upstream(socket_enabled: None) -> AsyncGenerator[Upstream]:
    app = web.Application()
    app.router.add_get("/ws", _ws_echo)
    app.router.add_get("/deep/path/ws", _ws_echo)
    app.router.add_get("/plain", _not_websocket)
    app.router.add_get("/forbidden", _forbidden)
    app.router.add_get("/login", _login)
    app.router.add_get("/whoami", _whoami)
    server = TestServer(app, host="127.0.0.1")
    fake = Upstream(server)
    app[UPSTREAM_KEY] = fake
    await server.start_server()
    yield fake
    await server.close()


@dataclass
class Relay:
    hass: HomeAssistant
    entries: list[MockConfigEntry]
    ws: MockHAClientWebSocket
    client: TestClient
    upstream: Upstream

    async def session_url(self, view_id: str = "echo") -> str:
        result = await ws_ok(self.ws, type=f"{DOMAIN}/session", view_id=view_id)
        return result["url"]

    async def whoami(self, prefix: str) -> str | None:
        """The Cookie header the device gets for a request through the proxy."""
        response = await self.client.get(prefix + "/whoami", headers=BROWSER_CREDENTIALS)
        assert response.status == 200
        return (await response.json())["cookie"]


@pytest.fixture
async def relay(
    hass: HomeAssistant,
    http: None,
    upstream: Upstream,
    hass_ws_client: WebSocketGenerator,
    hass_client_no_auth: ClientSessionGenerator,
) -> AsyncGenerator[Relay]:
    entries = [
        manual_entry("echo", "Echo", upstream.url),
        manual_entry(
            "echo_trusted",
            "Echo trusted",
            upstream.url + "deep/path/",
            **{CONF_MODE: MODE_TRUSTED, CONF_USERNAME: "u", CONF_PASSWORD: "p"},
        ),
    ]
    await setup_entries(hass, *entries)
    ws = await hass_ws_client()
    client = await hass_client_no_auth()
    yield Relay(hass, entries, ws, client, upstream)
    # Closes the upstream client sessions
    await unload_all(hass)


async def _receive(ws: aiohttp.ClientWebSocketResponse) -> aiohttp.WSMessage:
    return await asyncio.wait_for(ws.receive(), timeout=5)


async def test_ws_relay_echoes_text_and_binary(relay: Relay) -> None:
    url = await relay.session_url()
    async with relay.client.ws_connect(url + "ws") as ws:
        await ws.send_str("hello")
        msg = await _receive(ws)
        assert (msg.type, msg.data) == (WSMsgType.TEXT, "hello")

        payload = bytes(range(256)) * 4
        await ws.send_bytes(payload)
        msg = await _receive(ws)
        assert (msg.type, msg.data) == (WSMsgType.BINARY, payload)

        # Unicode and a larger message, in order
        await ws.send_str("héllo ✓")
        await ws.send_str("x" * 100_000)
        assert (await _receive(ws)).data == "héllo ✓"
        assert (await _receive(ws)).data == "x" * 100_000
        assert ws.protocol is None

    assert len(relay.upstream.requests) == 1
    request = relay.upstream.requests[0]
    assert request["path_qs"] == "/ws"
    assert request["protocol"] is None
    headers = {k.lower(): v for k, v in request["headers"].items()}
    # The token-bearing referer and HA's origin do not reach the device
    assert "origin" not in headers
    assert "referer" not in headers
    assert headers["x-ingress-path"] == url.rstrip("/")


async def test_ws_relay_keeps_query_and_forwards_credentials(relay: Relay) -> None:
    """A trusted view's own login is sent; the browser's credentials are not."""
    url = await relay.session_url("echo_trusted")
    assert url.endswith("/deep/path/")
    async with relay.client.ws_connect(
        url + "ws?x=1&y=two", headers={"Origin": "https://ha.example", **BROWSER_CREDENTIALS}
    ) as ws:
        await ws.send_str("ping")
        assert (await _receive(ws)).data == "ping"
    request = relay.upstream.requests[0]
    assert request["path_qs"] == "/deep/path/ws?x=1&y=two"
    headers = {k.lower(): v for k, v in request["headers"].items()}
    assert headers["authorization"] == "Basic dTpw"
    assert "origin" not in headers
    assert "cookie" not in headers
    assert "browser-secret" not in json.dumps(request["headers"])


@pytest.mark.parametrize("view_id", ["echo", "echo_trusted"])
async def test_ws_relay_sends_site_cookies_not_browser_credentials(
    relay: Relay, view_id: str
) -> None:
    """The handshake carries the site's server-side cookies instead of the browser's."""
    url = await relay.session_url(view_id)
    prefix = prefix_of(url)
    assert (await relay.client.get(prefix + "/login")).status == 200
    async with relay.client.ws_connect(prefix + "/ws", headers=BROWSER_CREDENTIALS) as ws:
        await ws.send_str("hi")
        assert (await _receive(ws)).data == "hi"
    headers = {k.lower(): v for k, v in relay.upstream.requests[0]["headers"].items()}
    assert headers["cookie"] == "sid=device-session"
    assert headers.get("authorization") == ("Basic dTpw" if view_id == "echo_trusted" else None)
    assert "browser-secret" not in json.dumps(headers)
    assert "cmV2ZXJzZTpwcm94eQ==" not in json.dumps(headers)


@pytest.mark.parametrize(
    ("offered", "expected"),
    [
        (("superchat", "chat"), "superchat"),
        (("chat",), "chat"),
        (("mqtt", "chat"), "chat"),
    ],
)
async def test_ws_relay_negotiates_subprotocol(
    relay: Relay, offered: tuple[str, ...], expected: str
) -> None:
    url = await relay.session_url()
    async with relay.client.ws_connect(url + "ws", protocols=offered) as ws:
        # The browser gets what the device chose
        assert ws.protocol == expected
        await ws.send_str("protocol?")
        assert (await _receive(ws)).data == expected
    assert relay.upstream.requests[0]["protocol"] == expected
    offered_upstream = relay.upstream.requests[0]["headers"].get("Sec-WebSocket-Protocol", "")
    assert [p.strip() for p in offered_upstream.split(",")] == list(offered)


async def test_ws_relay_unsupported_subprotocol(relay: Relay) -> None:
    url = await relay.session_url()
    async with relay.client.ws_connect(url + "ws", protocols=("mqtt",)) as ws:
        assert ws.protocol is None
        await ws.send_str("still works")
        assert (await _receive(ws)).data == "still works"


async def test_ws_relay_browser_close_closes_upstream(relay: Relay) -> None:
    url = await relay.session_url()
    ws = await relay.client.ws_connect(url + "ws")
    await ws.send_str("hi")
    assert (await _receive(ws)).data == "hi"
    assert not relay.upstream.closed.is_set()

    await asyncio.wait_for(ws.close(code=4000, message=b"leaving"), timeout=5)
    assert ws.closed
    await asyncio.wait_for(relay.upstream.closed.wait(), timeout=5)
    assert relay.upstream.close_codes == [4000]


async def test_ws_relay_upstream_close_closes_browser(relay: Relay) -> None:
    url = await relay.session_url()
    ws = await relay.client.ws_connect(url + "ws")
    await ws.send_str("close:4001")
    msg = await _receive(ws)
    assert msg.type is WSMsgType.CLOSE
    assert msg.data == 4001
    assert ws.closed
    assert ws.close_code == 4001
    await asyncio.wait_for(relay.upstream.closed.wait(), timeout=5)


async def test_ws_relay_upstream_normal_close(relay: Relay) -> None:
    url = await relay.session_url()
    ws = await relay.client.ws_connect(url + "ws")
    await ws.send_str("close:1000")
    msg = await _receive(ws)
    assert msg.type is WSMsgType.CLOSE
    assert ws.close_code == 1000
    await asyncio.wait_for(relay.upstream.closed.wait(), timeout=5)


async def test_ws_relay_upstream_drops_connection(relay: Relay) -> None:
    """The device dropping off the network (no close frame) ends the browser's socket."""
    url = await relay.session_url()
    ws = await relay.client.ws_connect(url + "ws")
    await ws.send_str("hi")
    assert (await _receive(ws)).data == "hi"
    await ws.send_str("drop")
    msg = await _receive(ws)
    assert msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR)
    await asyncio.wait_for(ws.close(), timeout=5)
    assert ws.closed


async def test_ws_relay_browser_drops_connection(relay: Relay) -> None:
    """The browser going away (no close frame) closes the device's socket."""
    url = await relay.session_url()
    ws = await relay.client.ws_connect(url + "ws")
    await ws.send_str("hi")
    assert (await _receive(ws)).data == "hi"
    ws._conn.transport.abort()
    await asyncio.wait_for(relay.upstream.closed.wait(), timeout=5)


# RFC 6455 7.4.1: these only describe what happened locally and MUST NOT be
# sent in a Close frame. Browsers fail the connection when they receive one.
RESERVED_CLOSE_CODES = {1005, 1006, 1015}


@pytest.mark.parametrize("dropped_by", ["upstream", "browser"])
async def test_ws_relay_abnormal_closure_is_relayed_as_going_away(
    relay: Relay, dropped_by: str
) -> None:
    url = await relay.session_url()
    ws = await relay.client.ws_connect(url + "ws")
    await ws.send_str("hi")
    assert (await _receive(ws)).data == "hi"
    if dropped_by == "upstream":
        await ws.send_str("drop")
        msg = await _receive(ws)
        # A CLOSE message (rather than CLOSED/ERROR) means a Close frame arrived
        assert msg.type is WSMsgType.CLOSE
        assert msg.data not in RESERVED_CLOSE_CODES
        assert msg.data == aiohttp.WSCloseCode.GOING_AWAY
    else:
        ws._conn.transport.abort()
        await asyncio.wait_for(relay.upstream.closed.wait(), timeout=5)
        # The upstream records codes of Close frames it actually received
        assert not set(relay.upstream.close_codes) & RESERVED_CLOSE_CODES
        assert relay.upstream.close_codes == [aiohttp.WSCloseCode.GOING_AWAY]


async def test_ws_relay_forwards_ping_and_pong(relay: Relay) -> None:
    url = await relay.session_url()
    async with relay.client.ws_connect(url + "ws", autoping=False) as ws:
        await ws.ping(b"are you there")
        msg = await _receive(ws)
        assert (msg.type, msg.data) == (WSMsgType.PONG, b"are you there")
        await ws.send_str("still here")
        assert (await _receive(ws)).data == "still here"


@pytest.mark.parametrize("path", ["plain", "forbidden", "missing"])
async def test_ws_relay_upstream_refuses_upgrade(relay: Relay, path: str) -> None:
    url = await relay.session_url()
    with pytest.raises(aiohttp.WSServerHandshakeError) as err:
        await relay.client.ws_connect(url + path)
    assert err.value.status == 502

    # The same, looked at as a plain HTTP exchange: no 101, no accepted socket
    response = await relay.client.get(
        url + path,
        headers={
            "Connection": "Upgrade",
            "Upgrade": "websocket",
            "Sec-WebSocket-Version": "13",
            "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
        },
    )
    assert response.status == 502
    assert "Echo" in await response.text()
    assert not relay.upstream.connected.is_set()


async def test_ws_relay_upstream_unreachable(relay: Relay) -> None:
    await relay.upstream.server.close()
    url = await relay.session_url()
    with pytest.raises(aiohttp.WSServerHandshakeError) as err:
        await relay.client.ws_connect(url + "ws")
    assert err.value.status == 502


async def test_ws_relay_requires_valid_session(relay: Relay) -> None:
    url = await relay.session_url()
    match = TOKEN_URL.match(url)
    assert match is not None
    bad = f"/api/local_web_ui/echo/{'A' * 43}/ws"
    with pytest.raises(aiohttp.WSServerHandshakeError) as err:
        await relay.client.ws_connect(bad)
    assert err.value.status == 404
    # A token only opens the view it was made for
    other = f"/api/local_web_ui/echo_trusted/{match['token']}/ws"
    with pytest.raises(aiohttp.WSServerHandshakeError) as err:
        await relay.client.ws_connect(other)
    assert err.value.status == 404
    assert not relay.upstream.connected.is_set()


# ---------------------------------------------------------------------------
# WebSockets end with their session
# ---------------------------------------------------------------------------


async def _assert_closed_by_proxy(ws: aiohttp.ClientWebSocketResponse, upstream: Upstream) -> None:
    """The proxy closed both the browser's and the device's socket."""
    msg = await _receive(ws)
    assert msg.type is WSMsgType.CLOSE, msg
    assert msg.data not in RESERVED_CLOSE_CODES
    await asyncio.wait_for(upstream.closed.wait(), timeout=5)
    await wait_until(lambda: upstream.open_sockets == 0)


async def test_ws_relay_closed_when_login_is_revoked(
    relay: Relay, hass_ws_client: WebSocketGenerator
) -> None:
    hass = relay.hass
    other = await create_admin_login(hass, "other")
    other_ws = await hass_ws_client(access_token=other.access_token)
    theirs = (await ws_ok(other_ws, type=f"{DOMAIN}/session", view_id="echo"))["url"]
    await other_ws.close()
    mine = await relay.session_url()

    ws = await relay.client.ws_connect(theirs + "ws")
    await ws.send_str("hi")
    assert (await _receive(ws)).data == "hi"

    hass.auth.async_remove_refresh_token(other.refresh_token)
    await _assert_closed_by_proxy(ws, relay.upstream)
    await ws.close()

    # The session is gone for plain requests and new WebSockets alike
    assert (await relay.client.get(prefix_of(theirs) + "/whoami")).status == 404
    with pytest.raises(aiohttp.WSServerHandshakeError) as err:
        await relay.client.ws_connect(theirs + "ws")
    assert err.value.status == 404
    # Sessions of other logins keep working
    async with relay.client.ws_connect(mine + "ws") as ws:
        await ws.send_str("still here")
        assert (await _receive(ws)).data == "still here"


@pytest.mark.parametrize(
    "noticed_by",
    [
        "proxy_request",
        "keepalive",
        "new_session",
        "timer",
    ],
)
async def test_ws_relay_closed_when_session_expires(
    relay: Relay, clock: FakeClock, noticed_by: str
) -> None:
    hass = relay.hass
    result = await ws_ok(relay.ws, type=f"{DOMAIN}/session", view_id="echo")
    url, token = result["url"], result["token"]
    ws = await relay.client.ws_connect(url + "ws")
    try:
        await ws.send_str("hi")
        assert (await _receive(ws)).data == "hi"

        # An open WebSocket does not keep its session alive on its own
        clock.now += SESSION_TTL + 1
        if noticed_by == "proxy_request":
            assert (await relay.client.get(prefix_of(url) + "/whoami")).status == 404
        elif noticed_by == "keepalive":
            again = await ws_ok(relay.ws, type=f"{DOMAIN}/session", view_id="echo", token=token)
            assert again["token"] != token
        elif noticed_by == "new_session":
            await relay.session_url("echo_trusted")
        else:
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
            await hass.async_block_till_done()
        await _assert_closed_by_proxy(ws, relay.upstream)
        assert hub_of(hass).sessions.get(token) is None
    finally:
        await ws.close()


async def test_ws_relay_session_socket_limit(relay: Relay) -> None:
    url = await relay.session_url()
    token = prefix_of(url).rsplit("/", 1)[1]
    sessions = hub_of(relay.hass).sessions
    sockets = [await relay.client.ws_connect(url + "ws") for _ in range(MAX_WEBSOCKETS_PER_SESSION)]
    try:
        for index, ws in enumerate(sockets):
            await ws.send_str(f"socket {index}")
            assert (await _receive(ws)).data == f"socket {index}"

        with pytest.raises(aiohttp.WSServerHandshakeError) as err:
            await relay.client.ws_connect(url + "ws")
        assert err.value.status == 503
        # Refused before connecting to the device
        assert len(relay.upstream.requests) == MAX_WEBSOCKETS_PER_SESSION

        # The limit is per session
        async with relay.client.ws_connect(await relay.session_url() + "ws") as other:
            await other.send_str("other session")
            assert (await _receive(other)).data == "other session"

        # Closing one makes room for another
        await sockets.pop().close()
        session = sessions.get(token)
        assert session is not None
        await wait_until(lambda: len(session.websockets) < MAX_WEBSOCKETS_PER_SESSION)
        sockets.append(await relay.client.ws_connect(url + "ws"))
        await sockets[-1].send_str("replacement")
        assert (await _receive(sockets[-1])).data == "replacement"
    finally:
        for ws in sockets:
            await ws.close()


async def test_ws_relay_session_socket_limit_holds_for_simultaneous_opens(
    relay: Relay,
) -> None:
    url = await relay.session_url()
    attempts = MAX_WEBSOCKETS_PER_SESSION + 4
    results = await asyncio.gather(
        *(relay.client.ws_connect(url + "ws") for _ in range(attempts)),
        return_exceptions=True,
    )
    opened = [r for r in results if isinstance(r, aiohttp.ClientWebSocketResponse)]
    refused = [r for r in results if isinstance(r, aiohttp.WSServerHandshakeError)]
    try:
        assert len(opened) + len(refused) == attempts
        assert {err.status for err in refused} <= {503}
        assert len(opened) == MAX_WEBSOCKETS_PER_SESSION
    finally:
        for ws in opened:
            await ws.close()


# ---------------------------------------------------------------------------
# web UIs shared with users who are not admins
# ---------------------------------------------------------------------------

SHARED_VIEW_KEYS = {"view_id", "name", "mode", "area", "icon"}


async def plain_login(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, name: str = "Kids"
) -> tuple[MockUser, MockHAClientWebSocket]:
    group = await hass.auth.async_get_group(GROUP_ID_USER)
    assert group is not None
    user = MockUser(name=name, groups=[group]).add_to_hass(hass)
    refresh_token = await hass.auth.async_create_refresh_token(user, CLIENT_ID)
    ws = await hass_ws_client(access_token=hass.auth.async_create_access_token(refresh_token))
    return user, ws


async def share(hass: HomeAssistant, entry: MockConfigEntry, *user_ids: str) -> None:
    options = {k: v for k, v in entry.options.items() if k != CONF_USERS}
    if user_ids:
        options[CONF_USERS] = sorted(user_ids)
    hass.config_entries.async_update_entry(entry, options=options)
    await hass.async_block_till_done()


async def test_user_sees_and_opens_only_what_is_shared_with_them(
    hass: HomeAssistant, home: Home, hass_ws_client: WebSocketGenerator
) -> None:
    kids, ws = await plain_login(hass, hass_ws_client)
    await share(hass, home.router, kids.id)
    hub = hub_of(hass)

    result = await ws_ok(ws, type=f"{DOMAIN}/views")
    assert set(result) == {"views"}  # Nothing about discovery or the hub
    [view] = result["views"]
    # What it takes to show it: no address, device or settings
    assert set(view) == SHARED_VIEW_KEYS
    assert view["view_id"] == ROUTER_ID

    session = await ws_ok(ws, type=f"{DOMAIN}/session", view_id=ROUTER_ID)
    assert set(session["view"]) == SHARED_VIEW_KEYS
    assert session["url"].startswith(f"/api/local_web_ui/{ROUTER_ID}/{session['token']}/")
    stored = hub.sessions.get(session["token"])
    assert stored is not None and stored.user_id == kids.id and not stored.admin
    # Kept alive like an admin's
    again = await ws_ok(ws, type=f"{DOMAIN}/session", view_id=ROUTER_ID, token=session["token"])
    assert again["token"] == session["token"]
    # Their own saved data can be cleared
    await ws_ok(ws, type=f"{DOMAIN}/clear_site_data", view_id=ROUTER_ID)

    # Not the others, and the answer doesn't tell whether one exists
    for view_id in (PRINTER_VIEW_ID, "nope"):
        error = await ws_error(ws, type=f"{DOMAIN}/session", view_id=view_id)
        assert error == {"code": "not_found", "message": "This web UI is not available to you"}
        error = await ws_error(ws, type=f"{DOMAIN}/clear_site_data", view_id=view_id)
        assert error["code"] == "not_found"


async def test_diagnostics_redacts_shared_user_ids(
    hass: HomeAssistant,
    home: Home,
    hass_client: ClientSessionGenerator,
    hass_ws_client: WebSocketGenerator,
) -> None:
    user, _ = await plain_login(hass, hass_ws_client)
    await share(hass, home.router, user.id)
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, home.router)
    assert diagnostics["options"][CONF_USERS] == "**REDACTED**"
    assert diagnostics["view"]["shared_with_users"] == 1
    assert user.id not in json.dumps(diagnostics)


async def test_unsharing_ends_the_users_sessions_only(
    hass: HomeAssistant, home: Home, hass_ws_client: WebSocketGenerator, ws: MockHAClientWebSocket
) -> None:
    kids, kids_ws = await plain_login(hass, hass_ws_client)
    zoe, zoe_ws = await plain_login(hass, hass_ws_client, "Zoe")
    await share(hass, home.router, kids.id, zoe.id)
    hub = hub_of(hass)
    kids_session = (await ws_ok(kids_ws, type=f"{DOMAIN}/session", view_id=ROUTER_ID))["token"]
    zoe_session = (await ws_ok(zoe_ws, type=f"{DOMAIN}/session", view_id=ROUTER_ID))["token"]
    admin_session = (await ws_ok(ws, type=f"{DOMAIN}/session", view_id=ROUTER_ID))["token"]

    await share(hass, home.router, zoe.id)
    assert hub.sessions.get(kids_session) is None
    assert hub.sessions.get(zoe_session) is not None
    assert hub.sessions.get(admin_session) is not None
    assert await ws_ok(kids_ws, type=f"{DOMAIN}/views") == {"views": []}
    # Other settings changes leave the sessions alone
    hass.config_entries.async_update_entry(
        home.router, options={**home.router.options, CONF_SHOW_IN_SIDEBAR: True}
    )
    await hass.async_block_till_done()
    assert hub.sessions.get(zoe_session) is not None


async def test_admins_see_who_a_web_ui_is_shared_with(
    hass: HomeAssistant, home: Home, hass_ws_client: WebSocketGenerator, ws: MockHAClientWebSocket
) -> None:
    kids, _ = await plain_login(hass, hass_ws_client)
    await share(hass, home.router, kids.id)
    views = await list_views(ws)
    assert views[ROUTER_ID]["users"] == [kids.id]
    assert views[PRINTER_VIEW_ID]["users"] == []
