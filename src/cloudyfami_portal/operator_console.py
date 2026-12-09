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

With a client of its own (`--name 營運台`), it also reads and switches each household's HCA
permissions, by sealed messages to that household's HCA (see hca_permissions). Without one, that page
says the console has no client to ask with.
"""
import hmac
import json
import os
import re
import secrets
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib import parse

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from . import hca_permissions, push
from .bonds import BondError
from .custom_clients import CustomClientError
from .devices import FAMILY_INVITE_SECONDS, INVITE_SECONDS, DeviceError
from .endorsement import OPERATOR, Endorsement, same_fingerprint
from .endorsement import fingerprint as keys_fingerprint
from .envelope import EnvelopeError
from .http_link import PortalError
from .identity import Registry, RegistryError, Role
from .keys import KeyStoreError
from .member_requests import RequestError
from .sealing import SealError

DEFAULT_PORT = 8792
PAGE = Path(__file__).with_name('operator.html')
CHANGE_HEADER = 'X-Cloudyfami-Operator'
POLICY = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; "
          "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


class Refused(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _person(principal, key, devices):
    return {'name': principal.name, 'role': principal.role.value, 'household': principal.customer,
            'service': principal.service, 'disabled': principal.disabled, 'home': principal.home,
            'family': principal.family, 'title': principal.title, 'full_name': principal.full_name, 'devices': devices,
            'key': key.to_json()['fingerprint'] if key else None, 'key_updated_at': key.updated_at if key else None}


def people(registry):
    keys = {key.name: key for key in registry.keys.list()}
    return [_person(principal, keys.get(principal.name), len(registry.devices.list(principal.name)))
            for principal in registry.list()]


def _text(data, field, *, required=True):
    value = data.get(field)
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise Refused(400, f'請填{ {"name": "名稱", "household": "戶名"}[field] }')
        return None
    if not isinstance(value, str):
        raise Refused(400, f'{field} 要是文字')
    return value.strip()


def hca_clients(registry):
    """Each household's HCA that answers permission requests: the enabled client named hca-<household>.
    Other clients of the HCA, such as its general assistant (hca-<household>-assistant), are not listed."""
    return [{'hca': principal.name, 'household': principal.customer} for principal in registry.list()
            if principal.role is Role.CLIENT and not principal.disabled and principal.customer
            and principal.name == f'hca-{principal.customer}']


class Asker:
    """The console's own client, asking one HCA at a time."""

    def __init__(self, client, timeout=hca_permissions.TIMEOUT):
        self.client, self.timeout = client, timeout
        self._lock = threading.Lock()

    def ask(self, registry, hca, body, *, change=False):
        if hca not in {item['hca'] for item in hca_clients(registry)}:
            raise Refused(404, f'「{hca}」不是登記中、可用的 HCA')
        check = (f'修改可能已經寄到，{hca_permissions.EXPIRES} 秒內 HCA 收到仍會套用；'
                 '請過一下按「取回清單」確認改了沒有，再決定要不要重送') if change else ''
        with self._lock:
            try:
                return hca_permissions.ask(self.client, hca, body, timeout=self.timeout)
            except TimeoutError as error:
                raise Refused(504, f'{hca} 沒有回應（可能不在線或忙碌）。' + (check or '請稍後再試')) from error
            except hca_permissions.PermissionsError as error:
                if error.code == 'bad_reply':
                    raise Refused(502, f'{hca}：{error}。' + check) from error
                raise Refused(409, f'{hca}：{error}') from error
            except (PortalError, KeyStoreError, SealError) as error:
                raise Refused(502, f'和 {hca} 往來時出錯：{error}。' + check) from error


def operator_signing_key(db):
    """The operator's signing key (ADR 0045), kept next to the database and made the first time; its public
    half is written to the registry, where clients fetch it."""
    path = Path(f'{db}.operator-sign-key')
    if not path.exists():
        fd, staging = tempfile.mkstemp(dir=path.parent, prefix='.operator-sign-')
        try:
            with os.fdopen(fd, 'wb') as target:
                target.write(Ed25519PrivateKey.generate().private_bytes_raw())
            try:
                os.link(staging, path)   # a console started at the same moment may have put its own first
            except FileExistsError:
                pass
        finally:
            os.unlink(staging)
    return Ed25519PrivateKey.from_private_bytes(path.read_bytes())


