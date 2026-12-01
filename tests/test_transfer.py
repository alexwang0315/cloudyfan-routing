import hashlib
import os

import pytest
from support import Accounts, free_port

from cloudyfami_portal import DeliveryPolicy, Relay
from cloudyfami_portal.http_link import (
    ChunkUnavailableError,
    HttpLink,
    PortalError,
    PortalUnreachable,
    StorageFullError,
)
from cloudyfami_portal.sealing import TAG_BYTES
from cloudyfami_portal.transfer import CHUNK_MIN, Manifest, TransferError, Transfers

MiB = 1024 * 1024


def write_random(path, size):
    with open(path, 'wb') as target:
        remaining = size
        while remaining:
            piece = os.urandom(min(MiB, remaining))
            target.write(piece)
            remaining -= len(piece)
    return path


def sha256_of(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as source:
        while piece := source.read(MiB):
            digest.update(piece)
    return digest.hexdigest()


class Portal:
    def __init__(self, tmp_path, *, limit=1024 * MiB, port=0):
        self.relay = Relay(tmp_path / 'portal.sqlite3', policy=DeliveryPolicy(ack_timeout=30))
        self.accounts = Accounts(tmp_path / 'portal.sqlite3')
        self.spool = tmp_path / 'spool'
        self.transfers = Transfers(self.relay, self.spool, limit=limit)
        self.port = port
        self.link = None
        self.start()

    def start(self):
        self.link = HttpLink(self.relay, port=self.port, registry=self.accounts.registry,
                             transfers=self.transfers).start()
        self.port = self.link._server.server_address[1]

    def stop(self):
        self.link.stop()

    @property
    def url(self):
        return f'http://127.0.0.1:{self.port}'

    def client(self, name, **options):
        return self.accounts.client(name, url=self.url, **options)

    def close(self):
        self.stop()
        self.relay.close()
        self.accounts.close()


@pytest.fixture
def portal(tmp_path):
    portal = Portal(tmp_path)
    yield portal
    portal.close()


def deliver(portal, source, tmp_path, name='received.bin'):
    bob = portal.client('乙')
    [envelope] = bob.receive(wait=2)
    target = tmp_path / name
    bob.fetch(envelope, target)
    bob.ack(envelope)
    return bob, envelope, target


def test_a_200_mb_file_arrives_with_the_same_hash(portal, tmp_path):
    source = write_random(tmp_path / 'recording.bin', 200 * MiB)
    manifest, info = portal.client('甲').send_file('乙', source)
    _, _, target = deliver(portal, source, tmp_path)
    assert sha256_of(target) == sha256_of(source) == info.sha256
    record = portal.transfers.record(manifest.transfer_id)
    assert record['state'] == 'done'
    assert record['chunks'] == 200 and record['uploads'] == 200 and record['downloads'] == 200
    assert record['retransmissions'] == 0 and record['upload_seconds'] >= 0
    assert not (portal.spool / manifest.id).exists()


def test_an_interrupted_upload_resumes_with_only_the_missing_chunks(tmp_path):
    portal = Portal(tmp_path, port=free_port())
    try:
        source = write_random(tmp_path / 'recording.bin', 20 * MiB)
        alice = portal.client('甲', retry_delays=())
        manifest, info = alice.prepare_file('乙', source)

        def cut_after_eight(index):
            if index == 7:
                portal.stop()

        with pytest.raises(PortalUnreachable):
            alice.upload(manifest, source, on_chunk=cut_after_eight)
        portal.start()
        assert len(alice.transfer(manifest.id)['missing']) == 12

        uploaded = []
        alice.upload(manifest, source, on_chunk=uploaded.append)
        assert uploaded == list(range(8, 20))
        _, _, target = deliver(portal, source, tmp_path)
        assert sha256_of(target) == info.sha256
        assert portal.transfers.record(manifest.transfer_id)['uploads'] == 20
    finally:
        portal.close()


def test_a_chunk_damaged_on_the_way_down_is_fetched_again(portal, tmp_path, monkeypatch):
    source = write_random(tmp_path / 'recording.bin', 5 * MiB)
    manifest, info = portal.client('甲').send_file('乙', source)
    bob = portal.client('乙')
    original = bob._download_chunk
    damaged = []

    def flip_a_bit_once(transfer_id, index):
        data = original(transfer_id, index)
        if index == 3 and not damaged:
            damaged.append(index)
            return bytes([data[0] ^ 1]) + data[1:]
        return data

    monkeypatch.setattr(bob, '_download_chunk', flip_a_bit_once)
    [envelope] = bob.receive(wait=2)
    bob.fetch(envelope, tmp_path / 'received.bin')
    assert damaged == [3]
    assert sha256_of(tmp_path / 'received.bin') == info.sha256
    record = portal.transfers.record(manifest.transfer_id)
    assert record['downloads'] == 6 and record['retransmissions'] == 1


def test_a_chunk_damaged_on_the_portal_is_reported_and_uploaded_again(portal, tmp_path):
    source = write_random(tmp_path / 'recording.bin', 5 * MiB)
    alice = portal.client('甲')
    manifest, info = alice.send_file('乙', source)
    stored = portal.spool / manifest.id / '2'
    stored.write_bytes(b'\0' + stored.read_bytes()[1:])

    bob = portal.client('乙')
    [envelope] = bob.receive(wait=2)
    with pytest.raises(ChunkUnavailableError, match='chunk 2 is damaged'):
        bob.fetch(envelope, tmp_path / 'received.bin')
    assert not (tmp_path / 'received.bin').exists()
    assert alice.transfer(manifest.id)['missing'] == [2]

    uploaded = []
    alice.upload(manifest, source, on_chunk=uploaded.append)
    assert uploaded == [2]
    bob.fetch(envelope, tmp_path / 'received.bin')
    assert sha256_of(tmp_path / 'received.bin') == info.sha256
    assert portal.transfers.record(manifest.transfer_id)['uploads'] == 6


def test_a_file_larger_than_the_free_spool_is_refused_with_the_reason_logged(tmp_path):
    portal = Portal(tmp_path, limit=5 * MiB)
    try:
        source = write_random(tmp_path / 'recording.bin', 8 * MiB)
        alice = portal.client('甲')
        needs = f'needs {8 * MiB + 8 * TAG_BYTES} bytes'
        with pytest.raises(StorageFullError, match=needs):
            alice.send_file('乙', source)
        [logged] = portal.client('營運').transfers()
        assert logged['state'] == 'rejected' and needs in logged['reason']
        assert portal.client('乙').receive() == []
    finally:
        portal.close()


def test_space_is_freed_once_the_recipient_acknowledges(tmp_path):
    portal = Portal(tmp_path, limit=6 * MiB)
    try:
        alice = portal.client('甲')
        first, _ = alice.send_file('乙', write_random(tmp_path / 'first.bin', 4 * MiB))
        with pytest.raises(StorageFullError):
            alice.send_file('乙', write_random(tmp_path / 'second.bin', 4 * MiB))
        deliver(portal, tmp_path / 'first.bin', tmp_path)
        assert portal.transfers.record(first.transfer_id)['state'] == 'done'
        alice.send_file('乙', tmp_path / 'second.bin')
    finally:
        portal.close()


def test_a_chunk_that_does_not_match_the_manifest_is_rejected_and_counted(portal, tmp_path):
    source = write_random(tmp_path / 'recording.bin', 2 * MiB)
    alice = portal.client('甲')
    manifest, _ = alice.prepare_file('乙', source)
    alice._call('POST', '/v1/transfers', manifest.to_json())
    with pytest.raises(PortalError, match='400'):
        alice._call('PUT', f'/v1/transfers/{manifest.id}/chunks/0', body=b'x' * MiB)
    assert alice.transfer(manifest.id)['upload_rejects'] == 1
    alice.upload(manifest, source)
    assert alice.transfer(manifest.id)['state'] == 'queued'


def test_a_file_transfer_is_announced_once_even_when_uploaded_twice(portal, tmp_path):
    source = write_random(tmp_path / 'recording.bin', 2 * MiB)
    alice = portal.client('甲')
    manifest, _ = alice.send_file('乙', source)
    alice.upload(manifest, source)
    bob = portal.client('乙')
    assert [envelope.id for envelope in bob.receive(wait=1)] == [manifest.id]
    assert bob.receive() == []


@pytest.mark.parametrize('change', [
    {'size': 0}, {'chunk_size': CHUNK_MIN - 1}, {'chunks': ('0' * 64,)}, {'sha256': 'not-a-hash'},
])
def test_inconsistent_manifests_are_rejected(change):
    fields = {'transfer_id': b'\1' * 16, 'sender': '甲', 'recipient': '乙', 'created_at': 0, 'size': 3 * CHUNK_MIN,
              'sha256': 'a' * 64, 'chunk_size': CHUNK_MIN, 'chunks': ('b' * 64,) * 3}
    with pytest.raises(TransferError):
        Manifest(**{**fields, **change})


def test_an_interrupted_download_resumes_after_the_chunks_already_saved(portal, tmp_path, monkeypatch):
    source = write_random(tmp_path / 'recording.bin', 5 * MiB)
    _, info = portal.client('甲').send_file('乙', source)
    bob = portal.client('乙', retry_delays=())
    original = bob._download_chunk
    fetched, cut = [], []

    def drop_the_link_once_at_chunk_three(transfer_id, index):
        if index == 3 and not cut:
            cut.append(index)
            raise PortalUnreachable('link dropped')
        fetched.append(index)
        return original(transfer_id, index)

    monkeypatch.setattr(bob, '_download_chunk', drop_the_link_once_at_chunk_three)
    [envelope] = bob.receive(wait=2)
    target = tmp_path / 'received.bin'
    with pytest.raises(PortalUnreachable):
        bob.fetch(envelope, target)
    partial = tmp_path / 'received.bin.part'
    assert partial.stat().st_size == 3 * MiB and not target.exists()
    fetched.clear()
    bob.fetch(envelope, target)
    assert fetched == [3, 4]
    assert sha256_of(target) == info.sha256 and not partial.exists()


def test_a_leftover_part_file_that_does_not_match_is_downloaded_again_from_the_start(portal, tmp_path):
    source = write_random(tmp_path / 'recording.bin', 3 * MiB)
    manifest, info = portal.client('甲').send_file('乙', source)
    target = tmp_path / 'received.bin'
    (tmp_path / 'received.bin.part').write_bytes(b'\0' * (2 * MiB))
    bob = portal.client('乙')
    [envelope] = bob.receive(wait=2)
    bob.fetch(envelope, target)
    assert sha256_of(target) == info.sha256
    assert portal.transfers.record(manifest.transfer_id)['downloads'] == 3


@pytest.mark.parametrize('field', ['sender', 'recipient', 'created_at'])
def test_a_manifest_under_a_message_header_that_does_not_match_it_is_refused(tmp_path, field):
    import dataclasses

    from support import opaque_manifest

    source = tmp_path / 'f.bin'
    source.write_bytes(b'x' * 100)
    manifest = opaque_manifest(source, '甲', '乙', created_at=1000)
    changed = {'sender': '丙', 'recipient': '丙', 'created_at': 2000}[field]
    moved = dataclasses.replace(manifest.envelope(), **{field: changed})
    with pytest.raises(TransferError, match='header'):
        Manifest.from_envelope(moved)
