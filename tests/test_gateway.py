import hashlib
import itertools
import os
import random
import subprocess
import sys
import time

import pytest
from support import HOUSEHOLD, Accounts, clean_env, free_port, opaque_manifest, start_server

from cloudyfami_portal import DeliveryPolicy, Envelope, Relay
from cloudyfami_portal import receipt as receipts
from cloudyfami_portal.cli import SettingsError, _base_config
from cloudyfami_portal.envelope import Kind
from cloudyfami_portal.gateway import Base, BaseConfig, HttpUplink
from cloudyfami_portal.http_link import HttpLink, NotPermitted
from cloudyfami_portal.identity import Registry, Role
from cloudyfami_portal.lora_link import SEGMENT_BYTES, LoRaLink
from cloudyfami_portal.lora_sim import Channel, LossyAir
from cloudyfami_portal.permission import Party
from cloudyfami_portal.transfer import Transfers


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


class Net:
    """Bases, an optional cloud and a LoRa mesh, all advanced one tick (one second) at a time."""

    def __init__(self, tmp_path, *, bases, edges, homes, uplinks=(), max_hops=3, policy=None, air=None,
                 serve_bases=False, households=None, options=None):
        """With `serve_bases`, each base also serves its own clients over HTTP, as `serve --role base` does.

        `households` gives some clients a household other than the tests' shared one, at the cloud and
        at their base alike. `options` gives some bases BaseConfig settings of their own, by name."""
        households = households or {}
        self.clock = Clock()
        self.policy = policy or DeliveryPolicy(ack_timeout=30, max_attempts=50)
        self.cloud = None
        if uplinks:
            self.cloud = Relay(tmp_path / 'cloud.sqlite3', clock=self.clock)
            self.cloud_transfers = Transfers(self.cloud, tmp_path / 'cloud.spool')
            self.port = free_port()
            self.accounts = Accounts(tmp_path / 'cloud.sqlite3', f'http://127.0.0.1:{self.port}')
            for name in uplinks:
                self.accounts.token(name, Role.BASE)
            for client, home in homes.items():
                self.accounts.token(client, Role.CLIENT, None if home == 'cloud' else home,
                                    **_household(households, client))
            self.cloud_link = self._serve_cloud()
        neighbors = {name: set() for name in bases}
        for a, b in edges:
            neighbors[a].add(b)
            neighbors[b].add(a)
        self.bases, self.at_base, self.base_links = {}, {}, {}
        self.history = []
        self.signing_keys = {name: receipts.new_key() for name in bases}
        base_keys = {name: receipts.public_bytes(key) for name, key in self.signing_keys.items()}
        for name in bases:
            relay = Relay(tmp_path / f'{name}.sqlite3', clock=self.clock, policy=self.policy)
            transfers = Transfers(relay, tmp_path / f'{name}.spool')
            uplink = HttpUplink(self.accounts.url, self.accounts.token(name), timeout=2) if name in uplinks else None
            registry = None
            if serve_bases:
                accounts = self.at_base[name] = Accounts(tmp_path / f'{name}.sqlite3', at_base=True)
                self.base_links[name] = HttpLink(relay, registry=accounts.registry, transfers=transfers).start()
                accounts.url, registry = self.base_links[name].url, accounts.registry
                for client, home in homes.items():
                    if home == name:
                        accounts.token(client, **_household(households, client))
            self.bases[name] = Base(BaseConfig(name, homes, max_hops, base_keys=base_keys,
                                               **(options or {}).get(name, {})), relay, transfers,
                                    uplink=uplink, lora=LoRaLink(name), registry=registry,
                                    signing_key=self.signing_keys[name])
            self.bases[name].log_listeners.append(self.history.append)
        self.channel = Channel([base.lora for base in self.bases.values()],
                               air or LossyAir(random.Random(0)), neighbors)

    def tick(self):
        self.clock.now += 1
        self.channel.step()
        for base in self.bases.values():
            base.step(self.channel.now)

    def run(self, ticks):
        for _ in range(ticks):
            self.tick()

    def run_until(self, condition, limit=600):
        for _ in range(limit):
            if condition():
                return
            self.tick()
        raise AssertionError('condition not reached')

    def send(self, base, sender, recipient, text):
        envelope = Envelope.new(sender, recipient, text)
        self.bases[base].relay.submit(envelope, 'http')
        return envelope

    def take(self, base, client):
        relay = self.bases[base].relay
        taken = relay.claim(client, 'http', limit=100)
        for envelope in taken:
            relay.ack(client, envelope.message_id, 'http')
        return taken

    def state(self, base, envelope):
        return self.bases[base].relay.status(envelope.message_id)['state']

    def lora_frames(self, envelope):
        return [frame for _, _, frame in self.channel.on_air if frame[0] & 0x0F == 1 and frame[1:7] == envelope.message_id[:6]]

    def events(self, envelope):
        """Every event any base logged about `envelope`, as the test saw them happen: a base itself
        forgets those about other households' messages once they settle."""
        return [(entry['base'], entry['event'], entry['detail']) for entry in self.history
                if entry['id'] == envelope.id]

    def cut(self):
        self.cloud_link.stop()

    def restore(self):
        self.cloud_link = self._serve_cloud()

    def _serve_cloud(self):
        return HttpLink(self.cloud, port=self.port, registry=self.accounts.registry,
                        transfers=self.cloud_transfers).start()

    def close(self):
        if self.cloud:
            self.cloud_link.stop()
            self.cloud.close()
            self.accounts.close()
        for link in self.base_links.values():
            link.stop()
        for accounts in self.at_base.values():
            accounts.close()
        for base in self.bases.values():
            base.relay.close()


def _household(households, client):
    return {'customer': households[client]} if client in households else {}


@pytest.fixture
def nets():
    made = []

    def make(*args, **kwargs):
        made.append(Net(*args, **kwargs))
        return made[-1]

    yield make
    for net in made:
        net.close()


def test_three_bases_in_a_line_carry_a_message_and_its_receipt_over_lora(tmp_path, nets):
    net = nets(tmp_path, bases=['甲基地', '乙基地', '丙基地'], edges=[('甲基地', '乙基地'), ('乙基地', '丙基地')],
               homes={'alice': '甲基地', 'bob': '丙基地'})
    sent = net.send('甲基地', 'alice', 'bob', '經乙基地轉送')
    received = []
    net.run_until(lambda: received.extend(net.take('丙基地', 'bob')) or received)
    assert received == [sent]
    net.run_until(lambda: net.state('甲基地', sent) == 'acked')
    events = net.events(sent)
    assert ('甲基地', 'forwarded', 'lora, 3 hop(s) left') in events
    assert ('乙基地', 'relaying', 'lora') in events and ('乙基地', 'forwarded', 'lora, 2 hop(s) left') in events
    assert ('丙基地', 'received', 'lora') in events
    history = net.bases['甲基地'].relay.status(sent.message_id)['history']
    assert [(step['state'], step['link']) for step in history] == [
        ('queued', 'http'), ('delivered', 'forward'), ('acked', 'lora')]


