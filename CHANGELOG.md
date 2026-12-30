# Changelog

Releases are on [GitHub](https://github.com/ashald/ha-local-web-ui/releases); each one has
fuller notes. HACS offers releases only.

## 0.5.6 (2026-12-30)
- New installations start with original device Visit links preserved. Upgrades from
  0.5.3 or earlier keep their previous global setting and individual overrides.
- If you already upgraded through 0.5.4 or 0.5.5, turn on the global Visit link switch
  or individual **Open the web UI here** choices again if you had them on before.

## 0.5.5 (2026-12-30)
- Fix startup on Home Assistant 2026.12 when device identifiers have a third component.
  This release includes all 0.5.4 changes below.

## 0.5.4 (2026-12-30, withdrawn)
- Replacing a device's original Visit link is opt-in at setup or in global options.
  Existing installations reset to off and restore saved links.
- Save the original link before replacing it and recover it on startup and removal.
- Honor **Verify SSL certificate** for discovered device web UIs.
- Redact shared user IDs in diagnostics and omit host subtitles for non-admins.

## 0.5.3 (2026-12-28)
- Docs: tested web UIs, security notes, install from the Marketplace, limitations for apps
  that expect to sit at `/`. CI runs the HACS checks with nothing skipped. No code changes.

## 0.5.2 (2026-12-27)
- Fix: pages that navigate themselves by script (`location.assign`, `replace` or
  `href = "/…"`, as UniFi OS does on its way to its login) now stay in the proxy in trusted
  web UIs and in a tab of their own. Isolated web UIs can't catch these navigations: use
  trusted mode for such pages (see Limitations in the README).

## 0.5.1 (2026-12-27)
- Fix: web UIs that build their own URLs under a path (WLED 0.15 and newer) no longer get the
  proxy prefix twice. In HTML pages, `url(` now counts only as a CSS token.

## 0.5.0 (2026-11-16)
- Share a web UI with users who are not admins (*Who else can open it*), checked on every
  request.
- Dashboard card `custom:local-web-ui-card`, with a visual editor and a card picker entry.

## 0.4.0 (2026-11-15)
- *Tell the site who is viewing*: a short-lived OpenID Connect style JWT signed by Home
  Assistant, with discovery and JWKS so sites and gateways (oauth2-proxy) can verify it.

## 0.3.12 (2026-11-12)
- Isolated web UIs get an in-memory IndexedDB and can start web workers, module workers
  included.

## 0.3.10 – 0.3.11 (2026-11-12)
- Discovery: apps (add-ons) from any repository are no longer offered as device web UIs;
  stale offers are withdrawn; one offer per URL.

## 0.3.6 – 0.3.9 (2026-09-29 – 2026-10-07)
- WebSocket and EventSource stay native objects (fixes noVNC and others that check them).
- An API token per web UI, sent as Bearer, `X-Api-Key` or a header you name.
- HTTP Digest authentication.
- More device headers that could act on Home Assistant's origin are dropped.
- Discovery no longer treats the domain of Home Assistant's own address as local.

## 0.3.0 – 0.3.5 (2026-09-25 – 2026-09-26)
- One config entry per web UI; global settings in their own entry.
- Linked devices, Visit links that open the web UI in Home Assistant, list buttons.
- Configurable local domain suffixes for discovery.

## 0.2.0 (2026-09-25)
- First public version: discovery, isolated and trusted modes, stored logins, per-user
  cookies and storage, follows a site's move from http to https.
