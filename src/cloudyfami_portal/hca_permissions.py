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
"""
import json
from dataclasses import dataclass

from . import compute

GET = 'cloudyfami.hca.permissions.get'
SET = 'cloudyfami.hca.permissions.set'
STATE = 'cloudyfami.hca.permissions.state'
ERROR = 'cloudyfami.hca.permissions.error'
VERSION = 1
TIMEOUT = 30.0
MAX_NOTE = 500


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


def set_body(changes, by=None):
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
    return _body(SET, changes=checked, **({} if by is None else {'by': by.strip()}))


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
    if data.get('type') != STATE or not isinstance(data.get('items'), list) \
            or not all(isinstance(item, dict) and isinstance(item.get('id'), str) for item in data['items']):
        raise PermissionsError('HCA 的回覆不是權限清單', 'bad_reply')
    return {key: value for key, value in data.items() if key not in ('type', 'v')}


@dataclass(frozen=True)
class _Request:
    body: bytes

    def to_body(self):
        return self.body


class _State:
    from_body = staticmethod(read_reply)


def ask(client, hca, body, *, timeout=TIMEOUT):
    """Send `body` (from get_body or set_body) to `hca` and return the state it answers with. Raises
    TimeoutError if no answer comes in time, PermissionsError if the HCA refuses."""
    return compute._ask(client, hca, _Request(body), _State, timeout=timeout, poll=min(timeout, 10.0))
