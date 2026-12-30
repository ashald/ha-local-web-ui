# Local Web UIs: design

A Home Assistant custom integration, distributed through HACS, that opens the web UIs of
local devices and sites inside HA: ESPHome `web_server`, WLED, printers, routers and so on.
HA proxies the traffic itself, so the UIs work wherever HA's frontend works:
- remotely, through Nabu Casa or a reverse proxy;
- over HTTPS, with no mixed-content blocking;
- in the companion apps.

It needs no firmware changes. It is "variant 2". Variant 1, the deeper version that tunnels
over the ESPHome native API, lives in `ashald/esphome@variant-1`, and this integration is
meant to become its carrier later.

Requires Home Assistant 2026.9 or newer (tested with 2026.9.3).

## Concepts

**View.** A web UI HA can open. It has:
- an id and a name;
- a base URL (`http(s)://host[:port]`) and an entry path;
- a mode: `isolated` (default) or `trusted`;
- `verify_ssl`;
- optional basic-auth credentials;
- an optional device link;
- an optional "show in sidebar" flag.

**Entries.** Since 0.3 there are two kinds of config entry (entry version 2):
- **The hub** (`data {kind: hub}`, `unique_id` `hub`, at most one) holds the global
  options: discovery, the default for device page links, and the sidebar entry of the main
  panel (shown or not, its title and icon).
- **A web UI**, one entry per view. The view id is the entry id. Its settings are the
  entry's options, edited with the entry's *Configure* button.

Web UIs come from two sources:
- **Device web UIs** (`data {device_id}`, `unique_id` `device:<device_id>`) come from
  discovery. Any device whose `configuration_url` is `http(s)` to a local host qualifies
  (see the discovery filter below). Examples:
  - ESPHome sets this to `http://<host>:<web_server port>` whenever `web_server` is enabled;
  - WLED, SMLIGHT, many printers and routers set it too.

  The hub starts an `integration_discovery` flow for each such device, once per HA run, so
  it shows under *Discovered* with **Add** and **Ignore**; ignoring is HA's own
  `SOURCE_IGNORE` entry. There is one offer per URL: since 2026.8 a device known to several
  integrations is one device per integration, each with the same link, so only the first is
  offered; a device offered before keeps its claim to the URL when the others change. Child devices (2026.9) are ignored; they share their parent's link. Turning
  discovery off aborts pending offers, and so does a device losing its local link (changed,
  disabled or removed); it is offered again if it gets one back. The URL follows the
  device's current link, so a device that moves to a new address keeps working.
- **Manual web UIs** (`data {}`) are added with *Add entry*. Credentials typed into the URL
  (`http://user:pass@host/`) are moved into the username and password fields.

All entries share one `LocalWebUiHub`, created in `async_setup` and kept in
`hass.data[DOMAIN]`. It is active while any entry is loaded.

**Migration from 0.2** (entry version 1, one entry with a `view` subentry per web UI):
each subentry is re-created as a web UI entry through an import flow, keeping its
settings; its per-device link choice becomes the `visit_link` option; its cookies and
storage move to the new id. Hidden discovered views become ignored entries. The old entry
becomes the hub.

**Session.** Grants one HA user's browser access to one view:
- a random 256-bit token, created over the WebSocket API by admins only;
- expires after 5 minutes of inactivity and 12 hours after creation, whichever comes first;
- kept alive by proxied requests and by panel keepalives;
- ends as soon as the HA login (refresh token) that created it is revoked, and its
  WebSockets are closed with it;
- every proxied request re-checks that the user is still an active admin and is allowed
  to log in from where the request comes from (`local_only` users).

## URL layout

```
/api/local_web_ui/<view_id>/<session_token>/<path…>
```

- **The token is in the path, not a cookie.** Iframes cannot send HA's bearer token, and
  isolated (opaque-origin) pages never send `SameSite=Strict`/`Lax` cookies (verified in
  Chromium). A path token also makes the UI's relative URLs carry the token automatically.
  Supervisor ingress cannot isolate apps for exactly this reason.