def households(registry, switches):
    """Each household with its switches on the platform (2026-12-10: phone reminders, `push`)."""
    names = sorted({principal.customer for principal in registry.list()
                    if principal.role is Role.CLIENT and principal.customer and not principal.service})
    return [{'household': name, 'push': switches.setting(name)} for name in names]


def act(registry, method, parts, data, asker=None, operator_key=None, switches=None):
    """One request's work on the registry, or with an HCA through `asker`: (status, body)."""
    if parts[:2] == ['api', 'hca'] and len(parts) > 2 and asker is None:
        raise Refused(409, '營運主控台沒有設定自己的收發身分（--name 營運台），問不了 HCA')
    match method, parts:
        case 'GET', ['api', 'households'] if switches is not None:
            return 200, {'households': households(registry, switches)}
        case 'POST', ['api', 'households', household, 'push'] if switches is not None:
            if not isinstance(data.get('enabled'), bool):
                raise Refused(400, '要寫 enabled: true 或 false')
            switches.set_setting(household, data['enabled'], by='營運台')
            return 200, {'households': households(registry, switches)}
        case 'GET', ['api', 'hca']:
            return 200, {'hcas': hca_clients(registry), 'asker': asker.client.name if asker else None}
        case 'GET', ['api', 'hca', hca, 'permissions']:
            return 200, asker.ask(registry, hca, hca_permissions.get_body(history=50))
        case 'POST', ['api', 'hca', hca, 'permissions']:
            try:
                body = hca_permissions.set_body(data.get('changes'), data.get('by'))
            except hca_permissions.PermissionsError as error:
                raise Refused(400, str(error)) from error
            state = asker.ask(registry, hca, body, change=True)
            if 'history' in state:
                return 200, state
            # The HCA may answer a change without its history; ask again so the page shows the record.
            # The change is applied either way, so a failure here must not read as the change failing.
            try:
                return 200, asker.ask(registry, hca, hca_permissions.get_body(history=50))
            except Refused:
                return 200, {**state, 'history_note': '切換紀錄這次沒取到，稍後按「取回清單」就看得到。'}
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
        # ADR 0045: families, devices and invite codes.
        case 'GET', ['api', 'families']:
            return 200, {'families': registry.families(), 'hosts': registry.hosts()}
        case 'POST', ['api', 'families', family, 'host']:
            host = data.get('host')
            registry.set_host(family, host.strip() if isinstance(host, str) and host.strip() else None)
            return 200, {'families': registry.families(), 'hosts': registry.hosts()}
        case 'GET', ['api', 'notices']:
            return 200, {'notices': registry.notices.recent()}
        case 'POST', ['api', 'families']:
            registry.add_family(_text(data, 'name'))
            return 200, {'families': registry.families()}
        case 'POST', ['api', 'people', name, 'family']:
            family, title = data.get('family') or None, data.get('title')
            registry.place(name, family=family, title=title if isinstance(title, str) else None)
            return 200, {'name': name}
        case 'GET', ['api', 'people', name, 'devices']:
            return 200, {'devices': [device.to_json() for device in registry.devices.list(name)]}
        case 'POST', ['api', 'people', name, 'devices', device_id, 'remove']:
            registry.devices.remove(name, device_id)
            return 200, {'name': name}
        case 'POST', ['api', 'people', name, 'endorse'] if operator_key is not None:
            published = registry.keys.get(name)
            if published is None or published.sign_key is None:
                raise Refused(404, f'{name} 還沒有用新版登記金鑰，沒辦法背書')
            if published.previous_key is None:
                raise Refused(409, f'{name} 沒有被換掉的舊金鑰，不需要背書')
            actual = keys_fingerprint(published.public_key, published.sign_key)
            if not same_fingerprint(_text(data, 'fingerprint'), published.public_key, published.sign_key):
                raise Refused(409, f'{name} 的新金鑰指紋是 {actual}，和本人唸的不一樣；沒有背書')
            registry.keys.endorse(Endorsement.make(operator_key, name, OPERATOR, 'operator', published.previous_key,
                                                   published.public_key, published.sign_key, int(time.time())))
            return 200, {'name': name, 'fingerprint': actual}
        case 'GET', ['api', 'bonds']:
            return 200, {'bonds': [{**bond.to_json(), 'log': registry.bonds.log(bond.id)}
                                   for bond in registry.bonds.everything()]}
        case 'POST', ['api', 'bonds', bond_id, 'break']:
            return 200, registry.bonds.end(bond_id, '營運端', operator=True).to_json()
        case 'GET', ['api', 'member-requests']:
            return 200, {'pending': [item.to_json() for item in registry.requests.pending()],
                         'recent': [item.to_json() for item in registry.requests.recent()]}
        case 'POST', ['api', 'member-requests', request_id, 'approve']:
            name, code, expires_at = registry.approve_request(request_id, '營運端')
            return 200, {'name': name, 'code': code, 'expires_at': expires_at}
        case 'POST', ['api', 'member-requests', request_id, 'reject']:
            registry.reject_request(request_id, '營運端', data.get('reason'))
            return 200, {'id': request_id}
        # ADR 0047: review custom clients' declarations; every decision is an approval signed with the
        # operator's key, which the household's HCA checks for itself.
        case 'GET', ['api', 'custom-clients']:
            custom = registry.custom
            return 200, {'capabilities': [item.to_json() for item in custom.catalogue.values()],
                         'pending': custom.submissions(status='pending'),
                         'clients': [custom.describe(name) for name in custom.owners()]}
        case 'GET', ['api', 'custom-clients', 'submissions', submission_id]:
            submission = registry.custom.submission(submission_id, program=True)
            if submission is None:
                raise Refused(404, '沒有這份申報單')
            return 200, submission
        case 'POST', ['api', 'custom-clients', 'submissions', submission_id, 'decide'] if operator_key is not None:
            return 200, registry.custom.decide(submission_id, data.get('decisions'), operator_key,
                                               days=data.get('days'), by=OPERATOR)
        case 'POST', ['api', 'custom-clients', name, 'amend'] if operator_key is not None:
            if not registry.is_custom(name):
                raise Refused(404, f'{name} 不是專屬客戶端')
            return 200, registry.custom.amend(name, operator_key, by=OPERATOR, block=data.get('block') or (),
                                              unblock=data.get('unblock') or (), reason=data.get('reason'))
        case 'POST', ['api', 'people', name, 'invite']:
            seconds = FAMILY_INVITE_SECONDS if data.get('long') is True else INVITE_SECONDS
            code, expires_at = registry.devices.invite(name, seconds=seconds)
            return 200, {'name': name, 'code': code, 'expires_at': expires_at}
    raise Refused(404, '沒有這個功能')


