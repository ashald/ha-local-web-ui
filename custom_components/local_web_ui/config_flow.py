"""Config and options flows for Local Web UIs.

The first entry is the hub (global options). After it, "Add entry" adds a web UI
by URL, and devices with a local web page are offered through discovery.
"""

from __future__ import annotations

from collections.abc import Mapping
import re
from typing import Any

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    IconSelector,
    ObjectSelector,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
import voluptuous as vol

from .const import (
    CONF_AUDIENCE,
    CONF_DEVICE_ID,
    CONF_DISCOVERY,
    CONF_ICON,
    CONF_IDENTITY,
    CONF_IDENTITY_CLAIMS,
    CONF_IDENTITY_URL,
    CONF_KIND,
    CONF_LINK_DEVICE_PAGES,
    CONF_LOCAL_DOMAINS,
    CONF_MODE,
    CONF_PANEL_ICON,
    CONF_PANEL_TITLE,
    CONF_PASSWORD,
    CONF_PREVIOUS_VIEW_ID,
    CONF_SHOW_IN_SIDEBAR,
    CONF_SHOW_PANEL,
    CONF_TOKEN,
    CONF_TOKEN_HEADER,
    CONF_TRUSTED_ACK,
    CONF_URL,
    CONF_USERNAME,
    CONF_USERS,
    CONF_VERIFY_SSL,
    CONF_VISIT_LINK,
    DEFAULT_DISCOVERY,
    DEFAULT_LINK_DEVICE_PAGES,
    DEFAULT_LOCAL_SUFFIXES,
    DEFAULT_PANEL_ICON,
    DEFAULT_SHOW_PANEL,
    DOMAIN,
    HUB_UNIQUE_ID,
    IDENTITY_BEARER,
    IDENTITY_CHOICES,
    IDENTITY_NONE,
    IDENTITY_PATH,
    KIND_HUB,
    KIND_VIEW,
    MODE_ISOLATED,
    MODE_TRUSTED,
    MODES,
    NAME,
    PANEL_URL_PATH,
    TOKEN_BEARER,
    TOKEN_CHOICES,
    TOKEN_NONE,
    TOKEN_X_API_KEY,
    VISIT_CHOICES,
    VISIT_DEFAULT,
)
from .discovery import parse_http_url
from .hub import device_unique_id, own_domain, parse_local_domains
from .identity import base_url, validate_claims

CONF_NAME = "name"

HUB_DEFAULTS = {
    CONF_DISCOVERY: DEFAULT_DISCOVERY,
    CONF_LINK_DEVICE_PAGES: DEFAULT_LINK_DEVICE_PAGES,
    CONF_SHOW_PANEL: DEFAULT_SHOW_PANEL,
}


