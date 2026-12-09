"""Reminders on the phone when /home is not open (Web Push, 2026-12-10). Nothing here reaches a real push
service: pushes go to a fake `post` that keeps them, and the content is opened the way a phone opens it."""
import hmac
import json
import os
import sqlite3
import stat
import threading
import time
from hashlib import sha256
from urllib import parse, request

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from support import Accounts
from test_operator_console import call

from cloudyfami_portal import Relay
from cloudyfami_portal.envelope import Category, Label, Provenance, Source
from cloudyfami_portal.http_link import DeviceRefused, HttpLink, PortalClient
from cloudyfami_portal.identity import Role
from cloudyfami_portal.operator_console import OperatorConsole
from cloudyfami_portal.push import (TEXTS, Pusher, b64url, encrypt, known_push_service, unb64url,
                                    vapid_authorization, vapid_key)


def test_content_is_encrypted_as_rfc_8291_appendix_a_says():
    key = ec.derive_private_key(int.from_bytes(unb64url('yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw'), 'big'),
                                ec.SECP256R1())
    body = encrypt(unb64url('V2hlbiBJIGdyb3cgdXAsIEkgd2FudCB0byBiZSBhIHdhdGVybWVsb24'),
                   unb64url('BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4'),
                   unb64url('BTBZMqHH6r4Tts7J_aSIgg'), salt=unb64url('DGv6ra1nlYgDCS1FRnbzlw'), as_private=key)
    assert b64url(body[:86]) == ('DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vC'
                                 'YLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A8')
    assert b64url(body[86:]) == ('8pfeW0KbunFT06SuDKoJH9Ql87S1QUrdirN6GcG7sFz1y1sqLgVi1VhjVkHsUoEsbI_0LpXMuGvnzQ')


def test_the_vapid_key_stays_private_and_signs_for_the_push_service(tmp_path):
    key = vapid_key(tmp_path / 'p.vapid-key')
    assert stat.S_IMODE(os.stat(tmp_path / 'p.vapid-key').st_mode) == 0o600
    assert vapid_key(tmp_path / 'p.vapid-key').private_numbers() == key.private_numbers()
    header = vapid_authorization('https://web.push.apple.com/QGuQyavXutnMH', key, subject='https://example.test',
                                 now=1000)
    token, public = header.removeprefix('vapid t=').split(', k=')
    head, claims, signature = token.split('.')
    assert json.loads(unb64url(claims)) == {'aud': 'https://web.push.apple.com', 'exp': 1000 + 12 * 3600,
                                            'sub': 'https://example.test'}
    raw = unb64url(signature)
    ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), unb64url(public)).verify(
        encode_dss_signature(int.from_bytes(raw[:32], 'big'), int.from_bytes(raw[32:], 'big')),
        f'{head}.{claims}'.encode(), ec.ECDSA(hashes.SHA256()))


def test_only_the_known_push_services_are_called():
    assert known_push_service('https://web.push.apple.com/abc')
    assert known_push_service('https://fcm.googleapis.com/fcm/send/abc')
    assert known_push_service('https://updates.push.services.mozilla.com/wpush/v2/abc')
    for other in ('http://web.push.apple.com/abc', 'https://push.apple.com.example.com/x', 'https://127.0.0.1/x',
                  'https://example.com/push.apple.com'):
        assert not known_push_service(other)


class Phone:
    """A browser's push subscription: its keys, and the reminders that reach it."""

    def __init__(self, endpoint):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.auth = os.urandom(16)
        self.endpoint = endpoint

    def subscription(self):
        public = self.key.public_key().public_bytes(encoding=_X962, format=_UNCOMPRESSED)
        return {'endpoint': self.endpoint, 'keys': {'p256dh': b64url(public), 'auth': b64url(self.auth)}}

    def open(self, body):
        """Decrypt a push the way the phone does (RFC 8291 from the receiving side)."""
        salt, as_public, ciphertext = body[:16], body[21:86], body[86:]
        shared = self.key.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_public))
        ua_public = self.key.public_key().public_bytes(encoding=_X962, format=_UNCOMPRESSED)
        mac = lambda key, data: hmac.new(key, data, sha256).digest()  # noqa: E731
        ikm = mac(mac(self.auth, shared), b'WebPush: info\x00' + ua_public + as_public + b'\x01')
        prk = mac(salt, ikm)
        plain = AESGCM(mac(prk, b'Content-Encoding: aes128gcm\x00\x01')[:16]).decrypt(
            mac(prk, b'Content-Encoding: nonce\x00\x01')[:12], ciphertext, None)
        assert plain.endswith(b'\x02')
        return json.loads(plain[:-1])