class OperatorConsole:
    def __init__(self, db, port=DEFAULT_PORT, client=None):
        registry = Registry(db)
        switches = self.switches = push.Store(db)
        operator_key = operator_signing_key(db)
        self.operator_public = operator_key.public_key().public_bytes_raw()
        registry.set_operator_sign_key(self.operator_public)
        asker = self.asker = Asker(client) if client is not None else None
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
                        if length > 65536:
                            raise Refused(413, '內容太大')
                        try:
                            data = json.loads(self.rfile.read(length) or b'{}')
                        except ValueError as error:
                            raise Refused(400, '內容不是 JSON') from error
                        if not isinstance(data, dict):
                            raise Refused(400, '內容要是 JSON 物件')
                    parts = [parse.unquote(part) for part in url.path.strip('/').split('/')]
                    status, body = act(registry, method, parts, data, asker, operator_key, switches)
                except Refused as error:
                    status, body = error.status, {'error': str(error)}
                except (RegistryError, EnvelopeError, DeviceError, RequestError, BondError,
                        CustomClientError) as error:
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
        self.switches.close()


_PLAIN = [(re.compile(r'(.+) is already registered'), r'「\1」已經登記過了'),
          (re.compile(r'(.+) is not registered'), r'沒有登記「\1」'),
          (re.compile(r'.* must not contain control characters or "/"'), '名稱不能有「/」或控制字元'),
          (re.compile(r'.* must be 1\.\.\d+ bytes'), '名稱太長或是空的')]


def _plain(message):
    for pattern, replacement in _PLAIN:
        if pattern.fullmatch(message):
            return pattern.sub(replacement, message)
    return message
