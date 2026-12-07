"""A page left open from an earlier version can tell (2026-12-07): /home carries its build, and GET /v1/build,
open to anyone, says which build is current."""
import json
import re
from urllib import request

from cloudyfami_portal import Relay
from cloudyfami_portal.http_link import HOME, HttpLink, page_build, page_bytes
from cloudyfami_portal.identity import Registry


def test_the_home_page_carries_the_build_the_platform_says_is_current(tmp_path):
    db = tmp_path / 'portal.sqlite3'
    relay, registry = Relay(db), Registry(db)
    link = HttpLink(relay, registry=registry).start()
    try:
        page = request.urlopen(link.url + '/home').read().decode('utf-8')
        current = json.loads(request.urlopen(link.url + '/v1/build').read())
    finally:
        link.stop()
        relay.close()
    carried = re.search(r'<meta name="cloudyfami-build" content="([0-9a-f]{12})">', page).group(1)
    assert current == {'home': carried} and carried == page_build(HOME)
    assert '{{BUILD}}' not in page


def test_the_build_changes_with_the_page(tmp_path):
    page = tmp_path / 'page.html'
    page.write_text('<meta name="cloudyfami-build" content="{{BUILD}}">一', encoding='utf-8')
    before = page_build(page)
    assert before.encode() in page_bytes(page)
    page.write_text('<meta name="cloudyfami-build" content="{{BUILD}}">二', encoding='utf-8')
    assert page_build(page) != before and re.fullmatch(r'[0-9a-f]{12}', before)
