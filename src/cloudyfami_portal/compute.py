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
CHAT = 'cloudyfami.compute.chat'
CHAT_REPLY = 'cloudyfami.compute.chat.reply'
ROLES = ('system', 'user', 'assistant', 'tool')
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


def _check_tool_calls(calls):
    if not isinstance(calls, list):
        raise ComputeError('tool_calls must be a list')
    for call in calls:
        if not isinstance(call, dict) or set(call) - {'id', 'name', 'arguments'} \
                or not all(isinstance(call.get(key), str) and call[key] for key in ('id', 'name')) \
                or not isinstance(call.get('arguments'), dict):
            raise ComputeError('each tool call needs id and name (text) and arguments (an object)')


def _check_content_blocks(blocks):
    """對話內容可以是一串內容（ADR 0050 附照片第二段）：``{"type": "text", "text": ...}`` 與
    ``{"type": "image", "media_type": ..., "data": "<base64>"}``。平台只檢查形狀；圖片的格式、張數、大小與
    只能放在 user 訊息這些規則由算力端（MRC）檢查並回固定錯誤代碼（image_unsupported、image_too_large、
    image_too_many），提問端才拿得到代碼。整則訊息照舊受平台單則訊息的大小上限管。"""
    if not blocks:
        raise ComputeError('a content list needs at least one block')
    for block in blocks:
        if not isinstance(block, dict) or not isinstance(block.get('type'), str):
            raise ComputeError('each content block needs a type')
        if block['type'] == 'text':
            if set(block) != {'type', 'text'} or not isinstance(block['text'], str):
                raise ComputeError('a text block is {"type": "text", "text": ...}')
        elif block['type'] == 'image':
            if set(block) != {'type', 'media_type', 'data'} or not all(
                    isinstance(block[key], str) for key in ('media_type', 'data')):
                raise ComputeError('an image block is {"type": "image", "media_type": ..., "data": "<base64>"}')
        else:
            raise ComputeError('content blocks are text or image')


def _check_message(message):
    if not isinstance(message, dict) or message.get('role') not in ROLES:
        raise ComputeError(f'each message needs a role, one of {", ".join(ROLES)}')
    role = message['role']
    allowed = {'role', 'content'} | ({'tool_calls'} if role == 'assistant' else set()) \
        | ({'tool_call_id'} if role == 'tool' else set())
    if set(message) - allowed:
        raise ComputeError(f'a {role} message may only have ' + ', '.join(sorted(allowed)))
    content = message.get('content', '')
    if isinstance(content, list):
        _check_content_blocks(content)
    elif not isinstance(content, str):
        raise ComputeError('message content must be text or a list of content blocks')
    if role == 'assistant' and 'tool_calls' in message:
        _check_tool_calls(message['tool_calls'])
    if role == 'tool' and not (isinstance(message.get('tool_call_id'), str) and message['tool_call_id']):
        raise ComputeError('a tool message needs the tool_call_id it answers')


@dataclass(frozen=True)
class ChatRequest:
    """A whole conversation for one more assistant turn, with the tools the asker can run (#130, #122).

    Messages follow the chat-completions roles; an assistant turn may carry `tool_calls`
    ({"id", "name", "arguments": {...}}) and a "tool" message answers one by `tool_call_id`. `tools` are
    {"name", "description", "parameters": <JSON schema>}. The worker keeps no state: every request
    carries the full conversation, and only the asker runs tools. The other fields mean what they mean
    in `ComputeRequest`."""

    messages: list
    tools: list = None
    data_class: str = 'general'
    prefer: str = 'auto'
    max_cost_usd: float = 0.0
    max_output_tokens: int = 1024
    overrides: dict | None = None

    def __post_init__(self):
        if not isinstance(self.messages, list) or not self.messages:
            raise ComputeError('messages must be a non-empty list')
        for message in self.messages:
            _check_message(message)
        tools = [] if self.tools is None else self.tools
        if not isinstance(tools, list):
            raise ComputeError('tools must be a list')
        names = set()
        for tool in tools:
            if not isinstance(tool, dict) or set(tool) - {'name', 'description', 'parameters'} \
                    or not isinstance(tool.get('name'), str) or not tool['name'] \
                    or not isinstance(tool.get('description', ''), str) \
                    or not isinstance(tool.get('parameters', {}), dict) or tool['name'] in names:
                raise ComputeError('each tool needs a unique name, and may have a description (text) '
                                   'and parameters (a JSON schema object)')
            names.add(tool['name'])
        object.__setattr__(self, 'tools', tools)
        # Reuse the request's checks for the shared fields.
        ComputeRequest('-', data_class=self.data_class, prefer=self.prefer, max_cost_usd=self.max_cost_usd,
                       max_output_tokens=self.max_output_tokens, overrides=self.overrides)

    def to_body(self):
        fields = asdict(self)
        if fields['overrides'] is None:
            del fields['overrides']
        return json.dumps({'type': CHAT, 'v': VERSION, **fields}, ensure_ascii=False).encode('utf-8')

    @classmethod
    def from_body(cls, body):
        data = _load(body, CHAT)
        fields = {key: data[key] for key in cls.__dataclass_fields__ if key in data}
        try:
            return cls(**fields)
        except TypeError as error:
            raise ComputeError(f'malformed chat request: {error}') from error