def test_internet_first_lora_during_the_outage_and_no_repeats_after_recovery(tmp_path, nets):
    net = nets(tmp_path, bases=['甲基地', '乙基地', '丙基地'], edges=[('甲基地', '乙基地'), ('乙基地', '丙基地')],
               homes={'alice': '甲基地', 'bob': '丙基地'}, uplinks=['甲基地', '丙基地'])
    received = []

    def bob_has(count):
        received.extend(net.take('丙基地', 'bob'))
        return len(received) >= count

    before = net.send('甲基地', 'alice', 'bob', '網路正常時送出')
    net.run_until(lambda: bob_has(1))
    net.run_until(lambda: net.state('甲基地', before) == 'acked')
    assert net.lora_frames(before) == [] and net.cloud.exists(before.message_id)

    net.cut()
    net.run_until(lambda: not net.bases['甲基地'].online and not net.bases['丙基地'].online)
    during = net.send('甲基地', 'alice', 'bob', '斷網時送出')
    net.run_until(lambda: bob_has(2))
    net.run_until(lambda: net.state('甲基地', during) == 'acked')
    assert net.lora_frames(during) and not net.cloud.exists(during.message_id)

    net.restore()
    net.run_until(lambda: net.bases['甲基地'].online and net.bases['丙基地'].online)
    net.run(90)
    bob_has(3)
    assert received == [before, during]
    assert not net.cloud.exists(during.message_id)


def test_a_message_no_lora_path_could_carry_goes_by_internet_once_it_returns(tmp_path, nets):
    net = nets(tmp_path, bases=['甲基地', '丁基地'], edges=[], homes={'alice': '甲基地', 'dave': '丁基地'},
               uplinks=['甲基地', '丁基地'])
    net.cut()
    net.run_until(lambda: not net.bases['甲基地'].online)
    stranded = net.send('甲基地', 'alice', 'dave', '斷網時沒有路')
    net.run(40)
    assert net.take('丁基地', 'dave') == []
    net.restore()
    received = []
    net.run_until(lambda: received.extend(net.take('丁基地', 'dave')) or received)
    net.run_until(lambda: net.state('甲基地', stranded) == 'acked')
    net.run(60)
    received.extend(net.take('丁基地', 'dave'))
    assert received == [stranded]


def test_a_file_queued_during_the_outage_crosses_by_internet_with_the_same_hash(tmp_path, nets):
    net = nets(tmp_path, bases=['甲基地', '乙基地', '丙基地'], edges=[('甲基地', '乙基地'), ('乙基地', '丙基地')],
               homes={'alice': '甲基地', 'bob': '丙基地'}, uplinks=['甲基地', '丙基地'])
    source = tmp_path / '錄製.bin'
    source.write_bytes(os.urandom(3 * 1024 * 1024 + 123))
    net.cut()
    net.run_until(lambda: not net.bases['甲基地'].online)

    origin = net.bases['甲基地'].transfers
    manifest = opaque_manifest(source, 'alice', 'bob')
    origin.create(manifest, 'http')
    with open(source, 'rb') as reader:
        for index in range(manifest.chunk_count):
            reader.seek(index * manifest.chunk_size)
            origin.put_chunk(manifest.transfer_id, index, reader.read(manifest.chunk_length(index)), 'http')
    net.run(30)
    assert net.lora_frames(manifest.envelope()) == [] and net.take('丙基地', 'bob') == []

    net.restore()
    arrived = []
    net.run_until(lambda: arrived.extend(net.bases['丙基地'].relay.claim('bob', 'http')) or arrived)
    [envelope] = arrived
    target = net.bases['丙基地'].transfers
    data = b''.join(target.get_chunk(manifest.transfer_id, i) for i in range(manifest.chunk_count))
    assert hashlib.sha256(data).hexdigest() == manifest.sha256 == hashlib.sha256(source.read_bytes()).hexdigest()
    net.bases['丙基地'].relay.ack('bob', envelope.message_id, 'http')
    net.run_until(lambda: net.state('甲基地', manifest.envelope()) == 'acked')
    assert origin.record(manifest.transfer_id)['state'] == 'done'


def test_a_message_past_its_hop_limit_is_dropped_and_forwarding_stops(tmp_path, nets):
    names = ['甲基地', '乙基地', '丙基地', '丁基地']
    net = nets(tmp_path, bases=names, edges=list(itertools.pairwise(names)),
               homes={'alice': '甲基地', 'dan': '丁基地'}, max_hops=2,
               policy=DeliveryPolicy(ack_timeout=30, max_attempts=3))
    sent = net.send('甲基地', 'alice', 'dan', '太遠了')
    net.run(400)
    assert net.take('丁基地', 'dan') == []
    assert ('丙基地', 'expired', 'hop limit reached at 丙基地; not forwarded') in net.events(sent)
    assert all(tick < net.channel.now - 100 for tick, _, frame in net.channel.on_air if frame[0] & 0x0F == 1)
    assert net.state('甲基地', sent) == 'failed'


def test_a_message_arriving_by_two_paths_is_delivered_once(tmp_path, nets):
    net = nets(tmp_path, bases=['甲基地', '乙基地', '丙基地', '丁基地'],
               edges=[('甲基地', '乙基地'), ('甲基地', '丁基地'), ('乙基地', '丙基地'), ('丁基地', '丙基地')],
               homes={'alice': '甲基地', 'bob': '丙基地'})
    sent = net.send('甲基地', 'alice', 'bob', '兩條路')
    received = []
    net.run_until(lambda: received.extend(net.take('丙基地', 'bob')) or received)
    net.run(120)
    received.extend(net.take('丙基地', 'bob'))
    assert received == [sent]
    relayed_by = {base for base, event, _ in net.events(sent) if event == 'relaying'}
    assert relayed_by == {'乙基地', '丁基地'}


def test_a_lossy_mesh_still_gets_the_message_and_the_receipt_through(tmp_path, nets):
    net = nets(tmp_path, bases=['甲基地', '乙基地', '丙基地'], edges=[('甲基地', '乙基地'), ('乙基地', '丙基地')],
               homes={'alice': '甲基地', 'bob': '丙基地'},
               air=LossyAir(random.Random(3), loss=0.3, duplicate=0.2, reorder=0.5))
    sent = [net.send('甲基地', 'alice', 'bob', f'第 {n} 則') for n in range(3)]
    received = []
    net.run_until(lambda: received.extend(net.take('丙基地', 'bob')) or len(received) >= 3, limit=2000)
    net.run_until(lambda: all(net.state('甲基地', envelope) == 'acked' for envelope in sent), limit=2000)
    assert sorted(envelope.id for envelope in received) == sorted(envelope.id for envelope in sent)


class ScriptedUplink:
    def __init__(self, probes):
        self.probes = list(probes)

    def probe(self):
        return self.probes.pop(0)

    def pull(self, name):
        return []


def test_flapping_internet_does_not_flip_the_base_back_and_forth(tmp_path):
    relay = Relay(tmp_path / 'base.sqlite3')
    probes = [True, False, False, True, False, False, True,
              False, False, False,
              True, False, True,
              True, True]
    base = Base(BaseConfig('甲基地', {'alice': '甲基地'}), relay, Transfers(relay, tmp_path / 'spool'),
                uplink=ScriptedUplink(probes))
    modes = []
    for tick in range(len(probes)):
        base.step(tick)
        modes.append(base.online)
    assert modes == [True] * 9 + [False] * 4 + [True] * 2
    assert [entry['event'] for entry in base.log] == ['offline', 'online']
    relay.close()


