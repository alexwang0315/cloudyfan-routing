import dataclasses
import json
import os
import stat

import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from cloudyfami_portal.envelope import Category, Envelope, Kind, Label, Provenance, Source
from cloudyfami_portal.keys import FingerprintMismatch, KeyChanged, KeyStore, NoKey
from cloudyfami_portal.sealing import (
    CHUNK,
    MESSAGE,
    OVERHEAD,
    Pair,
    SealError,
    display_fingerprint,
    header_aad,
    open_chunk,
    open_sealed,
    public_bytes,
    seal,
    seal_body,
    seal_chunk,
)

# The interop vector: console.html must turn the same inputs into the same bytes.
ALICE = X25519PrivateKey.from_private_bytes(bytes(range(1, 33)))
BOB = X25519PrivateKey.from_private_bytes(bytes(range(33, 65)))
VECTOR = Envelope(bytes(range(16)), '甲', '乙', 1_800_000_000, Kind.TEXT, '你好，乙'.encode())
NONCE = bytes(range(100, 112))
SEALED = bytes.fromhex('026465666768696a6b6c6d6e6fdd3e994b289af8289fcf36fdac752f87247c8af7d58e4da6d9b518bb6d')
LABELED = dataclasses.replace(VECTOR, label=Label(Category.EVENT_SUMMARY,
                                                  Provenance(Source.INFERRED, 1_800_000_000, 'hca/0.3')))
SEALED_LABELED = bytes.fromhex('026465666768696a6b6c6d6e6fded94fa21f3f42af4022fd741bd36aad26d79e700c8580038beb522b'
                               '909e8062daa9408bc060a37565ca')


def to_bob():
    return Pair(ALICE, public_bytes(BOB), True)


def at_bob():
    return [Pair(BOB, public_bytes(ALICE), False)]


def test_the_vector_seals_to_the_pinned_bytes_and_opens_again():
    assert public_bytes(ALICE).hex() == '07a37cbc142093c8b755dc1b10e86cb426374ad16aa853ed0bdfc0b2b86d1c7c'
    assert public_bytes(BOB).hex() == '5869aff450549732cbaaed5e5df9b30a6da31cb0e5742bad5ad4a1a768f1a67b'
    sealed = seal(to_bob(), VECTOR, nonce=NONCE)
    assert sealed.body == SEALED and len(SEALED) == 1 + len(VECTOR.body) + OVERHEAD
    assert open_sealed(at_bob(), sealed)[0] == VECTOR


def test_a_label_is_sealed_inside_where_the_platform_cannot_read_it():
    sealed = seal(to_bob(), LABELED, nonce=NONCE)
    assert sealed.body == SEALED_LABELED and sealed.label is None
    assert len(SEALED_LABELED) == len(Label.to_bytes(LABELED.label)) + len(VECTOR.body) + OVERHEAD
    assert b'hca/0.3' not in sealed.body and 'label' not in sealed.to_json()
    assert open_sealed(at_bob(), sealed)[0] == LABELED


def test_a_body_sealed_by_the_version_before_labels_is_refused_not_misread():
    key = to_bob().key(VECTOR.message_id, MESSAGE)
    aad = header_aad(VECTOR.message_id, VECTOR.sender, VECTOR.recipient, VECTOR.created_at, VECTOR.kind)
    old = seal_body(key, aad, b'\x00abc')
    old = dataclasses.replace(VECTOR, body=bytes([1]) + old[1:])
    with pytest.raises(SealError):
        open_sealed(at_bob(), old)


def test_a_sealed_message_whose_label_does_not_read_is_refused():
    key = to_bob().key(VECTOR.message_id, MESSAGE)
    aad = header_aad(VECTOR.message_id, VECTOR.sender, VECTOR.recipient, VECTOR.created_at, VECTOR.kind)
    broken = dataclasses.replace(VECTOR, body=seal_body(key, aad, bytes([9]) + VECTOR.body))
    with pytest.raises(SealError, match='label'):
        open_sealed(at_bob(), broken)


def test_a_file_chunk_seals_to_the_pinned_bytes_every_time():
    key = to_bob().key(VECTOR.message_id, CHUNK)
    sealed = seal_chunk(key, VECTOR.message_id, 3, '第四塊'.encode())
    assert sealed.hex() == '7616947b95492e98a6e5873c723e25ac85e221ad1da27f68e3'
    assert seal_chunk(key, VECTOR.message_id, 3, '第四塊'.encode()) == sealed
    assert open_chunk(at_bob()[0].key(VECTOR.message_id, CHUNK), VECTOR.message_id, 3, sealed) == '第四塊'.encode()
    with pytest.raises(SealError):
        open_chunk(key, VECTOR.message_id, 4, sealed)


def test_sealing_twice_gives_different_bytes_that_both_open():
    first, second = seal(to_bob(), VECTOR), seal(to_bob(), VECTOR)
    assert first.body != second.body and VECTOR.body not in first.body
    assert open_sealed(at_bob(), first)[0] == open_sealed(at_bob(), second)[0] == VECTOR


