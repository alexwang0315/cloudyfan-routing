"""The base deployment (ADR 0040): the same relay, plus a gateway that moves messages between bases.

Every client has a home: a base, or the cloud. A base is the local entry point for the clients homed
there. Messages for clients homed elsewhere go out over the internet while the cloud is reachable, and
over LoRa while it is not. The cloud is a plain relay: bases push into it and pull their clients'
messages out of it.

Receipts are end to end. When a client acknowledges a message from another home, its base sends a
RECEIPT message back to the sender's home, and every base holding the original along the way marks it
acknowledged. A forwarded message without a receipt is handed out again after the relay's ack timeout
and forwarded again, so a copy lost anywhere on the way is retried.

How many more bases a message relayed over LoRa may pass through is kept in the base's database next
to its relay, so a base that restarts sends a retry with the same hop count, not a fresh one.

Messages are sealed end to end (#97), and a base relays them as they are. Clients look up each
other's public keys at their own home, so while the cloud is reachable a base keeps its key directory
in step with the cloud's: it pushes the keys of its own clients and takes everyone else's. Offline, it
serves the keys it already has.

Who may message whom (#98) is decided where a message is submitted, so a base decides for its own
clients. While the cloud is reachable it copies the cloud's clients and consents, and makes the cloud's
record of its own clients' consents match its own. Offline, it decides with the last copy it took.

A base keeps nothing about other households' messages once they settle (#101, ADR 0039 decision 2,
rule 10): a message neither sent nor received by one of its own clients is forgotten as soon as it is
acknowledged, expires or fails, metadata, history, hop count and log entries included, at the start of
the base's next step (on its own thread, since a message may settle on an HTTP request's thread). Those
settled before the base last stopped are forgotten when it starts. Should a copy arrive again later by
another path, the base carries it again; the recipient's home keeps only one. The base's own event log
and its LoRa link's are kept in memory, the latest LOG_LIMIT entries each.
"""
import threading
from collections import deque
from dataclasses import dataclass, field

from .connectivity import Connectivity, Mode
from .envelope import Envelope, Kind, check_name
from .http_link import (
    Forbidden,
    NotPermitted,
    OverQuota,
    PortalClient,
    PortalError,
    PortalUnreachable,
    Unauthorized,
)
from .lora_link import RefusedOnLink
from .permission import Party
from .relay import Conflict, DeliveryPolicy, NotFound, State
from .transfer import Manifest, TransferError

CLOUD = 'cloud'
FORWARD = 'forward'
DEFAULT_MAX_HOPS = 3
# A base keeps trying for as long as an outage may last; ttl still bounds how long a message lives.
BASE_POLICY = DeliveryPolicy(ack_timeout=120.0, max_attempts=50)
# How long, in steps (about seconds), a sender the cloud rate limited waits before its next message goes.
SLOWED_TICKS = 60
_HOPS_TABLE = 'CREATE TABLE IF NOT EXISTS base_hops (message_id BLOB PRIMARY KEY, hops INTEGER NOT NULL)'


LOG_LIMIT = 1000

@dataclass(frozen=True)
class BaseConfig:
    name: str
    homes: dict = field(default_factory=dict)
    max_hops: int = DEFAULT_MAX_HOPS

    def __post_init__(self):
        if self.name == CLOUD:
            raise ValueError(f'a base cannot be called {CLOUD!r}')
        if not 1 <= self.max_hops <= 255:
            raise ValueError('max_hops must be 1..255')

    def home_of(self, client):
        return self.homes.get(client, CLOUD)


class HttpUplink:
    """The base's way into the cloud relay, acting on behalf of each client homed at the base.

    Every request carries the base's own token: at the cloud the base is registered as a base, and the
    clients homed at it are registered with it as their home.
    """

    def __init__(self, url, token, *, timeout=5.0):
        self.url = url
        self._token = token
        self._timeout = timeout
        self._clients = {}

    def client(self, name):
        if name not in self._clients:
            self._clients[name] = PortalClient(self.url, name, token=self._token, timeout=self._timeout,
                                               retry_delays=())
            self._clients[name].keep_receipts = True
        return self._clients[name]

    def probe(self):
        try:
            self.client('probe')._call('GET', '/health')
            return True
        except PortalUnreachable:
            return False

    def push(self, envelope):
        self.client(envelope.sender).resend(envelope)

    def keys(self):
        return self.client('directory').directory()

    def messaging_directory(self):
        """The cloud's clients, as Parties, and its consents, as (granter, peer) pairs."""
        data = self.client('directory').messaging_directory()
        consents = {(item['granter'], item['peer']) for item in data['consents']}
        for granter, peer in consents:
            check_name('granter', granter)
            check_name('peer', peer)
        return [Party.from_json(item) for item in data['clients']], consents

    def add_contact(self, client, peer):
        self.client(client).add_contact(peer)

    def remove_contact(self, client, peer):
        self.client(client).remove_contact(peer)

    def publish_key(self, name, public_key):
        self.client(name).publish_key(public_key)

    def push_transfer(self, manifest, read_chunk):
        self.client(manifest.sender).upload_chunks(manifest, read_chunk)

    def pull(self, name):
        return self.client(name).receive()

    def ack(self, name, envelope):
        self.client(name).ack(envelope)

    def fetch_chunk(self, name, transfer_id, index):
        return self.client(name).download_chunk(transfer_id, index)


