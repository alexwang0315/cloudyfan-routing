import sqlite3

import pytest

from cloudyfami_portal.envelope import Kind
from cloudyfami_portal.identity import TOKEN_PREFIX, Registry, RegistryError, _digest
from cloudyfami_portal.permission import Party, Refused, permitted, relation

HOME_A, HOME_B = Party('甲', '甲家'), Party('乙', '乙家')
SAME_HOUSE = Party('甲2', '甲家')
NO_HOUSE, NO_HOUSE_2 = Party('流浪', None), Party('流浪2', None)
AGENT_A, AGENT_B = Party('甲代理', '甲家', external=True), Party('乙代理', '乙家', external=True)
MRC = Party('mrc', None, service=True)
BOTH = {('甲', '乙'), ('乙', '甲')}


@pytest.mark.parametrize(('sender', 'recipient', 'consents', 'allowed', 'reason'), [
    (HOME_A, SAME_HOUSE, set(), True, 'same_household'),
    (HOME_A, HOME_A, set(), True, 'same_household'),
    (AGENT_A, HOME_A, set(), True, 'same_household'),
    (HOME_A, HOME_B, set(), False, 'no_consent'),
    (HOME_A, HOME_B, {('甲', '乙')}, False, 'no_consent'),
    (HOME_A, HOME_B, {('乙', '甲')}, False, 'no_consent'),
    (HOME_A, HOME_B, BOTH, True, 'mutual'),
    (HOME_B, HOME_A, BOTH, True, 'mutual'),
    (NO_HOUSE, NO_HOUSE_2, set(), False, 'no_consent'),
    (NO_HOUSE, NO_HOUSE_2, {('流浪', '流浪2'), ('流浪2', '流浪')}, True, 'mutual'),
    (AGENT_A, HOME_B, {('甲代理', '乙'), ('乙', '甲代理')}, False, 'external'),
    (HOME_B, AGENT_A, {('甲代理', '乙'), ('乙', '甲代理')}, False, 'external'),
    (AGENT_A, AGENT_B, set(), False, 'external'),
    (HOME_A, MRC, set(), True, 'service'),
    (MRC, HOME_B, set(), True, 'service'),
    (AGENT_B, MRC, set(), True, 'service'),
    (NO_HOUSE, MRC, set(), True, 'service'),
])
def test_the_rule(sender, recipient, consents, allowed, reason):
    verdict = permitted(sender, recipient, consents)
    assert (verdict.allowed, verdict.reason) == (allowed, reason)
    assert permitted(recipient, sender, consents).allowed == allowed


def test_a_refusal_names_who_has_not_consented_yet():
    assert '還沒同意的是 乙' in permitted(HOME_A, HOME_B, {('甲', '乙')}).explanation
    assert '甲代理 是外部代理' in permitted(HOME_B, AGENT_A, set()).explanation


def test_relation_shows_pending_consents_from_each_side():
    assert relation(HOME_A, HOME_B, {('甲', '乙')}) == 'i_asked'
    assert relation(HOME_A, HOME_B, {('乙', '甲')}) == 'asked_me'
    assert relation(HOME_A, HOME_B, set()) is None
    assert relation(HOME_A, AGENT_B, {('乙代理', '甲')}) is None


@pytest.fixture
def registry(tmp_path):
    made = Registry(tmp_path / 'portal.sqlite3')
    yield made
    made.close()


def test_consents_are_given_withdrawn_and_listed(registry):
    for name, customer in (('甲', '甲家'), ('甲2', '甲家'), ('乙', '乙家'), ('丙', '丙家')):
        registry.add(name, 'client', customer=customer)
    registry.add('mrc', 'client', service=True)
    registry.add('甲基地', 'base')
    assert registry.consent('甲', '乙') == 'i_asked'
    assert registry.consent('甲', '乙') == 'i_asked'
    registry.consent('丙', '甲')
    assert registry.contacts('甲') == {
        'client': '甲', 'household': '甲家', 'asked_me': ['丙'], 'i_asked': ['乙'],
        'contacts': [{'name': 'mrc', 'reason': 'service'}, {'name': '甲2', 'reason': 'same_household'}]}
    assert registry.consent('乙', '甲') == 'mutual'
    assert registry.permission('甲', '乙').allowed and registry.permission('乙', '甲').allowed
    assert registry.withdraw('乙', '甲') == 'asked_me'
    assert not registry.permission('甲', '乙').allowed
    assert registry.consent('甲', '甲2') == 'same_household'
    assert registry.consent('甲', 'mrc') == 'service'


def test_consents_refused_for_unknown_peers_oneself_and_external_agents(registry):
    registry.add('甲', 'client', customer='甲家')
    registry.add('乙', 'client', customer='乙家')
    registry.add('甲代理', 'client', customer='甲家', external=True)
    registry.add('甲基地', 'base')
    for peer in ('nobody', '甲', '甲基地'):
        with pytest.raises(RegistryError):
            registry.consent('甲', peer)
    for client, peer in (('甲代理', '乙'), ('乙', '甲代理')):
        with pytest.raises(Refused):
            registry.consent(client, peer)
    assert registry.consent('甲代理', '甲') == 'same_household'
    assert registry.own_consents() == {('甲代理', '甲')}


