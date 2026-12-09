"""The internet link: an HTTP adapter in front of the relay, and the client that dials out to it."""
import base64
import binascii
import contextlib
import hashlib
import json
import logging
import re
import select
import socket
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib import error, parse, request

from .acked import AckedIds
from .bonds import BondError
from .connectivity import Connectivity, Mode
from .devices import COMMITMENT_BYTES, PAIRING_KEY_BYTES, RANDOM_BYTES, DeviceError
from .endorsement import Endorsement, EndorsementError, same_fingerprint
from .endorsement import fingerprint as keys_fingerprint
from .envelope import Envelope, EnvelopeError, Kind, hca_defect
from .identity import Action, NotAllowed, RegistryError, Role
from .keys import FingerprintMismatch, KeyChanged, NoKey, UnknownPeer
from .custom_clients import CustomClientError
from .member_requests import RequestError
from .permission import PHASE_ONE_OPEN, RELATION_TEXT, SAME_HOUSEHOLD, SERVICE, Refused
from .push import PushError
from .quota import QuotaExceeded, RateLimiter, check_message_size
from .relay import Conflict, NotFound, State
from .sealing import CHUNK, SealError, fingerprint, open_chunk, open_sealed, seal, seal_chunk
from .transfer import (
    DEFAULT_CHUNK,
    SEALED_CHUNK_MAX,
    ChunkUnavailable,
    FileChanged,
    Manifest,
    StorageFull,
    TransferError,
    open_file_info,
    seal_file,
)

LINK = 'http'
MAX_WAIT_SECONDS = 30.0
MAX_RELATIONS = 50       # clients one GET /v1/relations asks about
MAX_REQUEST_BYTES = 8 * 1024 * 1024
MAX_BODY_BYTES = max(MAX_REQUEST_BYTES, SEALED_CHUNK_MAX)


CONSOLE = Path(__file__).with_name('console.html')
HOME = Path(__file__).with_name('home.html')
SERVICE_WORKER = Path(__file__).with_name('sw.js')
MANIFEST = Path(__file__).with_name('manifest.webmanifest')
ICON = Path(__file__).with_name('icon-180.png')
CLIENT = Path(__file__).with_name('client.js')


BUILD_MARK = b'{{BUILD}}'


def page_bytes(page):
    """A page as it is served: one file, with the code both pages share put in where it asks for it, and its
    build (`page_build`) where it asks for that, so a page left open can tell it is from an earlier one."""
    whole = page.read_bytes().replace(b'/*{{CLIENT}}*/', CLIENT.read_bytes(), 1)
    return whole.replace(BUILD_MARK, _build(whole).encode('ascii'))


def _build(whole):
    return hashlib.sha256(whole).hexdigest()[:12]


def page_build(page):
    """Twelve hex digits that change whenever the page or the code it shares changes (2026-12-07: a phone kept
    a page open from before a fix, and it went on holding answers back)."""
    return _build(page.read_bytes().replace(b'/*{{CLIENT}}*/', CLIENT.read_bytes(), 1))
# Pages from these may call the platform across sites (#107): the console served from the user's own
# computer (`cloudyfami-portal console`), at any port. Only a bearer token authorises a request, never a
# cookie, so letting a page call does not let it act as anyone.
_LOOPBACK_ORIGIN = re.compile(r'http://(127\.0\.0\.1|localhost|\[::1\])(:[0-9]{1,5})?')
CORS_METHODS = 'GET, POST, PUT, DELETE'
CORS_HEADERS = 'Authorization, Content-Type'
OPEN_ROUTES = {('GET', ('health',)), ('GET', ('',)), ('GET', ('console',)), ('GET', ('home',)),
               ('GET', ('sw.js',)), ('GET', ('manifest.webmanifest',)), ('GET', ('icon-180.png',)), ('GET', ('v1', 'build')),
               # ADR 0045: a new device has no token yet. Starting a pairing and redeeming an invite are limited
               # to PAIRING_PER_MINUTE a minute for each address; following a pairing takes its secret instead.
               ('POST', ('v1', 'pairings')), ('POST', ('v1', 'invites', 'redeem'))}
PAIRING_PER_MINUTE = 10
LOOKUPS_PER_MINUTE = 60


def _open_route(method, parts):
    return (method, tuple(parts)) in OPEN_ROUTES or _follows_pairing(method, parts)


def _follows_pairing(method, parts):
    return method == 'POST' and len(parts) == 4 and parts[:2] == ['v1', 'pairings'] and parts[3] in ('follow', 'reveal')


def _b64(data, field, size=None):
    try:
        value = base64.b64decode(data[field], validate=True)
    except (KeyError, TypeError, binascii.Error) as exc:
        raise BadRequest(f'{field} must be base64') from exc
    if size is not None and len(value) != size:
        raise BadRequest(f'{field} must be {size} bytes')
    return value


class BadRequest(ValueError):
    pass


class _Unauthenticated(Exception):
    pass


class _Page(bytes):
    """An HTML page, as opposed to raw chunk bytes."""


class _Asset(bytes):
    """A file /home needs besides the page (its service worker, manifest and icon), with its own type."""

    def __new__(cls, data, content_type):
        asset = super().__new__(cls, data)
        asset.content_type = content_type
        return asset


def _message_id(text):
    try:
        raw = bytes.fromhex(text)
    except ValueError as exc:
        raise BadRequest('message id must be hex') from exc
    if len(raw) != 16:
        raise BadRequest('message id must be 16 bytes')
    return raw


def _wait(query):
    try:
        return max(0.0, min(MAX_WAIT_SECONDS, float(query.get('wait', ['0'])[0])))
    except ValueError as exc:
        raise BadRequest('wait must be a number of seconds') from exc


def _only(query):
    """`only=<id>,<id>`: hand out just these messages and leave the rest of the inbox alone."""
    ids = [item for value in query.get('only', []) for item in value.split(',') if item]
    if len(ids) > 100:
        raise BadRequest('only takes at most 100 message ids')
    return {_message_id(item).hex() for item in ids}


def _chunk_index(text):
    try:
        return int(text)
    except ValueError as exc:
        raise BadRequest('chunk index must be a whole number') from exc


def _public_key(data):
    try:
        return base64.b64decode(data['public_key'], validate=True)
    except (KeyError, TypeError, binascii.Error) as exc:
        raise BadRequest('body must be {"public_key": "<base64 of the raw X25519 public key>"}') from exc


def _consent_reply(client, peer, consented, relation):
    note = RELATION_TEXT[relation]
    if consented and relation in (SAME_HOUSEHOLD, SERVICE):
        note += '；這個同意目前沒有作用'
    return {'client': client, 'peer': peer, 'consented': consented, 'relation': relation, 'note': note}


def _peer_gone(sock):
    """True when the client closed its end: the socket reads as ended. Bytes waiting there (a next request on a
    kept-alive connection) are only peeked at, never taken."""
    try:
        readable, _, _ = select.select([sock], [], [], 0)
        return bool(readable) and sock.recv(1, socket.MSG_PEEK) == b''
    except (OSError, ValueError):
        return True


def _bearer(header):
    scheme, _, token = (header or '').partition(' ')
    return token.strip() if scheme.lower() == 'bearer' else None


def _client_address(handler):
    """The caller's address. A tunnel or proxy on this computer reports the real one in a header; a caller
    that reaches the platform directly could write any header, so its own address counts."""
    peer = handler.client_address[0]
    if peer in ('127.0.0.1', '::1'):
        for header in ('CF-Connecting-IP', 'X-Forwarded-For'):
            value = handler.headers.get(header)
            if value:
                return value.split(',')[0].strip()
    return peer


