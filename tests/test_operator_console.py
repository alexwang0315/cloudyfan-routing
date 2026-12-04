"""The operator console (#113): issue and manage tokens on this computer only, never on the platform."""
import json
import threading
from urllib import error, request

import pytest

from cloudyfami_portal.identity import Registry
from cloudyfami_portal.operator_console import CHANGE_HEADER, OperatorConsole


@pytest.fixture
def db(tmp_path):
    return tmp_path / 'portal.sqlite3'


@pytest.fixture
def console(db):
    server = OperatorConsole(db, port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()


def call(console, method, path, body=None, headers=None):
    sent = {CHANGE_HEADER: console.secret, **({'Content-Type': 'application/json'} if method == 'POST' else {})}
    sent.update(headers or {})
    data = json.dumps(body or {}).encode() if method == 'POST' else None
    try:
        with request.urlopen(request.Request(console.url.rstrip('/') + path, data=data, method=method,
                                             headers=sent)) as response:
            return response.status, json.loads(response.read())
    except error.HTTPError as refused:
        body = refused.read()
        return refused.code, json.loads(body) if refused.headers.get_content_type() == 'application/json' else body


def test_a_token_issued_here_lets_its_holder_in_and_only_it(console, db):
    status, issued = call(console, 'POST', '/api/people', {'name': '家人-電腦', 'household': '研究者家'})
    assert status == 200 and issued['token'].startswith('cfp_')
    registry = Registry(db)
    assert registry.authenticate(issued['token']).name == '家人-電腦'
    assert registry.get('家人-電腦').customer == '研究者家'
    status, listing = call(console, 'GET', '/api/people')
    assert [person['name'] for person in listing['people']] == ['家人-電腦']
    assert 'token' not in json.dumps(listing)
    registry.close()


def test_a_new_token_ends_the_old_one(console, db):
    first = call(console, 'POST', '/api/people', {'name': '阿嬤', 'household': '王家'})[1]['token']
    second = call(console, 'POST', '/api/people/%E9%98%BF%E5%AC%A4/token')[1]['token']
    registry = Registry(db)
    assert registry.authenticate(first) is None and registry.authenticate(second).name == '阿嬤'
    registry.close()


def test_disable_enable_and_household(console, db):
    token = call(console, 'POST', '/api/people', {'name': '阿嬤', 'household': '王家'})[1]['token']
    assert call(console, 'POST', '/api/people/%E9%98%BF%E5%AC%A4/disable')[0] == 200
    registry = Registry(db)
    assert registry.authenticate(token) is None
    call(console, 'POST', '/api/people/%E9%98%BF%E5%AC%A4/enable')
    call(console, 'POST', '/api/people/%E9%98%BF%E5%AC%A4/household', {'household': '李家'})
    assert registry.authenticate(token).customer == '李家'
    registry.close()


def test_mistakes_come_back_in_plain_words(console):
    call(console, 'POST', '/api/people', {'name': '阿嬤', 'household': '王家'})
    assert call(console, 'POST', '/api/people', {'name': '阿嬤'}) == (400, {'error': '「阿嬤」已經登記過了'})
    assert call(console, 'POST', '/api/people/%E6%B2%92%E6%9C%89/token') == (400, {'error': '沒有登記「沒有」'})
    assert call(console, 'POST', '/api/people', {'name': 'a/b'})[1] == {'error': '名稱不能有「/」或控制字元'}
    assert call(console, 'POST', '/api/people', {'name': ''})[1] == {'error': '請填名稱'}


def test_nothing_is_read_or_changed_without_the_secret(console, db):
    """Other programs on this computer reach 127.0.0.1 too; a web page elsewhere cannot send the header
    without a preflight this server never grants."""
    call(console, 'POST', '/api/people', {'name': '阿嬤', 'household': '王家'})
    for wrong in ('', '1', console.secret[:-1] + '?'):
        assert call(console, 'POST', '/api/people', {'name': '冒名'}, {CHANGE_HEADER: wrong})[0] == 403
        assert call(console, 'GET', '/api/people', headers={CHANGE_HEADER: wrong})[0] == 403
        assert call(console, 'POST', '/api/people/%E9%98%BF%E5%AC%A4/token', headers={CHANGE_HEADER: wrong})[0] == 403
    assert call(console, 'OPTIONS', '/api/people')[0] == 501
    assert Registry(db).get('冒名') is None


def test_it_answers_only_to_its_own_address(console):
    """A name that resolves here (DNS rebinding) is not this console's own address."""
    assert call(console, 'GET', '/api/people', headers={'Host': 'evil.example'})[0] == 421
    assert call(console, 'POST', '/api/people', {'name': 'x'}, {'Host': 'evil.example'})[0] == 421


def test_it_listens_on_this_computer_alone(console):
    assert console.url.startswith('http://127.0.0.1:')
    assert console.private_url == f'{console.url}#{console.secret}' and len(console.secret) >= 32


def test_the_page_loads_nothing_from_elsewhere(console):
    with request.urlopen(console.url) as response:
        page = response.read().decode()
        policy = response.headers['Content-Security-Policy']
    assert "connect-src 'self'" in policy and "default-src 'none'" in policy
    for where in ('<script src', '<img src', '<link', 'https://'):
        assert where not in page


def test_families_devices_and_invites_are_managed_here(console, db):
    call(console, 'POST', '/api/people', {'name': '爸爸', 'household': '王家'})
    assert call(console, 'POST', '/api/families', {'name': '王家族'}) == (200, {'families': ['王家族']})
    assert call(console, 'POST', '/api/people/%E7%88%B8%E7%88%B8/family', {'family': '王家族', 'title': '爸爸'})[0] == 200
    [person] = call(console, 'GET', '/api/people')[1]['people']
    assert (person['family'], person['title'], person['devices']) == ('王家族', '爸爸', 1)
    status, issued = call(console, 'POST', '/api/people/%E7%88%B8%E7%88%B8/invite', {'long': True})
    assert status == 200 and len(issued['code']) == 8
    registry = Registry(db)
    _, token = registry.devices.redeem(issued['code'], '新手機')
    [first, second] = call(console, 'GET', '/api/people/%E7%88%B8%E7%88%B8/devices')[1]['devices']
    assert second['label'] == '新手機' and second['how'] == 'invite'
    assert call(console, 'POST', f'/api/people/%E7%88%B8%E7%88%B8/devices/{first["id"]}/remove')[0] == 200
    assert registry.authenticate(token).name == '爸爸'
    status, body = call(console, 'POST', '/api/people/%E7%88%B8%E7%88%B8/family', {'family': '沒有這個家族'})
    assert status == 400 and '請先建立' in body['error']
    registry.close()


def test_the_operator_page_asks_nothing_in_a_browser_pop_up_box():
    """window.prompt is blocked in some browsers, the app's built-in one among them (2026-12-04)."""
    from cloudyfami_portal.operator_console import PAGE
    assert 'prompt(' not in PAGE.read_text(encoding='utf-8')
