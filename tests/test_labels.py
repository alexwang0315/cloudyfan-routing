"""Data category and provenance (#99, ADR 0039 decision 2, rules 3 and 5)."""
from urllib import parse

import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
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
from cloudyfami_portal.http_link import HttpLink, NotPermitted, PortalUnreachable
from cloudyfami_portal.permission import HCA_FILE, Party, permitted
from cloudyfami_portal.relay import State
from cloudyfami_portal.sealing import Pair, open_sealed, public_bytes, seal
from cloudyfami_portal.transfer import Transfers

AT = 1_800_000_000
ALICE, BOB = X25519PrivateKey.generate(), X25519PrivateKey.generate()
TO_BOB, AT_BOB = Pair(ALICE, public_bytes(BOB), True), [Pair(BOB, public_bytes(ALICE), False)]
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
    sealed = seal(TO_BOB, Envelope.new('hca-王家', '李家', '晚間活動摘要', kind, label=label, clock=lambda: AT))
    via_json = Envelope.from_json(sealed.to_json())
    via_compact = Envelope.from_compact(sealed.to_compact())
    both_ways = Envelope.from_json(Envelope.from_compact(Envelope.from_json(sealed.to_json()).to_compact()).to_json())
    for arrived in (via_json, via_compact, both_ways):
        opened = open_sealed(AT_BOB, arrived)[0]
        assert opened.label == label and opened.body == '晚間活動摘要'.encode()


def test_the_label_costs_one_byte_when_absent_and_is_named_by_code():
    plain = seal(TO_BOB, Envelope.new('a', 'b', '', clock=lambda: AT))
    labelled = seal(TO_BOB, Envelope.new('a', 'b', '', label=INFERRED, clock=lambda: AT))
    assert len(Label.to_bytes(None)) == 1 and len(Label.to_bytes(Label(Category.GENERAL))) == 2
    assert len(labelled.to_compact()) - len(plain.to_compact()) == 1 + 4 + 1 + len('hca/0.3')
    assert Label.to_bytes(INFERRED)[:2] == bytes([Category.EVENT_SUMMARY.value, Source.INFERRED.value])


def test_neither_form_has_a_place_for_a_label_in_the_clear():
    labelled = Envelope.new('a', 'b', 'x', label=INFERRED)
    for to_form in (labelled.to_json, labelled.to_compact):
        with pytest.raises(EnvelopeError, match='seal'):
            to_form()
    forged = {**seal(TO_BOB, Envelope.new('a', 'b', 'x')).to_json(), 'label': INFERRED.to_json()}
    with pytest.raises(EnvelopeError, match='never in the clear'):
        Envelope.from_json(forged)


@pytest.mark.parametrize('name', ['raw_radar', 'image', 'photo', 'fingerprint', 'daily_movement', 'model_io',
                                  'emergency'])
def test_data_q46_keeps_off_the_platform_has_no_category_to_be_labelled_with(name):
    with pytest.raises(EnvelopeError, match='no category'):
        Label.from_json({'category': name})


@pytest.mark.parametrize('coded', [bytes([9, 0]), bytes([3, 7]) + bytes(4) + b'\x01v', bytes([3, 3]) + bytes(4),
                                   bytes([3, 3]) + bytes(4) + b'\x05v', bytes([3, 3]) + bytes(4) + b'\x01\xff'])
def test_unknown_codes_and_truncated_labels_are_refused(coded):
    with pytest.raises(EnvelopeError):
        Label.read(coded)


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


def test_a_sender_flagged_hca_later_is_held_to_the_rules_without_a_restart(portal):
    portal.token('王二', customer='王家')
    family = portal.client('王一')
    first = portal.client('王二').send('王一', '還不是 HCA')
    assert family.receive(wait=2) == [first]
    portal.registry.set('王二', hca=True)
    family.hca_recheck_seconds = 0
    second = portal.client('王二').send('王一', '現在是 HCA 了，卻沒有標示')
    assert family.receive(wait=2) == [] and family.refused[-1]['id'] == second.id


def test_a_base_holds_its_own_client_to_the_hca_rules_if_either_side_flags_it(tmp_path):
    accounts = Accounts(tmp_path / 'base.sqlite3', at_base=True)
    relay = Relay(tmp_path / 'base.sqlite3')
    link = HttpLink(relay, registry=accounts.registry,
                    transfers=Transfers(relay, tmp_path / 'spool')).start()
    accounts.url = link.url
    try:
        accounts.token('hca-王家', customer='王家')
        accounts.token('王一', customer='王家')
        accounts.registry.replace_cloud_copy([Party('hca-王家', '王家', hca=True), Party('王一', '王家')], set())
        assert accounts.registry.permission('hca-王家', '王一', Kind.TRANSFER).reason == HCA_FILE
        with pytest.raises(NotPermitted):
            accounts.client('hca-王家').send('王一', b'x', Kind.FILE, label=INFERRED)
        family = accounts.client('王一')
        assert family._call('GET', '/v1/keys/' + parse.quote('hca-王家'))['hca'] is True
        unlabelled = accounts.client('hca-王家').send('王一', '沒有標示')
        assert family.receive(wait=2) == [] and family.refused[-1]['id'] == unlabelled.id
    finally:
        link.stop()
        relay.close()
        accounts.close()



def test_one_malformed_envelope_does_not_hold_up_the_rest_of_the_inbox(portal):
    family = portal.client('王一')
    collect = family._call

    def with_a_forged_label(method, path, *args, **kwargs):
        data = collect(method, path, *args, **kwargs)
        if '/v1/inbox/' in path and data['messages']:
            data['messages'].insert(0, {**data['messages'][0], 'id': 'ab' * 16, 'label': INFERRED.to_json()})
        return data

    family._call = with_a_forged_label
    sent = portal.client('hca-王家').send('王一', '晚上 9 點後沒有活動', label=INFERRED)
    assert family.receive(wait=2) == [sent] and family.refused[-1]['id'] == 'ab' * 16


def test_a_failed_recheck_keeps_the_last_answer_instead_of_failing_the_batch(portal):
    portal.token('王二', customer='王家')
    family = portal.client('王一')
    first = portal.client('王二').send('王一', '第一則')
    assert family.receive(wait=2) == [first]
    family.hca_recheck_seconds = 0

    def unreachable(peer):
        raise PortalUnreachable('cannot reach the portal')

    family._directory_record = unreachable
    second = portal.client('王二').send('王一', '第二則')
    assert family.receive(wait=2) == [second]