class AccessLog:
    """One JSON line per request. Past `max_bytes` the file is renamed to `<path>.1`, replacing the
    previous one, so the log never takes more than about twice that."""

    def __init__(self, path, *, max_bytes=10 * 1024 * 1024):
        self.path = Path(path).expanduser()
        self.max_bytes = max_bytes
        self._lock = threading.Lock()
        self._file = open(self.path, 'a', encoding='utf-8')  # noqa: SIM115

    def write(self, record):
        line = json.dumps(record, ensure_ascii=False) + '\n'
        with self._lock:
            if self._file.tell() + len(line.encode('utf-8')) > self.max_bytes and self._file.tell() > 0:
                self._file.close()
                self.path.replace(self.path.with_name(self.path.name + '.1'))
                self._file = open(self.path, 'a', encoding='utf-8')  # noqa: SIM115
            self._file.write(line)
            self._file.flush()

    def close(self):
        with self._lock:
            self._file.close()


def _handler(relay, transfers, registry, access_log, rate, console_origins, pusher=None):
    def allowed_origin(origin):
        return origin is not None and (_LOOPBACK_ORIGIN.fullmatch(origin) is not None or origin in console_origins)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *args):
            pass

        def _cors(self):
            origin = self.headers.get('Origin')
            self.send_header('Vary', 'Origin')
            if allowed_origin(origin):
                self.send_header('Access-Control-Allow-Origin', origin)

        def do_OPTIONS(self):
            """A browser's preflight before a cross-site call from the console."""
            try:
                self._read_body()
            except BadRequest:
                self.close_connection = True
                self.send_response(400)
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            self.send_response(204)
            self._cors()
            if allowed_origin(self.headers.get('Origin')):
                self.send_header('Access-Control-Allow-Methods', CORS_METHODS)
                self.send_header('Access-Control-Allow-Headers', CORS_HEADERS)
                self.send_header('Access-Control-Max-Age', '600')
            self.end_headers()

        def do_GET(self):
            self._dispatch('GET')

        def do_POST(self):
            self._dispatch('POST')

        def do_PUT(self):
            self._dispatch('PUT')

        def do_DELETE(self):
            self._dispatch('DELETE')

        def _dispatch(self, method):
            url = parse.urlsplit(self.path)
            parts = [parse.unquote(part) for part in url.path.strip('/').split('/')]
            query = parse.parse_qs(url.query)
            principal = refused = over = None
            self._claimed = None
            self._device = None
            self._would_refuse = None
            try:
                # Read the whole body before routing, whether or not the route uses it. A proxy such as
                # the tunnel reuses connections, and unread bytes would prefix the next request.
                self._body = self._read_body()
                if _open_route(method, parts):
                    if method == 'POST' and not _follows_pairing(method, parts):
                        rate.take(f'address {_client_address(self)}', PAIRING_PER_MINUTE)
                else:
                    found = registry.authenticate_device(_bearer(self.headers.get('Authorization')))
                    if found is None:
                        raise _Unauthenticated('a valid token is required: Authorization: Bearer <token>')
                    principal, self._device = found
                status, payload = self._route(method, parts, query, principal)
            except _Unauthenticated as exc:
                status, payload = 401, {'error': str(exc), 'code': 'unauthorized'}
            except NotAllowed as exc:
                status, payload = 403, {'error': str(exc), 'code': 'forbidden'}
            except Refused as exc:
                refused = exc.verdict.reason
                status, payload = 403, {'error': str(exc), 'code': 'not_permitted', 'reason': refused}
            except QuotaExceeded as exc:
                over = exc.code
                status, payload = exc.status, {'error': str(exc), 'code': exc.code}
                log.warning('refused over quota (%s): %s', exc.code, exc)
            except (DeviceError, RequestError, BondError, PushError) as exc:
                status, payload = 400, {'error': str(exc), 'code': 'device'}
            except CustomClientError as exc:
                status, payload = 400, {'error': str(exc), 'code': 'custom_client'}
            except (BadRequest, EnvelopeError, TransferError, RegistryError) as exc:
                status, payload = (507, 'storage_full') if isinstance(exc, StorageFull) else (400, 'bad_request')
                payload = {'error': str(exc), 'code': payload}
            except ChunkUnavailable as exc:
                status, payload = 409, {'error': str(exc), 'code': 'chunk_unavailable'}
            except NotFound as exc:
                status, payload = 404, {'error': str(exc), 'code': 'not_found'}
            except Conflict as exc:
                status, payload = 409, {'error': str(exc), 'code': 'conflict'}
            if isinstance(payload, _Page):
                body, content_type = payload, 'text/html; charset=utf-8'
            elif isinstance(payload, _Asset):
                body, content_type = payload, payload.content_type
            elif isinstance(payload, bytes):
                body, content_type = payload, 'application/octet-stream'
            else:
                body, content_type = json.dumps(payload, ensure_ascii=False).encode('utf-8'), \
                    'application/json; charset=utf-8'
            if access_log is not None:
                record = {'at': time.time(), 'ip': _client_address(self), 'method': method,
                          'path': parse.unquote(url.path), 'status': status,
                          'principal': principal.name if principal else None}
                # Which page of a person's (/home sends a random `page`), and whether the poll waited for one
                # answer only: two pages taking from one inbox are told apart this way (2026-12-07).
                page = query.get('page', [''])[0]
                if re.fullmatch(r'[0-9a-f]{8}', page):
                    record['page'] = page
                if 'only' in query:
                    record['only'] = True
                if refused:
                    record['not_permitted'] = refused
                if over:
                    record['quota'] = over
                if self._would_refuse:
                    record['would_refuse'] = self._would_refuse
                access_log.write(record)
            # Messages handed out to a client that is gone are due again at once, not after the ack timeout
            # (12-04: the first question after a restart went to the old process's poll and waited 60 s).
            claimed = self._claimed
            if claimed and _peer_gone(self.connection):
                self._lost(*claimed)
                return
            try:
                self.send_response(status)
                self.send_header('Content-Type', content_type)
                self.send_header('Content-Length', str(len(body)))
                if isinstance(payload, _Asset):
                    self.send_header('Cache-Control', 'no-cache')
                elif not isinstance(payload, _Page):
                    self._cors()
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                if not claimed:
                    raise
                self._lost(*claimed)

        def _endorse(self, endorser, subject):
            """Keep an endorsement of `subject`'s current keys (ADR 0045): by the person themselves, or by a
            member of their family. Clients check every endorsement themselves; the platform only refuses
            ones that cannot be right: the wrong endorser, kind or keys, or a family member's signature that
            does not match the signing key they published."""
            try:
                endorsement = Endorsement.from_json(self._json())
            except EndorsementError as error:
                raise BadRequest(str(error)) from error
            target = registry.get(subject)
            published = registry.keys.get(subject)
            if target is None or published is None:
                raise NotFound(f'{subject} has not published a key here')
            kind = 'self' if endorser.name == subject else 'member'
            if kind == 'member' and (endorser.family is None or endorser.family != target.family):
                raise NotAllowed(f'只有 {subject} 本人或同一家族的成員能替他的新金鑰背書')
            if (endorsement.subject, endorsement.by, endorsement.kind) != (subject, endorser.name, kind) \
                    or endorsement.box_key != published.public_key:
                raise BadRequest('背書的對象、背書人或金鑰和平台上的不符')
            if kind == 'member':
                own = registry.keys.get(endorser.name)
                if own is None or own.sign_key is None or not endorsement.verify(own.sign_key):
                    raise BadRequest('簽章和背書人登記的簽章金鑰對不上')
            registry.keys.endorse(endorsement)
            return {'endorsed': subject, 'kind': kind}

        def _own_device(self, recipient):
            """The device id when a client collects its own messages from one of its devices (ADR 0045):
            each device gets its own copy. None when a base collects for a client homed at it."""
            return self._device.id if self._device is not None and self._device.principal == recipient else None

        def _lost(self, recipient, message_ids, device=None):
            self.close_connection = True
            relay.release(recipient, message_ids, device)
            log.info('%d message(s) for %s went out on a connection already closed; due again now',
                     len(message_ids), recipient)

        def _route(self, method, parts, query, principal):
            def allow(action, sender=None, recipient=None):
                registry.check(principal, action, sender=sender, recipient=recipient)

            def allow_submit(kind, sender, recipient, size, *, retry=False):
                # Receipts are the platform's own bookkeeping about a message already let through.
                if kind is Kind.RECEIPT:
                    allow(Action.RELAY_RECEIPT, sender, recipient)
                    return
                allow(Action.SUBMIT, sender, recipient)
                verdict = registry.permission(sender, recipient, kind)
                if not verdict.allowed:
                    raise Refused(verdict)
                if verdict.reason == PHASE_ONE_OPEN:
                    # Recorded, not enforced, while phase one is open (ADR 0045): what phase two would refuse.
                    shadow = registry.permission(sender, recipient, kind, phase_one_open=False)
                    if not shadow.allowed:
                        self._would_refuse = shadow.reason
                if retry:
                    # The same message or transfer again, after a lost answer: it costs nothing more.
                    return
                quota = registry.quota(sender)
                if kind is not Kind.TRANSFER:
                    check_message_size(sender, size, quota)
                rate.take(sender, quota.per_minute)

            def client():
                if principal.role is not Role.CLIENT:
                    raise NotAllowed(f'{principal.name} 不是客戶端，沒有裝置與家族')
                return principal

            def person():
                # A custom client is an entrance to the household's HCA, not a family member (ADR 0047):
                # it does not vouch for keys, bond families, ask to add people or register clients.
                if registry.is_custom(client().name):
                    raise NotAllowed(f'{principal.name} 是專屬客戶端，只能和家裡的 HCA 往來，不能管家族與金鑰')
                return principal

            def custom_client(name, *, viewers):
                # The custom client called `name`, for those who may see it: itself, its owner, or (with
                # viewers='all') an HCA of its household too.
                found = registry.custom.get(name)
                me = client()
                if found is None:
                    raise NotFound(f'{name} 不是專屬客戶端')
                household = registry.get(name).customer
                hca = me.customer == household and (me.hca or me.name == f'hca-{household}')
                if me.name not in (name, found[0]) and not (viewers == 'all' and hca):
                    raise NotAllowed(f'只有 {name} 本身、登記它的人與那一戶的 HCA 能看')
                return found

            devices = registry.devices
            match method, parts:
                case 'GET', ['health']:
                    return 200, {'ok': True}
                case 'GET', ['v1', 'me']:
                    return 200, registry.me(client(), self._device)
                case 'GET', ['v1', 'family']:
                    return 200, {'family': client().family, 'host': registry.host_of(principal.family),
                                 'members': registry.roster(principal.family),
                                 'bonded': registry.bonded_rosters(principal.family)}
                case 'PUT', ['v1', 'members', name, 'full-name']:
                    # 本名 (2026-12-09): by the person themselves or their family's host.
                    return 200, {'name': name, 'full_name': registry.set_full_name(
                        name, self._json().get('full_name'), by=client())}
                case 'GET', ['v1', 'relations']:
                    names = query.get('with', [])
                    if not 1 <= len(names) <= MAX_RELATIONS:
                        raise BadRequest(f'name 1 to {MAX_RELATIONS} clients, each as with=<name>')
                    asker = client()
                    return 200, {'me': {'name': asker.name, 'family': asker.family, 'household': asker.customer},
                                 'relations': [registry.relation(asker, name) for name in names]}
                case 'POST', ['v1', 'bonds']:
                    invited = registry.get(str(self._json().get('with') or ''))
                    if invited is None or invited.role is not Role.CLIENT or invited.service \
                            or registry.is_custom(invited.name):
                        raise BondError('找不到這位成員，請輸入對方在 Cloudyfami 的名稱')
                    return 200, registry.bonds.ask(person().name, principal.family, invited.name,
                                                   invited.family).to_json()
                case 'GET', ['v1', 'bonds']:
                    family = client().family
                    return 200, {'bonds': [{**bond.to_json(), 'log': registry.bonds.log(bond.id)}
                                           for bond in (registry.bonds.of_family(family) if family else [])]}
                case 'POST', ['v1', 'bonds', bond_id, ('accept' | 'decline') as answer]:
                    return 200, registry.bonds.answer(bond_id, person().name, answer == 'accept').to_json()
                case 'DELETE', ['v1', 'bonds', bond_id]:
                    return 200, registry.bonds.end(bond_id, client().name).to_json()
                case 'GET', ['v1', 'devices']:
                    return 200, {'devices': [item.to_json() for item in devices.list(client().name)],
                                 'current': self._device.id if self._device else None}
                case 'DELETE', ['v1', 'devices', device_id]:
                    devices.remove(client().name, device_id)
                    return 200, {'removed': device_id}
                case 'POST', ['v1', 'devices', device_id, 'lost']:
                    # Only from another of the person's own devices, still signed in (2026-12-09, ADR 0045).
                    lost, others, notice = registry.declare_lost(client(), device_id, self._device)
                    return 200, {'lost': lost.to_json(), 'signed_out': [item.to_json() for item in others],
                                 'host_told': notice['recipient'] is not None}
                case 'GET', ['v1', 'notices']:
                    return 200, {'notices': registry.notices.of(client().name)}
                case 'POST', ['v1', 'notices', notice_id, 'read']:
                    registry.notices.read(client().name, notice_id)
                    return 200, {'read': notice_id}
                case 'POST', ['v1', 'pairings']:
                    data = self._json()
                    pairing_id, code, secret, expires_at = devices.start_pairing(
                        data.get('name'), data.get('label'), _b64(data, 'pairing_key', PAIRING_KEY_BYTES),
                        _b64(data, 'commitment', COMMITMENT_BYTES))
                    return 200, {'id': pairing_id, 'code': code, 'secret': secret, 'expires_at': expires_at}
                case 'GET', ['v1', 'pairings', code]:
                    rate.take(f'pairing lookups {client().name}', LOOKUPS_PER_MINUTE)
                    return 200, devices.pairing(code, principal.name, aliases=(client().title,))
                case 'POST', ['v1', 'pairings', code, 'join']:
                    data = self._json()
                    devices.join(code, client().name, _b64(data, 'approver_key', PAIRING_KEY_BYTES),
                                 _b64(data, 'approver_random', RANDOM_BYTES))
                    return 200, {'joined': True}
                case 'POST', ['v1', 'pairings', code, 'approve']:
                    return 200, devices.approve(code, client().name, _b64(self._json(), 'bundle'))
                case 'POST', ['v1', 'pairings', pairing_id, 'follow']:
                    return 200, devices.follow(pairing_id, self._json().get('secret'))
                case 'POST', ['v1', 'pairings', pairing_id, 'reveal']:
                    data = self._json()
                    devices.reveal(pairing_id, data.get('secret'), _b64(data, 'new_random', RANDOM_BYTES))
                    return 200, {'revealed': True}
                case 'POST', ['v1', 'invites', 'redeem']:
                    data = self._json()
                    device, token = devices.redeem(data.get('code'), data.get('label'))
                    return 200, {'name': device.principal, 'token': token, 'device': device.to_json()}
                case 'GET', [''] | ['console']:
                    return 200, _Page(page_bytes(CONSOLE))
                case 'GET', ['home']:
                    return 200, _Page(page_bytes(HOME))
                case 'GET', ['sw.js']:
                    return 200, _Asset(SERVICE_WORKER.read_bytes(), 'text/javascript; charset=utf-8')
                case 'GET', ['manifest.webmanifest']:
                    return 200, _Asset(MANIFEST.read_bytes(), 'application/manifest+json; charset=utf-8')
                case 'GET', ['icon-180.png']:
                    return 200, _Asset(ICON.read_bytes(), 'image/png')
                case 'GET', ['v1', 'push']:
                    # Reminders on the phone (Web Push, 2026-12-10, see `push`): the key the browser subscribes
                    # with, whether this household has them on, and whether this device is subscribed.
                    me = client()
                    if pusher is None:
                        return 200, {'available': False}
                    return 200, {'available': True, 'key': pusher.public_key,
                                 'enabled': pusher.store.setting(me.customer),
                                 'subscribed': self._device is not None
                                 and pusher.store.subscription(self._device.id) is not None}
                case 'PUT', ['v1', 'push', 'subscription']:
                    client()
                    if pusher is None:
                        raise NotFound('這個平台沒有開提醒')
                    if self._device is None:
                        raise RequestError('要用登入的手機或電腦開啟提醒')
                    pusher.subscribe(self._device, self._json())
                    return 200, {'subscribed': True}
                case 'DELETE', ['v1', 'push', 'subscription']:
                    client()
                    removed = pusher is not None and self._device is not None \
                        and pusher.store.unsubscribe(self._device.id)
                    return 200, {'subscribed': False, 'removed': bool(removed)}
                case 'GET', ['v1', 'build']:
                    return 200, {'home': page_build(HOME)}
                case 'POST', ['v1', 'messages']:
                    envelope = Envelope.from_json(self._json())
                    if envelope.kind is Kind.TRANSFER:
                        raise BadRequest('file transfers are registered with POST /v1/transfers')
                    retry = relay.exists(envelope.message_id)
                    allow_submit(envelope.kind, envelope.sender, envelope.recipient, envelope.size, retry=retry)
                    state = relay.submit(envelope, LINK)
                    if pusher is not None and not retry and envelope.kind is not Kind.RECEIPT:
                        pusher.notice(envelope.recipient, envelope.message_id, envelope.sender)
                    return 200, {'state': state.value}
                case 'GET', ['v1', 'messages', message_id]:
                    message_id, wait = _message_id(message_id), _wait(query)
                    wait_for = State(query['until'][0]) if 'until' in query else None
                    record = relay.status(message_id)
                    allow(Action.READ, record['sender'], record['recipient'])
                    return 200, relay.status(message_id, wait_for=wait_for, wait=wait) if wait else record
                case 'GET', ['v1', 'inbox', recipient]:
                    try:
                        limit = max(1, min(100, int(query.get('limit', ['10'])[0])))
                    except ValueError as exc:
                        raise BadRequest('limit must be a whole number') from exc
                    allow(Action.COLLECT, recipient=recipient)
                    only = _only(query)
                    device = self._own_device(recipient)
                    claimed = relay.claim(recipient, LINK, limit=limit, wait=_wait(query),
                                          accept=(lambda envelope: envelope.id in only) if only else None,
                                          device=device)
                    if claimed:
                        self._claimed = (recipient, [envelope.message_id for envelope in claimed], device)
                    return 200, {'messages': [envelope.to_json() for envelope in claimed]}
                case 'POST', ['v1', 'inbox', recipient, message_id, 'ack']:
                    message_id = _message_id(message_id)
                    allow(Action.COLLECT, recipient=recipient)
                    return 200, {'state': relay.ack(recipient, message_id, LINK, self._own_device(recipient)).value}
                case 'GET', ['v1', 'clients']:
                    allow(Action.OPERATE)
                    return 200, {'clients': relay.clients()}
                case 'GET', ['v1', 'transmissions']:
                    allow(Action.OPERATE)
                    return 200, {'transmissions': relay.transmissions(),
                                 'transfers': transfers.list() if transfers else []}
                case 'PUT', ['v1', 'keys', name]:
                    allow(Action.PUBLISH_KEY, name)
                    data = self._json()
                    sign_key = _b64(data, 'sign_key', 32) if data.get('sign_key') else None
                    return 200, registry.keys.put(name, _public_key(data), sign_key).to_json()
                case 'POST', ['v1', 'keys', name, 'endorsements']:
                    return 200, self._endorse(person(), name)
                case 'POST', ['v1', 'member-requests']:
                    data = self._json()
                    request = registry.ask_to_add(person(), data.get('name'), data.get('title'), data.get('household'),
                                                  data.get('note'))
                    return 200, request.to_json()
                # ADR 0047: custom clients and the capabilities Cloudyfami approves for them.
                case 'GET', ['v1', 'capabilities']:
                    client()
                    return 200, {'capabilities': [item.to_json() for item in registry.custom.catalogue.values()]}
                case 'POST', ['v1', 'custom-clients']:
                    name = self._json().get('name')
                    token = registry.register_custom(person(), name)
                    return 200, {'name': name.strip(), 'token': token,
                                 'allowed': sorted(registry.custom.allowed(name.strip()))}
                case 'GET', ['v1', 'custom-clients']:
                    return 200, {'clients': [registry.custom.describe(name)
                                             for name in registry.custom.of_owner(client().name)]}
                case 'GET', ['v1', 'custom-clients', name]:
                    custom_client(name, viewers='all')
                    return 200, registry.custom.describe(name)
                case 'PUT', ['v1', 'custom-clients', name, 'version']:
                    if client().name != name or not registry.is_custom(name):
                        raise NotAllowed('只有專屬客戶端自己能報它正在跑的版本')
                    registry.custom.set_running(name, self._json().get('version'))
                    return 200, registry.custom.describe(name)
                case 'POST', ['v1', 'custom-clients', name, 'submissions']:
                    custom_client(name, viewers='own')
                    return 200, registry.custom.file(name, principal.name, self._json())
                case 'GET', ['v1', 'member-requests']:
                    if client().family is None:
                        return 200, {'requests': []}
                    return 200, {'requests': registry.requests.of_family(principal.family, principal.name)}
                case 'GET', ['v1', 'clients', name, 'affiliation']:
                    # For a platform service such as MRC to order its work (ADR 0045): an HCA serving its family
                    # first, then a family's members, then everyone else. Says nothing about content.
                    if not client().service:
                        raise NotAllowed('只有平台服務能查詢別人屬於哪個家族')
                    party = registry.party(name)
                    if party is None:
                        raise NotFound(f'{name} is not registered')
                    hca = party.hca or (party.customer is not None and name == f'hca-{party.customer}')
                    tier = 1 if hca and party.family else 2 if party.family else 3
                    return 200, {'name': name, 'family': party.family, 'hca': hca, 'tier': tier}
                case 'GET', ['v1', 'operator-key']:
                    key = registry.operator_sign_key
                    return 200, {'sign_key': base64.b64encode(key).decode('ascii') if key else None}
                case 'GET', ['v1', 'keys', name]:
                    allow(Action.READ_KEY)
                    published = registry.keys.get(name)
                    if published is None:
                        raise NotFound(f'{name} has not published a key here')
                    party = registry.party(name)
                    record = {**published.to_json(), 'hca': bool(party and party.hca),
                              'endorsements': registry.keys.endorsements(name, published.public_key)}
                    return 200, {**record, 'phase_one_open': True} if registry.phase_one_open else record
                case 'GET', ['v1', 'keys']:
                    allow(Action.LIST_KEYS)
                    return 200, {'keys': [published.to_json() for published in registry.keys.list()]}
                case 'GET', ['v1', 'contacts', client]:
                    allow(Action.CONTACTS, client)
                    return 200, registry.contacts(client)
                case 'PUT', ['v1', 'contacts', client, peer]:
                    allow(Action.CONTACTS, client)
                    return 200, _consent_reply(client, peer, True, registry.consent(client, peer))
                case 'DELETE', ['v1', 'contacts', client, peer]:
                    allow(Action.CONTACTS, client)
                    return 200, _consent_reply(client, peer, False, registry.withdraw(client, peer))
                case 'GET', ['v1', 'directory']:
                    allow(Action.DIRECTORY)
                    return 200, registry.directory()
                case 'POST', ['v1', 'transfers'] if transfers:
                    manifest = Manifest.from_json(self._json())
                    allow_submit(Kind.TRANSFER, manifest.sender, manifest.recipient, manifest.size,
                                 retry=transfers.accepted(manifest.transfer_id))
                    return 200, transfers.create(manifest, LINK, quota=registry.quota(manifest.sender))
                case 'GET', ['v1', 'transfers', transfer_id] if transfers:
                    transfer_id = self._allow_transfer(allow, Action.READ, transfer_id)
                    return 200, transfers.record(transfer_id)
                case 'PUT', ['v1', 'transfers', transfer_id, 'chunks', index] if transfers:
                    transfer_id = self._allow_transfer(allow, Action.UPLOAD, transfer_id)
                    data = self._raw(SEALED_CHUNK_MAX)
                    return 200, transfers.put_chunk(transfer_id, _chunk_index(index), data, LINK)
                case 'GET', ['v1', 'transfers', transfer_id, 'chunks', index] if transfers:
                    transfer_id = self._allow_transfer(allow, Action.READ, transfer_id)
                    return 200, transfers.get_chunk(transfer_id, _chunk_index(index))
            raise NotFound('no such route')

        def _allow_transfer(self, allow, action, transfer_id):
            transfer_id = _message_id(transfer_id)
            manifest = transfers.manifest(transfer_id)
            allow(action, manifest.sender, manifest.recipient)
            return transfer_id

        def _read_body(self):
            if self.headers.get('Transfer-Encoding'):
                self.close_connection = True
                raise BadRequest('chunked request bodies are not supported; send Content-Length')
            try:
                length = int(self.headers.get('Content-Length') or 0)
            except ValueError as exc:
                self.close_connection = True
                raise BadRequest('Content-Length must be a number') from exc
            if not 0 <= length <= MAX_BODY_BYTES:
                self.close_connection = True
                raise BadRequest(f'request body must be at most {MAX_BODY_BYTES} bytes')
            return self.rfile.read(length) if length else b''

        def _raw(self, limit):
            if not 0 < len(self._body) <= limit:
                raise BadRequest(f'request body must be 1..{limit} bytes')
            return self._body

        def _json(self):
            try:
                return json.loads(self._raw(MAX_REQUEST_BYTES))
            except ValueError as exc:
                raise BadRequest('request body must be JSON') from exc

    return Handler