- **The route is registered directly on HA's aiohttp router**, not as a
  `HomeAssistantView`. HA attaches CORS handling to views, which claims `OPTIONS` (only
  `/api/hassio_ingress/` is exempt), and isolated pages need their preflights answered by us.
- **It stays under `/api/`**, which HA's frontend service worker never caches.
- The path must match the prefix byte for byte: percent-encoded ids are rejected.
- A bad or expired token is a 404, never a 401, which HA's ban middleware would count as a
  failed login.

## Isolation modes

| | isolated (default) | trusted |
|---|---|---|
| **Origin of the page** | opaque (`null`): CSP `sandbox allow-scripts allow-forms allow-popups allow-popups-to-escape-sandbox allow-modals allow-downloads` on every response (errors included), plus the same iframe `sandbox`. Holds in a new tab too. | HA's origin, like Supervisor ingress. The page can act as the logged-in HA user. The form makes you confirm. |
| **Site cookies** | Server-side jar per (HA user, view), persisted in `.storage`. The browser never holds them; the proxy strips `Set-Cookie` and sends `Cookie` itself. | Same. Device cookies never land in, or read, the browser's jar for HA's origin. |
| **`document.cookie`** | Emulated, backed by the same jar (non-HttpOnly cookies only). | Same. |
| **localStorage** | Emulated and stored server side per (HA user, view); see below. | Native: shared with HA and every other trusted view. |
| **sessionStorage** | Emulated, per page (does not survive a reload). | Native. |
| **IndexedDB** | In memory, per page: fake-indexeddb (`www/memory-indexeddb.js`, Apache-2.0), loaded just before the injected script, which installs it along with its classes (`IDBRequest`…, so `instanceof` checks hold). | Native. |
| **Web workers** | An opaque origin cannot start a worker from the proxy's URLs, nor a module worker at all. So each one starts as a classic worker from a `blob:` loader (`workerMain` in inject.js) that loads the real script: a module with `import()`, holding the messages that arrive before it has run; a classic script with a synchronous XHR and `eval` (`importScripts` the same way). The loader rewrites the worker's fetch/XHR/WebSocket/EventSource URLs like the page's, and shows the script's URL as `location`. | Native. |
| **Cache Storage, service workers** | Removed, so feature detection falls back (they would throw). | Native, except service workers, which are refused in both modes: one registered from HA's origin could intercept HA itself. |
| **CORS** | Requests carry `Origin: null`. The proxy answers preflights itself and adds `Access-Control-Allow-Origin: null` with `Access-Control-Allow-Credentials: true` (errors included), so credentialed `fetch`/XHR work. The browser holds no site credentials for these paths; the credential is the path token. | Not needed. |

**Emulated localStorage.** The data is inlined into each HTML page the proxy serves.
- **Writes.** The page writes back changes (not snapshots) to `POST …/__lwu/storage`:
  `{"w": write id, "p": page id, "s": sequence number, "set": {key: value or null},
  "clear": bool}`. They are debounced by 250 ms, sent at once for values over 16 KiB and
  after `pagehide`, and flushed when the page is hidden. One write is in flight at a time;
  one that must go out while another is still in flight (the page is going away) carries
  the whole data instead, and the server ignores a write that arrives after a later one of
  the same page. `keepalive` is used within the browser's 64 KiB budget; a write lost to
  the network is followed by the whole data.