@pytest.mark.parametrize('position', range(len(SEALED)))
def test_any_flipped_byte_is_refused(position):
    body = bytearray(SEALED)
    body[position] ^= 0x01
    with pytest.raises(SealError):
        open_sealed(at_bob(), dataclasses.replace(VECTOR, body=bytes(body)))


@pytest.mark.parametrize('change', [
    {'message_id': bytes(16)}, {'sender': '丙'}, {'recipient': '丙'}, {'created_at': 1_800_000_001},
    {'kind': Kind.SIGNAL},
])
def test_a_sealed_body_moved_under_another_header_is_refused(change):
    moved = dataclasses.replace(seal(to_bob(), VECTOR), **change)
    with pytest.raises(SealError):
        open_sealed(at_bob(), moved)


def test_a_body_sealed_by_anyone_but_the_named_sender_is_refused():
    mallory = X25519PrivateKey.generate()
    forged = seal(Pair(mallory, public_bytes(BOB), True), VECTOR)
    with pytest.raises(SealError):
        open_sealed(at_bob(), forged)
    with pytest.raises(SealError):
        open_sealed([Pair(mallory, public_bytes(ALICE), False)], seal(to_bob(), VECTOR))


def test_receipts_are_never_sealed():
    with pytest.raises(SealError):
        seal(to_bob(), dataclasses.replace(VECTOR, kind=Kind.RECEIPT))


def test_a_new_key_is_private_to_its_owner(tmp_path):
    store = KeyStore(tmp_path, '甲')
    with pytest.raises(NoKey):
        store.sending(public_bytes(ALICE))
    assert store.create() and not store.create()
    [key_file] = (tmp_path / 'keys').glob('*.key')
    assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
    assert stat.S_IMODE((tmp_path / 'keys').stat().st_mode) == 0o700
    assert KeyStore(tmp_path, '甲').public_key == store.public_key


def test_a_message_sealed_to_the_key_before_rotation_still_opens(tmp_path):
    bob = KeyStore(tmp_path, '乙')
    bob.create()
    before = seal(Pair(ALICE, bob.public_key, True), VECTOR)
    old_public = bob.public_key
    bob.rotate()
    assert bob.public_key != old_public
    after = seal(Pair(ALICE, bob.public_key, True), dataclasses.replace(VECTOR, message_id=os.urandom(16)))
    for sealed in (before, after):
        assert open_sealed(bob.receiving(public_bytes(ALICE)), sealed)[0].body == VECTOR.body


def test_the_fingerprint_people_compare_is_16_bytes_of_the_keys_sha256_in_groups_of_four():
    assert display_fingerprint(public_bytes(ALICE)) == 'aaa8 fff7 03b5 0b22 97f4 f6e1 3508 f724'


def test_a_peer_key_is_pinned_whole_on_first_use_and_a_new_one_needs_trust(tmp_path):
    bob = KeyStore(tmp_path, '乙')
    first, second = public_bytes(ALICE), public_bytes(X25519PrivateKey.generate())
    bob.pin('甲', first)
    bob.pin('甲', first)
    assert json.loads((tmp_path / 'keys' / '%E4%B9%99.peers.json').read_text()) == {'甲': first.hex()}
    with pytest.raises(KeyChanged) as changed:
        bob.pin('甲', second)
    assert (changed.value.peer, changed.value.old_fp, changed.value.new_fp) == \
        ('甲', display_fingerprint(first), display_fingerprint(second))
    assert 'keys trust 甲' in str(changed.value) and display_fingerprint(second) in str(changed.value)
    with pytest.raises(FingerprintMismatch):
        bob.trust('甲', second, display_fingerprint(first))
    with pytest.raises(KeyChanged):
        bob.pin('甲', second)
    assert bob.trust('甲', second, display_fingerprint(second).replace(' ', '').upper()) == display_fingerprint(first)
    bob.pin('甲', second)
    assert KeyStore(tmp_path, '乙').peers() == {'甲': display_fingerprint(second)}


def test_a_short_pin_from_before_whole_keys_were_kept_is_upgraded_only_by_its_own_key(tmp_path):
    bob = KeyStore(tmp_path, '乙')
    first, other = public_bytes(ALICE), public_bytes(X25519PrivateKey.generate())
    (tmp_path / 'keys').mkdir()
    peers = tmp_path / 'keys' / '%E4%B9%99.peers.json'
    peers.write_text(json.dumps({'甲': 'aaa8fff703b50b22', '丙': 'aaa8fff703b50b22'}))
    bob.pin('甲', first)
    with pytest.raises(KeyChanged) as changed:
        bob.pin('丙', other)
    assert changed.value.old_fp == 'aaa8 fff7 03b5 0b22'
    assert json.loads(peers.read_text()) == {'甲': first.hex(), '丙': 'aaa8fff703b50b22'}