class HttpLink:
    """Serves the relay over HTTP. Clients only ever dial out to it."""

    def __init__(self, relay, host='127.0.0.1', port=0, *, registry, transfers=None, access_log=None, rate=None,
                 console_origins=(), pusher=None):
        """Callers are identified by their tokens in `registry`, a `Registry`. Each request is recorded
        in `access_log`, an `AccessLog`, when one is given. `rate` counts each sender's messages per
        minute (#105); by default a fresh `RateLimiter`. Pages from loopback origins, and from
        `console_origins`, may call it across sites (#107). `pusher`, a `push.Pusher`, reminds people's
        phones of messages they have not got (2026-12-10)."""
        relay.per_device = True   # each of a person's devices gets its own copy (ADR 0045)
        self._server = ThreadingHTTPServer((host, port), _handler(relay, transfers, registry, access_log,
                                                                  rate or RateLimiter(), frozenset(console_origins),
                                                                  pusher))
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self):
        host, port = self._server.server_address[:2]
        return f'http://{host}:{port}'

    def start(self):
        self._thread.start()
        return self

    def serve_forever(self):
        self._server.serve_forever()

    def stop(self):
        self._server.shutdown()
        self._server.server_close()
        if self._thread.is_alive():
            self._thread.join()


class PortalError(RuntimeError):
    """A request the portal answered with an error. Retrying the same request will not help."""