def test_the_same_program_runs_as_cloud_or_as_base_by_configuration(tmp_path):
    cloud_port, base_port = free_port(), free_port()
    cloud = start_server(tmp_path / 'cloud.sqlite3', cloud_port)
    at_cloud = Accounts(tmp_path / 'cloud.sqlite3', f'http://127.0.0.1:{cloud_port}')
    at_base = Accounts(tmp_path / 'base.sqlite3', f'http://127.0.0.1:{base_port}')
    at_cloud.token('alice', Role.CLIENT, home='甲基地')
    config = tmp_path / 'base.toml'
    config.write_text(f'name = "甲基地"\ncloud = "http://127.0.0.1:{cloud_port}"\ntick_seconds = 0.2\n'
                      f'cloud_token = "{at_cloud.token("甲基地", Role.BASE)}"\n'
                      '[homes]\nalice = "甲基地"\ndave = "cloud"\n'
                      f'[base_keys]\n"乙基地" = "{receipts.public_bytes(receipts.new_key()).hex()}"\n', encoding='utf-8')
    base = subprocess.Popen(
        [sys.executable, '-B', '-m', 'cloudyfami_portal', 'serve', '--role', 'base', '--base-config', str(config),
         '--db', str(tmp_path / 'base.sqlite3'), '--port', str(base_port)],
        env=clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert '甲基地' in base.stdout.readline()
        key_file = tmp_path / 'base.sqlite3.base-key'
        assert key_file.stat().st_mode & 0o777 == 0o600
        assert base.stdout.readline().split()[-1] == receipts.public_bytes(receipts.signing_key(key_file)).hex()
        alice, dave = at_base.client('alice'), at_cloud.client('dave')
        deadline = time.monotonic() + 10
        while at_base.registry.keys.get('dave') is None and time.monotonic() < deadline:
            time.sleep(0.1)
        sent = alice.send('dave', '從基地經雲端')
        [got] = dave.receive(wait=10)
        assert got == sent
        dave.ack(got)
        assert alice.status(sent.id, until=None)['history'][-1]['link'] == 'cloud'

        reply = dave.send('alice', '從雲端回基地')
        deadline = time.monotonic() + 10
        inbox = []
        while not inbox and time.monotonic() < deadline:
            inbox = alice.receive(wait=1)
        assert inbox == [reply]
        alice.ack(inbox[0])
    finally:
        base.kill()
        cloud.kill()
        base.wait()
        cloud.wait()
        at_cloud.close()
        at_base.close()


@pytest.mark.parametrize('key', ['"not hex"', '"abcd"', '7'])
def test_a_base_config_with_an_unusable_base_key_is_refused(tmp_path, key):
    config = tmp_path / 'base.toml'
    config.write_text(f'name = "甲基地"\n[base_keys]\n"乙基地" = {key}\n', encoding='utf-8')
    with pytest.raises(SettingsError, match='cannot use base config') as refused:
        _base_config(config)
    assert 'line' not in str(refused.value)


class RecordingLoRa:
    on_message = None

    def __init__(self):
        self.sent = []

    def accepts(self, envelope):
        return True

    def send(self, envelope, now=0, *, hops=0, priority=None):
        self.sent.append((envelope.id, hops))

    def forget(self, message_id):
        pass

    def take_again(self, message_id):
        pass


def test_a_restarted_base_keeps_the_hop_count_of_a_message_it_relays(tmp_path):
    relay = Relay(tmp_path / '乙基地.sqlite3', policy=DeliveryPolicy(ack_timeout=30))
    transfers = Transfers(relay, tmp_path / 'spool')
    config = BaseConfig('乙基地', {'alice': '甲基地', 'bob': '丙基地'}, max_hops=3)
    try:
        before = Base(config, relay, transfers, lora=RecordingLoRa())
        passing = Envelope.new('alice', 'bob', '經乙基地轉送')
        before._from_lora(passing, 3)
        relay.settle_listeners.remove(before._settled)

        lora = RecordingLoRa()
        after = Base(config, relay, transfers, lora=lora)
        after.step(1)
        assert lora.sent == [(passing.id, 2)]

        relay.ack('bob', passing.message_id, 'lora')
        with relay.transaction() as db:
            assert db.execute('SELECT COUNT(*) FROM base_hops').fetchone()[0] == 0
    finally:
        relay.close()


def test_a_client_the_cloud_refuses_does_not_hold_up_the_others(tmp_path, nets):
    net = nets(tmp_path, bases=['甲基地'], edges=[], homes={'alice': '甲基地', 'carol': '甲基地', 'dave': 'cloud'},
               uplinks=['甲基地'])
    net.accounts.registry.disable('alice')
    net.accounts.publish('alice')
    net.accounts.publish('carol')
    dave = net.accounts.client('dave')
    with pytest.raises(NotPermitted, match='已停用'):
        dave.send('alice', '給已停用的 alice')
    to_carol = dave.send('carol', '給 carol')
    received = []
    net.run_until(lambda: received.extend(net.take('甲基地', 'carol')) or received)
    net.run(5)
    assert [envelope.id for envelope in received] == [to_carol.id] and net.bases['甲基地'].online
    refusals = [entry for entry in net.bases['甲基地'].log if entry['event'] == 'refused']
    assert len(refusals) == 1 and 'alice' in refusals[0]['detail'] and '403' in refusals[0]['detail']
    assert net.take('甲基地', 'alice') == []


def test_base_and_cloud_clients_exchange_sealed_messages_both_ways_and_over_lora(tmp_path, nets):
    net = nets(tmp_path, bases=['甲基地', '丙基地'], edges=[('甲基地', '丙基地')], uplinks=['甲基地', '丙基地'],
               homes={'alice': '甲基地', 'bob': '丙基地', 'dave': 'cloud'}, serve_bases=True)
    alice, bob = net.at_base['甲基地'].client('alice'), net.at_base['丙基地'].client('bob')
    dave = net.accounts.client('dave')
    net.run_until(lambda: net.accounts.registry.keys.get('alice') and net.at_base['丙基地'].registry.keys.get('alice')
                  and net.at_base['甲基地'].registry.keys.get('dave'))
    assert net.accounts.registry.keys.get('alice').public_key == alice.keys.public_key

    received = []
    to_cloud = alice.send('dave', '從基地到雲端')
    net.run_until(lambda: received.extend(dave.receive()) or received)
    to_base = dave.send('alice', '從雲端回基地')
    net.run_until(lambda: received.extend(alice.receive()) or len(received) == 2)

    net.cut()
    net.run_until(lambda: not net.bases['甲基地'].online and not net.bases['丙基地'].online)
    over_lora = alice.send('bob', '斷網時經 LoRa')
    net.run_until(lambda: received.extend(bob.receive()) or len(received) == 3)
    assert received == [to_cloud, to_base, over_lora] and net.lora_frames(over_lora)
    assert not any(client.refused for client in (alice, bob, dave))
    stored = b''.join(path.read_bytes() for path in tmp_path.glob('*.sqlite3*'))
    for envelope in received:
        assert envelope.message_id in stored and envelope.body not in stored


def test_a_key_the_cloud_refuses_is_logged_once_and_the_others_still_sync(tmp_path, nets):
    net = nets(tmp_path, bases=['甲基地'], edges=[], uplinks=['甲基地'], serve_bases=True,
               homes={'alice': '甲基地', 'carol': '甲基地'})
    net.accounts.registry.disable('alice')
    net.run_until(lambda: net.accounts.registry.keys.get('carol'))
    net.run(5)
    failures = [entry['detail'] for entry in net.bases['甲基地'].log if entry['event'] == 'key sync failed']
    assert len(failures) == 1 and 'alice' in failures[0] and '403' in failures[0]
    assert net.accounts.registry.keys.get('alice') is None


def test_a_malformed_file_manifest_does_not_hold_up_the_rest_of_the_round(nets, tmp_path):
    net = nets(tmp_path, bases=['A'], edges=[], homes={'alice': 'A', 'dave': 'cloud'}, uplinks=['A'])
    bad = Envelope.new('alice', 'dave', b'not a manifest', Kind.TRANSFER)
    net.bases['A'].relay.submit(bad, 'http')
    good = net.send('A', 'alice', 'dave', '照常送出')
    net.run_until(lambda: net.cloud.exists(good.message_id), limit=20)
    assert any(event == 'held' and 'malformed' in detail for _, event, detail in net.events(bad))


def test_consents_given_and_withdrawn_at_a_base_reach_the_cloud_and_the_other_base(tmp_path, nets):
    net = nets(tmp_path, bases=['甲基地', '丙基地'], edges=[], uplinks=['甲基地', '丙基地'], serve_bases=True,
               homes={'alice': '甲基地', 'bob': '丙基地'}, households={'alice': '艾家', 'bob': '鮑家'})
    alice, bob = net.at_base['甲基地'].client('alice'), net.at_base['丙基地'].client('bob')
    cloud = net.accounts.registry
    net.run_until(lambda: net.at_base['甲基地'].registry.party('bob'))
    assert alice.add_contact('bob')['relation'] == 'i_asked'
    net.run_until(lambda: ('alice', 'bob') in cloud.own_consents())
    net.run_until(lambda: bob.contacts()['asked_me'] == ['alice'])
    assert bob.add_contact('alice')['relation'] == 'mutual'
    net.run_until(lambda: cloud.permission('alice', 'bob').allowed)
    net.run_until(lambda: {'name': 'bob', 'reason': 'mutual'} in alice.contacts()['contacts'])

    assert alice.remove_contact('bob')['relation'] == 'asked_me'
    net.run_until(lambda: not cloud.permission('alice', 'bob').allowed)
    assert cloud.own_consents() == {('bob', 'alice')}
    net.run_until(lambda: bob.contacts()['i_asked'] == ['alice'])


def test_a_consent_the_cloud_refuses_is_logged_once_and_the_others_still_sync(tmp_path, nets):
    net = nets(tmp_path, bases=['甲基地'], edges=[], uplinks=['甲基地'], serve_bases=True,
               homes={'alice': '甲基地', 'carol': '甲基地', 'dave': 'cloud'},
               households={'alice': '艾家', 'carol': '卡家', 'dave': '戴家'})
    net.accounts.registry.disable('alice')
    net.run_until(lambda: net.at_base['甲基地'].registry.party('dave'))
    net.at_base['甲基地'].client('alice').add_contact('dave')
    net.at_base['甲基地'].client('carol').add_contact('dave')
    net.run_until(lambda: ('carol', 'dave') in net.accounts.registry.own_consents())
    net.run(5)
    failures = [entry['detail'] for entry in net.bases['甲基地'].log if entry['event'] == 'directory sync failed']
    assert len(failures) == 1 and 'alice' in failures[0] and '403' in failures[0]
    assert ('alice', 'dave') not in net.accounts.registry.own_consents()


def test_a_base_offline_decides_with_the_directory_it_last_synced(tmp_path, nets):
    net = nets(tmp_path, bases=['甲基地', '丙基地'], edges=[('甲基地', '丙基地')], uplinks=['甲基地', '丙基地'],
               serve_bases=True, homes={'alice': '甲基地', 'bob': '丙基地', 'carol': '丙基地'},
               households={'alice': '艾家', 'bob': '鮑家', 'carol': '卡家'})
    alice, bob = net.at_base['甲基地'].client('alice'), net.at_base['丙基地'].client('bob')
    at_alice = net.at_base['甲基地'].registry
    net.run_until(lambda: at_alice.party('bob') and at_alice.keys.get('carol'))
    alice.add_contact('bob')
    bob.add_contact('alice')
    net.run_until(lambda: at_alice.permission('alice', 'bob').allowed
                  and net.at_base['丙基地'].registry.permission('bob', 'alice').allowed)

    net.cut()
    net.run_until(lambda: not net.bases['甲基地'].online and not net.bases['丙基地'].online)
    received = []
    over_lora = alice.send('bob', '斷網時雙方都同意')
    net.run_until(lambda: received.extend(bob.receive()) or received)
    assert received == [over_lora] and net.lora_frames(over_lora)
    reply = bob.send('alice', '收到')
    net.run_until(lambda: received.extend(alice.receive()) or len(received) == 2)
    assert received[1] == reply

    with pytest.raises(NotPermitted) as refused:
        alice.send('carol', '沒有同意')
    assert refused.value.reason == 'no_consent'
    with pytest.raises(NotPermitted) as unknown:
        alice.resend(Envelope.new('alice', 'erin', '名冊上沒有'))
    assert unknown.value.reason == 'unknown' and '同步' in str(unknown.value)
    assert {'carol', 'erin'}.isdisjoint(net.bases['甲基地'].relay.due_recipients())


def test_an_hca_flagged_only_at_its_base_is_reported_so_the_cloud_gets_it_too(tmp_path, nets):
    net = nets(tmp_path, bases=['甲基地'], edges=[], uplinks=['甲基地'], serve_bases=True,
               homes={'alice': '甲基地', 'dave': 'cloud'})
    net.at_base['甲基地'].registry.set('alice', hca=True)
    net.run(5)
    failures = [entry['detail'] for entry in net.bases['甲基地'].log if entry['event'] == 'directory sync failed']
    assert len(failures) == 1 and 'alice is an HCA here but not at the cloud' in failures[0]


def test_edge_case_6_a_neighbours_message_crosses_my_base_sealed(tmp_path, nets):
    """ADR 0039 edge case 6, the part that exists: my base carries a neighbour's message over LoRa and
    never holds it in the clear. Putting my own HCA's signals first and forgetting the neighbour's
    metadata once delivered are #103 and #101."""
    net = nets(tmp_path, bases=['甲基地', '乙基地', '丙基地'], edges=[('甲基地', '乙基地'), ('乙基地', '丙基地')],
               uplinks=['甲基地', '乙基地', '丙基地'], serve_bases=True,
               homes={'alice': '甲基地', 'bob': '乙基地', 'carol': '丙基地'},
               households={'alice': '王家', 'bob': '鮑家', 'carol': '王家'})
    alice, carol = net.at_base['甲基地'].client('alice'), net.at_base['丙基地'].client('carol')
    net.run_until(lambda: net.at_base['甲基地'].registry.keys.get('carol') and net.at_base['甲基地'].registry.party('carol'))
    net.cut()
    net.run_until(lambda: not any(base.online for base in net.bases.values()))
    sent = alice.send('carol', '斷網時經過鄰居家的基地')
    arrived = []
    net.run_until(lambda: arrived.extend(carol.receive()) or arrived)
    assert arrived == [sent]
    assert ('乙基地', 'relaying', 'lora') in net.events(sent)
    held = net.bases['乙基地'].relay.status(sent.message_id)
    assert held['sender'] == 'alice' and held['recipient'] == 'carol'
    stored = b''.join(path.read_bytes() for path in tmp_path.glob('*.sqlite3*'))
    assert sent.message_id in stored and sent.body not in stored


def test_a_base_keeps_no_trace_of_another_households_message_once_it_is_delivered(tmp_path, nets):
    net = nets(tmp_path, bases=['甲基地', '乙基地', '丙基地'], edges=[('甲基地', '乙基地'), ('乙基地', '丙基地')],
               homes={'alice': '甲基地', 'bob': '乙基地', 'carol': '丙基地'})
    passing = net.send('甲基地', 'alice', 'carol', '經過乙家')
    own = net.send('乙基地', 'bob', 'carol', '乙家自己的')
    arrived = []
    net.run_until(lambda: arrived.extend(net.take('丙基地', 'carol')) or len(arrived) == 2)
    net.run_until(lambda: net.state('甲基地', passing) == 'acked' and net.state('乙基地', own) == 'acked')
    middle = net.bases['乙基地']
    assert ('乙基地', 'relaying', 'lora') in net.events(passing)
    assert not middle.relay.exists(passing.message_id)
    assert all(item['id'] != passing.id for item in middle.relay.transmissions())
    assert all(entry['id'] != passing.id for entry in middle.log)
    assert all(entry['id'] != passing.id for entry in middle.lora.log)
    assert 'alice' not in {item['name'] for item in middle.relay.clients(window=10**9)}
    with middle.relay.transaction() as db:
        assert db.execute('SELECT COUNT(*) FROM base_hops').fetchone()[0] == 0
    assert middle.relay.status(own.message_id)['state'] == 'acked'
    assert net.bases['甲基地'].relay.status(passing.message_id)['state'] == 'acked'


def test_a_base_forgets_another_households_message_that_expired_and_old_ones_when_it_restarts(tmp_path):
    relay = Relay(tmp_path / '乙基地.sqlite3', policy=DeliveryPolicy(ack_timeout=30, ttl=100))
    transfers = Transfers(relay, tmp_path / 'spool')
    config = BaseConfig('乙基地', {'alice': '甲基地', 'bob': '乙基地', 'carol': '丙基地'}, max_hops=3)
    try:
        base = Base(config, relay, transfers, lora=RecordingLoRa())
        passing = Envelope.new('alice', 'carol', '沒人收')
        base._from_lora(passing, 3)
        own = Envelope.new('bob', 'carol', '乙家自己的')
        relay.submit(own, 'http')
        relay.settle_listeners.remove(base._settled)
        with relay.transaction() as db:
            db.execute('UPDATE messages SET queued_at = queued_at - 200')
        relay.sweep()
        assert relay.exists(passing.message_id)

        restarted = Base(config, relay, transfers, lora=RecordingLoRa())
        restarted.step(1)
        assert not relay.exists(passing.message_id) and relay.status(own.message_id)['state'] == 'expired'

        later = Envelope.new('carol', 'alice', '也沒人收')
        restarted._from_lora(later, 3)
        with relay.transaction() as db:
            db.execute('UPDATE messages SET queued_at = queued_at - 200 WHERE message_id = ?', (later.message_id,))
        relay.sweep()
        restarted.step(2)
        assert not relay.exists(later.message_id)
    finally:
        relay.close()


def test_a_base_holds_what_the_cloud_rate_limits_and_gives_up_on_what_it_never_will_take(tmp_path, nets):
    net = nets(tmp_path, bases=['甲基地'], edges=[], uplinks=['甲基地'], homes={'alice': '甲基地', 'dave': 'cloud'})
    net.accounts.registry.set_quota('alice', per_minute=2)
    queued = [net.send('甲基地', 'alice', 'dave', f'第 {n} 則') for n in range(5)]
    net.run(5)
    states = [net.state('甲基地', envelope) for envelope in queued]
    assert states.count('acked') == 2
    held = [entry for entry in net.history if entry['event'] == 'held' and 'rate_limited' in entry['detail']]
    assert held and all(entry['base'] == '甲基地' for entry in held)

    assert net.bases['甲基地']._slowed['alice'] > net.bases['甲基地'].now
    net.accounts.registry.set_quota('alice', max_message_bytes=10, per_minute=600)
    net.bases['甲基地']._slowed.clear()
    too_big = net.send('甲基地', 'alice', 'dave', '這一則比十個位元組還長')
    net.run_until(lambda: net.state('甲基地', too_big) == 'failed', limit=200)
    assert any(event == 'failed' and 'too_large' in detail for _, event, detail in net.events(too_big))
def test_a_base_with_relaying_for_others_switched_off_carries_nothing_for_them(tmp_path, nets):
    net = nets(tmp_path, bases=['甲基地', '乙基地', '丙基地'], edges=[('甲基地', '乙基地'), ('乙基地', '丙基地')],
               homes={'alice': '甲基地', 'bob': '乙基地', 'carol': '丙基地'},
               options={'乙基地': {'relay_for_others': False}})
    passing = net.send('甲基地', 'alice', 'carol', '想經過乙家')
    own = net.send('乙基地', 'bob', 'carol', '乙家自己的照常走')
    arrived = []
    net.run_until(lambda: arrived.extend(net.take('丙基地', 'carol')) or arrived)
    net.run(120)
    arrived.extend(net.take('丙基地', 'carol'))
    assert arrived == [own]
    middle = net.bases['乙基地']
    assert not middle.relay.exists(passing.message_id)
    assert any(entry['event'] == 'not relaying' and entry['id'] is None for entry in middle.log)
    assert all(entry['id'] != passing.id for entry in list(middle.log) + list(middle.lora.log))


def test_a_base_carrying_its_limit_for_others_takes_no_more_until_one_is_done(tmp_path, nets):
    net = nets(tmp_path, bases=['甲基地', '乙基地', '丙基地'], edges=[('甲基地', '乙基地'), ('乙基地', '丙基地')],
               homes={'alice': '甲基地', 'carol': '丙基地'}, options={'乙基地': {'others_max_messages': 1}})
    first, second = (net.send('甲基地', 'alice', 'carol', text) for text in ('第一則', '第二則'))
    arrived = []
    net.run_until(lambda: arrived.extend(net.take('丙基地', 'carol')) or len(arrived) == 2, limit=900)
    assert {envelope.message_id for envelope in arrived} == {first.message_id, second.message_id}
    assert any(entry['event'] == 'not relaying' and 'already carrying 1' in entry['detail']
               for entry in net.history if entry['base'] == '乙基地')


def test_a_bases_own_short_signal_goes_on_the_air_before_what_it_carries_for_others(tmp_path):
    relay = Relay(tmp_path / '乙基地.sqlite3')
    lora = LoRaLink('乙基地')
    try:
        base = Base(BaseConfig('乙基地', {'alice': '甲基地', 'bob': '乙基地', 'carol': '丙基地'}), relay,
                    Transfers(relay, tmp_path / 'spool'), lora=lora)
        for n in range(5):
            base._from_lora(Envelope.new('alice', 'carol', f'別戶的第 {n} 則'), 3)
        own_text = Envelope.new('bob', 'carol', '乙家的文字')
        help_signal = Envelope.new('bob', 'carol', b'\x01help', Kind.SIGNAL)
        for envelope in (own_text, help_signal):
            relay.submit(envelope, 'http')
        base.step(1)
        order = []
        for now in range(1, 200):
            for frame in lora.poll(now):
                if frame[0] & 0x0F == 1 and frame[1:7] not in order:
                    order.append(frame[1:7])
        assert order[:2] == [help_signal.message_id[:6], own_text.message_id[:6]]
        assert len(order) == 7
    finally:
        relay.close()


def test_a_refusal_from_the_recipients_base_stops_the_sender_resending_over_lora(tmp_path, nets):
    net = nets(tmp_path, bases=['甲基地', '乙基地', '丙基地'], edges=[('甲基地', '乙基地'), ('乙基地', '丙基地')],
               uplinks=['甲基地', '乙基地', '丙基地'], homes={'alice': '甲基地', 'carol': '丙基地'}, serve_bases=True,
               households={'alice': '艾家', 'carol': '卡家'})
    net.run_until(lambda: net.at_base['丙基地'].registry.party('alice'))
    net.cut()
    net.run_until(lambda: not any(base.online for base in net.bases.values()))
    refused = net.send('甲基地', 'alice', 'carol', '沒有通訊許可')
    net.run_until(lambda: net.state('甲基地', refused) == 'failed', limit=900)
    assert any(entry['base'] == '丙基地' and entry['event'] == 'refused' and 'no_consent' in entry['detail']
               for entry in net.history)
    assert any(entry['base'] == '甲基地' and entry['event'] == 'refused by recipient' for entry in net.history)
    assert len(net.lora_frames(refused)) <= 6


def test_a_base_that_has_not_synced_the_sender_yet_sends_no_refusal_and_the_message_keeps_trying(tmp_path, nets):
    net = nets(tmp_path, bases=['甲基地', '丙基地'], edges=[('甲基地', '丙基地')],
               homes={'alice': '甲基地', 'carol': '丙基地'}, serve_bases=True)
    waiting = net.send('甲基地', 'alice', 'carol', '丙基地還不認得 alice')
    net.run(200)
    assert any(entry['base'] == '丙基地' and 'unknown' in entry['detail'] for entry in net.history
               if entry['event'] == 'refused')
    assert not any(entry['event'] == 'refusal sent' for entry in net.history)
    assert net.state('甲基地', waiting) == 'delivered'


def _receipt(key, original, *, content=None, sender='carol', recipient='alice', refused=False, research=False):
    """A receipt for `original`, a text message unless `content` gives another digest."""
    content = content or receipts.digest(Kind.TEXT, original.sha256)
    return receipts.envelope(key, research=research, original=original.message_id, content=content, sender=sender,
                             recipient=recipient, refused=refused)


def test_forged_receipts_and_refusals_are_dropped_and_change_nothing(tmp_path):
    """#109: only the recipient's home base can mark a message delivered or refused."""
    relay = Relay(tmp_path / '甲基地.sqlite3')
    carols_base, mallory = receipts.new_key(), receipts.new_key()
    try:
        base = Base(BaseConfig('甲基地', {'alice': '甲基地', 'carol': '丙基地'},
                               base_keys={'丙基地': receipts.public_bytes(carols_base)}),
                    relay, Transfers(relay, tmp_path / 'spool'), lora=RecordingLoRa())
        sent = Envelope.new('alice', 'carol', '給 carol')
        relay.submit(sent, 'http')
        relay.claim('carol', 'forward')
        original = sent.message_id
        genuine = _receipt(carols_base, sent).body
        forged = [
            _receipt(mallory, sent), _receipt(mallory, sent, refused=True),
            _receipt(carols_base, sent, refused=True, research=True),
            Envelope.new('carol', 'alice', genuine[:16] + b'R' + genuine[17:], Kind.RECEIPT),
            Envelope.new('carol', 'alice', genuine[:17] + bytes(8) + genuine[25:], Kind.RECEIPT),
            Envelope.new('carol', 'bob', genuine, Kind.RECEIPT),
            Envelope.new('carol', 'alice', original, Kind.RECEIPT),
            Envelope.new('carol', 'alice', original + b'R', Kind.RECEIPT),
        ]
        for envelope in forged:
            base._from_lora(envelope, 3)
        assert relay.status(original)['state'] == 'delivered'
        assert not any(relay.exists(envelope.message_id) for envelope in forged)
        assert [entry['event'] for entry in base.log] == ['discarded'] * len(forged)
        assert all(entry['id'] is None for entry in base.log)
        # Signed by carol's base, but for another message under the same id: a file someone sent as alice
        # to carol, or a message to mallory, whose home this base does not know. Neither is this one.
        base._from_lora(_receipt(carols_base, sent, refused=True,
                                 content=receipts.digest(Kind.FILE, sent.sha256)), 3)
        base._from_lora(_receipt(carols_base, sent, sender='mallory', refused=True), 3)
        assert relay.status(original)['state'] == 'delivered'
        base._from_lora(_receipt(carols_base, sent, refused=True), 3)
        assert relay.status(original)['state'] == 'failed'
    finally:
        relay.close()


def test_a_copy_overheard_and_resent_as_a_file_cannot_get_the_real_hca_signal_refused(tmp_path, nets):
    """#109 review: a base gone bad (it signs with a base's key, so LoRa takes it, #110) hears an HCA
    signal's id and sends a file under it ahead of the real one. carol's base rightly refuses that copy,
    but the refusal names the copy, so the signal is not failed, and carol's base still takes the real
    signal when it comes."""
    net = nets(tmp_path, bases=['甲基地', '丙基地'], edges=[], homes={'hca': '甲基地', 'carol': '丙基地'},
               serve_bases=True)
    net.at_base['甲基地'].registry.set('hca', hca=True)
    net.bases['丙基地'].registry.replace_cloud_copy([Party('hca', HOUSEHOLD, hca=True)], set())
    signal = Envelope.new('hca', 'carol', b'\x01', Kind.SIGNAL)
    attacker = LoRaLink('mallory', signing_key=net.signing_keys['甲基地'])
    net.channel.links.append(attacker)
    net.channel.neighbors.update({'mallory': {'丙基地'}, '甲基地': {'丙基地'}, '丙基地': {'甲基地'}})
    attacker.send(Envelope(signal.message_id, 'hca', 'carol', signal.created_at, Kind.FILE, b'x'), 0, hops=3)
    net.run_until(lambda: any(entry['event'] == 'refusal sent' for entry in net.history), limit=60)
    net.bases['甲基地'].relay.submit(signal, 'http')
    net.run_until(lambda: net.bases['丙基地'].relay.exists(signal.message_id), limit=300)
    net.take('丙基地', 'carol')
    net.run_until(lambda: net.state('甲基地', signal) == 'acked', limit=300)
    assert not any(entry['event'] == 'refused by recipient' for entry in net.history)


@pytest.mark.parametrize('copy', ['a file in the hca\'s name', 'in the name of a client of 乙基地', 'with one hop left',
                                  'from someone carol\'s base does not know'])
def test_a_copy_slipped_to_a_base_on_the_way_does_not_block_the_real_signal(tmp_path, nets, copy):
    """#109 reviews and #110: someone without a base's key hears the signal's id and gets a copy of their
    own to 乙基地 first. 乙基地 does not take it, so the real signal gets through, whatever the copy says."""
    net = nets(tmp_path, bases=['甲基地', '乙基地', '丙基地'], edges=[('甲基地', '乙基地'), ('乙基地', '丙基地')],
               homes={'hca': '甲基地', 'eve': '乙基地', 'carol': '丙基地'}, serve_bases=True,
               policy=DeliveryPolicy(ack_timeout=10, max_attempts=3))
    net.at_base['甲基地'].registry.set('hca', hca=True)
    net.bases['丙基地'].registry.replace_cloud_copy([Party('hca', HOUSEHOLD, hca=True)], set())
    signal = Envelope.new('hca', 'carol', b'\x01', Kind.SIGNAL)
    sender, kind, hops = {'a file in the hca\'s name': ('hca', Kind.FILE, 3),
                          'in the name of a client of 乙基地': ('eve', Kind.SIGNAL, 3),
                          'with one hop left': ('hca', Kind.SIGNAL, 1),
                          'from someone carol\'s base does not know': ('zed', Kind.SIGNAL, 3)}[copy]
    attacker = LoRaLink('mallory')
    net.channel.links.append(attacker)
    net.channel.neighbors['mallory'] = {'乙基地'}
    net.bases['甲基地'].relay.submit(signal, 'http')
    attacker.send(Envelope(signal.message_id, sender, 'carol', signal.created_at, kind, b'x'), 0, hops=hops)
    net.run(1)
    assert net.channel.on_air[0][1] == 'mallory'
    net.run_until(lambda: net.bases['丙基地'].relay.exists(signal.message_id), limit=200)
    assert [envelope.message_id for envelope in net.take('丙基地', 'carol')] == [signal.message_id]
    net.run_until(lambda: net.state('甲基地', signal) == 'acked', limit=200)


def test_a_base_whose_homes_leave_out_the_recipient_still_believes_and_carries_its_receipts(tmp_path):
    """#109 review: a base passing messages on need not list every household under [homes]."""
    relay = Relay(tmp_path / '乙基地.sqlite3')
    carols_base, mallory = receipts.new_key(), receipts.new_key()
    try:
        base = Base(BaseConfig('乙基地', {'bob': '乙基地'}, base_keys={'丙基地': receipts.public_bytes(carols_base)}),
                    relay, Transfers(relay, tmp_path / 'spool'), lora=RecordingLoRa())
        carried = Envelope.new('alice', 'carol', '經過乙基地')
        base._from_lora(carried, 3)
        relay.claim('carol', 'forward')
        base._from_lora(_receipt(mallory, carried), 3)
        assert relay.status(carried.message_id)['state'] == 'delivered'
        receipt = _receipt(carols_base, carried)
        base._from_lora(receipt, 3)
        assert relay.status(carried.message_id)['state'] == 'acked'
        assert relay.exists(receipt.message_id)
    finally:
        relay.close()


def test_a_signed_receipt_between_the_longest_names_fits_one_lora_packet():
    longest = 'x' * 32
    receipt = _receipt(receipts.new_key(), Envelope.new(longest, longest, ''), sender=longest, recipient=longest,
                       refused=True)
    assert 1 + len(receipt.to_compact(limit=None)) <= SEGMENT_BYTES


def test_a_forged_receipt_does_not_take_the_id_of_the_real_one(tmp_path):
    """#109 final review: a forged receipt sent first under the real receipt's id must not stop it."""
    relay = Relay(tmp_path / '甲基地.sqlite3')
    carols_base, mallory = receipts.new_key(), receipts.new_key()
    try:
        base = Base(BaseConfig('甲基地', {'alice': '甲基地', 'carol': '丙基地'},
                               base_keys={'丙基地': receipts.public_bytes(carols_base)}),
                    relay, Transfers(relay, tmp_path / 'spool'), lora=LoRaLink('甲基地'))
        sent = Envelope.new('alice', 'carol', '給 carol')
        relay.submit(sent, 'http')
        relay.claim('carol', 'forward')
        real = _receipt(carols_base, sent)
        forged = _receipt(mallory, sent)
        forged = Envelope(real.message_id, forged.sender, forged.recipient, forged.created_at, Kind.RECEIPT,
                          forged.body)
        air = LoRaLink('空中')
        channel = Channel([air, base.lora], LossyAir(random.Random(0)))
        for envelope in (forged, real):
            air.send(envelope, channel.now, hops=3)
            channel.run_until_idle()
        assert relay.status(sent.message_id)['state'] == 'acked'
    finally:
        relay.close()


def test_a_genuine_receipt_has_one_id_only():
    """#110 second review: its time is signed, so a new time with the id worked out again does not verify."""
    key = receipts.new_key()
    genuine = _receipt(key, Envelope.new('alice', 'carol', '給 carol'))
    public = [receipts.public_bytes(key)]
    assert receipts.read(genuine, public, research=False) is not None
    for created_at in (genuine.created_at + 1, 0, 2**32 - 1):
        moved = Envelope(receipts.receipt_id(created_at, genuine.body), genuine.sender, genuine.recipient, created_at,
                         Kind.RECEIPT, genuine.body)
        assert receipts.read(moved, public, research=False) is None


@pytest.mark.parametrize('at', ['乙基地', '丙基地'])
def test_a_genuine_receipt_sent_again_under_a_messages_id_does_not_take_it(tmp_path, nets, at):
    """#110 review: someone without any key overhears a genuine receipt, here for another household, and
    sends it again under the id of a signal they also overheard. Its id no longer follows from its body,
    so no base takes it, and the signal gets through."""
    net = nets(tmp_path, bases=['甲基地', '乙基地', '丙基地'], edges=[('甲基地', '乙基地'), ('乙基地', '丙基地')],
               homes={'hca': '甲基地', 'carol': '丙基地', 'dave': '甲基地', 'erin': '丙基地'}, serve_bases=True,
               policy=DeliveryPolicy(ack_timeout=10, max_attempts=3))
    net.at_base['甲基地'].registry.set('hca', hca=True)
    net.bases['丙基地'].registry.replace_cloud_copy([Party('hca', HOUSEHOLD, hca=True)], set())
    overheard = _receipt(net.signing_keys['丙基地'], Envelope.new('dave', 'erin', '別戶的'), sender='erin',
                         recipient='dave')
    signal = Envelope.new('hca', 'carol', b'\x01', Kind.SIGNAL)
    net.bases['甲基地'].relay.submit(signal, 'http')
    attacker = LoRaLink('mallory')
    net.channel.links.append(attacker)
    net.channel.neighbors['mallory'] = {at}
    attacker.send(Envelope(signal.message_id, overheard.sender, overheard.recipient, overheard.created_at,
                           Kind.RECEIPT, overheard.body), 0, hops=3)
    net.run(1)
    assert net.channel.on_air[0][1] == 'mallory'
    net.run_until(lambda: net.bases['丙基地'].relay.exists(signal.message_id), limit=200)
    assert [envelope.message_id for envelope in net.take('丙基地', 'carol')] == [signal.message_id]
    net.run_until(lambda: net.state('甲基地', signal) == 'acked', limit=200)


def test_receipts_forged_over_the_air_are_neither_believed_nor_carried(tmp_path, nets):
    net = nets(tmp_path, bases=['甲基地', '乙基地', '丙基地'], edges=[('甲基地', '乙基地')],
               homes={'alice': '甲基地', 'carol': '丙基地'})
    attacker = LoRaLink('mallory')
    net.channel.links.append(attacker)
    net.channel.neighbors['mallory'] = {'甲基地', '乙基地'}
    for name in ('甲基地', '乙基地'):
        net.channel.neighbors[name].add('mallory')
    sent = net.send('甲基地', 'alice', 'carol', '丙基地收不到，但有人假冒它')
    net.run_until(lambda: net.bases['乙基地'].relay.exists(sent.message_id))
    mallory = receipts.new_key()
    forged = [_receipt(mallory, sent), _receipt(mallory, sent, refused=True)]
    for envelope in forged:
        attacker.send(envelope, net.channel.now, hops=3)
    net.run(30)
    for name in ('甲基地', '乙基地'):
        assert net.state(name, sent) == 'delivered'
        assert not any(net.bases[name].relay.exists(envelope.message_id) for envelope in forged)
    discarded = [entry['base'] for entry in net.history if entry['event'] == 'discarded']
    assert sorted(discarded) == ['乙基地', '乙基地', '甲基地', '甲基地']


def test_research_and_normal_bases_in_range_never_cross_even_for_the_same_names(tmp_path):
    """#104 and #109: alice and bob exist in both instances; each instance's message reaches its own bob."""
    instances = {False: {'alice': '甲基地', 'bob': '乙基地'}, True: {'alice': '研甲', 'bob': '研乙'}}
    bases, registries = {}, []
    try:
        for research, homes in instances.items():
            keys = {name: receipts.new_key() for name in homes.values()}
            public = {name: receipts.public_bytes(key) for name, key in keys.items()}
            for client, name in homes.items():
                registry = Registry(tmp_path / f'{name}.sqlite3', at_base=True)
                registries.append(registry)
                registry.add(client, 'client', customer='王家', research=research)
                other = next(peer for peer in homes if peer != client)
                registry.replace_cloud_copy([Party(other, '王家', research=research)], set())
                relay = Relay(tmp_path / f'{name}.sqlite3')
                bases[name] = Base(BaseConfig(name, homes, base_keys=public), relay,
                                   Transfers(relay, tmp_path / f'{name}.spool'), lora=LoRaLink(name),
                                   registry=registry, signing_key=keys[name])
        channel = Channel([base.lora for base in bases.values()], LossyAir(random.Random(0)))
        normal = Envelope.new('alice', 'bob', '一般實例')
        research = Envelope.new('alice', 'bob', '研究實例')
        bases['甲基地'].relay.submit(normal, 'http')
        bases['研甲'].relay.submit(research, 'http')
        for _ in range(200):
            channel.step()
            for base in bases.values():
                base.step(channel.now)
                for envelope in base.relay.claim('bob', 'http', limit=10):
                    base.relay.ack('bob', envelope.message_id, 'http')
        assert bases['甲基地'].relay.status(normal.message_id)['state'] == 'acked'
        assert bases['研甲'].relay.status(research.message_id)['state'] == 'acked'
        assert bases['乙基地'].relay.exists(normal.message_id) and not bases['乙基地'].relay.exists(research.message_id)
        assert bases['研乙'].relay.exists(research.message_id) and not bases['研乙'].relay.exists(normal.message_id)
        assert {frame[0] >> 4 for _, sender, frame in channel.on_air if sender.startswith('研')} == {1}
        assert {frame[0] >> 4 for _, sender, frame in channel.on_air if not sender.startswith('研')} == {0}
    finally:
        for base in bases.values():
            base.relay.close()
        for registry in registries:
            registry.close()


def test_with_relaying_off_a_base_does_not_carry_other_households_receipts_either(tmp_path):
    relay = Relay(tmp_path / '乙基地.sqlite3')
    try:
        carols_base = receipts.new_key()
        base = Base(BaseConfig('乙基地', {'alice': '甲基地', 'bob': '乙基地', 'carol': '丙基地'}, relay_for_others=False,
                               base_keys={'丙基地': receipts.public_bytes(carols_base)}),
                    relay, Transfers(relay, tmp_path / 'spool'), lora=RecordingLoRa())
        receipt = _receipt(carols_base, Envelope.new('alice', 'carol', '別戶的'))
        base._from_lora(receipt, 3)
        assert not relay.exists(receipt.message_id)
        assert not any(entry['event'] == 'discarded' for entry in base.log)
    finally:
        relay.close()


def test_a_base_carrying_others_up_to_its_byte_limit_takes_no_more(tmp_path):
    relay = Relay(tmp_path / '乙基地.sqlite3')
    try:
        base = Base(BaseConfig('乙基地', {'alice': '甲基地', 'carol': '丙基地'}, others_max_bytes=300), relay,
                    Transfers(relay, tmp_path / 'spool'), lora=RecordingLoRa())
        first, second = Envelope.new('alice', 'carol', b'x' * 200), Envelope.new('alice', 'carol', b'y' * 200)
        base._from_lora(first, 3)
        base._from_lora(second, 3)
        assert relay.exists(first.message_id) and not relay.exists(second.message_id)
        assert any('over 300 bytes' in entry['detail'] for entry in base.log if entry['event'] == 'not relaying')
    finally:
        relay.close()


def test_an_hca_message_left_in_a_round_when_the_internet_drops_still_waits_for_it(tmp_path):
    relay = Relay(tmp_path / '甲基地.sqlite3')
    registry = Registry(tmp_path / '甲基地.sqlite3', at_base=True)
    try:
        registry.add('hca', 'client', '甲基地', hca=True)
        lora = RecordingLoRa()
        base = Base(BaseConfig('甲基地', {'hca': '甲基地', 'carol': '丙基地'}), relay, Transfers(relay, tmp_path / 's'),
                    lora=lora, registry=registry)
        text = Envelope.new('hca', 'carol', '一段摘要')
        base._send_on(text)
        assert lora.sent == [] and any(entry['event'] == 'held' for entry in base.log)
    finally:
        relay.close()
        registry.close()


def test_over_lora_a_bases_own_hca_sends_only_short_signals(tmp_path, nets):
    net = nets(tmp_path, bases=['甲基地', '丙基地'], edges=[('甲基地', '丙基地')], uplinks=['甲基地', '丙基地'],
               homes={'hca': '甲基地', 'carol': '丙基地'}, serve_bases=True)
    net.at_base['甲基地'].registry.set('hca', hca=True)
    net.run_until(lambda: net.at_base['丙基地'].registry.party('hca'))
    net.cut()
    net.run_until(lambda: not any(base.online for base in net.bases.values()))
    text = net.send('甲基地', 'hca', 'carol', '一段摘要')
    signal = Envelope.new('hca', 'carol', b'\x02', Kind.SIGNAL)
    net.bases['甲基地'].relay.submit(signal, 'http')
    arrived = []
    net.run_until(lambda: arrived.extend(net.take('丙基地', 'carol')) or arrived)
    net.run(100)
    arrived.extend(net.take('丙基地', 'carol'))
    assert [envelope.message_id for envelope in arrived] == [signal.message_id]
    assert net.lora_frames(text) == [] and net.state('甲基地', text) == 'queued'


def test_neighbours_who_agree_during_an_outage_are_not_refused_for_good(tmp_path, nets):
    net = nets(tmp_path, bases=['甲基地', '丙基地'], edges=[('甲基地', '丙基地')], uplinks=['甲基地', '丙基地'],
               homes={'alice': '甲基地', 'carol': '丙基地'}, serve_bases=True,
               households={'alice': '艾家', 'carol': '卡家'})
    at_alice, at_carol = net.at_base['甲基地'].registry, net.at_base['丙基地'].registry
    net.run_until(lambda: at_carol.party('alice') and at_alice.party('carol'))
    at_carol.consent('carol', 'alice')
    net.run_until(lambda: ('carol', 'alice') in at_alice.consents())
    net.cut()
    net.run_until(lambda: not any(base.online for base in net.bases.values()))
    at_alice.consent('alice', 'carol')
    late = net.send('甲基地', 'alice', 'carol', '斷網後才互相同意')
    net.run(150)
    assert not any(entry['event'] == 'refusal sent' for entry in net.history)
    assert net.state('甲基地', late) != 'failed'
    net.restore()
    arrived = []
    net.run_until(lambda: arrived.extend(net.take('丙基地', 'carol')) or arrived, limit=900)
    assert [envelope.message_id for envelope in arrived] == [late.message_id]


def test_a_signing_key_others_can_read_is_refused_and_a_kept_one_is_reused(tmp_path):
    path = tmp_path / 'base.sqlite3.base-key'
    first = receipts.public_bytes(receipts.signing_key(path))
    assert receipts.public_bytes(receipts.signing_key(path)) == first
    path.chmod(0o644)
    with pytest.raises(ValueError, match='chmod 600'):
        receipts.signing_key(path)