- **Save, then reload.** The last write of a page can reach HA after the next page was
  rendered. So the page remembers its view and last write id in `window.name` (which
  survives navigation; the page's own name is kept), the server lists recently received
  write ids in the injected config, and a page of the same view whose copy predates that
  write fetches fresh data with a synchronous `GET …/__lwu/storage?w=<id>`, which waits up
  to 2 s for it.
- **Limits** per (user, view): 1000 keys and 1 Mi characters.

## Proxy behaviour

**Request headers**
- Hop-by-hop headers, `Host`, `Origin` (device UIs such as ESPHome's reject HA's origin as
  cross-origin) and `Referer` (which contains the token) are dropped.
- Credentials the browser holds for HA's origin never reach a device: `Cookie`,
  `Authorization` (a reverse proxy's Basic auth, for example) and the identity and token
  headers of authenticating proxies (`Remote-*`, `X-Forwarded-*`, `X-Auth-Request-*`,
  `Cf-Access-*`, authentik, AWS ALB OIDC, Azure App Service, Google IAP, Pomerium,
  Tailscale, mod_auth_openidc…) are dropped.
  Site cookies come from the server-side jar and site logins from the view's settings:
  Basic auth, or Digest once the device asks for it. A stored API token is sent as a
  Bearer token, in `X-Api-Key`, or in a header the user names (never one the proxy sets
  itself, such as `Host`, `Cookie`, `Origin` or `X-Forwarded-*`); it replaces a value the
  page sent in that header.
- Who is viewing (`identity.py`), for views that ask: a JWT signed by HA (RS256, 5 minutes,
  reused until 90 s are left) naming the session's user (`sub` = user id, `name`,
  `preferred_username` = HA login, plus per-user claims from the hub options; `iss`, `sub`,
  `aud`, `exp`, `nbf`, `iat`, `jti` can't be set there). `aud` = the view's origin unless set.
  Sent as `Authorization: Bearer` or raw in a header the user names, replacing whatever the
  page sent. Discovery and JWKS are public HA views under `/api/local_web_ui/identity/`
  (plain routes, which aiohttp resolves before the proxy's dynamic route with the same
  prefix). The RSA key is made on first use and stored in `.storage/local_web_ui.identity`;
  `kid` = its RFC 7638 thumbprint. If HA does not know its own URL, the request fails with
  503 rather than reaching the site without the identity it asked for.
- Client-sent `Forwarded`/`X-Forwarded-*`/`X-Real-IP` are dropped and replaced with HA's
  own view of the request. `X-Ingress-Path` is set to the prefix, as Supervisor ingress
  does.
- `If-None-Match`/`If-Modified-Since` are dropped for document and iframe loads, so pages
  with injected per-user data are never revalidated.
- Request bodies keep their `Content-Length`: small device web servers (ESPAsyncWebServer,
  esp_http_server) cannot read chunked uploads.

**Response headers**
- Device response headers are forwarded except a denylist, so a device's custom data
  headers reach the page even when they don't use the `X-` convention (an SLZB-06
  returns its values in a `respValuesArr` header a script reads). The response comes
  from HA's origin, so the denylist drops the headers the browser would act on for that
  origin (`Set-Cookie`, `Content-Security-Policy`, `Strict-Transport-Security`,
  `Clear-Site-Data`, `X-Frame-Options`, `Cross-Origin-*`, `NEL`/`Report-To`,
  `Service-Worker-Allowed`, `Permissions-Policy`, `Link`, `Refresh`, `WWW-Authenticate`…),
  the CORS headers the proxy answers itself, reverse-proxy control headers (`X-Accel-*`,
  `X-Sendfile`…), and the framing/identity headers the proxy sets (`Content-Length`,
  `Content-Encoding`, `Content-Type`, `Location`, `Server`…).
- `Cache-Control` is made `private`; HTML gets `no-store`, without `ETag`/`Last-Modified`.
- `Set-Cookie` always goes to the server-side jar.
- `Location` headers pointing at the target origin (absolute, protocol-relative or
  root-relative) are rewritten under the prefix.
- The proxy sets `X-Content-Type-Options: nosniff` and `Referrer-Policy: no-referrer` on
  every response itself, because HA's headers middleware cannot reach streamed responses.
- A missing or generic `Content-Type` for `.js`/`.mjs`/`.css` is fixed up from the
  extension, since `nosniff` would make browsers refuse them. A missing one for a
  directory, `.html` or a body that starts like HTML becomes `text/html`.
- Complete responses of isolated views are sent by the proxy itself, before HA's headers
  middleware would add `X-Frame-Options: SAMEORIGIN`, which a page's own frames can never
  meet when its origin is opaque.

**Server-side rewriting**
- HTML: root-relative and same-site absolute or protocol-relative URLs in
  `src`/`href`/`action`/`formaction`/`poster`/`data`/`background`/`manifest` attributes
  (quoted or not, `<base href="/">` included), `srcset`, `<meta http-equiv="refresh">`, and
  `url(...)`/`@import` in `<style>` blocks and `style` attributes are rewritten under the
  prefix. In a page, `url(` counts only as a CSS token in lowercase, so inline scripts
  keep their own calls: WLED's `getURL("/json/si")` already adds the path the page is
  served under, and `new URL("/x", base)` names its own base. `<meta name="referrer">`
  tags and `referrerpolicy` attributes are neutralized.
- Every pattern stops at `<` and `>`, so rewriting stays linear in the size of the page
  whatever a device sends; pages over 256 KiB are rewritten in a worker thread.
- The script below is injected right after `<head>` (or `<html>`, or the doctype), so
  it runs before any script of the page. HTML over 4 MiB gets it too, in its first 4 MiB,
  and the rest is streamed.
- CSS: root-relative `url(...)` and `@import`, chunked stylesheets included.
- XHTML: the script is wrapped in CDATA.

**Runtime rewriting** (`inject.js`)
- The script keeps URLs that the page builds at runtime under the prefix: `fetch`, XHR,
  `EventSource`, `WebSocket`, `history.pushState`/`replaceState`, `window.open`, `src`/`href`/
  `action` set through `setAttribute` or properties, and link clicks and form submits.
- `EventSource` and `WebSocket` are wrapped in a `Proxy` with a `construct` trap, not a
  subclass, so their objects keep the native prototype: noVNC, for one, rejects a socket
  whose prototype lacks its own `send`.
- It unprefixes `getAttribute` / `getAttributeNS` on link attributes (`href`, `src`, `action`,
  etc.) and `pathname` on `<a>` / `<area>` elements, so client-side routers, frameworks and
  scripts querying the DOM observe the author's original root-relative paths while browser
  navigation remains inside the proxy.
- It handles root-relative paths, URLs built from `location.host` or `location.origin`
  (which is HA's host even when isolated), whatever their scheme (`"ws://" +
  location.host` on an HTTPS page becomes `wss:`), and absolute URLs to the device.
- It sets `no-referrer` on requests and elements where the page asks for another
  policy, and `fetch(new Request(...))` with a body keeps working when its URL changes.
- It provides the storage and cookie emulation above.
- **Navigation by script.** `location` cannot be patched (`location.href = "/login"`,
  `assign`, `replace`), so the script listens to the Navigation API's `navigate` event: a
  push or replace navigation to a different document whose URL would leave the proxy is
  cancelled and started again at the proxied URL (same type, so history stays right).
  Form submissions and downloads are left alone (the submit and click handlers rewrote
  them already; starting them again would lose their data). Browsers fire the event
  only in a document with a real origin, so this covers trusted views and pages opened
  in a tab of their own, in browsers with the Navigation API (verified in Chromium).
  Fallback: the panel and the card check a trusted frame on every `load`, and a frame
  that landed on one of HA's own paths is sent to the same path under the session
  (Home Assistant shows for a moment). Isolated views have neither: their opaque origin
  gets no `navigate` events and cannot be read from the panel, so such a page leaves the
  proxy; trusted mode is the remedy. UniFi OS does this (`location.assign("/login?…")`).

**Bodies and streaming**
- Bodies up to 4 MiB are buffered, and compressible types are compressed.
- Larger or unknown-length bodies, and SSE, are streamed without compression, which would
  hold data back.
- Streams end with their session, like WebSockets. A stream the device cuts off is cut
  off for the browser too, so a truncated download does not look complete.
- WebSockets connect upstream first, then accept the browser with the negotiated
  subprotocol, and relay frames. At most 8 per session. A side that drops without a close
  frame is relayed as close code 1001, never as the reserved 1006.

**Upstream connections**
- Manual web UIs use HA's shared aiohttp connectors (so `.local` names resolve over mDNS),
  one per `verify_ssl` value.
- Device web UIs use their own connector with a resolver that only returns LAN
  addresses (it wraps HA's resolver, so mDNS still works), so a device-supplied host name
  cannot resolve to something else.
- `DummyCookieJar`, because cookies are per user and view, as above.
- At most 6 concurrent requests per site; small device web servers have few sockets.
  Streams release their slot once the headers arrive.
- A 10 s connect timeout, 60 s from the end of the upload to the response headers (an
  upload may take as long as it needs), and no overall limit.

**Safety**
- Targets always come from view config or the device registry, never from the request.
- Everything is admin only in v0.1.
- Unexpected errors are answered with the same sandboxed error response as others.

**Discovery filter.** A discovered URL must point at one of:
- a private IPv4/IPv6 address, or `100.64.0.0/10` (Tailscale/CGNAT);
- a `.local` or `.home.arpa` name, or one in a domain listed in the `local_domains` option;
- a single-label hostname.

It excludes loopback, link-local, multicast, cloud metadata addresses and names,
Supervisor's `172.30.32.0/23` network, `*.localhost`, app hostnames (`core-*`, `local-*`
and `<8 hex digits>-*` for any other repository, like `d5369777-music-assistant`, which
Music Assistant links its players to; `supervisor`, `homeassistant`) and Home Assistant's
own URLs. IPv4-mapped IPv6 addresses are checked as IPv4. Discovered web UIs default to
TLS verification off. Their **Verify SSL certificate** setting selects a verified or
unverified client, both using the same LAN-only resolver. Manual web UIs default to
TLS verification on and use Home Assistant's connector without discovery filtering.

## Storage

Two private stores (`private=True`, `atomic_writes=True`):
- `.storage/local_web_ui`: original device links;
- `.storage/local_web_ui.jar`: site cookies and emulated localStorage per (user, view).

A removed user's data and a removed web UI's data (every user's) are dropped. Removing
the last entry deletes the site data store. The private link journal retains saved URLs
while Home Assistant's device registry writes are pending. A later startup with the
integration loaded prunes originals whose device links are already restored.

## Lifecycle

- The proxy route, the static path of the panel and the WebSocket commands are registered
  once, in `async_setup`; they cannot be unregistered, and they look the hub up per call.
- Option changes are applied in place by the update listener: views are rebuilt from the
  entries, device links and linked devices re-synced, and sidebar panels added, replaced
  or removed. Open views keep working.
- The main panel stays registered while any entry is loaded, even when hidden from the
  sidebar, because it serves the device pages' "Visit" links.
- Sessions live in `hass.data`, outside the entry, so they also survive a reload.
- The panel module URL carries a hash of its content, so it can be cached for long.

## Frontend

A panel is registered with `panel_custom` at `/local-web-ui`. It is a plain web component
with no build step.
- **List view:** "Devices" (with device name and area) and "Sites" (manual), plus a
  notice when discoveries wait to be added. A row opens the web UI; its buttons open it in
  a new tab, open the device page, and open the settings (the entry's page).
- **View page:** a toolbar with back, title, a mode badge, the device page and web UI
  device page, forget my saved logins and data (then reload), reload and open in new tab,
  plus the iframe (with `sandbox` when isolated).
- **Sidebar entries:** web UIs flagged "show in sidebar" get their own entry at
  `/local-web-ui-<view_id>`, using the same component in single-view mode.

**Device page "Visit" link** (off by default)
- The hub switch `link_device_pages` is offered in setup and options. It lets Local Web
  UIs set the owning integration's `configuration_url` to
  `homeassistant://local-web-ui/<view_id>`. Individual web UIs can follow the hub
  setting, opt in with `visit_link: here`, or keep the device URL with `visit_link: device`.
  The hub switch defaults off for new installations. The migration preserves the previous
  effective setting and existing individual overrides.
- Store the original URL before rewriting. If the owning integration sets a new URL,
  save that URL before rewriting again. Restore only a URL that still points here
  and has a recorded original. At startup, recover recorded links before setting up
  entries and applying their current options.
- Turning the hub option off or unloading the hub restores original links that followed
  that option. Disabling or removing a web UI restores its own link. Remove the config entries
  before uninstalling the files so Home Assistant can run the removal hooks.

**Linked devices**
- Each device web UI entry owns a device named "<name> web UI". It shares the device's
  connections (MAC address and so on), or its identifiers when it has no connections, so
  HA 2026.9 shows it in the "Linked devices" card of the device's page. Its "Visit"
  button opens the web UI here.
- The device itself is not changed, so this works alongside, or instead of, the "Visit"
  link above.

**Standalone access.** Every view is reachable without the device page:
- from the panel list;
- at its own bookmarkable route, `/local-web-ui/<view_id>`;
- through "open in new tab", which shows the proxied UI full page (still isolated through
  the CSP header);
- optionally, from its own sidebar entry.

## WebSocket API (admin only)

| command | purpose |
|---|---|
| `local_web_ui/views` | list the views, the number of pending discoveries and the global options |
| `local_web_ui/session {view_id, token?}` | create a session, or extend the caller's own; returns `{url, token, view, expires_in}` |
| `local_web_ui/clear_site_data {view_id}` | forget the caller's cookies and stored data for a view ("log out") |

Adding, ignoring and editing web UIs go through HA's own config entry flows.

## Users who are not admins (0.5)

- A view's `users` option lists user ids, besides admins, who may open it
  (`LocalWebUiHub.may_open`: `user.is_admin or user.id in view.users`). The options form offers
  active, non-system users who are not admins.
- Checked on every proxied request (`proxy._handle_request`): a session whose user may no longer
  open the view is ended (that session only). Sessions remember whether an admin opened them;
  `SessionManager.end_unshared` ends a non-admin's sessions as soon as the view stops being
  shared with them (on every `async_refresh`).
- Websocket API: `views` returns only what the user may open, and for non-admins only
  `view_id, name, subtitle, mode, area, icon`; `session` and `clear_site_data` answer
  `not_found` "not available to you" whether or not the view exists. Admins can still clear
  data of a view that has none right now.
- Panels: a view's sidebar panel is `require_admin` unless it is shared; the list panel unless
  any view is. HA panels are global, so the entry shows for every user then.

## Dashboard card (0.5)

- `custom:local-web-ui-card` (`view_id`, `title`, `aspect_ratio`) and its editor
  (`ha-form`, a select of the views from `local_web_ui/views`) live in the panel's module, which
  is also registered with `frontend.add_extra_js_url` while any entry is loaded (versioned
  by content; removed when the last entry unloads). It is listed in `window.customCards`.
- The card opens its own session (`local_web_ui/session`), keeps it alive every 60 s while
  connected, and points the iframe at the new session when it is renewed; same sandbox as the
  panel for isolated views. In `layout` "grid" (sections) or "panel" it fills its height.
- HA's index page imports extra modules at the same time as its app, and the app replaces
  `window.customElements` with a scoped-registry polyfill as it starts: elements defined
  before that are lost to it. The module therefore defines its elements after
  `customElements.whenDefined("home-assistant")`, in the registry the app ends up with
  (seen in HA 2026.9: the card was "Custom element doesn't exist" on some loads).

## Known limitations

- **HA's security filter** rejects (400) request paths and queries that look like attacks
  (`../`, `<script>`, SQL keywords…), before the proxy sees them, and logs the path, which
  contains the session token, at WARNING. Some router diagnostic pages can trip it.
- Root-relative ES module imports (`import "/x.js"`) cannot be rewritten at runtime.
- `Storage.prototype.getItem.call(localStorage, k)` throws with the emulated storage.
- Iframes a page creates with script (`about:blank`) get their own opaque origin.
- Isolated views: a page that navigates itself by script to a root-relative URL
  (`location.assign("/login")`) leaves the proxy (see Navigation by script). Trusted mode works.
- Isolated views: IndexedDB does not survive a reload; shared workers, and workers a
  worker starts, are not available.

## Out of scope (designed for)

- A pluggable transport, for example the ESPHome native-API tunnel from variant 1.