class PortalUnreachable(PortalError):
    """The portal could not be reached, or failed on its side. Retrying the same request may help."""


class StorageFullError(PortalError):
    """The portal has no spool space left for this file."""


class ChunkUnavailableError(PortalError):
    """A chunk is not on the portal right now; the sender has to upload it again."""


class FileCorrupted(PortalError):
    """A downloaded file kept failing its hash check."""


class ConflictError(PortalError):
    """The portal already holds a different message under this id."""


class Unauthorized(PortalError):
    """The portal does not accept this client's token: missing, wrong, rotated or disabled."""


class Forbidden(PortalError):
    """The portal knows this client but does not let it do this."""


class NotFoundError(PortalError):
    """The portal has no such thing."""


class NotCompliant(Exception):
    """A message from a household's HCA that breaks its rules (#99): a file, or one without a full label."""


class NotPermitted(PortalError):
    """Messaging permission (#98) does not let these two clients exchange messages, or link up.

    The message is the portal's explanation. `reason` is its code: `no_consent`, `external`, `unknown`,
    `hca_file` or `research_boundary`. Sending again will not help until the consents or the households change."""

    def __init__(self, explanation, reason=None):
        super().__init__(explanation)
        self.reason = reason


class OverQuota(PortalError):
    """The sender is over one of its limits (#105): `rate_limited` (429; wait a minute), `too_large` or
    `over_quota` (413). `code` says which. It is not retried."""

    def __init__(self, explanation, code=None):
        super().__init__(explanation)
        self.code = code


