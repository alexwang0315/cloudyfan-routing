"""A household's HCA permissions, as the operator's console reads and changes them over the portal.

Each household's HCA keeps its own list of permissions, which the company switches on or off for the
household on its word; the list, the rules and the record of changes live with the HCA, not here. The
console asks the HCA with sealed messages from its own client (by default `營運台`), and the HCA
answers with a reply, so the reply's id follows from the request's:

    cloudyfami.hca.permissions.get    {"history": N?}                        -> state
    cloudyfami.hca.permissions.set    {"changes": [{id, enabled, notified_at?, note?}], "by": name?}
                                                                             -> state, or error
    cloudyfami.hca.permissions.state  {household, items: [{id, title, data, recipient, enabled, set_by,
                                       set_at, notified_at, note}], updated_at, history?: [...]}
    cloudyfami.hca.permissions.error  {code, error}

Bodies are JSON with "type" and "v", like cloudyfami.compute.*. Times are Unix seconds. Which senders
may change permissions is the HCA's own setting; the HCA answers get and set itself, ahead of anything
it is still thinking about, so a console waits seconds, not minutes.

A set carries `expires_at`: the HCA refuses it after that (code "expired"), so a change the console
gave up waiting for is not applied by an HCA that comes back online later. The HCA's state and error
replies carry a full label (category and provenance, #99; REPLY_LABEL is one that fits): a client
refuses an HCA's unlabelled message unless the portal is phase one open. The HCA compares
`expires_at` with its own clock, so it handles a set only once its clock is synchronised.
"""
import json
import time

from .envelope import Category, Envelope, Label, Provenance, Source

GET = 'cloudyfami.hca.permissions.get'
SET = 'cloudyfami.hca.permissions.set'
STATE = 'cloudyfami.hca.permissions.state'
ERROR = 'cloudyfami.hca.permissions.error'
VERSION = 1
TIMEOUT = 30.0
EXPIRES = 60
MAX_NOTE = 500


def reply_label(clock=time.time):
    """A label an HCA can put on its state and error replies: device settings, as the company set them."""
    return Label(Category.DEVICE_STATUS, Provenance(Source.STATED, int(clock()), 'hca-permissions/1'))


class PermissionsError(ValueError):
    """A request that cannot be sent, a reply that cannot be read, or the HCA's refusal (`code`)."""

    def __init__(self, message, code='bad_request'):
        super().__init__(message)
        self.code = code


def _body(kind, **fields):
    return json.dumps({'type': kind, 'v': VERSION, **fields}, ensure_ascii=False).encode('utf-8')


def get_body(history=None):
    if history is not None and (isinstance(history, bool) or not isinstance(history, int)
                                or not 0 <= history <= 1000):
        raise PermissionsError('history 要是 0 到 1000 的整數')
    return _body(GET, **({} if history is None else {'history': history}))


def set_body(changes, by=None, *, clock=time.time):
    if not isinstance(changes, list) or not changes:
        raise PermissionsError('沒有要改的項目')
    checked = []
    for change in changes:
        if not isinstance(change, dict) or set(change) - {'id', 'enabled', 'notified_at', 'note'}:
            raise PermissionsError('每一項只能有 id、enabled、notified_at、note')
        if not isinstance(change.get('id'), str) or not change['id'].strip():
            raise PermissionsError('每一項都要有權限代號')
        if not isinstance(change.get('enabled'), bool):
            raise PermissionsError(f'{change["id"]}：要說明是開還是關')
        notified = change.get('notified_at')
        if notified is not None and (isinstance(notified, bool) or not isinstance(notified, int) or notified < 0):
            raise PermissionsError(f'{change["id"]}：告知家人的時間不對')
        note = change.get('note')
        if note is not None and (not isinstance(note, str) or len(note) > MAX_NOTE):
            raise PermissionsError(f'{change["id"]}：備註要是 {MAX_NOTE} 字以內的文字')
        checked.append({key: value for key, value in change.items() if value is not None})
    if len({change['id'] for change in checked}) != len(checked):
        raise PermissionsError('同一項不能在一次修改裡出現兩次')
    if by is not None and (not isinstance(by, str) or not by.strip() or len(by) > 100):
        raise PermissionsError('設定人的名字要是 100 字以內的文字')
    return _body(SET, changes=checked, expires_at=int(clock()) + EXPIRES, **({} if by is None else {'by': by.strip()}))


def read_reply(body):
    """The state an HCA answered with. Raises PermissionsError for its refusal or an unreadable reply."""
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError) as error:
        raise PermissionsError('HCA 的回覆讀不懂', 'bad_reply') from error
    if not isinstance(data, dict):
        raise PermissionsError('HCA 的回覆讀不懂', 'bad_reply')
    if data.get('type') == ERROR:
        code = data.get('code') if isinstance(data.get('code'), str) else 'refused'
        message = data.get('error') if isinstance(data.get('error'), str) else 'HCA 不接受這次修改'
        raise PermissionsError(message, code)
    if data.get('history', ...) is None:
        del data['history']
    entries = data.get('items'), data.get('history', [])
    if data.get('type') != STATE or not all(isinstance(entry, list) for entry in entries) \
            or not all(isinstance(item, dict) and isinstance(item.get('id'), str)
                       and isinstance(item.get('enabled'), bool) for item in entries[0] + entries[1]):
        raise PermissionsError('HCA 的回覆不是權限清單', 'bad_reply')
    return {key: value for key, value in data.items() if key not in ('type', 'v')}


def ask(client, hca, body, *, timeout=TIMEOUT, poll=10.0):
    """Send `body` (from get_body or set_body) to `hca` and return the state it answers with. Raises
    TimeoutError if no answer comes in time, PermissionsError if the HCA refuses or its answer cannot
    be used (for one the client refused, with the client's reason).

    Only a reply sealed by `hca` under the id that follows from the request is taken, as in compute.ask."""
    sent = client.send(hca, body)
    reply_id = Envelope.reply_to(sent.message_id, hca, client.name, b'').id
    deadline = time.monotonic() + timeout
    while (remaining := deadline - time.monotonic()) > 0:
        for envelope in client.receive(wait=min(poll, remaining), only=[reply_id]):
            if envelope.sender == hca:
                client.ack(envelope)
                return read_reply(envelope.body)
        for refused in client.refused:
            if refused['id'] == reply_id:
                raise PermissionsError(f'HCA 有回，但回覆不能用：{refused["reason"]}', 'bad_reply')
    raise TimeoutError(f'no reply from {hca} within {timeout:g}s (request {sent.id})')
