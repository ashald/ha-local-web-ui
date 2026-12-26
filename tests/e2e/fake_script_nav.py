"""A stand-in web UI that navigates itself by script, for end-to-end tests.

Like UniFi OS: "/" sends the browser to "/login?redirect=<path>" with
location.assign(), "/replace" does the same with location.replace(), "/href"
with location.href = ..., and "/login" shows a login page. Through the proxy the
frame must end on the proxied /login, never on Home Assistant's own.

Usage: python fake_script_nav.py [port]
"""

import sys

from aiohttp import web

NAVIGATE = """<!doctype html><html><head><title>Script navigation</title></head><body>
<p id="state">navigating</p>
<script>
setTimeout(function () {
  var to = "/login?redirect=" + encodeURIComponent(location.pathname);
  %s
}, 200);
</script></body></html>"""

CALLS = {
    "/": "location.assign(to);",
    "/replace": "location.replace(to);",
    "/href": "location.href = to;",
}

LOGIN = """<!doctype html><html><head><title>Device login</title></head><body>
<h1 id="login">Device login</h1><p id="redirect"></p>
<script>document.getElementById("redirect").textContent =
  new URLSearchParams(location.search).get("redirect");</script></body></html>"""


async def page(request: web.Request) -> web.Response:
    if request.path == "/login":
        return web.Response(text=LOGIN, content_type="text/html")
    call = CALLS.get(request.path)
    if call is None:
        raise web.HTTPNotFound
    return web.Response(text=NAVIGATE % call, content_type="text/html")


def main() -> None:
    app = web.Application()
    app.router.add_get("/{tail:.*}", page)
    web.run_app(app, port=int(sys.argv[1]) if len(sys.argv) > 1 else 8082)


if __name__ == "__main__":
    main()
