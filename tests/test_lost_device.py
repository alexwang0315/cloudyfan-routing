"""A device lost or stolen (2026-12-09, the user's decision on ADR 0045): declared from another of the person's
devices still signed in, never from itself; it and the person's other devices are signed out, nothing set up
beforehand brings one back, and the family's host gets a fixed sentence from the platform."""
import sqlite3
import threading
from urllib.parse import quote

import pytest
from support import Accounts
from test_operator_console import call

from cloudyfami_portal import Relay
from cloudyfami_portal.http_link import DeviceRefused, HttpLink, PortalClient, Unauthorized
from cloudyfami_portal.identity import Registry
from cloudyfami_portal.operator_console import OperatorConsole


@pytest.fixture
def portal(tmp_path):
    db = tmp_path / 'portal.sqlite3'
    relay, accounts = Relay(db), Accounts(db, state_dir=tmp_path / 'state')
    link = HttpLink(relay, registry=accounts.registry).start()
    accounts.url, accounts.db = link.url, db
    accounts.registry.add_family('王家族')
    for name in ('王先生', '王媽媽', '王小弟'):
        accounts.token(name, customer='王家')
        accounts.registry.place(name, family='王家族')
    accounts.token('陳一', customer='陳家')
    yield accounts
    link.stop()
    relay.close()
    accounts.close()


def device(portal, name, label):
    """Another signed-in device of `name`: (its id, a client signing in with it)."""
    added, token = portal.registry.devices.add(name, label, 'paired')
    return added.id, PortalClient(portal.url, name, token=token, retry_delays=())


def lost(client, device_id):
    return client._call('POST', f'/v1/devices/{device_id}/lost')


def test_declaring_a_device_lost_signs_it_and_the_others_out_and_tells_the_host(portal):
    portal.registry.set_host('王家族', '王媽媽')
    here_id, here = device(portal, '王先生', '客廳的平板')
    phone_id, phone = device(portal, '王先生', '王先生的手機')
    laptop_id, laptop = device(portal, '王先生', '筆電')
    declared = lost(here, phone_id)
    assert declared['lost']['label'] == '王先生的手機' and declared['lost']['lost'] is True
    assert {item['label'] for item in declared['signed_out']} == {'筆電', '第一台裝置'}
    assert declared['host_told'] is True
    for gone in (phone, laptop):
        with pytest.raises(Unauthorized):
            gone.me()
    assert [item['label'] for item in here._call('GET', '/v1/devices')['devices']] == ['客廳的平板']
    assert portal.registry.devices.get(phone_id).lost_at is not None
    assert portal.registry.devices.get(laptop_id).lost_at is None   # signed out, not lost
    [notice] = portal.client('王媽媽')._call('GET', '/v1/notices')['notices']
    assert notice['text'] == '王先生 宣告「王先生的手機」這台裝置遺失或被偷，那台已經登出；王先生 接著會換新的確認碼。'
    assert notice['read'] is False
    portal.client('王媽媽')._call('POST', f'/v1/notices/{notice["id"]}/read')
    assert portal.client('王媽媽')._call('GET', '/v1/notices')['notices'][0]['read'] is True
    assert portal.client('王小弟')._call('GET', '/v1/notices')['notices'] == []
    portal.client('王小弟')._call('POST', f'/v1/notices/{notice["id"]}/read')   # not theirs: nothing changes
    assert here._call('GET', '/v1/family')['host'] == '王媽媽'


def test_only_another_of_ones_own_signed_in_devices_may_declare(portal):
    here_id, here = device(portal, '王先生', '平板')
    phone_id, phone = device(portal, '王先生', '手機')
    with pytest.raises(DeviceRefused, match='不能宣告正在用的這台'):
        lost(phone, phone_id)
    other_id, _ = device(portal, '陳一', '陳一的手機')
    with pytest.raises(DeviceRefused, match='沒有這台裝置'):
        lost(here, other_id)
    lost(phone, here_id)   # whoever declares first wins: the platform cannot tell the owner from a thief
    with pytest.raises(Unauthorized):
        lost(here, phone_id)
    with pytest.raises(DeviceRefused, match='沒有這台裝置'):
        lost(phone, here_id)


def test_nothing_set_up_beforehand_brings_a_device_back(portal):
    here_id, here = device(portal, '王先生', '平板')
    phone_id, _ = device(portal, '王先生', '手機')
    code, _ = portal.registry.devices.invite('王先生')
    pairing_id, pairing_code, secret, _ = portal.registry.devices.start_pairing('王先生', '小偷的新手機', bytes(32), bytes(32))
    lost(here, phone_id)
    with pytest.raises(Exception, match='邀請碼不對'):
        portal.registry.devices.redeem(code, '小偷的新手機')
    with pytest.raises(Exception, match='找不到這個配對碼'):
        portal.registry.devices.pairing(pairing_code, '王先生')


def test_without_a_host_only_the_operator_sees_it(portal):
    here_id, here = device(portal, '王先生', '平板')
    phone_id, _ = device(portal, '王先生', '手機')
    assert lost(here, phone_id)['host_told'] is False
    console = OperatorConsole(portal.db, port=0)
    threading.Thread(target=console.serve_forever, daemon=True).start()
    try:
        [notice] = call(console, 'GET', '/api/notices')[1]['notices']
        assert (notice['recipient'], notice['family'], notice['about']) == (None, '王家族', 'device_lost')
        status, families = call(console, 'POST', f'/api/families/{quote("王家族")}/host', {'host': '陳一'})
        assert status == 400 and '家族「王家族」裡的人' in families['error']
        status, families = call(console, 'POST', f'/api/families/{quote("王家族")}/host', {'host': '王媽媽'})
        assert status == 200 and families['hosts'] == {'王家族': '王媽媽'}
        status, families = call(console, 'POST', f'/api/families/{quote("王家族")}/host', {'host': None})
        assert families['hosts'] == {'王家族': None}
    finally:
        console.shutdown()
    portal.registry.set_host('王家族', '王先生')
    _, phone = device(portal, '王先生', '新手機')
    assert lost(phone, here_id)['host_told'] is False   # the host declared: no one else to tell but the operator


def test_a_database_from_before_gets_the_new_column(tmp_path):
    db = tmp_path / 'old.sqlite3'
    with sqlite3.connect(db) as old:
        old.execute('CREATE TABLE devices (id TEXT PRIMARY KEY, principal TEXT NOT NULL, label TEXT NOT NULL,'
                    ' token_sha256 TEXT NOT NULL UNIQUE, how TEXT NOT NULL, created_at REAL NOT NULL, last_seen REAL,'
                    ' removed_at REAL)')
        old.execute('CREATE TABLE families (name TEXT PRIMARY KEY, created_at REAL NOT NULL)')
    registry = Registry(db)
    try:
        registry.add('甲', 'client', customer='甲家')
        here, _ = registry.devices.add('甲', '平板', 'paired')
        phone, _ = registry.devices.add('甲', '手機', 'paired')
        gone, others = registry.devices.declare_lost('甲', phone.id, here)
        assert gone.lost_at is not None and [item.label for item in others] == ['第一台裝置']
        assert registry.hosts() == {}
    finally:
        registry.close()
