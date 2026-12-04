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

Relaying for other households (#103, ADR 0039 decision 2, rule 12): on by default, and the owner may
switch it off (`relay_for_others`). A base carries only ciphertext for them, holds at most
`others_max_messages` of their messages and `others_max_bytes` of their content at once, and puts them
last on the air: its own short signals first, then the rest of its own, then everyone else's. Over LoRa,
its own HCA still sends only structured short signals (Q52): anything else from it waits for the
internet. When the base a message is for refuses it (one of its clients may not get it), that base
sends back a refusal, a receipt marked REFUSED, so the bases holding the message stop sending it.

Receipts and refusals are signed (#109): the recipient's home base signs each with its own key, and
every base takes the public keys of the others from its configuration (`base_keys`). A base drops a
receipt that the recipient's home base did not sign, by whatever path it came, so nothing on the air
can mark a message delivered or refused. For a recipient its [homes] does not list, any base it has a
key for may sign. Over LoRa, a research base and a normal one keep to
networks of their own (see `lora_link`).

Every message a base puts on LoRa is signed with the same key, and a base takes from the air only
what a base in `base_keys` signed (#110, see `lora_link`). Receipts carry their own signature instead,
and a receipt's id follows from its content. So someone transmitting without a base's key cannot get a
copy of their own, or a genuine receipt under another id, taken under a message's id.

Everything here is tried in the LoRa simulation only; no radio is used.
"""
import threading
from collections import deque
from dataclasses import dataclass, field

from . import receipt as receipts
from .connectivity import Connectivity, Mode
from .envelope import Kind, check_name
from .http_link import (
    Forbidden,
    NotPermitted,
    OverQuota,
    PortalClient,
    PortalError,
    PortalUnreachable,
    Unauthorized,
)
from .lora_link import GENERAL_NETWORK, RESEARCH_NETWORK, Priority, RefusedOnLink
from .permission import DISABLED, EXTERNAL, HCA_FILE, NO_CONSENT, Party
from .relay import Conflict, DeliveryPolicy, NotFound, State
from .transfer import Manifest, TransferError

CLOUD = 'cloud'
FORWARD = 'forward'
DEFAULT_MAX_HOPS = 3
# A base keeps trying for as long as an outage may last; ttl still bounds how long a message lives.
BASE_POLICY = DeliveryPolicy(ack_timeout=120.0, max_attempts=50)
# How long, in steps (about seconds), a sender the cloud rate limited waits before its next message goes.
SLOWED_TICKS = 60
# Refusals the recipient's base is sure of. Others (a name it has not synced yet, a research mismatch
# that may be a setup mistake) may clear up, so the message is left to its usual retries instead.
# A missing consent is sure only when it is the recipient's own: see `_refusal_is_final`.
FINAL_REFUSALS = frozenset({EXTERNAL, HCA_FILE, DISABLED})
DEFAULT_OTHERS_MAX_MESSAGES = 100
DEFAULT_OTHERS_MAX_BYTES = 128 * 1024
_HOPS_TABLE = 'CREATE TABLE IF NOT EXISTS base_hops (message_id BLOB PRIMARY KEY, hops INTEGER NOT NULL)'


LOG_LIMIT = 1000

@dataclass(frozen=True)
class BaseConfig:
    name: str
    homes: dict = field(default_factory=dict)
    max_hops: int = DEFAULT_MAX_HOPS
    relay_for_others: bool = True
    others_max_messages: int = DEFAULT_OTHERS_MAX_MESSAGES
    others_max_bytes: int = DEFAULT_OTHERS_MAX_BYTES
    base_keys: dict = field(default_factory=dict)

    def __post_init__(self):
        if self.name == CLOUD:
            raise ValueError(f'a base cannot be called {CLOUD!r}')
        if not 1 <= self.max_hops <= 255:
            raise ValueError('max_hops must be 1..255')
        if not isinstance(self.relay_for_others, bool):
            raise TypeError('relay_for_others must be true or false')
        if self.others_max_messages < 1 or self.others_max_bytes < 1:
            raise ValueError('others_max_messages and others_max_bytes must be at least 1')
        for base, key in self.base_keys.items():
            if not isinstance(key, bytes) or len(key) != receipts.PUBLIC_KEY_BYTES:
                raise ValueError(f'the public key of {base} must be {receipts.PUBLIC_KEY_BYTES} bytes')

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
    consents there, and its HTTP link decides with it who may message whom. It also says whether this
    is a research instance. `signing_key` signs this base's receipts and every message it puts on LoRa;
    without one, a new key is made, which no other base knows, so other bases take nothing it sends over
    LoRa.
    """

    def __init__(self, config, relay, transfers, *, uplink=None, lora=None, registry=None, signing_key=None):
        self.config = config
        self.relay = relay
        self.transfers = transfers
        self.uplink = uplink
        self.lora = lora
        self.registry = registry
        self.research = bool(registry is not None and registry.research)
        self._signing_key = signing_key or receipts.new_key()
        self.public_key = receipts.public_bytes(self._signing_key)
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
            lora.network = RESEARCH_NETWORK if self.research else GENERAL_NETWORK
            # Messages over LoRa are signed by the base that transmits them, and taken only from bases (#110).
            lora.signing_key = self._signing_key
            lora.trusted_keys = (self.public_key, *config.base_keys.values())
        self._to_forget.extend(item for item in relay.settled()
                               if not self.is_local(item[1]) and not self.is_local(item[2]))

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
            self._forget(*self._to_forget.popleft())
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
        if self._hca_waits_for_internet(envelope):
            return False
        return self.lora is not None and self.lora.accepts(envelope)

    def _hca_waits_for_internet(self, envelope):
        """Q52: over LoRa, this base's own HCA sends structured short signals and nothing else."""
        if envelope.kind in (Kind.SIGNAL, Kind.RECEIPT) or not self.is_local(envelope.sender) or self.registry is None:
            return False
        party = self.registry.party(envelope.sender)
        return bool(party and party.hca)

    def _for_others(self, envelope):
        return not self.is_local(envelope.sender) and not self.is_local(envelope.recipient)

    def _lora_priority(self, envelope):
        """This household's messages keep their order by kind; others' come after, those of this household's
        families first, then of families bonded with them, then everyone else's (ADR 0045)."""
        if not self._for_others(envelope):
            return None
        if self.registry is None:
            return Priority.OTHERS
        local = [party for party in (self.registry.party(name) for name in self.config.homes if self.is_local(name))
                 if party is not None]
        families = {party.family for party in local if party.family is not None}
        bonded = set().union(*(party.bonded for party in local)) if local else set()
        theirs = {party.family for party in (self.registry.party(envelope.sender), self.registry.party(envelope.recipient))
                  if party is not None and party.family is not None}
        if theirs & families:
            return Priority.FAMILY
        if theirs & bonded:
            return Priority.BONDED
        return Priority.OTHERS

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
        if self.lora is None or self._hca_waits_for_internet(envelope):
            # Went offline partway through this round: what may not go over LoRa waits for the internet.
            self._record(envelope, 'held', 'waits for the internet')
            return
        hops = self._hops_left(envelope.message_id)
        try:
            self.lora.send(envelope, self.now, hops=hops, priority=self._lora_priority(envelope))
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
        """True when this base keeps the message; otherwise its link takes the next copy under that id."""
        # Hops are signed for messages, not for receipts: no copy goes further than this base would send it.
        return self._arrived(envelope, 'lora', min(hops, self.config.max_hops))

    def _arrived(self, envelope, via, hops):
        """Take in a message from the cloud or LoRa. False when it is not kept: refused, so not to be
        acknowledged at the cloud, and over LoRa, a later copy under the same id is looked at afresh (#109).
        Anyone on the air can send a copy under an id they overheard; one that is not kept must not stop
        the real message."""
        if envelope.kind is Kind.RECEIPT:
            return self._receipt(envelope, via, hops)
        if self.relay.exists(envelope.message_id):
            record = self.relay.status(envelope.message_id)
            if via == 'lora' and ((record['sender'], record['recipient']) != (envelope.sender, envelope.recipient)
                                  or _digest(record) != receipts.digest(envelope.kind, envelope.sha256)):
                # Another message under an id this base holds: one of the two is someone else's copy.
                self._record(None, 'discarded', 'a different message under an id this base already holds')
                return False
            if record['state'] == State.ACKED.value and self.is_local(envelope.recipient):
                self._send_receipt(record)
            return True
        if via == 'lora' and self.is_local(envelope.sender):
            # This base's own clients send through it, never over the air: such a copy is not theirs.
            self._record(None, 'discarded', 'a message over LoRa in the name of a client of this base')
            return False
        if self.registry is not None and self.is_local(envelope.recipient):
            # Decided again here, with this base's own record, before one of its clients gets it: a cloud
            # set up differently (one of this base's clients research there but not here) must not decide.
            verdict = self.registry.permission(envelope.sender, envelope.recipient, envelope.kind)
            if not verdict.allowed:
                self._record(envelope, 'refused', f'{verdict.reason}: {verdict.explanation}')
                if via == 'lora' and self._refusal_is_final(verdict, envelope):
                    self._send_refusal(envelope)
                return False
        if self._for_others(envelope) and (refusal := self._others_refusal(envelope)):
            # Nothing about another household's message is kept, not even this refusal's id.
            self._record(None, 'not relaying', refusal)
            if self.lora is not None:
                self.lora.forget(envelope.id)
            return False
        if not self.is_local(envelope.recipient) and via == 'lora' and hops <= 1:
            self._record(envelope, 'expired', f'hop limit reached at {self.name}; not forwarded')
            return False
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

    def _others_refusal(self, envelope):
        if not self.config.relay_for_others:
            return 'a message for another household: relaying for others is switched off here'
        carried = [size for sender, recipient, size, kind in self.relay.live()
                   if kind is not Kind.RECEIPT and not self.is_local(sender) and not self.is_local(recipient)]
        if len(carried) >= self.config.others_max_messages:
            return f'a message for another household: already carrying {len(carried)} for others'
        if sum(carried) + envelope.size > self.config.others_max_bytes:
            return f'a message for another household: over {self.config.others_max_bytes} bytes carried for others'
        return None

    def _refusal_is_final(self, verdict, envelope):
        if verdict.reason == NO_CONSENT:
            # The recipient's own consent is known here for certain; the sender's comes from the copy of
            # the cloud's, which may be behind (consents given during an outage).
            return (envelope.recipient, envelope.sender) not in self.registry.own_consents()
        return verdict.reason in FINAL_REFUSALS

    def _send_refusal(self, envelope):
        """Tell the bases holding `envelope` that its recipient's home refused it, so they stop sending it."""
        refusal = self._signed_receipt(envelope.recipient, envelope.sender, envelope.message_id,
                                       receipts.digest(envelope.kind, envelope.sha256), refused=True)
        self.relay.submit(refusal, FORWARD)
        self._record(refusal, 'refusal sent', f'for {envelope.id[:8]}')

    def _copy_transfer(self, envelope):
        manifest = Manifest.from_envelope(envelope)
        record = self.transfers.create(manifest, CLOUD)
        for index in record['missing']:
            data = self.uplink.fetch_chunk(envelope.recipient, manifest.id, index)
            self.transfers.put_chunk(manifest.transfer_id, index, data, CLOUD)

    def _signed_receipt(self, sender, recipient, original, content, *, refused=False):
        return receipts.envelope(self._signing_key, research=self.research, original=original, content=content,
                                 sender=sender, recipient=recipient, refused=refused)

    def _signers(self, client):
        """Who may sign receipts from `client`: the base it lives at; any known base when this base's
        [homes] does not list it, as a base passing messages on need not list every household."""
        keys = {self.name: self.public_key, **self.config.base_keys}
        if client in self.config.homes:
            home = self.config.homes[client]
            return home, [keys[home]] if home in keys else []
        return 'any base', list(keys.values())

    def _receipt(self, receipt, via, hops):
        """False for a receipt that does not verify, so a forged one does not take the real one's id."""
        signer, keys = self._signers(receipt.sender)
        verified = receipts.read(receipt, keys, research=self.research)
        if verified is None:
            # Not acted on and not carried on. Nothing in the entry says which message it named.
            why = f'{signer} did not sign it' if keys else f'no key for {signer} under base_keys'
            self._record(None, 'discarded', f'a receipt via {via}: {why}')
            return False
        original = verified.original
        try:
            record = self.relay.status(original)
        except NotFound:
            record = None
        if record and ((record['recipient'], record['sender']) != (receipt.sender, receipt.recipient)
                       or _digest(record) != verified.digest):
            # A receipt for another message under the same id: someone else's copy, not this one.
            record = None
        if verified.refused:
            if record and self.relay.fail(original, via):
                self._record(receipt, 'refused by recipient', f'for {original.hex()[:8]} via {via}')
                if self.lora is not None:
                    # What this base held may have been someone else's copy under the real message's id.
                    self.lora.take_again(original.hex())
        elif record and record['state'] == State.DELIVERED.value:
            try:
                self.relay.ack(record['recipient'], original, via)
            except Conflict:
                pass
            self._record(receipt, 'receipt', f'for {original.hex()[:8]} via {via}')
        if self.is_local(receipt.recipient) or self.relay.exists(receipt.message_id):
            return True
        if via == 'lora' and hops <= 1:
            return True
        if self._for_others(receipt) and not self.config.relay_for_others:
            return True
        self.relay.submit(receipt, via)
        self._remember_hops(receipt.message_id, hops - 1 if via == 'lora' else self.config.max_hops)
        return True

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
            self._to_forget.append((message_id, record['sender'], record['recipient']))
            return
        if state is State.ACKED and record['kind'] != Kind.RECEIPT.name.lower() \
                and self.is_local(record['recipient']) and not self.is_local(record['sender']):
            self._send_receipt(record)

    def _forget(self, message_id, sender, recipient):
        """Forget a message carried for other households: relay, log and LoRa link keep no trace."""
        self.relay.forget(message_id)
        self.relay.forget_clients([name for name in (sender, recipient) if not self.is_local(name)])
        gone = message_id.hex()
        with self._log_lock:
            kept = [entry for entry in self.log if entry['id'] != gone]
            self.log.clear()
            self.log.extend(kept)
        if self.lora is not None:
            self.lora.forget(gone)

    def _send_receipt(self, record):
        receipt = self._signed_receipt(record['recipient'], record['sender'], bytes.fromhex(record['id']),
                                       _digest(record))
        self.relay.submit(receipt, FORWARD)
        self._record(receipt, 'receipt sent', f'for {record["id"][:8]}')

    def _record(self, envelope, event, detail):
        entry = {'tick': self.now, 'base': self.name, 'id': envelope.id if envelope else None,
                 'event': event, 'detail': detail}
        with self._log_lock:
            self.log.append(entry)
        for listener in self.log_listeners:
            listener(entry)


def _digest(record):
    return receipts.digest(Kind[record['kind'].upper()], record['sha256'])