@dataclass(frozen=True)
class ChatReply:
    """The next assistant turn: `message` is {"role": "assistant", "content": ..., "tool_calls": [...]} with
    tool calls only when the model asks the asker to run tools. Other fields as in `ComputeReply`."""

    request: str
    status: str
    message: dict = None
    model: str = ''
    cost_usd: float = 0.0
    reason: str = ''
    code: str = ''

    def __post_init__(self):
        if self.status not in STATUSES:
            raise ComputeError(f'status must be one of {", ".join(STATUSES)}')
        message = {'role': 'assistant', 'content': ''} if self.message is None else self.message
        _check_message(message)
        if message['role'] != 'assistant':
            raise ComputeError('a chat reply carries an assistant message')
        object.__setattr__(self, 'message', message)

    def to_body(self):
        return json.dumps({'type': CHAT_REPLY, 'v': VERSION, **asdict(self)}, ensure_ascii=False).encode('utf-8')

    @classmethod
    def from_body(cls, body):
        data = _load(body, CHAT_REPLY)
        fields = {key: data[key] for key in cls.__dataclass_fields__ if key in data}
        try:
            return cls(**fields)
        except TypeError as error:
            raise ComputeError(f'malformed chat reply: {error}') from error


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


def _type(envelope):
    if envelope.kind is not Kind.TEXT:
        return None
    try:
        return json.loads(envelope.body).get('type')
    except (ValueError, AttributeError):
        return None


def is_request(envelope):
    return _type(envelope) == REQUEST


def is_chat(envelope):
    return _type(envelope) == CHAT


def ask(client, worker, request, *, timeout=120.0, poll=20.0):
    """Send `request` to `worker` and wait for its reply. Raises TimeoutError if none comes in time.

    Asking again with the same request after a timeout sends a new request; the earlier reply, if it
    arrives later, stays in the inbox like any other message.

    Anyone who learns the request id can derive the reply id, so only a reply that opened as sealed
    by `worker` is taken. One from anyone else is left in the inbox, where it reads as theirs.
    """
    return _ask(client, worker, request, ComputeReply, timeout=timeout, poll=poll)


def ask_chat(client, worker, request, *, timeout=120.0, poll=20.0):
    """`ask` for a `ChatRequest`: returns the worker's `ChatReply`."""
    return _ask(client, worker, request, ChatReply, timeout=timeout, poll=poll)


def _ask(client, worker, request, reply_type, *, timeout, poll):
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
            return reply_type.from_body(envelope.body)
    raise TimeoutError(f'no reply from {worker} within {timeout:g}s (request {sent.id})')


def serve(client, handle, *, stop=None, until=None, wait=20.0, chat=None):
    """Answer compute requests sent to `client` with `handle(request, envelope) -> ComputeReply`, and chat
    requests with `chat(request, envelope) -> ChatReply` when given (a worker without it answers a chat
    request with an "error" reply saying so).

    A request that cannot be read gets an "error" reply. If `handle` raises, the request is left
    unacknowledged and handed out again later; the reply id stays the same, so the asker still gets
    one reply. Messages that are not compute requests are acknowledged and logged.
    """
    stop = stop or threading.Event()

    def on_message(envelope):
        if is_chat(envelope):
            try:
                request = ChatRequest.from_body(envelope.body)
            except ComputeError as error:
                reply = ChatReply(envelope.id, 'error', reason=str(error))
            else:
                reply = (chat(request, envelope) if chat is not None else
                         ChatReply(envelope.id, 'error', reason='this worker does not take chat requests',
                                   code='chat_not_supported'))
            client.reply(envelope, envelope.sender, reply.to_body())
            return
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
