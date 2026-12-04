"""The LoRa link: messages as segments of at most one LoRa packet, with selective retransmission.

Frames (every frame fits one packet of FRAME_MAX_BYTES):

    DATA    0x01 | tag (6) | index (1) | total (1) | segment of (hops (1) + compact envelope)
    STATUS  0x02 | tag (6) | total (1) | bitmap of the segments received so far
    DONE    0x03 | tag (6)

The high four bits of the first byte name the network the frame belongs to: 0 for a normal instance,
1 for a research one (#104, #109). A link ignores every frame of another network, so a research base
and a normal one within range of each other never take, acknowledge or answer each other's messages,
even for clients of the same name. A message travels as hops (1) + compact envelope, and, between bases, an Ed25519 signature (64) of the
base that put it on the air (#110), over the network, the hops and the envelope. A link given
`trusted_keys` takes only messages one of them signed, so someone transmitting without a base's key
cannot get a copy of their own taken under a message's id and hold up the real one. Receipts carry
their own signature (#109) and go without this one. Every base signs what it transmits with its own
key, so a message keeps moving whichever bases carry it. DONE and STATUS frames are not signed: forging
them only delays or repeats sending, as jamming the channel would.

The tag is the first six bytes of the message id. `hops` is how many more LoRa transmissions the
message may take; bases use it to stop forwarding (ADR 0040). `on_message` returns False for a message
the receiver did not keep; the link then looks at the next copy under that id as new (#109). The receiver answers DONE once it holds every
segment, or STATUS with what it is missing when segments stop arriving. The sender resends only the
missing segments, for a bounded number of rounds, then gives up and records why.

Time is counted in ticks so the link can be driven by a simulation as well as by a real radio loop.
Nothing here transmits; a radio driver or `lora_sim` carries the frames.
"""
import heapq
import itertools
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from enum import IntEnum

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .envelope import COMPACT_MAX_BYTES, Envelope, EnvelopeError, Kind

FRAME_MAX_BYTES = COMPACT_MAX_BYTES
TAG_BYTES = 6
DATA, STATUS, DONE = 0x01, 0x02, 0x03
GENERAL_NETWORK, RESEARCH_NETWORK = 0, 1
_DATA_HEADER = 1 + TAG_BYTES + 2
SEGMENT_BYTES = FRAME_MAX_BYTES - _DATA_HEADER
MAX_SEGMENTS = 255
LOG_LIMIT = 1000
DEFAULT_MAX_MESSAGE_BYTES = 1024
SIGNATURE_BYTES = 64
_SIGNED = b'cloudyfami-lora-v1\x00'
_KIND_AT = 1 + 1 + 16 + 4  # hops, then the compact envelope's version, id and time


class Priority(IntEnum):
    """Lower goes first. Structured short signals always lead, as on the base radio (ADR 0029)."""
    SIGNAL = 0
    TEXT = 1
    FILE = 2
    FAMILY = 3     # other households of this base's families (ADR 0045)
    BONDED = 4     # households of families bonded with them
    OTHERS = 5


_PRIORITY = {Kind.SIGNAL: Priority.SIGNAL, Kind.TEXT: Priority.TEXT, Kind.RECEIPT: Priority.TEXT,
             Kind.FILE: Priority.FILE}


@dataclass(frozen=True)
class LinkPolicy:
    max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES
    max_rounds: int = 5
    status_timeout: int = 8
    gap_timeout: int = 3
    frames_per_tick: int = 1

    def __post_init__(self):
        if not 1 <= self.max_message_bytes <= SEGMENT_BYTES * MAX_SEGMENTS:
            raise ValueError(f'max_message_bytes must be 1..{SEGMENT_BYTES * MAX_SEGMENTS}')
        if min(self.max_rounds, self.status_timeout, self.gap_timeout, self.frames_per_tick) < 1:
            raise ValueError('rounds, timeouts and frames_per_tick must be at least 1')


DEFAULT_LINK_POLICY = LinkPolicy()
_REMEMBERED_FINISHED = 10_000


class RefusedOnLink(ValueError):
    """The message cannot travel over LoRa; it has to wait for the internet."""


@dataclass
class _Outgoing:
    envelope: Envelope
    priority: Priority
    order: int
    segments: list
    pending: list
    rounds: int = 1
    waiting_since: int | None = None


@dataclass
class _Incoming:
    total: int
    segments: dict = field(default_factory=dict)
    last_heard: int = 0
    status_sent_at: int | None = None