def test_unknown_names_are_refused_and_a_base_says_its_copy_may_be_behind(tmp_path, registry):
    registry.add('甲', 'client', customer='甲家')
    verdict = registry.permission('甲', 'nobody')
    assert (verdict.allowed, verdict.reason) == (False, 'unknown') and '沒有登記' in verdict.explanation
    at_base = Registry(tmp_path / 'base.sqlite3', at_base=True)
    try:
        at_base.add('甲', 'client', customer='甲家')
        assert '還沒從雲端同步' in at_base.permission('甲', 'nobody').explanation
    finally:
        at_base.close()


def test_flags_and_households_are_checked(registry):
    with pytest.raises(RegistryError):
        registry.add('mrc', 'client', external=True, service=True)
    with pytest.raises(RegistryError):
        registry.add('甲基地', 'base', service=True)
    with pytest.raises(ValueError):
        registry.add('甲', 'client', customer='a/b')
    registry.add('甲', 'client')
    assert registry.get('甲').customer is None
    assert registry.set('甲', customer='甲家', external=True).party == Party('甲', '甲家', external=True)
    with pytest.raises(RegistryError):
        registry.set('甲', service=True)
    assert registry.set('甲', external=False, service=True).party == Party('甲', '甲家', service=True)
    with pytest.raises(RegistryError):
        registry.set('甲', hca=True)
    assert registry.set('甲', service=False, hca=True).party == Party('甲', '甲家', hca=True)
    with pytest.raises(RegistryError):
        registry.add('乙', 'client', external=True, hca=True)
    with pytest.raises(RegistryError):
        registry.add('甲基地', 'base', hca=True)


def test_a_base_decides_its_own_clients_from_its_registry_and_others_from_its_copy(tmp_path):
    at_base = Registry(tmp_path / 'base.sqlite3', at_base=True)
    try:
        at_base.add('alice', 'client', customer='甲家')
        at_base.replace_cloud_copy(
            [Party('alice', '別家'), Party('bob', '乙家', hca=True), Party('mrc', None, service=True)],
            {('bob', 'alice'), ('alice', 'bob')})
        assert at_base.party('alice') == Party('alice', '甲家')
        assert at_base.party('bob').hca and at_base.permission('bob', 'alice', Kind.TRANSFER).reason == 'hca_file'
        assert at_base.contacts('alice')['asked_me'] == ['bob']
        assert not at_base.permission('alice', 'bob').allowed
        at_base.consent('alice', 'bob')
        assert at_base.permission('alice', 'bob').reason == 'mutual'
        at_base.replace_cloud_copy([Party('bob', '乙家')], set())
        assert at_base.permission('alice', 'bob').reason == 'no_consent'
        assert at_base.permission('alice', 'mrc').reason == 'unknown'
    finally:
        at_base.close()


OLD_PRINCIPALS = '''
CREATE TABLE principals (
    name TEXT PRIMARY KEY,
    role TEXT NOT NULL,
    home TEXT,
    token_sha256 TEXT UNIQUE,
    disabled INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    rotated_at REAL
)
'''


def test_a_database_from_before_permissions_gains_the_columns_and_keeps_its_tokens(tmp_path):
    db, token = tmp_path / 'old.sqlite3', TOKEN_PREFIX + 'old-token'
    with sqlite3.connect(db) as old:
        old.execute(OLD_PRINCIPALS)
        old.execute("INSERT INTO principals (name, role, token_sha256, created_at) VALUES ('甲', 'client', ?, 0)",
                    (_digest(token),))
    old.close()
    first, second = Registry(db), Registry(db)
    try:
        assert first.authenticate(token).name == '甲'
        assert first.party('甲') == Party('甲', None)
        assert first.set('甲', customer='甲家').customer == '甲家'
        assert second.get('甲').customer == '甲家'
    finally:
        first.close()
        second.close()


def test_a_base_copy_from_before_hca_flags_gains_the_column(tmp_path):
    db = tmp_path / 'base.sqlite3'
    with sqlite3.connect(db) as old:
        old.execute('CREATE TABLE cloud_clients (name TEXT PRIMARY KEY, customer TEXT, external INTEGER NOT NULL,'
                    ' service INTEGER NOT NULL)')
        old.execute("INSERT INTO cloud_clients VALUES ('bob', '乙家', 0, 0)")
    old.close()
    at_base = Registry(db, at_base=True)
    try:
        assert at_base.party('bob') == Party('bob', '乙家')
        at_base.replace_cloud_copy([Party('bob', '乙家', hca=True)], set())
        assert at_base.party('bob').hca
    finally:
        at_base.close()
