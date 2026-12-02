"""The operator's console (#113): register who may use the platform, issue and replace their tokens,
put them in households, disable them. It acts on the platform's database directly, through the same
Registry the `admin` command uses, and only on this computer:

    cloudyfami-portal operator --db PATH [--port 8792]

It listens on 127.0.0.1 alone and adds nothing to the public platform, so the internet has no way in.
Other programs and accounts on this computer can reach 127.0.0.1 too, so every API request carries a
secret made at start and printed only in the URL the operator opens (after '#', so it never travels in
a request line or a log). A web page elsewhere could not send that header without a CORS preflight,
which this server never grants, and a request must name the console by its own address (no DNS
rebinding).
"""
import hmac
import json
import re
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib import parse

from .envelope import EnvelopeError
from .identity import Registry, RegistryError, Role

DEFAULT_PORT = 8792
PAGE = Path(__file__).with_name('operator.html')
CHANGE_HEADER = 'X-Cloudyfami-Operator'
POLICY = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; "
          "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


class Refused(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _person(principal, key):
    return {'name': principal.name, 'role': principal.role.value, 'household': principal.customer,
            'service': principal.service, 'disabled': principal.disabled, 'home': principal.home,
            'key': key.to_json()['fingerprint'] if key else None, 'key_updated_at': key.updated_at if key else None}


def people(registry):
    keys = {key.name: key for key in registry.keys.list()}
    return [_person(principal, keys.get(principal.name)) for principal in registry.list()]


def _text(data, field, *, required=True):
    value = data.get(field)
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise Refused(400, f'請填{ {"name": "名稱", "household": "戶名"}[field] }')
        return None
    if not isinstance(value, str):
        raise Refused(400, f'{field} 要是文字')
    return value.strip()


def act(registry, method, parts, data):
    """One request's work on the registry: (status, body)."""
    match method, parts:
        case 'GET', ['api', 'people']:
            return 200, {'people': people(registry)}
        case 'POST', ['api', 'people']:
            name, household = _text(data, 'name'), _text(data, 'household', required=False)
            role = data.get('role', 'client')
            if role not in ('client', 'operator'):
                raise Refused(400, '身分只能是住戶（client）或營運者（operator）')
            token = registry.add(name, Role(role), customer=household if role == 'client' else None)
            return 200, {'name': name, 'token': token}
        case 'POST', ['api', 'people', name, 'token']:
            return 200, {'name': name, 'token': registry.rotate(name)}
        case 'POST', ['api', 'people', name, ('disable' | 'enable') as change]:
            getattr(registry, change)(name)
            return 200, {'name': name}
        case 'POST', ['api', 'people', name, 'household']:
            registry.set(name, customer=_text(data, 'household'))
            return 200, {'name': name}
    raise Refused(404, '沒有這個功能')


class OperatorConsole:
    def __init__(self, db, port=DEFAULT_PORT):
        registry = Registry(db)
        self.secret = secret = secrets.token_urlsafe(24)
        self.registry = registry
        page = PAGE.read_bytes()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _own_address(self):
                host, port = self.server.server_address[:2]
                return self.headers.get('Host') in (f'{host}:{port}', f'localhost:{port}')

            def _answer(self, status, body, content_type='application/json; charset=utf-8'):
                if not isinstance(body, bytes):
                    body = json.dumps(body, ensure_ascii=False).encode('utf-8')
                self.send_response(status)
                self.send_header('Content-Type', content_type)
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Security-Policy', POLICY)
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.end_headers()
                self.wfile.write(body)

            def _handle(self, method):
                if not self._own_address():
                    self._answer(421, {'error': '只接受用 127.0.0.1 或 localhost 打開'})
                    return
                url = parse.urlsplit(self.path)
                if method == 'GET' and url.path in ('/', '/operator'):
                    self._answer(200, page, 'text/html; charset=utf-8')
                    return
                try:
                    data = {}
                    if not hmac.compare_digest(self.headers.get(CHANGE_HEADER, ''), secret):
                        raise Refused(403, '鑰匙不對：請用 operator 指令印出的完整網址打開（含 # 後面那段）')
                    if method == 'POST':
                        length = int(self.headers.get('Content-Length') or 0)
                        if length > 4096:
                            raise Refused(413, '內容太大')
                        try:
                            data = json.loads(self.rfile.read(length) or b'{}')
                        except ValueError as error:
                            raise Refused(400, '內容不是 JSON') from error
                        if not isinstance(data, dict):
                            raise Refused(400, '內容要是 JSON 物件')
                    parts = [parse.unquote(part) for part in url.path.strip('/').split('/')]
                    status, body = act(registry, method, parts, data)
                except Refused as error:
                    status, body = error.status, {'error': str(error)}
                except (RegistryError, EnvelopeError) as error:
                    status, body = 400, {'error': _plain(str(error))}
                self._answer(status, body)

            def do_GET(self):
                self._handle('GET')

            def do_POST(self):
                self._handle('POST')

        self._server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
        self._server.daemon_threads = True

    @property
    def url(self):
        host, port = self._server.server_address[:2]
        return f'http://{host}:{port}/'

    @property
    def private_url(self):
        """The URL to open: the page, with the secret where the page reads it and no request carries it."""
        return f'{self.url}#{self.secret}'

    def serve_forever(self):
        self._server.serve_forever()

    def shutdown(self):
        self._server.shutdown()
        self._server.server_close()
        self.registry.close()


_PLAIN = [(re.compile(r'(.+) is already registered'), r'「\1」已經登記過了'),
          (re.compile(r'(.+) is not registered'), r'沒有登記「\1」'),
          (re.compile(r'.* must not contain control characters or "/"'), '名稱不能有「/」或控制字元'),
          (re.compile(r'.* must be 1\.\.\d+ bytes'), '名稱太長或是空的')]


def _plain(message):
    for pattern, replacement in _PLAIN:
        if pattern.fullmatch(message):
            return pattern.sub(replacement, message)
    return message