def _bitmap(total, held):
    bits = bytearray((total + 7) // 8)
    for index in held:
        bits[index // 8] |= 1 << (index % 8)
    return bytes(bits)


def _unbitmap(total, bits):
    return {index for index in range(total) if bits[index // 8] >> (index % 8) & 1}


class LoRaLink:
    """One end of a LoRa link. Feed it frames with `receive`, take frames to transmit with `poll`."""

    def __init__(self, name, *, network=GENERAL_NETWORK, policy=DEFAULT_LINK_POLICY, on_message=None,
                 on_delivered=None, on_failed=None, signing_key=None, trusted_keys=()):
        if not 0 <= network <= 15:
            raise ValueError('network must be 0..15')
        self.name = name
        self.network = network
        self.signing_key = signing_key
        self.trusted_keys = tuple(trusted_keys)
        self.policy = policy
        self.on_message = on_message or (lambda envelope, hops: None)
        self.on_delivered = on_delivered or (lambda envelope: None)
        self.on_failed = on_failed or (lambda envelope, reason: None)
        self.log = deque(maxlen=LOG_LIMIT)
        self._quiet = OrderedDict()
        self._order = itertools.count()
        self._outgoing = {}
        self._queue = []
        self._control = []
        self._incoming = {}
        self._finished = OrderedDict()

    def forget(self, message_id):
        """Drop one message's log entries (hex id) and log nothing more about it, for a base that keeps
        no trace of it (#101). A send already under way still finishes: a base settles a receipt as it
        hands it over, before it is on the air. Until then the envelope stays in memory. Its id stays
        among the last LOG_LIMIT forgotten ones, and its 6-byte tag a while among the recently finished,
        against repeats: in memory only, without sender, recipient or time."""
        self._quiet[message_id] = None
        while len(self._quiet) > LOG_LIMIT:
            self._quiet.popitem(last=False)
        kept = [entry for entry in self.log if entry['id'] != message_id]
        self.log.clear()
        self.log.extend(kept)

    def take_again(self, message_id):
        """Accept the next copy of one message (hex id) as new, instead of as a repeat of one already
        received: for a base that let go of the copy it kept (#109)."""
        self._finished.pop(bytes.fromhex(message_id)[:TAG_BYTES], None)

    def accepts(self, envelope):
        return self._refusal(envelope) is None

    def send(self, envelope, now=0, *, hops=0, priority=None):
        """Queue a message, by `priority` if given, else by its kind. Raises RefusedOnLink when it cannot
        go over LoRa at all."""
        if not 0 <= hops <= 255:
            raise ValueError('hops must be 0..255')
        reason = self._refusal(envelope)
        if reason:
            self._record(now, envelope.id, 'refused', reason)
            raise RefusedOnLink(reason)
        tag = envelope.message_id[:TAG_BYTES]
        if tag in self._outgoing:
            return
        packed = bytes([hops]) + envelope.to_compact(limit=None)
        if self._signs(envelope):
            packed += self.signing_key.sign(self._signed(packed))
        segments = [packed[at:at + SEGMENT_BYTES] for at in range(0, len(packed), SEGMENT_BYTES)]
        item = _Outgoing(envelope, _PRIORITY[envelope.kind] if priority is None else priority, next(self._order),
                         segments, list(range(len(segments))))
        self._outgoing[tag] = item
        heapq.heappush(self._queue, (item.priority, item.order, tag))
        self._record(now, envelope.id, 'queued', f'{len(packed)} bytes in {len(segments)} segments')

    def pending(self):
        return len(self._outgoing)

    def poll(self, now):
        """Frames to transmit at tick `now`: acknowledgements first, then data by priority."""
        self._timers(now)
        frames, budget = [], self.policy.frames_per_tick
        while self._control and len(frames) < budget:
            frames.append(self._control.pop(0))
        while self._queue and len(frames) < budget:
            _, _, tag = self._queue[0]
            item = self._outgoing.get(tag)
            if item is None or not item.pending:
                heapq.heappop(self._queue)
                continue
            index = item.pending.pop(0)
            frames.append(self._head(DATA) + tag + bytes([index, len(item.segments)]) + item.segments[index])
            if not item.pending:
                heapq.heappop(self._queue)
                item.waiting_since = now
        return frames

    def receive(self, frame, now):
        if not frame:
            return
        kind, tag = frame[0] & 0x0F, frame[1:1 + TAG_BYTES]
        if frame[0] >> 4 != self.network or len(tag) != TAG_BYTES:
            return
        if kind == DATA and len(frame) > _DATA_HEADER:
            self._on_data(tag, frame[7], frame[8], frame[_DATA_HEADER:], now)
        elif kind == STATUS and len(frame) >= 8:
            self._on_status(tag, frame[7], frame[8:], now)
        elif kind == DONE:
            self._on_done(tag, now)

    def _refusal(self, envelope):
        if envelope.kind is Kind.TRANSFER:
            return 'file transfers wait for the internet; their chunks are not reachable over LoRa'
        size = 1 + len(envelope.to_compact(limit=None)) + (SIGNATURE_BYTES if self._signs(envelope) else 0)
        if size > self.policy.max_message_bytes:
            return (f'{size} bytes exceeds the LoRa limit of {self.policy.max_message_bytes} bytes; '
                    'waits for the internet')
        return None

    def _on_data(self, tag, index, total, segment, now):
        if tag in self._finished:
            self._queue_control(self._head(DONE) + tag)
            return
        if not 1 <= total <= MAX_SEGMENTS or index >= total:
            return
        # Kept apart by count too: a copy claiming another number of segments cannot hold up this one.
        incoming = self._incoming.setdefault((tag, total), _Incoming(total))
        incoming.segments[index] = segment
        incoming.last_heard = now
        if len(incoming.segments) < total:
            if index == total - 1:
                self._send_status(tag, incoming, now)
            return
        del self._incoming[(tag, total)]
        packed = b''.join(incoming.segments[i] for i in range(total))
        if self.trusted_keys and len(packed) > _KIND_AT and packed[_KIND_AT] != Kind.RECEIPT.value:
            packed, signature = packed[:-SIGNATURE_BYTES], packed[-SIGNATURE_BYTES:]
            if len(packed) <= _KIND_AT or not self._trusted(packed, signature):
                # Taken from no one: no DONE, and the next copy under this tag is looked at afresh.
                self._record(now, tag.hex(), 'discarded', 'not signed by a known base')
                return
        try:
            hops, envelope = packed[0], Envelope.from_compact(packed[1:], limit=None)
        except EnvelopeError as error:
            self._record(now, tag.hex(), 'discarded', f'reassembled message is invalid: {error}')
            return
        if envelope.message_id[:TAG_BYTES] != tag:
            self._record(now, tag.hex(), 'discarded', 'reassembled message does not match its tag')
            return
        self._queue_control(self._head(DONE) + tag)
        self._record(now, envelope.id, 'received', f'{len(packed)} bytes in {total} segments')
        if self.on_message(envelope, hops) is False:
            # Not kept (#109): it may be someone else's copy under this id, so the next one is looked at too.
            return
        self._finished[tag] = None
        while len(self._finished) > _REMEMBERED_FINISHED:
            self._finished.popitem(last=False)

    def _on_status(self, tag, total, bits, now):
        item = self._outgoing.get(tag)
        if item is None or total != len(item.segments) or len(bits) < (total + 7) // 8:
            return
        missing = sorted(set(range(total)) - _unbitmap(total, bits))
        if missing:
            self._retransmit(tag, item, missing, now)

    def _on_done(self, tag, now):
        item = self._outgoing.pop(tag, None)
        if item is not None:
            self._record(now, item.envelope.id, 'delivered', f'after {item.rounds} round(s)')
            self.on_delivered(item.envelope)

    def _timers(self, now):
        for tag, item in list(self._outgoing.items()):
            if item.waiting_since is not None and now - item.waiting_since >= self.policy.status_timeout:
                self._retransmit(tag, item, list(range(len(item.segments))), now)
        give_up = self.policy.status_timeout * (self.policy.max_rounds + 1)
        for (tag, total), incoming in list(self._incoming.items()):
            if now - incoming.last_heard > give_up:
                del self._incoming[(tag, total)]
                self._record(now, tag.hex(), 'abandoned', f'{len(incoming.segments)} of {incoming.total} '
                                                          'segments arrived before the sender went quiet')
                continue
            quiet = now - incoming.last_heard >= self.policy.gap_timeout
            due = incoming.status_sent_at is None or now - incoming.status_sent_at >= self.policy.status_timeout
            if quiet and due:
                self._send_status(tag, incoming, now)

    def _retransmit(self, tag, item, missing, now):
        if item.rounds >= self.policy.max_rounds:
            del self._outgoing[tag]
            reason = f'no receipt after {item.rounds} rounds; {len(missing)} of {len(item.segments)} segments missing'
            self._record(now, item.envelope.id, 'failed', reason)
            self.on_failed(item.envelope, reason)
            return
        item.rounds += 1
        item.pending = missing
        item.waiting_since = None
        heapq.heappush(self._queue, (item.priority, item.order, tag))
        self._record(now, item.envelope.id, 'retransmit', f'round {item.rounds}: segments {missing}')

    def _send_status(self, tag, incoming, now):
        incoming.status_sent_at = now
        self._queue_control(self._head(STATUS) + tag + bytes([incoming.total]) + _bitmap(incoming.total,
                                                                                      incoming.segments))

    def _signs(self, envelope):
        return self.signing_key is not None and envelope.kind is not Kind.RECEIPT

    def _signed(self, packed):
        return _SIGNED + bytes([self.network]) + packed

    def _trusted(self, packed, signature):
        for public_key in self.trusted_keys:
            try:
                Ed25519PublicKey.from_public_bytes(public_key).verify(signature, self._signed(packed))
                return True
            except InvalidSignature:
                continue
        return False

    def _head(self, kind):
        return bytes([self.network << 4 | kind])

    def _queue_control(self, frame):
        if frame not in self._control:
            self._control.append(frame)

    def _record(self, now, message_id, event, detail):
        if message_id in self._quiet:
            return
        self.log.append({'tick': now, 'link': self.name, 'id': message_id, 'event': event, 'detail': detail})