class DeviceRefused(PortalError):
    """A device, invite or pairing request the portal turned down (ADR 0045); the message says why."""


class CustomClientRefused(PortalError):
    """A custom client's registration or declaration the portal turned down (ADR 0047); the message says why."""


_ERROR_CODES = {'device': DeviceRefused, 'custom_client': CustomClientRefused, 'storage_full': StorageFullError, 'chunk_unavailable': ChunkUnavailableError,
                'conflict': ConflictError, 'unauthorized': Unauthorized, 'forbidden': Forbidden,
                'not_found': NotFoundError, 'not_permitted': NotPermitted,
                'rate_limited': OverQuota, 'too_large': OverQuota, 'over_quota': OverQuota}


DEFAULT_RETRY_DELAYS = (0.5, 1.0, 2.0)
log = logging.getLogger(__name__)


def _verified_chunks(info, partial, whole):
    """How many leading plaintext chunks of `partial` match `info`; those chunks are fed to `whole`."""
    if not partial.exists():
        return 0
    count = 0
    with open(partial, 'rb') as source:
        while count < info.chunk_count:
            data = source.read(info.chunk_length(count))
            if not info.check_chunk(count, data):
                break
            whole.update(data)
            count += 1
    return count


class PortalClient:
    """A client that dials out to the portal.

    Everything it sends is sealed for the recipient, and everything it hands to its caller was opened
    and checked first (see `sealing`). A message that is not sealed, does not open, comes from a
    sender whose key no longer matches the pinned one, or comes from a household's HCA without a full
    label or as a file (`hca_defect`, #99) is refused: never returned, logged once with the reason in
    `refused`, and left unacknowledged. The portal hands it out again until it runs out of
    attempts and fails, which its sender can see. One refused for a changed key opens on a later
    delivery once that key is trusted.

    Sends and acknowledgements are retried with the same message id, so a retry never creates a
    second message. Messages this client already acknowledged are dropped if the portal hands them
    out again, which happens when an acknowledgement was lost on the way. With `acked_file`, that
    memory survives a restart of the client.
    """

    def __init__(self, base_url, name, *, token, keys=None, timeout=10.0, retry_delays=DEFAULT_RETRY_DELAYS,
                 sleep=time.sleep, acked_file=None):
        """`token` is the credential the portal issued for `name`, or for the base acting on its behalf.

        `keys` is this client's `KeyStore`. Its public key is put in the directory at this client's
        home on first use, once per client. Only a base's uplink goes without keys: it moves envelopes
        that are already sealed, as they are. Without keys, `receive` returns envelopes unopened and
        everything that seals or opens raises NoKey.
        """
        self._base = base_url.rstrip('/')
        self.name = name
        self._token = token
        self.keys = keys
        self._timeout = timeout
        self._retry_delays = tuple(retry_delays)
        self._sleep = sleep
        self.acked = AckedIds(acked_file)
        self.connectivity = Connectivity(mode=Mode.ONLINE)
        self.keep_receipts = False
        self.refused = deque(maxlen=100)
        self._peer_keys = {}
        self.endorsed = {}   # peer -> how its new key was vouched for, to show the person (ADR 0045)
        # peer -> (held to the HCA rules, monotonic time looked up), looked up again after
        # hca_recheck_seconds, so a peer flagged later, or phase one open switched (#129), counts
        # without a restart. Only phase one open lets an HCA off the rules.
        self._peer_is_hca = {}
        self.hca_recheck_seconds = 60.0
        self._published = False

    @property
    def online(self):
        return self.connectivity.mode is Mode.ONLINE

    def send(self, recipient, body, kind=Kind.TEXT, *, label=None):
        """Seal and send, with `label` sealed inside. Returns the envelope as written, before sealing."""
        envelope = Envelope.new(self.name, recipient, body, kind, label=label)
        self.resend(self.seal(envelope))
        return envelope

    def resend(self, envelope):
        """Send an envelope, already sealed, that may already have reached the portal. The portal keeps
        only one copy, as long as the bytes are the same: resend the sealed envelope, never seal again."""
        self._retrying('POST', '/v1/messages', envelope.to_json())
        return envelope

    def reply(self, original, recipient, body, kind=Kind.TEXT, *, label=None):
        """Answer `original` (an Envelope or its hex id) at most once.

        The reply's id is derived from the message it answers, so a handler that runs again after a
        failure sends the same reply id; the portal keeps the first one and the rerun is a no-op.
        """
        original_id = original.message_id if isinstance(original, Envelope) else bytes.fromhex(original)
        envelope = Envelope.reply_to(original_id, self.name, recipient, body, kind, label=label)
        with contextlib.suppress(ConflictError):
            self.resend(self.seal(envelope))
        return envelope

    def receive(self, *, wait=0.0, limit=10, only=None):
        """Collect due messages. With `only`, a list of hex ids, just those; the rest stay queued."""
        path = f'/v1/inbox/{parse.quote(self.name, safe="")}?wait={wait}&limit={limit}'
        if only:
            path += '&only=' + ','.join(only)
        if self.keys is not None:
            self._publish_once()
        data = self._call('GET', path, extra_timeout=wait)
        fresh = []
        for item in data['messages']:
            try:
                envelope = Envelope.from_json(item)
            except EnvelopeError as error:
                # One malformed envelope must not hold up the rest; like a refused one, it is not acknowledged.
                self._refuse(str(item.get('id')) if isinstance(item, dict) else '?', '?', error)
                continue
            if envelope.kind is Kind.RECEIPT and not self.keep_receipts:
                self.ack(envelope)
            elif envelope.id in self.acked:
                self._ack_remote(envelope.id)
            elif self.keys is None or envelope.kind is Kind.RECEIPT:
                fresh.append(envelope)
            elif (opened := self._open(envelope)) is not None:
                fresh.append(opened)
        return fresh

    def publish_key(self, public_key=None):
        """Put this client's public key in the directory at its home, where others look it up.

        A base passes `public_key` to publish the key a client homed at it published there. A client
        publishes its signing key with it (ADR 0045)."""
        payload = {'public_key': base64.b64encode(public_key or self._keys().public_key).decode('ascii')}
        if public_key is None:
            payload['sign_key'] = base64.b64encode(self._keys().sign_public).decode('ascii')
        record = self._retrying('PUT', f'/v1/keys/{parse.quote(self.name, safe="")}', payload)
        if public_key is None and isinstance(record, dict) and record.get('sign_key') \
                and base64.b64decode(record['sign_key']) != self._keys().sign_public:
            log.warning('%s: the directory holds another signing key, made on another of your devices; pair this '
                        'device with that one again so they share it (ADR 0045)', self.name)

    def endorse(self, subject, fingerprint):
        """Vouch for a family member's new keys with this client's signing key (ADR 0045), after comparing
        in person the `fingerprint` their new device shows: it covers both new keys. The endorsement names
        the key this client has pinned for them, the one being replaced."""
        replaces = self._keys().pinned(subject)
        if replaces is None or len(replaces) != 64:
            raise FingerprintMismatch(f'你還沒和 {subject} 聯絡過，沒有可以替換的舊金鑰；請改由營運端確認')
        record = self._directory_record(subject)
        box_key = base64.b64decode(record['public_key'])
        sign_key = base64.b64decode(record['sign_key']) if record.get('sign_key') else b''
        if len(sign_key) != 32 or not same_fingerprint(fingerprint, box_key, sign_key):
            shown = keys_fingerprint(box_key, sign_key) if len(sign_key) == 32 else '（沒有簽章金鑰）'
            raise FingerprintMismatch(f'平台上 {subject} 的新金鑰指紋是 {shown}，和你核對的不一樣；沒有背書')
        endorsement = Endorsement.make(self._keys().signing_key, subject, self.name, 'member', bytes.fromhex(replaces),
                                       box_key, sign_key, int(time.time()))
        reply = self._call('POST', f'/v1/keys/{parse.quote(subject, safe="")}/endorsements', endorsement.to_json())
        # This person compared both keys in person: they are verified here.
        self._keys().accept(subject, box_key, sign_key, '你親自核對', verified=True)
        self._peer_keys.pop(subject, None)
        return reply

    def endorse_own(self, replaces):
        """Vouch for this client's own new key, made on this device, which replaces `replaces`. Uses only the
        keys on this device; refuses if the directory holds another key for it."""
        keys = self._keys()
        record = self._directory_record(self.name)
        if base64.b64decode(record['public_key']) != keys.public_key:
            raise FingerprintMismatch('平台上登記的不是這台裝置剛換的金鑰；沒有背書，請檢查是否有人動過你的登記')
        endorsement = Endorsement.make(keys.signing_key, self.name, self.name, 'self', replaces, keys.public_key,
                                       keys.sign_public, int(time.time()))
        return self._call('POST', f'/v1/keys/{parse.quote(self.name, safe="")}/endorsements', endorsement.to_json())

    def _take_endorsed(self, peer, record):
        """`peer`'s key changed. Take the new one if someone this client knows by signing key vouched for
        it, naming the key pinned here as the one replaced; returns how it was vouched for, or None."""
        keys = self._keys()
        pinned = keys.pinned(peer)
        box_key = base64.b64decode(record['public_key'])
        for data in record.get('endorsements') or []:
            try:
                endorsement = Endorsement.from_json(data)
            except EndorsementError:
                continue
            if endorsement.subject != peer or endorsement.box_key != box_key or pinned is None \
                    or pinned not in (endorsement.replaces.hex(), fingerprint(endorsement.replaces).hex()):
                continue
            signer = None
            if endorsement.kind == 'operator':
                signer = keys.operator_key
            elif endorsement.kind == 'self':
                known = keys.signer(peer)
                # One's own key vouches only for keeping the same signing key.
                if known is not None and endorsement.sign_key == known[0]:
                    signer = known[0]
            elif endorsement.by != peer:
                known = keys.signer(endorsement.by)
                # Only a signing key compared in person may vouch for someone else.
                if known is not None and known[1]:
                    signer = known[0]
            if signer is not None and endorsement.verify(signer):
                verified = endorsement.kind == 'self' and keys.signer(peer)[1]
                keys.accept(peer, box_key, endorsement.sign_key, endorsement.label(), verified=verified,
                            keep_origin=endorsement.kind == 'self')
                self.endorsed[peer] = endorsement.label()
                log.warning('took the new key of %s: %s', peer, endorsement.label())
                return endorsement.label()
        return None

    def directory(self):
        """Every public key in the directory, by client name. Only bases and operators may ask."""
        return {item['name']: base64.b64decode(item['public_key'], validate=True)
                for item in self._call('GET', '/v1/keys')['keys']}

    def me(self):
        """Who this device signs in as, its family and its devices (ADR 0045)."""
        return self._call('GET', '/v1/me')

    def set_full_name(self, name, full_name):
        """Write down `name`'s own name (本名): this client's own, or a member's of the family it hosts. '' clears it."""
        return self._call('PUT', f'/v1/members/{parse.quote(name, safe="")}/full-name', {'full_name': full_name})

    def relations(self, *names):
        """How each of `names` stands to this client: self, household, family, bonded, other, service or
        unknown, and who they are when they are family (ADR 0045; see docs/family-relations.md)."""
        query = parse.urlencode([('with', name) for name in names])
        return self._call('GET', f'/v1/relations?{query}')['relations']

    # ----- custom clients (ADR 0047; see docs/custom-clients.md)

    def capabilities(self):
        return self._call('GET', '/v1/capabilities')['capabilities']

    def register_custom_client(self, name):
        """Register a custom client of this person's: its name, its token (shown once) and what it may do."""
        return self._call('POST', '/v1/custom-clients', {'name': name})

    def custom_clients(self):
        return self._call('GET', '/v1/custom-clients')['clients']

    def custom_client(self, name):
        """A custom client's owner, running version, latest approval and what it may do now. An HCA verifies
        the approval with `custom_clients.verify` and the operator key it trusts."""
        return self._call('GET', f'/v1/custom-clients/{parse.quote(name, safe="")}')

    def report_version(self, version):
        """A custom client says which version of its program it runs now."""
        return self._call('PUT', f'/v1/custom-clients/{parse.quote(self.name, safe="")}/version',
                          {'version': version})

    def submit_custom_client(self, name, declaration):
        return self._call('POST', f'/v1/custom-clients/{parse.quote(name, safe="")}/submissions', declaration)

    def devices(self):
        return self._call('GET', '/v1/devices')

    def remove_device(self, device_id):
        return self._call('DELETE', f'/v1/devices/{parse.quote(device_id, safe="")}')

    def contacts(self):
        """Whom this client may message and why, and the consents waiting on one side (#98)."""
        return self._call('GET', f'/v1/contacts/{parse.quote(self.name, safe="")}')

    def add_contact(self, peer):
        """Consent to messaging `peer`. Across households both sides must consent."""
        return self._retrying('PUT', self._contact_path(peer))

    def remove_contact(self, peer):
        """Withdraw this client's consent to messaging `peer`."""
        return self._retrying('DELETE', self._contact_path(peer))

    def _contact_path(self, peer):
        return f'/v1/contacts/{parse.quote(self.name, safe="")}/{parse.quote(peer, safe="")}'

    def messaging_directory(self):
        """Every client and consent the portal knows. Only bases and operators may ask."""
        return self._call('GET', '/v1/directory')

    def directory_key(self, peer):
        """The public key the directory at this client's home holds for `peer`, unchecked."""
        return base64.b64decode(self._directory_record(peer)['public_key'])

    def _directory_record(self, peer):
        try:
            return self._retrying('GET', f'/v1/keys/{parse.quote(peer, safe="")}')
        except NotFoundError as error:
            raise UnknownPeer(f'{peer} has not published a key at {self._base} yet') from error

    def peer_key(self, peer):
        """`peer`'s public key, pinned the first time it is used. Raises KeyChanged if it changed since."""
        if peer not in self._peer_keys:
            record = self._directory_record(peer)
            public_key = base64.b64decode(record['public_key'])
            sign_key = base64.b64decode(record['sign_key']) if record.get('sign_key') else None
            try:
                self._keys().pin_first(peer, public_key, sign_key if sign_key and len(sign_key) == 32 else None)
            except KeyChanged:
                if self._take_endorsed(peer, record) is None:
                    raise
            self._peer_keys[peer] = public_key
            self._peer_is_hca[peer] = (_held_to_hca_rules(record), time.monotonic())
        return self._peer_keys[peer]

    def peer_is_hca(self, peer):
        """Whether the directory at this client's home says `peer` is a household's HCA, looked up now."""
        return self._directory_record(peer).get('hca') is True

    def _sender_is_hca(self, peer):
        """Whether messages from `peer` must follow the HCA rules (#99). An HCA stays held to them
        until the portal says it is phase one open (#129)."""
        held, looked_up = self._peer_is_hca[peer]
        if time.monotonic() - looked_up >= self.hca_recheck_seconds:
            try:
                record = self._directory_record(peer)
            except PortalError as error:
                # Keep the last answer and look again with the next message, rather than fail the batch.
                log.warning('cannot check again whether %s is an HCA: %s', peer, error)
                return held
            held = _held_to_hca_rules(record) or (held and record.get('phase_one_open') is not True)
            self._peer_is_hca[peer] = (held, time.monotonic())
        return held

    def _publish_once(self):
        if not self._published:
            self.publish_key()
            self._published = True

    def _keys(self):
        if self.keys is None:
            raise NoKey(f'{self.name} has no key store, so it cannot seal or open messages')
        return self.keys

    def seal(self, envelope):
        """`envelope` with its body sealed for its recipient, ready for `resend`."""
        self._publish_once()
        return seal(self._keys().sending(self.peer_key(envelope.recipient)), envelope)

    def _open(self, envelope):
        """The opened envelope, or None. A sender whose key is not known here yet is left for later.

        A file transfer stays as it is, a manifest; `file_info` and `fetch` read what is sealed in it."""
        try:
            try:
                return self._open_with_peer_key(envelope)
            except SealError:
                # The sender's key was looked up earlier in this process and may have changed since.
                if self._peer_keys.pop(envelope.sender, None) is None:
                    raise
                return self._open_with_peer_key(envelope)
        except UnknownPeer as error:
            log.warning('message %s waits until its sender\'s key is known: %s', envelope.id, error)
        except (KeyChanged, SealError, TransferError, NotCompliant) as error:
            self._refuse(envelope.id, envelope.sender, error)
        return None

    def _refuse(self, message_id, sender, error):
        if all(item['id'] != message_id for item in self.refused):
            log.warning('refused message %s from %s: %s', message_id, sender, error)
            self.refused.append({'id': message_id, 'sender': sender, 'reason': str(error)})

    def _open_with_peer_key(self, envelope):
        pairs = self._keys().receiving(self.peer_key(envelope.sender))
        if envelope.kind is Kind.TRANSFER:
            self._open_file(Manifest.from_envelope(envelope))
            opened = envelope
        else:
            opened = open_sealed(pairs, envelope)[0]
        if self._sender_is_hca(envelope.sender) and (defect := hca_defect(opened.kind, opened.label)):
            raise NotCompliant(defect)
        return opened

    def ack(self, envelope):
        self.acked.add(envelope.id)
        return self._ack_remote(envelope.id)

    def status(self, message_id, *, until=None, wait=0.0):
        path = f'/v1/messages/{message_id}?wait={wait}'
        if until is not None:
            path += f'&until={until.value}'
        return self._call('GET', path, extra_timeout=wait)

    def transmissions(self):
        return self._call('GET', '/v1/transmissions')['transmissions']

    def clients(self):
        return self._call('GET', '/v1/clients')['clients']

    def transfers(self):
        return self._call('GET', '/v1/transmissions')['transfers']

    def send_file(self, recipient, path, *, chunk_size=DEFAULT_CHUNK, on_chunk=None):
        """Seal and send a file. Returns its manifest, for `upload` to resume with, and its FileInfo."""
        manifest, info = self.prepare_file(recipient, path, chunk_size=chunk_size)
        self.upload(manifest, path, on_chunk=on_chunk)
        return manifest, info

    def prepare_file(self, recipient, path, *, chunk_size=DEFAULT_CHUNK):
        """Seal a file for `recipient` without sending it: its manifest and its FileInfo."""
        self._publish_once()
        return seal_file(self._keys().sending(self.peer_key(recipient)), path, self.name, recipient,
                         chunk_size=chunk_size)

    def upload(self, manifest, path, *, on_chunk=None):
        """Upload whatever chunks the portal is still missing. Safe to call again after an interruption.

        Each chunk is checked against the file as it was prepared before it is sealed; a file changed
        since raises FileChanged."""
        pair = self._keys().sending(self.peer_key(manifest.recipient))
        info, _ = open_file_info([pair], manifest)
        key = pair.key(manifest.transfer_id, CHUNK)
        with open(path, 'rb') as source:
            def read_chunk(index):
                source.seek(index * info.chunk_size)
                data = source.read(info.chunk_length(index))
                if not info.check_chunk(index, data):
                    raise FileChanged(f'{path} changed after it was prepared; send it again')
                return seal_chunk(key, manifest.transfer_id, index, data)

            return self.upload_chunks(manifest, read_chunk, on_chunk=on_chunk)

    def upload_chunks(self, manifest, read_chunk, *, on_chunk=None):
        """Like `upload`, with chunks already sealed coming from `read_chunk(index)`."""
        record = self._retrying('POST', '/v1/transfers', manifest.to_json())
        for index in record['missing']:
            record = self._retrying('PUT', f'/v1/transfers/{manifest.id}/chunks/{index}', body=read_chunk(index))
            if on_chunk:
                on_chunk(index)
        return record

    def transfer(self, transfer_id):
        return self._call('GET', f'/v1/transfers/{transfer_id}')

    def file_info(self, envelope):
        """The name, size and hashes of the file a transfer message carries, as its sender sealed them."""
        return self._open_file(Manifest.from_envelope(envelope))[0]

    def fetch(self, envelope, destination, *, attempts=3):
        """Download a file transfer to `destination`, checking and opening every chunk. Returns its FileInfo.

        Each sealed chunk is checked against the manifest, opened, and checked against the sender's
        plaintext hash; at the end the whole file is checked too. Chunks are written, opened, to
        `<destination>.part`. If the portal becomes unreachable, that file is kept and the next fetch of
        the same transfer continues after the chunks it already holds, once each of them is checked
        again. Any other failure discards it.
        """
        manifest = Manifest.from_envelope(envelope)
        info, pair = self._open_file(manifest)
        key = pair.key(manifest.transfer_id, CHUNK)
        destination = Path(destination)
        partial = destination.with_name(destination.name + '.part')
        whole = hashlib.sha256()
        try:
            start = _verified_chunks(info, partial, whole)
            with open(partial, 'r+b' if start else 'wb') as target:
                target.seek(start * info.chunk_size)
                target.truncate()
                for index in range(start, manifest.chunk_count):
                    for _ in range(attempts):
                        data = self._download_chunk(manifest.id, index)
                        if manifest.check_chunk(index, data):
                            break
                    else:
                        raise FileCorrupted(f'chunk {index} failed its hash check {attempts} times')
                    try:
                        data = open_chunk(key, manifest.transfer_id, index, data)
                    except SealError as error:
                        raise FileCorrupted(f'{error}: altered, or not sealed by {manifest.sender}') from error
                    if not info.check_chunk(index, data):
                        raise FileCorrupted(f'chunk {index} does not match the sender\'s hash once opened')
                    target.write(data)
                    whole.update(data)
            if whole.hexdigest() != info.sha256:
                raise FileCorrupted('the reassembled file does not match its sha256')
            partial.replace(destination)
        except PortalUnreachable:
            raise
        except BaseException:
            partial.unlink(missing_ok=True)
            raise
        return info

    def _open_file(self, manifest):
        return open_file_info(self._keys().receiving(self.peer_key(manifest.sender)), manifest)

    def listen(self, handler, *, stop=None, until=None, wait=20.0, backoff=(0.5, 1.0, 2.0, 5.0, 10.0)):
        """Hand every incoming message to `handler` until `stop` is set, reconnecting on its own.

        `until` is a `time.monotonic()` deadline; no long poll runs past it.

        A message is acknowledged only after `handler` returns. If `handler` raises, the message is
        left unacknowledged and the portal hands it out again after its ack timeout.
        """
        self._keys()
        stop = stop or threading.Event()
        failures = 0
        while not stop.is_set():
            remaining = None if until is None else until - time.monotonic()
            if remaining is not None and remaining <= 0:
                return
            try:
                batch = self.receive(wait=wait if remaining is None else min(wait, remaining))
                failures = 0
            except PortalUnreachable as error:
                delay = backoff[min(failures, len(backoff) - 1)]
                log.warning('portal unreachable, retrying in %.1fs: %s', delay, error)
                stop.wait(delay if remaining is None else min(delay, remaining))
                failures += 1
                continue
            for envelope in batch:
                if stop.is_set():
                    return
                try:
                    handler(envelope)
                except Exception:
                    log.exception('handler failed for message %s; it will be handed out again', envelope.id)
                    continue
                try:
                    self.ack(envelope)
                except PortalUnreachable as error:
                    log.warning('receipt for %s not delivered yet, will resend it: %s', envelope.id, error)

    def download_chunk(self, transfer_id, index):
        return self._download_chunk(transfer_id, index)

    def _download_chunk(self, transfer_id, index):
        return self._retrying('GET', f'/v1/transfers/{transfer_id}/chunks/{index}', raw=True)

    def _ack_remote(self, message_id):
        path = f'/v1/inbox/{parse.quote(self.name, safe="")}/{message_id}/ack'
        return self._retrying('POST', path, {})['state']

    def _retrying(self, method, path, payload=None, **options):
        for delay in self._retry_delays:
            try:
                return self._call(method, path, payload, **options)
            except PortalUnreachable:
                self._sleep(delay)
        return self._call(method, path, payload, **options)

    def _call(self, method, path, payload=None, *, body=None, raw=False, extra_timeout=0.0):
        if payload is not None:
            body, content_type = json.dumps(payload).encode('utf-8'), 'application/json'
        else:
            content_type = 'application/octet-stream'
        headers = {'Content-Type': content_type}
        if self._token:
            headers['Authorization'] = f'Bearer {self._token}'
        req = request.Request(self._base + path, data=body, method=method, headers=headers)
        try:
            with request.urlopen(req, timeout=self._timeout + extra_timeout) as response:
                content = response.read()
                result = content if raw else json.loads(content)
        except error.HTTPError as exc:
            detail = exc.read().decode('utf-8', 'replace')
            try:
                problem = json.loads(detail)
            except ValueError:
                problem = None
            problem = problem if isinstance(problem, dict) else {}
            code = problem.get('code')
            server_side = exc.code >= 500 and code not in _ERROR_CODES
            self.connectivity = self.connectivity.observe(not server_side)
            kind = PortalUnreachable if server_side else _ERROR_CODES.get(code, PortalError)
            if kind is NotPermitted:
                raise NotPermitted(problem.get('error') or detail, problem.get('reason')) from exc
            if kind is OverQuota:
                raise OverQuota(problem.get('error') or detail, code) from exc
            if kind in (DeviceRefused, CustomClientRefused):
                raise kind(problem.get('error') or detail) from exc
            raise kind(f'{method} {path} failed with {exc.code}: {detail}') from exc
        except (error.URLError, OSError) as exc:
            self.connectivity = self.connectivity.observe(False)
            reason = getattr(exc, 'reason', exc)
            raise PortalUnreachable(f'cannot reach the portal at {self._base}: {reason}') from exc
        self.connectivity = self.connectivity.observe(True)
        return result


def _held_to_hca_rules(record):
    """Whether a key record from the directory names an HCA whose messages must follow #99's rules."""
    return record.get('hca') is True and record.get('phase_one_open') is not True