from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat  # noqa: E402

_X962, _UNCOMPRESSED = Encoding.X962, PublicFormat.UncompressedPoint


@pytest.fixture
def portal(tmp_path):
    db = tmp_path / 'portal.sqlite3'
    relay, accounts = Relay(db), Accounts(db, state_dir=tmp_path / 'state')
    clock = [1_000_000.0]
    pushes, answer = [], [201]

    def post(endpoint, body, headers):
        pushes.append((endpoint, body, headers))
        return answer[0]

    pusher = Pusher(db, relay, accounts.registry, key=ec.generate_private_key(ec.SECP256R1()), delay=20,
                    accepts=lambda endpoint: endpoint.startswith('https://push.test/'), post=post,
                    clock=lambda: clock[0])
    link = HttpLink(relay, registry=accounts.registry, pusher=pusher).start()
    accounts.url, accounts.db, accounts.pusher = link.url, db, pusher
    accounts.clock, accounts.pushes, accounts.answer = clock, pushes, answer
    for name in ('測試爸爸', '測試媽媽'):
        accounts.token(name, customer='測試家')
    accounts.token('hca-測試家', customer='測試家', hca=True)
    accounts.token('mrc-測試', service=True)
    yield accounts
    link.stop()
    pusher.stop()
    relay.close()
    accounts.close()


def phone_of(portal, name, label='手機'):
    device, token = portal.registry.devices.add(name, label, 'paired')
    client = PortalClient(portal.url, name, token=token, keys=portal.keys(name), retry_delays=())
    phone = Phone(f'https://push.test/{device.id}')
    client._call('PUT', '/v1/push/subscription', phone.subscription())
    return device, client, phone


def hca_says(portal):
    label = Label(Category.GENERAL, Provenance(Source.INFERRED, int(time.time()), 'hca/test'))
    return portal.client('hca-測試家').send('測試爸爸', b'{"type": "cloudyfami.hca.ask"}', label=label)


def later(portal, seconds):
    portal.clock[0] += seconds
    return portal.pusher.run_due()


def test_a_phone_not_looking_gets_a_fixed_sentence_and_nothing_of_the_message(portal):
    device, client, phone = phone_of(portal, '測試爸爸')
    assert client._call('GET', '/v1/push') == {'available': True, 'key': portal.pusher.public_key,
                                               'enabled': True, 'subscribed': True}
    portal.client('測試媽媽').send('測試爸爸', '晚上七點吃飯，記得帶傘'.encode())
    assert later(portal, 19) == []                       # not before the delay
    assert later(portal, 2) == [device.id]
    [(endpoint, body, headers)] = portal.pushes
    assert endpoint == phone.endpoint and headers['Content-Encoding'] == 'aes128gcm'
    assert headers['Authorization'].startswith('vapid t=')
    assert phone.open(body) == {'title': 'Cloudyfami', 'body': TEXTS['family'], 'url': '/home'}
    assert '吃飯'.encode() not in body and '測試媽媽'.encode() not in body

    hca_says(portal)
    assert later(portal, 25) == []                       # within five minutes of the last one
    hca_says(portal)
    assert later(portal, 300) == [device.id]
    assert phone.open(portal.pushes[-1][1])['body'] == TEXTS['hca']


