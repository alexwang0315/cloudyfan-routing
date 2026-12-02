"""The web console served from this computer instead of the platform (#107, ADR 0039 decision 2, rule 8).

The console seals and opens messages in the browser, but a page the platform serves is only as
trustworthy as the platform: one that is broken into, or a tunnel that opens TLS, could serve a page
that reads what you type. Served from here, the page is the copy installed with this package; the
platform only ever answers its HTTP requests, and the page may connect to nothing else.

    cloudyfami-portal console --platform https://the-platform

serves it at http://127.0.0.1:8791/. The browser treats 127.0.0.1 as a secure origin, as WebCrypto
needs. The platform lets loopback origins call it across sites (CORS, see `http_link`).
"""
import html
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib import parse

from .http_link import CONSOLE, HOME, page_bytes

DEFAULT_PORT = 8791


class PlatformUrlError(ValueError):
    pass


_HOST = re.compile(r'[a-z0-9.-]+')
_PORT = re.compile(r'[0-9]{1,5}')
_PATH = re.compile(r"[A-Za-z0-9._~/%-]*")


def platform_origin(url):
    """The platform's origin (scheme, host and port, lower case), from its URL; refuses anything but
    plain http(s), since the origin goes into the page's Content-Security-Policy. A host is a name or an
    IPv4 address: a Content-Security-Policy cannot name an IPv6 one. The port is left out when it is the
    scheme's own, as browsers do."""
    refused = PlatformUrlError(f'the platform URL must be http:// or https://, a host name or IPv4 address, an '
                               f'optional port and path, and nothing else: {url!r}')
    try:
        parts = parse.urlsplit(url)
    except ValueError as error:
        raise refused from error
    host, _, port = parts.netloc.lower().partition(':')
    if parts.scheme not in ('http', 'https') or parts.query or parts.fragment or not _HOST.fullmatch(host) \
            or not _PATH.fullmatch(parts.path) or (port and not (_PORT.fullmatch(port) and 0 < int(port) < 65536)):
        raise refused
    if port and int(port) == {'http': 80, 'https': 443}[parts.scheme]:
        port = ''
    return f'{parts.scheme}://{host}' + (f':{int(port)}' if port else '')


def page(platform, source=CONSOLE):
    """An installed page (the console, or the household page), told to talk to `platform`."""
    parts = parse.urlsplit(platform)
    url = platform_origin(platform) + parts.path.rstrip('/')
    meta = f'<meta name="cloudyfami-platform" content="{html.escape(url, quote=True)}">'
    return page_bytes(source).replace(b'<head>', b'<head>\n' + meta.encode('utf-8'), 1)


def policy(platform):
    """Content Security Policy: the page's own inline code, and connections to the platform alone."""
    return ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; "
            f"connect-src {platform_origin(platform)}; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


class ConsoleServer:
    def __init__(self, platform, host='127.0.0.1', port=DEFAULT_PORT):
        pages = {'/': page(platform), '/console': page(platform), '/home': page(platform, HOME)}
        csp = policy(platform)

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                body = pages.get(parse.urlsplit(self.path).path)
                if body is None:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Content-Security-Policy', csp)
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                self.wfile.write(body)

        self._server = ThreadingHTTPServer((host, port), Handler)
        self._server.daemon_threads = True

    @property
    def url(self):
        host, port = self._server.server_address[:2]
        return f'http://{host}:{port}/'

    def serve_forever(self):
        self._server.serve_forever()

    def shutdown(self):
        self._server.shutdown()
        self._server.server_close()
