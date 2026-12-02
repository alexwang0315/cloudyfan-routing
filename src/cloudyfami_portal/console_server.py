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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib import parse

from .http_link import CONSOLE

DEFAULT_PORT = 8791


class PlatformUrlError(ValueError):
    pass


def platform_origin(url):
    """The platform's origin (scheme, host and port), from its URL; refuses anything but http(s)."""
    parts = parse.urlsplit(url)
    if parts.scheme not in ('http', 'https') or not parts.hostname or parts.query or parts.fragment \
            or parts.username or parts.password:
        raise PlatformUrlError(f'the platform URL must be http:// or https:// with a host and nothing after '
                               f'its path: {url!r}')
    return f'{parts.scheme}://{parts.netloc}'


def page(platform):
    """The installed console, told to talk to `platform`."""
    meta = f'<meta name="cloudyfami-platform" content="{html.escape(platform.rstrip("/"), quote=True)}">'
    return CONSOLE.read_bytes().replace(b'<head>', b'<head>\n' + meta.encode('utf-8'), 1)


def policy(platform):
    """Content Security Policy: the page's own inline code, and connections to the platform alone."""
    return ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; "
            f"connect-src {platform_origin(platform)}; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


class ConsoleServer:
    def __init__(self, platform, host='127.0.0.1', port=DEFAULT_PORT):
        body, csp = page(platform), policy(platform)

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if parse.urlsplit(self.path).path not in ('/', '/console'):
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