def test_each_device_is_reminded_of_what_it_has_not_got_itself(portal):
    device, client, _ = phone_of(portal, '測試爸爸')
    portal.client('mrc-測試').send('測試爸爸', b'an answer to a question being waited for')
    assert later(portal, 30) == []                       # a service answering: the person is waiting on the page
    for message in client.receive():
        client.ack(message)
    portal.client('測試媽媽').send('測試爸爸', b'one')
    [got] = client.receive()                             # the page is open: it got it at once
    assert later(portal, 30) == []
    client.ack(got)
    assert later(portal, 30) == [] and portal.pushes == []
    # A page left open elsewhere (the Chrome tab, a computer) takes every message; the phone's home-screen app,
    # another device of the same person, still has to be told.
    home_screen, home_client, phone = phone_of(portal, '測試爸爸', '主畫面')
    with sqlite3.connect(portal.db) as db:   # paired a while ago, not in the same second as the message below
        db.execute('UPDATE devices SET created_at = created_at - 5 WHERE id = ?', (home_screen.id,))
    hca_says(portal)
    [ask] = client.receive()
    client.ack(ask)
    assert later(portal, 30) == [home_screen.id]
    assert phone.open(portal.pushes[-1][1])['body'] == TEXTS['hca']
    # Opened from the reminder: its own copy is there, beside what was still kept from before it was added.
    assert ask.id in {message.id for message in home_client.receive()}


def test_the_household_switch_and_the_operator(portal):
    device, client, _ = phone_of(portal, '測試爸爸')
    console = OperatorConsole(portal.db, port=0)
    threading.Thread(target=console.serve_forever, daemon=True).start()
    try:
        assert {'household': '測試家', 'push': True} in call(console, 'GET', '/api/households')[1]['households']
        status, body = call(console, 'POST', f'/api/households/{parse.quote("測試家")}/push', {'enabled': False})
        assert status == 200 and {'household': '測試家', 'push': False} in body['households']
        status, body = call(console, 'POST', f'/api/households/{parse.quote("測試家")}/push', {'enabled': 'no'})
        assert status == 400
        assert client._call('GET', '/v1/push')['enabled'] is False
        portal.client('測試媽媽').send('測試爸爸', b'one')
        assert later(portal, 30) == []
        call(console, 'POST', f'/api/households/{parse.quote("測試家")}/push', {'enabled': True})
        portal.client('測試媽媽').send('測試爸爸', b'two')
        assert later(portal, 30) == [device.id]
    finally:
        console.shutdown()


def test_subscriptions_belong_to_a_signed_in_device_and_end_with_it(portal):
    device, client, _ = phone_of(portal, '測試爸爸')
    with pytest.raises(DeviceRefused, match='推播服務不在平台接受的範圍內'):
        client._call('PUT', '/v1/push/subscription', Phone('https://elsewhere.example/x').subscription())
    portal.answer[0] = 410                               # the push service says the subscription is gone
    portal.client('測試媽媽').send('測試爸爸', b'one')
    assert later(portal, 30) == []
    assert client._call('GET', '/v1/push')['subscribed'] is False
    portal.answer[0] = 201
    client._call('PUT', '/v1/push/subscription', Phone(f'https://push.test/{device.id}').subscription())
    assert client._call('DELETE', '/v1/push/subscription') == {'subscribed': False, 'removed': True}
    second, second_client, _ = phone_of(portal, '測試爸爸', '平板')
    portal.registry.devices.remove('測試爸爸', second.id)
    portal.client('測試媽媽').send('測試爸爸', b'two')
    assert later(portal, 30) == [] and portal.pusher.store.of('測試爸爸') == []


def test_the_page_files_for_the_home_screen(portal):
    for path, kind in (('/sw.js', 'text/javascript'), ('/manifest.webmanifest', 'application/manifest+json'),
                       ('/icon-180.png', 'image/png')):
        with request.urlopen(portal.url + path) as response:
            assert response.headers['Content-Type'].startswith(kind) and response.read()
    with request.urlopen(portal.url + '/manifest.webmanifest') as response:
        assert json.loads(response.read())['start_url'] == '/home'
    with request.urlopen(portal.url + '/home') as response:
        page = response.read().decode()
    assert 'rel="manifest"' in page and '開啟提醒' in page


def test_a_platform_without_reminders_says_so(tmp_path):
    db = tmp_path / 'portal.sqlite3'
    relay, accounts = Relay(db), Accounts(db, state_dir=tmp_path / 'state')
    link = HttpLink(relay, registry=accounts.registry).start()
    try:
        accounts.url = link.url
        accounts.token('測試爸爸', customer='測試家')
        assert accounts.client('測試爸爸')._call('GET', '/v1/push') == {'available': False}
        assert accounts.registry.get('測試爸爸').role is Role.CLIENT
    finally:
        link.stop()
        relay.close()
        accounts.close()
