"""Data category and provenance (#99, ADR 0039 decision 2, rules 3 and 5)."""
from urllib import parse

import pytest
from support import Accounts

from cloudyfami_portal import Envelope, Relay
from cloudyfami_portal.envelope import (
    Category,
    EnvelopeError,
    Kind,
    Label,
    Provenance,
    Source,
    hca_defect,
)
from cloudyfami_portal.http_link import HttpLink, NotPermitted
from cloudyfami_portal.permission import HCA_FILE, Party, permitted
from cloudyfami_portal.relay import State
from cloudyfami_portal.transfer import Transfers

AT = 1_800_000_000
INFERRED = Label(Category.EVENT_SUMMARY, Provenance(Source.INFERRED, AT, 'hca/0.3'))
LABELS = [
    None,
    Label(Category.GENERAL),
    Label(Category.DEVICE_STATUS, Provenance(Source.SENSED, AT, 'radar-fw/3.6.2')),
    Label(Category.MANUAL_ENTRY, Provenance(Source.STATED, 0, '手冊 v1')),
    Label(Category.SHORT_SIGNAL, Provenance(Source.INFERRED, 2**32 - 1, 'x' * 32)),
    INFERRED,
]


@pytest.mark.parametrize('label', LABELS)
@pytest.mark.parametrize('kind', [Kind.TEXT, Kind.SIGNAL])
def test_full_and_compact_forms_carry_the_label_unchanged_both_ways(label, kind):
    envelope = Envelope.new('hca-王家', '李家', '晚間活動摘要', kind, label=label, clock=lambda: AT)
    assert Envelope.from_json(envelope.to_json()) == envelope
    assert Envelope.from_compact(envelope.to_compact()) == envelope
    assert Envelope.from_json(Envelope.from_compact(envelope.to_compact()).to_json()) == envelope
    assert Envelope.from_compact(Envelope.from_json(envelope.to_json()).to_compact()).label == label


def test_the_compact_form_spends_one_byte_without_a_label_and_names_the_rest_by_code():
    plain = Envelope.new('a', 'b', '', clock=lambda: AT)
    labelled = Envelope.new('a', 'b', '', label=INFERRED, clock=lambda: AT)
    assert len(Label.to_bytes(None)) == 1 and len(Label.to_bytes(Label(Category.GENERAL))) == 2
    assert len(labelled.to_compact()) - len(plain.to_compact()) == 1 + 4 + 1 + len('hca/0.3')
    assert Label.to_bytes(INFERRED)[:2] == bytes([Category.EVENT_SUMMARY.value, Source.INFERRED.value])


@pytest.mark.parametrize('name', ['raw_radar', 'image', 'photo', 'fingerprint', 'daily_movement', 'model_io',
                                  'emergency'])
def test_data_q46_keeps_off_the_platform_has_no_category_to_be_labelled_with(name):
    with pytest.raises(EnvelopeError, match='no category'):
        Label.from_json({'category': name})


def test_unknown_codes_in_the_compact_form_are_refused():
    packet = bytearray(Envelope.new('a', 'b', '', label=INFERRED, clock=lambda: AT).to_compact())
    at = 22 + 2 + 2  # the fixed part, then each one-letter name with its length
    assert packet[at:at + 2] == bytes([Category.EVENT_SUMMARY.value, Source.INFERRED.value])
    for position, code in ((at, 9), (at + 1, 7)):
        broken = bytearray(packet)
        broken[position] = code
        with pytest.raises(EnvelopeError):
            Envelope.from_compact(bytes(broken))


@pytest.mark.parametrize(('kind', 'label', 'defect'), [
    (Kind.TEXT, INFERRED, None),
    (Kind.SIGNAL, INFERRED, None),
    (Kind.RECEIPT, None, None),
    (Kind.TEXT, None, '缺資料類別與來源標示'),
    (Kind.TEXT, Label(Category.EVENT_SUMMARY), '缺來源標示'),
    (Kind.FILE, INFERRED, '不能送檔案'),
    (Kind.TRANSFER, INFERRED, '不能送檔案'),
])
def test_what_makes_a_message_from_hca_unusable(kind, label, defect):
    found = hca_defect(kind, label)
    assert found == defect if defect is None else defect in found


def test_the_relay_never_holds_a_label_in_the_clear(tmp_path):
    relay = Relay(tmp_path / 'relay.sqlite3')
    try:
        with pytest.raises(EnvelopeError, match='sealed'):
            relay.submit(Envelope.new('甲', '乙', 'x', label=INFERRED), 'test')
    finally:
        relay.close()


@pytest.mark.parametrize('kind', [Kind.FILE, Kind.TRANSFER])
def test_the_rule_lets_no_hca_send_a_file_even_within_its_household(kind):
    hca, family = Party('hca-王家', '王家', hca=True), Party('王一', '王家')
    assert permitted(hca, family, set(), kind).reason == HCA_FILE
    assert permitted(hca, family, set(), Kind.TEXT).allowed and permitted(family, hca, set(), kind).allowed


@pytest.fixture
def portal(tmp_path):
    db = tmp_path / 'portal.sqlite3'
    relay, accounts = Relay(db), Accounts(db)
    link = HttpLink(relay, registry=accounts.registry, transfers=Transfers(relay, tmp_path / 'spool')).start()
    accounts.url, accounts.relay = link.url, relay
    accounts.token('hca-王家', customer='王家', hca=True)
    accounts.token('王一', customer='王家')
    yield accounts
    link.stop()
    relay.close()
    accounts.close()


def test_the_portal_refuses_a_file_from_hca(portal, tmp_path):
    hca = portal.client('hca-王家')
    recording = tmp_path / 'rc1.bin'
    recording.write_bytes(b'radar' * 100)
    with pytest.raises(NotPermitted) as refused:
        hca.send_file('王一', recording)
    assert refused.value.reason == HCA_FILE
    with pytest.raises(NotPermitted):
        hca.send('王一', b'small file', Kind.FILE, label=INFERRED)
    assert portal.relay.transmissions() == []


def test_a_labelled_summary_from_hca_arrives_with_its_label(portal):
    sent = portal.client('hca-王家').send('王一', '晚上 9 點後沒有活動', label=INFERRED)
    [received] = portal.client('王一').receive(wait=2)
    assert received == sent and received.label == INFERRED


@pytest.mark.parametrize(('label', 'reason'), [(None, '缺資料類別與來源標示'),
                                               (Label(Category.EVENT_SUMMARY), '缺來源標示')])
def test_a_message_from_hca_without_a_full_label_is_marked_unusable_and_not_acknowledged(portal, label, reason):
    sent = portal.client('hca-王家').send('王一', '晚上 9 點後沒有活動', label=label)
    family = portal.client('王一')
    assert family.receive(wait=2) == []
    [refused] = family.refused
    assert refused['id'] == sent.id and reason in refused['reason'] and '不合格' in refused['reason']
    assert portal.relay.status(sent.message_id)['state'] == State.DELIVERED.value


def test_other_clients_may_still_send_without_a_label(portal):
    sent = portal.client('王一').send('hca-王家', '今天好嗎？')
    assert portal.client('hca-王家').receive(wait=2) == [sent]


def test_the_key_directory_says_which_client_is_an_hca(portal):
    family = portal.client('王一')
    assert family._call('GET', '/v1/keys/' + parse.quote('hca-王家'))['hca'] is True
    assert family._call('GET', '/v1/keys/' + parse.quote('王一'))['hca'] is False
