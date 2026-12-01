import importlib.util
import json
import threading
import time
from pathlib import Path

import pytest
from support import Accounts

from cloudyfami_portal import Relay
from cloudyfami_portal.envelope import Category, Source
from cloudyfami_portal.home_gate import HomeGate
from cloudyfami_portal.http_link import HttpLink

spec = importlib.util.spec_from_file_location('hca_stub', Path(__file__).resolve().parents[1] / 'examples/hca_stub.py')
hca_stub = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hca_stub)


@pytest.fixture
def portal(tmp_path):
    relay, accounts = Relay(tmp_path / 'portal.sqlite3'), Accounts(tmp_path / 'portal.sqlite3')
    link = HttpLink(relay, registry=accounts.registry).start()
    accounts.url = link.url
    stop = threading.Event()
    accounts.token('hca-替身', hca=True)
    gate = HomeGate(tmp_path / 'gate.sqlite3', version=hca_stub.VERSION)
    gate.set_member('甲')
    for category in Category:
        gate.grant('openclaw', category, hca_stub.PURPOSE, time.time() + 3600, subjects={'甲'}, consented_by={'甲'})
    client = accounts.client('hca-替身')
    worker = threading.Thread(target=hca_stub.run, args=(client, gate.for_hca(client), stop, 1.0))
    worker.start()
    yield accounts
    stop.set()
    worker.join(timeout=30)
    gate.close()
    link.stop()
    relay.close()
    accounts.close()


def ask(portal, question, *, labelled=False):
    agent = portal.client('openclaw')
    agent.send('hca-替身', question)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        for envelope in agent.receive(wait=1):
            agent.ack(envelope)
            return (json.loads(envelope.body), envelope.label) if labelled else json.loads(envelope.body)
    raise AssertionError(f'no answer from the stand-in; refused: {list(agent.refused)}')


def test_the_stand_in_answers_with_labelled_synthetic_facts(portal):
    reply = ask(portal, '今天的摘要是什麼？')
    assert reply['synthetic'] == hca_stub.SYNTHETIC and reply['topic'] == '今日摘要'
    assert {fact['source'] for fact in reply['facts']} <= {'感測', '人的陳述', 'HCA 推測'}


def test_the_stand_in_labels_each_answer_with_its_category_and_weakest_source(portal):
    _, label = ask(portal, '今天的摘要是什麼？', labelled=True)
    assert label.category is Category.EVENT_SUMMARY and label.provenance.source is Source.INFERRED
    assert label.provenance.version == hca_stub.VERSION
    _, label = ask(portal, '雷達還在線嗎？', labelled=True)
    assert label.category is Category.DEVICE_STATUS and label.provenance.source is Source.SENSED


def test_the_stand_in_says_it_does_not_know_instead_of_guessing(portal):
    reply = ask(portal, '明天會下雨嗎？')
    assert reply['topic'] == '不知道'


def test_every_answer_marks_guesses_as_guesses():
    for keywords, _ in hca_stub.ANSWERS:
        for fact in hca_stub.answer(keywords[0])['facts']:
            assert fact['source'] in ('感測', '人的陳述', 'HCA 推測')
