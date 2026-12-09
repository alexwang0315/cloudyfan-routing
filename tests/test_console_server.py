"""The console served from the user's own computer (#107): the platform answers its requests but
cannot change its code."""
import re
import subprocess
import sys
import threading
from urllib import error, request

import pytest
from support import Accounts, clean_env, free_port

from cloudyfami_portal import Relay
from cloudyfami_portal.console_server import ConsoleServer, PlatformUrlError, page, platform_origin
from cloudyfami_portal.http_link import CLIENT, CONSOLE, HOME, HttpLink, page_bytes


@pytest.fixture
def platform(tmp_path):
    relay, accounts = Relay(tmp_path / 'portal.sqlite3'), Accounts(tmp_path / 'portal.sqlite3')
    link = HttpLink(relay, registry=accounts.registry, console_origins=['https://console.example']).start()
    accounts.url = link.url
    yield accounts
    link.stop()
    relay.close()
    accounts.close()


@pytest.fixture
def console(platform):
    server = ConsoleServer(platform.url + '/', port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()


def fetch(url, method='GET', headers=None):
    try:
        with request.urlopen(request.Request(url, method=method, headers=headers or {})) as response:
            return response.status, response.headers, response.read()
    except error.HTTPError as refused:
        return refused.code, refused.headers, refused.read()


def test_the_page_is_the_installed_one_told_which_platform_to_use(platform, console):
    for path in ('', 'console'):
        status, headers, body = fetch(console.url + path)
        assert status == 200
        meta = f'<meta name="cloudyfami-platform" content="{platform.url}">'.encode()
        assert body == page_bytes(CONSOLE).replace(b'<head>', b'<head>\n' + meta, 1)
        policy = headers['Content-Security-Policy']
        assert f'connect-src {platform.url};' in policy and "default-src 'none'" in policy
    assert fetch(console.url + 'v1/clients')[0] == 404


def test_the_household_page_is_installed_too(platform, console):
    status, headers, body = fetch(console.url + 'home')
    meta = f'<meta name="cloudyfami-platform" content="{platform.url}">'.encode()
    assert status == 200 and body == page_bytes(HOME).replace(b'<head>', b'<head>\n' + meta, 1)
    assert f'connect-src {platform.url};' in headers['Content-Security-Policy']


@pytest.mark.parametrize('source', [CONSOLE, HOME])
def test_each_page_is_one_file_with_the_shared_code_put_in(source):
    served = page_bytes(source).decode('utf-8')
    assert '/*{{CLIENT}}*/' not in served and CLIENT.read_text(encoding='utf-8') in served
    assert served.count('async function sealBody(') == 1


@pytest.mark.parametrize('source', [CONSOLE, HOME])
def test_the_page_loads_nothing_and_runs_nothing_from_elsewhere(source):
    text = page_bytes(source).decode('utf-8')
    for where in ('<script src', '<img src', '<iframe', 'import('):
        assert where not in text
    # Only the home-screen manifest and icon (2026-12-10), from the site the page came from; the console
    # server's policy (default-src 'none') leaves them unloaded, which costs nothing there.
    links = re.findall(r'<link[^>]*>', text)
    assert all(re.fullmatch(r'<link rel="(manifest|apple-touch-icon)" href="/[\w.-]+">', link) for link in links), links


@pytest.mark.parametrize('url', ['javascript:alert(1)', 'file:///etc/passwd', 'https://', 'https://p.example/?x=1',
                                 'https://user:pw@p.example', 'https://p.example/#x', 'https://p.example/a"><script',
                                 'https://p.example script-src https://evil', 'https://p.example;script-src *',
                                 'https://p.example:abc', 'https://p.example:99999', "https://p.example/a'b",
                                 'https://[::1', 'https://h:²', 'https://h:٨٠', 'https://h:８０', 'http://[::1]:8790',
                                 'https://bücher.de', 'https://h%2e:1'])
def test_only_a_plain_http_or_https_platform_url_is_taken(url):
    """The origin goes into the page's Content-Security-Policy, and the URL into the page."""
    with pytest.raises(PlatformUrlError):
        platform_origin(url)


def test_the_platform_origin_is_lower_case_and_keeps_its_port_and_path():
    assert platform_origin('HTTPS://P.Example:8443/relay/') == 'https://p.example:8443'
    assert platform_origin('https://p.example:443') == 'https://p.example'
    assert platform_origin('http://p.example:080') == 'http://p.example'
    assert b'content="https://p.example:8443/relay"' in page('https://P.example:8443/relay/')


def test_what_the_browser_keeps_is_kept_per_platform():
    """One local console site may talk to several platforms; none may get another's token or keys."""
    text = page_bytes(CONSOLE).decode('utf-8') + page_bytes(HOME).decode('utf-8')
    for key in ('cloudyfami-keys', 'cloudyfami-pins', 'cloudyfami-acked', 'cloudyfami-me', 'cloudyfami-token'):
        assert f"'{key}'" not in text and f'`{key}:' not in text and f'`{key}${{STORE}}' in text
    assert '${STORE}:' not in text  # a name may hold ':', never '/'


@pytest.mark.parametrize('origin, allowed', [
    ('http://127.0.0.1:8791', True), ('http://localhost:9000', True), ('http://[::1]:8791', True),
    ('https://console.example', True), ('https://evil.example', False), ('http://127.0.0.1.evil.example', False),
    ('null', False)])
def test_the_platform_lets_only_the_local_console_and_named_origins_call_across_sites(platform, origin, allowed):
    status, headers, _ = fetch(platform.url + '/v1/clients', 'OPTIONS', {
        'Origin': origin, 'Access-Control-Request-Method': 'GET',
        'Access-Control-Request-Headers': 'authorization'})
    assert status == 204
    assert headers['Access-Control-Allow-Origin'] == (origin if allowed else None)
    assert (headers['Access-Control-Allow-Headers'] == 'Authorization, Content-Type') is allowed
    assert (headers['Access-Control-Allow-Methods'] == 'GET, POST, PUT, DELETE') is allowed
    token = platform.token('營運')
    status, headers, _ = fetch(platform.url + '/v1/clients', headers={'Origin': origin,
                                                                      'Authorization': f'Bearer {token}'})
    assert status == 200 and headers['Access-Control-Allow-Origin'] == (origin if allowed else None)
    assert 'Origin' in headers['Vary']


def test_a_malformed_preflight_is_answered_and_does_not_break_the_platform(platform):
    import http.client

    connection = http.client.HTTPConnection(platform.url.removeprefix('http://'))
    connection.putrequest('OPTIONS', '/v1/clients')
    connection.putheader('Origin', 'http://127.0.0.1:8791')
    connection.putheader('Content-Length', 'abc')
    connection.endheaders()
    assert connection.getresponse().status == 400
    connection.close()
    assert fetch(platform.url + '/health')[0] == 200


def test_a_call_across_sites_still_needs_a_token_and_the_platforms_own_page_is_not_shared(platform):
    status, headers, _ = fetch(platform.url + '/v1/clients', headers={'Origin': 'http://127.0.0.1:8791'})
    assert status == 401
    status, headers, _ = fetch(platform.url + '/console', headers={'Origin': 'http://127.0.0.1:8791'})
    assert status == 200 and headers['Access-Control-Allow-Origin'] is None


def test_the_console_command_refuses_a_bad_platform_url_and_serve_a_bad_origin(tmp_path):
    def run(*args):
        return subprocess.run([sys.executable, '-B', '-m', 'cloudyfami_portal', *args], check=False,
                              capture_output=True, text=True, timeout=30, env=clean_env())

    refused = run('console', '--platform', 'javascript:alert(1)', '--port', str(free_port()))
    assert refused.returncode != 0 and 'platform URL' in refused.stderr and 'Traceback' not in refused.stderr
    refused = run('serve', '--db', str(tmp_path / 'p.sqlite3'), '--port', str(free_port()),
                  '--console-origin', 'https://console.example/x')
    assert refused.returncode != 0 and '--console-origin' in refused.stderr and 'Traceback' not in refused.stderr