class LocalWebUiConfigFlow(ConfigFlow, domain=DOMAIN):
    """The hub first; then web UIs, added by URL or discovered."""

    VERSION = 2
    MINOR_VERSION = 3

    def __init__(self) -> None:
        self._discovered: dict[str, Any] = {}

    def _hub_exists(self) -> bool:
        return any(
            entry.data.get(CONF_KIND) == KIND_HUB
            for entry in self.hass.config_entries.async_entries(DOMAIN, include_ignore=False)
        )

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if not self._hub_exists():
            return await self.async_step_hub()
        return await self.async_step_web_ui()

    async def async_step_hub(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        await self.async_set_unique_id(HUB_UNIQUE_ID)
        self._abort_if_unique_id_configured()
        if user_input is not None:
            return self.async_create_entry(
                title=NAME,
                data={CONF_KIND: KIND_HUB},
                options={
                    **HUB_DEFAULTS,
                    CONF_LINK_DEVICE_PAGES: user_input.get(
                        CONF_LINK_DEVICE_PAGES, DEFAULT_LINK_DEVICE_PAGES
                    ),
                },
            )
        return self.async_show_form(
            step_id="hub",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_LINK_DEVICE_PAGES, default=DEFAULT_LINK_DEVICE_PAGES
                    ): BooleanSelector()
                }
            ),
        )

    async def async_step_web_ui(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """A web UI added by URL: any page Home Assistant can reach."""
        errors: dict[str, str] = {}
        if user_input is not None and not (errors := _validate(user_input, {}, manual=True)):
            return self.async_create_entry(
                title=user_input[CONF_NAME].strip(),
                data={CONF_KIND: KIND_VIEW},
                options=_view_options(user_input, {}, manual=True),
            )
        return self.async_show_form(
            step_id="web_ui",
            data_schema=self.add_suggested_values_to_schema(
                _view_schema(manual=True, device=False, users=await _shareable_users(self.hass)),
                {k: v for k, v in (user_input or {}).items() if k not in SECRETS},
            ),
            errors=errors,
        )

    async def async_step_integration_discovery(
        self, discovery_info: dict[str, Any]
    ) -> ConfigFlowResult:
        """A device whose integration links to a local web page."""
        await self.async_set_unique_id(device_unique_id(discovery_info[CONF_DEVICE_ID]))
        self._abort_if_unique_id_configured()
        self._discovered = discovery_info
        self.context["title_placeholders"] = {"name": discovery_info["name"]}
        return await self.async_step_discovery_confirm()

    async def async_step_discovery_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        info = self._discovered
        if user_input is not None:
            return self.async_create_entry(
                title=info["name"],
                data={CONF_KIND: KIND_VIEW, CONF_DEVICE_ID: info[CONF_DEVICE_ID]},
                options={CONF_MODE: MODE_ISOLATED, CONF_VERIFY_SSL: False},
            )
        return self.async_show_form(
            step_id="discovery_confirm",
            description_placeholders={
                "name": info["name"],
                "url": info[CONF_URL],
                "subtitle": info.get("subtitle") or "",
            },
        )

    async def async_step_import(self, import_data: dict[str, Any]) -> ConfigFlowResult:
        """A web UI of an older version (a subentry of the one entry)."""
        if device_id := import_data.get(CONF_DEVICE_ID):
            # Wins over the device being offered through discovery meanwhile
            await self.async_set_unique_id(device_unique_id(device_id), raise_on_progress=False)
            self._abort_if_unique_id_configured()
        data: dict[str, Any] = {
            CONF_KIND: KIND_VIEW,
            CONF_PREVIOUS_VIEW_ID: import_data[CONF_PREVIOUS_VIEW_ID],
        }
        options = dict(import_data["options"])
        if device_id:
            data[CONF_DEVICE_ID] = device_id
            options.pop(CONF_URL, None)  # Follows the device's own link
        return self.async_create_entry(title=import_data["title"], data=data, options=options)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        if config_entry.data.get(CONF_KIND) == KIND_HUB:
            return HubOptionsFlow()
        return WebUiOptionsFlow()


class HubOptionsFlow(OptionsFlow):
    """Options for all web UIs."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self.async_step_hub(user_input)

    async def async_step_hub(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            url = (user_input.get(CONF_IDENTITY_URL) or "").strip().rstrip("/")
            if url:
                parsed = parse_http_url(url)
                if parsed is None or parsed.query_string or parsed.fragment:
                    errors[CONF_IDENTITY_URL] = "invalid_identity_url"
                else:
                    user_input[CONF_IDENTITY_URL] = url
            users = [u for u in await self.hass.auth.async_get_users() if not u.system_generated]
            if error := validate_claims(user_input.get(CONF_IDENTITY_CLAIMS), users):
                errors[CONF_IDENTITY_CLAIMS] = error
            if not errors:
                # Left empty: the default name, icon and address
                return self.async_create_entry(
                    data={k: v for k, v in user_input.items() if v not in ("", None, {})}
                )
        options = {**self.config_entry.options, **(user_input or {})}
        schema: dict[Any, Any] = {
            vol.Required(key, default=options.get(key, default)): BooleanSelector()
            for key, default in HUB_DEFAULTS.items()
        }
        schema[
            vol.Optional(
                CONF_PANEL_TITLE, description={"suggested_value": options.get(CONF_PANEL_TITLE)}
            )
        ] = TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT))
        schema[
            vol.Optional(
                CONF_PANEL_ICON,
                description={"suggested_value": options.get(CONF_PANEL_ICON, DEFAULT_PANEL_ICON)},
            )
        ] = IconSelector()
        schema[
            vol.Optional(
                CONF_LOCAL_DOMAINS,
                description={"suggested_value": options.get(CONF_LOCAL_DOMAINS)},
            )
        ] = TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT))
        schema[
            vol.Optional(
                CONF_IDENTITY_URL,
                description={"suggested_value": options.get(CONF_IDENTITY_URL)},
            )
        ] = TextSelector(TextSelectorConfig(type=TextSelectorType.URL))
        schema[
            vol.Optional(
                CONF_IDENTITY_CLAIMS,
                description={"suggested_value": options.get(CONF_IDENTITY_CLAIMS)},
            )
        ] = ObjectSelector()
        default_url = base_url(self.hass, None)
        issuer = base_url(self.hass, options.get(CONF_IDENTITY_URL))
        return self.async_show_form(
            step_id="hub",
            data_schema=vol.Schema(schema),
            errors=errors,
            description_placeholders={
                "panel_url": f"/{PANEL_URL_PATH}",
                "own_domain": _own_domain_hint(self.hass, options.get(CONF_LOCAL_DOMAINS)),
                "default_url": default_url or "unknown",
                "issuer": f"{issuer}{IDENTITY_PATH}" if issuer else "unknown",
            },
        )


def _own_domain_hint(hass: HomeAssistant, configured: Any) -> str:
    """Point at the domain of Home Assistant's own address, unless already covered."""
    domain = own_domain(hass)
    if (
        domain is None
        or f".{domain}" in DEFAULT_LOCAL_SUFFIXES
        or domain in parse_local_domains(configured)
    ):
        return ""
    return f" Home Assistant's own address is in {domain}: add it if your devices are too."


# Never shown back in a form
SECRETS = frozenset({CONF_PASSWORD, CONF_TOKEN})
# RFC 9110 field name
HEADER_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
# Headers the proxy sets or controls itself, or that would change what the request is
RESERVED_TOKEN_HEADERS = frozenset(
    {
        "connection",
        "content-length",
        "content-type",
        "cookie",
        "forwarded",
        "host",
        "keep-alive",
        "origin",
        "proxy-authorization",
        "referer",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-proto",
        "x-ingress-path",
        "x-real-ip",
    }
)


class WebUiOptionsFlow(OptionsFlow):
    """Settings of one web UI."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self.async_step_web_ui(user_input)

    async def async_step_web_ui(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self.config_entry
        manual = not entry.data.get(CONF_DEVICE_ID)
        errors: dict[str, str] = {}
        if user_input is not None and not (
            errors := _validate(user_input, entry.options, manual=manual)
        ):
            # A web UI added by URL is renamed here too; others with HA's own rename
            if manual and (name := user_input[CONF_NAME].strip()) != entry.title:
                self.hass.config_entries.async_update_entry(entry, title=name)
            return self.async_create_entry(
                data=_view_options(user_input, dict(entry.options), manual=manual)
            )
        users = await _shareable_users(self.hass)
        current: dict[str, Any] = {k: v for k, v in entry.options.items() if k not in SECRETS}
        if manual:
            current[CONF_NAME] = entry.title
        # Someone made an admin meanwhile sees it anyway; the list only offers others
        shareable = {u["value"] for u in users}
        current[CONF_USERS] = [u for u in current.get(CONF_USERS, []) if u in shareable]
        typed = {k: v for k, v in (user_input or {}).items() if k not in SECRETS}
        return self.async_show_form(
            step_id="web_ui",
            data_schema=self.add_suggested_values_to_schema(
                _view_schema(manual=manual, device=not manual, users=users), {**current, **typed}
            ),
            errors=errors,
            description_placeholders={"panel_url": f"/{PANEL_URL_PATH}/{entry.entry_id}"},
        )


async def _shareable_users(hass: HomeAssistant) -> list[SelectOptionDict]:
    """Users a web UI can be shared with: people who are not admins (those see all)."""
    users = [
        u
        for u in await hass.auth.async_get_users()
        if u.is_active and not u.system_generated and not u.is_admin
    ]
    return [
        SelectOptionDict(value=u.id, label=u.name or u.id)
        for u in sorted(users, key=lambda u: (u.name or "").casefold())
    ]


def _view_schema(
    manual: bool, device: bool, users: list[SelectOptionDict] | None = None
) -> vol.Schema:
    schema: dict[Any, Any] = {}
    if manual:
        schema[vol.Required(CONF_NAME)] = TextSelector()
        schema[vol.Required(CONF_URL)] = TextSelector(TextSelectorConfig(type=TextSelectorType.URL))
    schema[vol.Required(CONF_MODE, default=MODE_ISOLATED)] = SelectSelector(
        SelectSelectorConfig(
            options=list(MODES), mode=SelectSelectorMode.LIST, translation_key=CONF_MODE
        )
    )
    schema[vol.Required(CONF_TRUSTED_ACK, default=False)] = BooleanSelector()
    if device:
        schema[vol.Required(CONF_VISIT_LINK, default=VISIT_DEFAULT)] = SelectSelector(
            SelectSelectorConfig(
                options=list(VISIT_CHOICES),
                mode=SelectSelectorMode.LIST,
                translation_key=CONF_VISIT_LINK,
            )
        )
    schema[vol.Required(CONF_VERIFY_SSL, default=manual)] = BooleanSelector()
    schema[vol.Optional(CONF_USERNAME)] = TextSelector(TextSelectorConfig(autocomplete="off"))
    # When editing, an empty password keeps the stored one
    schema[vol.Optional(CONF_PASSWORD)] = TextSelector(
        TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="off")
    )
    schema[vol.Required(CONF_TOKEN_HEADER, default=TOKEN_NONE)] = SelectSelector(
        SelectSelectorConfig(
            options=list(TOKEN_CHOICES),
            mode=SelectSelectorMode.DROPDOWN,
            custom_value=True,
            translation_key=CONF_TOKEN_HEADER,
        )
    )
    # When editing, an empty token keeps the stored one
    schema[vol.Optional(CONF_TOKEN)] = TextSelector(
        TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="off")
    )
    schema[vol.Required(CONF_IDENTITY, default=IDENTITY_NONE)] = SelectSelector(
        SelectSelectorConfig(
            options=list(IDENTITY_CHOICES),
            mode=SelectSelectorMode.DROPDOWN,
            custom_value=True,
            translation_key=CONF_IDENTITY,
        )
    )
    schema[vol.Optional(CONF_AUDIENCE)] = TextSelector()
    schema[vol.Optional(CONF_USERS, default=[])] = SelectSelector(
        SelectSelectorConfig(options=users or [], multiple=True, mode=SelectSelectorMode.LIST)
    )
    schema[vol.Required(CONF_SHOW_IN_SIDEBAR, default=False)] = BooleanSelector()
    schema[vol.Optional(CONF_ICON)] = IconSelector()
    return vol.Schema(schema)


def _token_header(user_input: dict[str, Any]) -> str:
    """How the token is sent: a TOKEN_ choice, or a header name of its own."""
    how = (user_input.get(CONF_TOKEN_HEADER) or TOKEN_NONE).strip()
    return how.lower() if how.lower() in TOKEN_CHOICES else how


def _identity_header(user_input: dict[str, Any]) -> str:
    """How the identity token is sent: an IDENTITY_ choice, or a header name of its own."""
    how = (user_input.get(CONF_IDENTITY) or IDENTITY_NONE).strip()
    if how.lower() == "authorization":
        return IDENTITY_BEARER
    return how.lower() if how.lower() in IDENTITY_CHOICES else how


def _validate(
    user_input: dict[str, Any], previous: Mapping[str, Any], manual: bool
) -> dict[str, str]:
    errors: dict[str, str] = {}
    token_how = _token_header(user_input)
    token_in_authorization = token_how == TOKEN_BEARER or token_how.lower() == "authorization"
    if (identity := _identity_header(user_input)) != IDENTITY_NONE:
        if identity == IDENTITY_BEARER:
            if (user_input.get(CONF_USERNAME) or "").strip() or token_in_authorization:
                errors[CONF_IDENTITY] = "identity_conflicts_with_authorization"
        elif not HEADER_NAME.fullmatch(identity) or identity.lower() in RESERVED_TOKEN_HEADERS:
            errors[CONF_IDENTITY] = "invalid_identity_header"
        elif identity.lower() == (
            "x-api-key" if token_how == TOKEN_X_API_KEY else token_how.lower()
        ):
            errors[CONF_IDENTITY] = "identity_conflicts_with_token"
    if any(c.isspace() for c in (user_input.get(CONF_AUDIENCE) or "").strip()):
        errors[CONF_AUDIENCE] = "invalid_audience"
    if (how := _token_header(user_input)) != TOKEN_NONE:
        if how not in TOKEN_CHOICES and (
            not HEADER_NAME.fullmatch(how) or how.lower() in RESERVED_TOKEN_HEADERS
        ):
            errors[CONF_TOKEN_HEADER] = "invalid_token_header"
        elif not user_input.get(CONF_TOKEN) and not previous.get(CONF_TOKEN):
            errors[CONF_TOKEN] = "token_required"
        elif (user_input.get(CONF_USERNAME) or "").strip() and (
            how == TOKEN_BEARER or how.lower() == "authorization"
        ):
            errors[CONF_TOKEN_HEADER] = "token_conflicts_with_login"
    if manual:
        if not user_input.get(CONF_NAME, "").strip():
            errors[CONF_NAME] = "name_required"
        if parse_http_url(user_input.get(CONF_URL, "").strip()) is None:
            errors[CONF_URL] = "invalid_url"
    if user_input.get(CONF_MODE) == MODE_TRUSTED and not user_input.get(CONF_TRUSTED_ACK):
        errors[CONF_TRUSTED_ACK] = "trusted_not_acknowledged"
    return errors


def _view_options(
    user_input: dict[str, Any], previous: dict[str, Any], manual: bool
) -> dict[str, Any]:
    username = (user_input.get(CONF_USERNAME) or "").strip()
    password = user_input.get(CONF_PASSWORD) or previous.get(CONF_PASSWORD)
    options: dict[str, Any] = {
        CONF_MODE: user_input[CONF_MODE],
        CONF_TRUSTED_ACK: bool(user_input.get(CONF_TRUSTED_ACK)),
        CONF_VERIFY_SSL: user_input[CONF_VERIFY_SSL],
        CONF_SHOW_IN_SIDEBAR: user_input[CONF_SHOW_IN_SIDEBAR],
    }
    if manual:
        url = parse_http_url(user_input[CONF_URL].strip())
        assert url is not None  # Validated before
        if url.user is not None or url.password is not None:
            # Credentials typed into the URL: keep them where they are used (and redacted)
            username = username or url.user or ""
            password = user_input.get(CONF_PASSWORD) or url.password or password
            url = url.with_user(None)
        options[CONF_URL] = str(url)
    elif (visit := user_input.get(CONF_VISIT_LINK)) and visit != VISIT_DEFAULT:
        options[CONF_VISIT_LINK] = visit
    if username:
        options[CONF_USERNAME] = username
        if password:
            options[CONF_PASSWORD] = password
    if (how := _token_header(user_input)) != TOKEN_NONE:
        options[CONF_TOKEN_HEADER] = how
        options[CONF_TOKEN] = user_input.get(CONF_TOKEN) or previous[CONF_TOKEN]
    if (identity := _identity_header(user_input)) != IDENTITY_NONE:
        options[CONF_IDENTITY] = identity
        if audience := (user_input.get(CONF_AUDIENCE) or "").strip():
            options[CONF_AUDIENCE] = audience
    if users := sorted(set(user_input.get(CONF_USERS) or [])):
        options[CONF_USERS] = users
    if user_input.get(CONF_ICON):
        options[CONF_ICON] = user_input[CONF_ICON]
    return options