class Base:
    """Runs one base. Call `step(now)` regularly; it probes the cloud, syncs the directory and keys,
    pulls, and forwards.

    `registry` is the base's `Registry`, made with `at_base=True`: its own clients publish keys and give
    consents there, and its HTTP link decides with it who may message whom.
    """

    def __init__(self, config, relay, transfers, *, uplink=None, lora=None, registry=None):
        self.config = config
        self.relay = relay
        self.transfers = transfers
        self.uplink = uplink
        self.lora = lora
        self.registry = registry
        self.connectivity = Connectivity(mode=Mode.ONLINE if uplink else Mode.OFFLINE)
        self.log = deque(maxlen=LOG_LIMIT)
        self.log_listeners = []
        self._log_lock = threading.Lock()
        self._to_forget = deque()
        self.now = 0
        self._refused = set()
        self._slowed = {}
        self._key_problems = set()
        self._directory_problems = set()
        with relay.transaction() as db:
            db.execute(_HOPS_TABLE)
        relay.settle_listeners.append(self._settled)
        if lora is not None:
            lora.on_message = self._from_lora
        self._to_forget.extend(message_id for message_id, sender, recipient in relay.settled()
                               if not self.is_local(sender) and not self.is_local(recipient))

    @property
    def name(self):
        return self.config.name

    @property
    def online(self):
        return self.uplink is not None and self.connectivity.mode is Mode.ONLINE

    def is_local(self, client):
        return self.config.home_of(client) == self.name

    def step(self, now):
        self.now = now
        while self._to_forget:
            self._forget(self._to_forget.popleft())
        if self.uplink is not None:
            before = self.connectivity.mode
            self.connectivity = self.connectivity.observe(self.uplink.probe())
            if self.connectivity.mode is not before:
                self._record(None, 'online' if self.online else 'offline', 'cloud')
        if self.online and self.registry is not None:
            self._sync_directory()
        if self.online and self.registry is not None:
            self._sync_keys()
        if self.online:
            self._pull()
        self._forward()

    def _sync_directory(self):
        try:
            parties, consents = self.uplink.messaging_directory()
        except PortalUnreachable:
            self.connectivity = self.connectivity.observe(False)
            return
        except (PortalError, ValueError, KeyError, TypeError) as error:
            self._directory_problems.add(self._problem(self._directory_problems, 'directory sync failed',
                                                       f'cannot read the cloud directory: {error}'))
            return
        self.registry.replace_cloud_copy(parties, consents)
        mine = {pair for pair in self.registry.own_consents() if self.is_local(pair[0])}
        mirrored = {pair for pair in consents if self.is_local(pair[0])}
        problems = set()
        at_cloud = {party.name: party for party in parties}
        for principal in self.registry.list():
            if not self.is_local(principal.name):
                continue
            cloud = at_cloud.get(principal.name)
            if principal.hca and not (cloud and cloud.hca):
                # This base holds it to the HCA rules; the cloud and other bases do not know to.
                problems.add(self._problem(self._directory_problems, 'directory sync failed',
                                           f'{principal.name} is an HCA here but not at the cloud; '
                                           f'set --hca there too'))
            if cloud is not None and cloud.research != principal.research:
                problems.add(self._problem(self._directory_problems, 'directory sync failed',
                                           f'{principal.name} is {"" if principal.research else "not "}in research '
                                           f'mode here but {"" if cloud.research else "not "}at the cloud; a research '
                                           'base belongs with a research cloud'))
        for granter, peer in sorted(mine - mirrored) + sorted(mirrored - mine):
            change, verb = (self.uplink.add_contact, 'consent') if (granter, peer) in mine else \
                (self.uplink.remove_contact, 'withdrawal')
            try:
                change(granter, peer)
            except PortalUnreachable:
                self.connectivity = self.connectivity.observe(False)
                return
            except PortalError as error:
                problems.add(self._problem(self._directory_problems, 'directory sync failed',
                                           f'cloud refused the {verb} of {granter} for {peer}: {error}'))
        self._directory_problems = problems

    def _sync_keys(self):
        try:
            cloud = self.uplink.keys()
        except PortalUnreachable:
            self.connectivity = self.connectivity.observe(False)
            return
        except (PortalError, ValueError) as error:
            self._key_problem(f'cannot read the cloud key directory: {error}')
            return
        problems = set()
        for published in self.registry.keys.list():
            if self.is_local(published.name) and cloud.get(published.name) != published.public_key:
                try:
                    self.uplink.publish_key(published.name, published.public_key)
                except PortalUnreachable:
                    self.connectivity = self.connectivity.observe(False)
                    return
                except PortalError as error:
                    problems.add(self._key_problem(f'cloud refused the key of {published.name}: {error}'))
        for name, public_key in cloud.items():
            if self.is_local(name):
                continue
            mine = self.registry.keys.get(name)
            if mine is None or mine.public_key != public_key:
                try:
                    self.registry.keys.put(name, public_key)
                except ValueError as error:
                    problems.add(self._key_problem(f'cloud gave an unusable key for {name}: {error}'))
        self._key_problems = problems

    def _key_problem(self, detail):
        self._key_problems.add(self._problem(self._key_problems, 'key sync failed', detail))
        return detail

    def _problem(self, seen, event, detail):
        """Log a sync failure once, not on every step while it lasts."""
        if detail not in seen:
            self._record(None, event, detail)
        return detail

    def _forward(self):
        for recipient in sorted(self.relay.due_recipients()):
            if self.is_local(recipient):
                continue
            for envelope in self.relay.claim(recipient, FORWARD, limit=50, accept=self._can_send_now):
                self._send_on(envelope)

    def _can_send_now(self, envelope):
        if self.online:
            return self._slowed.get(envelope.sender, 0) <= self.now
        return self.lora is not None and self.lora.accepts(envelope)

    def _send_on(self, envelope):
        recipient = envelope.recipient
        if self.online:
            try:
                if envelope.kind is Kind.TRANSFER:
                    manifest = Manifest.from_envelope(envelope)
                    self.uplink.push_transfer(manifest, lambda index: self.transfers.get_chunk(
                        manifest.transfer_id, index))
                else:
                    self.uplink.push(envelope)
            except PortalUnreachable as error:
                self.connectivity = self.connectivity.observe(False)
                self._record(envelope, 'held', f'cloud unreachable: {error}')
                return
            except TransferError as error:
                # A malformed manifest must not stop the rest of this round; the relay fails it after its attempts.
                self._record(envelope, 'held', f'malformed file manifest: {error}')
                return
            except (Unauthorized, Forbidden, NotPermitted) as error:
                self._record(envelope, 'held', f'cloud refused: {error}')
                return
            except OverQuota as error:
                if error.code == 'too_large':
                    # Over the sender's size for one message: sending it again will not help.
                    self.relay.fail(envelope.message_id, CLOUD)
                    self._record(envelope, 'failed', f'cloud over quota ({error.code}): {error}')
                    return
                if error.code == 'rate_limited':
                    # Over the sender's messages a minute at the cloud: its others wait out the minute too.
                    self._slowed[envelope.sender] = self.now + SLOWED_TICKS
                # Rate limited, or over the sender's spool until a file of its is collected: try again later.
                self._record(envelope, 'held', f'cloud over quota ({error.code}): {error}')
                return
            self._record(envelope, 'forwarded', 'cloud')
            if envelope.kind is Kind.RECEIPT or self.config.home_of(recipient) == CLOUD:
                self.relay.ack(recipient, envelope.message_id, CLOUD)
            return
        hops = self._hops_left(envelope.message_id)
        try:
            self.lora.send(envelope, self.now, hops=hops)
        except RefusedOnLink as error:
            self._record(envelope, 'held', str(error))
            return
        self._record(envelope, 'forwarded', f'lora, {hops} hop(s) left')
        if envelope.kind is Kind.RECEIPT:
            self.relay.ack(recipient, envelope.message_id, 'lora')

    def _pull(self):
        local = [client for client, home in self.config.homes.items() if home == self.name]
        for client in local:
            try:
                incoming = self.uplink.pull(client)
            except PortalUnreachable:
                self.connectivity = self.connectivity.observe(False)
                return
            except (Unauthorized, Forbidden) as error:
                # One client the cloud will not let this base collect for must not hold up the others.
                if client not in self._refused:
                    self._refused.add(client)
                    self._record(None, 'refused', f'cloud refused collecting for {client}: {error}')
                continue
            self._refused.discard(client)
            for envelope in incoming:
                if not self._arrived(envelope, CLOUD, self.config.max_hops):
                    continue
                try:
                    self.uplink.ack(client, envelope)
                except PortalUnreachable:
                    self.connectivity = self.connectivity.observe(False)
                    return

    def _from_lora(self, envelope, hops):
        self._arrived(envelope, 'lora', hops)

    def _arrived(self, envelope, via, hops):
        """Take in a message from the cloud or LoRa. False when it is refused and must not be acknowledged."""
        if envelope.kind is Kind.RECEIPT:
            self._receipt(envelope, via, hops)
            return True
        if self.relay.exists(envelope.message_id):
            record = self.relay.status(envelope.message_id)
            if record['state'] == State.ACKED.value and self.is_local(envelope.recipient):
                self._send_receipt(record)
            return True
        if self.registry is not None and self.is_local(envelope.recipient):
            # Decided again here, with this base's own record, before one of its clients gets it: a cloud
            # set up differently (one of this base's clients research there but not here) must not decide.
            verdict = self.registry.permission(envelope.sender, envelope.recipient, envelope.kind)
            if not verdict.allowed:
                self._record(envelope, 'refused', f'{verdict.reason}: {verdict.explanation}')
                return False
        if not self.is_local(envelope.recipient) and via == 'lora' and hops <= 1:
            self._record(envelope, 'expired', f'hop limit reached at {self.name}; not forwarded')
            return True
        if envelope.kind is Kind.TRANSFER and via == CLOUD:
            try:
                self._copy_transfer(envelope)
            except TransferError as error:
                self._record(envelope, 'refused', f'malformed file manifest: {error}')
                return False
        else:
            self.relay.submit(envelope, via)
        if not self.is_local(envelope.recipient):
            self._remember_hops(envelope.message_id, hops - 1 if via == 'lora' else self.config.max_hops)
            self._record(envelope, 'relaying', via)
        else:
            self._record(envelope, 'received', via)
        return True

    def _copy_transfer(self, envelope):
        manifest = Manifest.from_envelope(envelope)
        record = self.transfers.create(manifest, CLOUD)
        for index in record['missing']:
            data = self.uplink.fetch_chunk(envelope.recipient, manifest.id, index)
            self.transfers.put_chunk(manifest.transfer_id, index, data, CLOUD)

    def _receipt(self, receipt, via, hops):
        original = receipt.body
        try:
            record = self.relay.status(original)
        except NotFound:
            record = None
        if record and record['state'] == State.DELIVERED.value:
            try:
                self.relay.ack(record['recipient'], original, via)
            except Conflict:
                pass
            self._record(receipt, 'receipt', f'for {original.hex()[:8]} via {via}')
        if self.is_local(receipt.recipient) or self.relay.exists(receipt.message_id):
            return
        if via == 'lora' and hops <= 1:
            return
        self.relay.submit(receipt, via)
        self._remember_hops(receipt.message_id, hops - 1 if via == 'lora' else self.config.max_hops)

    def _remember_hops(self, message_id, hops):
        with self.relay.transaction() as db:
            db.execute('INSERT INTO base_hops (message_id, hops) VALUES (?, ?)'
                       ' ON CONFLICT (message_id) DO UPDATE SET hops = excluded.hops', (message_id, hops))

    def _hops_left(self, message_id):
        with self.relay.transaction() as db:
            row = db.execute('SELECT hops FROM base_hops WHERE message_id = ?', (message_id,)).fetchone()
        return self.config.max_hops if row is None else row['hops']

    def _settled(self, message_id, state):
        # A settled message is never forwarded again, so its hop count is no longer needed.
        with self.relay.transaction() as db:
            db.execute('DELETE FROM base_hops WHERE message_id = ?', (message_id,))
        record = self.relay.status(message_id)
        if not self.is_local(record['sender']) and not self.is_local(record['recipient']):
            self._to_forget.append(message_id)
            return
        if state is State.ACKED and record['kind'] != Kind.RECEIPT.name.lower() \
                and self.is_local(record['recipient']) and not self.is_local(record['sender']):
            self._send_receipt(record)

    def _forget(self, message_id):
        """Forget a message carried for other households: relay, log and LoRa link keep no trace."""
        self.relay.forget(message_id)
        gone = message_id.hex()
        with self._log_lock:
            kept = [entry for entry in self.log if entry['id'] != gone]
            self.log.clear()
            self.log.extend(kept)
        if self.lora is not None:
            self.lora.forget(gone)

    def _send_receipt(self, record):
        receipt = Envelope.new(record['recipient'], record['sender'], bytes.fromhex(record['id']), Kind.RECEIPT)
        self.relay.submit(receipt, FORWARD)
        self._record(receipt, 'receipt sent', f'for {record["id"][:8]}')

    def _record(self, envelope, event, detail):
        entry = {'tick': self.now, 'base': self.name, 'id': envelope.id if envelope else None,
                 'event': event, 'detail': detail}
        with self._log_lock:
            self.log.append(entry)
        for listener in self.log_listeners:
            listener(entry)
