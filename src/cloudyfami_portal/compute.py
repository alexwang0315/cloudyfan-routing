"""Asking for compute over the portal: a request message to a worker, and the worker's reply.

Any client may ask any worker. MRC is meant to be the worker clients ask; it picks a model and may in
turn ask other workers, such as a base running a local model. Both legs use these same two messages.

A request is a TEXT message whose body is the JSON of `ComputeRequest`. The worker answers with
`PortalClient.reply`, so the reply's id follows from the request's id and a worker that handles the
same request twice still sends one reply. The asker collects exactly that reply and leaves any other
message in its inbox untouched.
"""
import json
import logging
import threading
import time
from dataclasses import asdict, dataclass

from .envelope import Envelope, Kind

REQUEST = 'cloudyfami.compute.request'
REPLY = 'cloudyfami.compute.reply'
VERSION = 1
DATA_CLASSES = ('general', 'care')
PREFERENCES = ('auto', 'local', 'cloud')
STATUSES = ('ok', 'refused', 'error')
log = logging.getLogger(__name__)


class ComputeError(ValueError):
    pass


@dataclass(frozen=True)
class ComputeRequest:
    """`data_class` "care" may only be answered by a model that runs in the household (ADR 0003).
    `max_cost_usd` 0 allows only models that cost nothing; a paid model needs a positive ceiling.
    `overrides` (optional, #130) is the asker's per-request routing choice, ADR 0038's shape: risk, route,
    setting, escalation, max_usd. The portal only checks it is a non-empty object; the worker (MRC) checks
    each field and answers status "error" with a `code` when it may not follow one."""

    prompt: str
    system: str = ''
    data_class: str = 'general'
    prefer: str = 'auto'
    max_cost_usd: float = 0.0
    max_output_tokens: int = 1024
    overrides: dict | None = None

    def __post_init__(self):
        if self.overrides is not None and (not isinstance(self.overrides, dict) or not self.overrides):
            raise ComputeError('overrides must be a non-empty object when given')
        if not isinstance(self.prompt, str) or not self.prompt.strip():
            raise ComputeError('prompt must be non-empty text')
        if not isinstance(self.system, str):
            raise ComputeError('system must be text')
        if self.data_class not in DATA_CLASSES:
            raise ComputeError(f'data_class must be one of {", ".join(DATA_CLASSES)}')
        if self.prefer not in PREFERENCES:
            raise ComputeError(f'prefer must be one of {", ".join(PREFERENCES)}')
        if isinstance(self.max_cost_usd, bool) or not isinstance(self.max_cost_usd, (int, float)) \
                or self.max_cost_usd < 0:
            raise ComputeError('max_cost_usd must be a number of dollars, 0 or more')
        if isinstance(self.max_output_tokens, bool) or not isinstance(self.max_output_tokens, int) \
                or not 1 <= self.max_output_tokens <= 32768:
            raise ComputeError('max_output_tokens must be a whole number 1..32768')

    def to_body(self):
        fields = asdict(self)
        if fields['overrides'] is None:  # a request without overrides reads the same as before #130
            del fields['overrides']
        return json.dumps({'type': REQUEST, 'v': VERSION, **fields}, ensure_ascii=False).encode('utf-8')

    @classmethod
    def from_body(cls, body):
        data = _load(body, REQUEST)
        fields = {key: data[key] for key in cls.__dataclass_fields__ if key in data}
        try:
            return cls(**fields)
        except TypeError as error:
            raise ComputeError(f'malformed compute request: {error}') from error


@dataclass(frozen=True)
class ComputeReply:
    """`request` is the hex id of the request it answers; `model` is "vendor:model" as MRC names it.
    `code` is a short machine-readable cause for "refused" or "error" (for example "setting_not_in_pool"),
    empty when the worker gives none."""

    request: str
    status: str
    text: str = ''
    model: str = ''
    cost_usd: float = 0.0
    reason: str = ''
    code: str = ''

    def __post_init__(self):
        if self.status not in STATUSES:
            raise ComputeError(f'status must be one of {", ".join(STATUSES)}')

    def to_body(self):
        return json.dumps({'type': REPLY, 'v': VERSION, **asdict(self)}, ensure_ascii=False).encode('utf-8')

    @classmethod
    def from_body(cls, body):
        data = _load(body, REPLY)
        fields = {key: data[key] for key in cls.__dataclass_fields__ if key in data}
        try:
            return cls(**fields)
        except TypeError as error:
            raise ComputeError(f'malformed compute reply: {error}') from error


def _load(body, expected_type):
    try:
        data = json.loads(body)
    except ValueError as error:
        raise ComputeError('body is not JSON') from error
    if not isinstance(data, dict) or data.get('type') != expected_type:
        raise ComputeError(f'body is not a {expected_type}')
    if data.get('v') != VERSION:
        raise ComputeError(f'unsupported version {data.get("v")!r}, expected {VERSION}')
    return data


def is_request(envelope):
    if envelope.kind is not Kind.TEXT:
        return False
    try:
        return json.loads(envelope.body).get('type') == REQUEST
    except (ValueError, AttributeError):
        return False


def ask(client, worker, request, *, timeout=120.0, poll=20.0):
    """Send `request` to `worker` and wait for its reply. Raises TimeoutError if none comes in time.

    Asking again with the same request after a timeout sends a new request; the earlier reply, if it
    arrives later, stays in the inbox like any other message.

    Anyone who learns the request id can derive the reply id, so only a reply that opened as sealed
    by `worker` is taken. One from anyone else is left in the inbox, where it reads as theirs.
    """
    sent = client.send(worker, request.to_body())
    reply_id = Envelope.reply_to(sent.message_id, worker, client.name, b'').id
    deadline = time.monotonic() + timeout
    warned = False
    while (remaining := deadline - time.monotonic()) > 0:
        for envelope in client.receive(wait=min(poll, remaining), only=[reply_id]):
            if envelope.sender != worker:
                if not warned:
                    log.warning('not taking %s as the answer from %s: %s sealed it', reply_id, worker,
                                envelope.sender)
                    warned = True
                continue
            client.ack(envelope)
            return ComputeReply.from_body(envelope.body)
    raise TimeoutError(f'no reply from {worker} within {timeout:g}s (request {sent.id})')


def serve(client, handle, *, stop=None, until=None, wait=20.0):
    """Answer compute requests sent to `client` with `handle(request, envelope) -> ComputeReply`.

    A request that cannot be read gets an "error" reply. If `handle` raises, the request is left
    unacknowledged and handed out again later; the reply id stays the same, so the asker still gets
    one reply. Messages that are not compute requests are acknowledged and logged.
    """
    stop = stop or threading.Event()

    def on_message(envelope):
        if not is_request(envelope):
            log.info('ignoring %s from %s: not a compute request', envelope.id, envelope.sender)
            return
        try:
            request = ComputeRequest.from_body(envelope.body)
        except ComputeError as error:
            reply = ComputeReply(envelope.id, 'error', reason=str(error))
        else:
            reply = handle(request, envelope)
        client.reply(envelope, envelope.sender, reply.to_body())

    client.listen(on_message, stop=stop, until=until, wait=wait)
