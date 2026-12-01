import pytest

from cloudyfami_portal.envelope import EnvelopeError
from cloudyfami_portal.identity import Action, NotAllowed, Registry, RegistryError, Role


@pytest.fixture
def registry(tmp_path):
    made = Registry(tmp_path / 'portal.sqlite3')
    yield made
    made.close()


def test_a_token_identifies_its_principal_and_only_its_hash_is_stored(registry, tmp_path):
    token = registry.add('甲', Role.CLIENT)
    assert token.startswith('cfp_') and len(token) > 40
    assert registry.authenticate(token).name == '甲'
    assert registry.authenticate(token + 'x') is None and registry.authenticate('') is None
    assert token.encode() not in (tmp_path / 'portal.sqlite3').read_bytes()


def test_a_client_homed_at_a_base_gets_no_token(registry):
    assert registry.add('alice', 'client', home='甲基地') is None
    assert registry.get('alice').home == '甲基地'
    with pytest.raises(RegistryError):
        registry.rotate('alice')
    with pytest.raises(RegistryError):
        registry.add('甲基地', Role.BASE, home='乙基地')


def test_names_are_unique_and_checked_like_envelope_names(registry):
    registry.add('甲', Role.CLIENT)
    with pytest.raises(RegistryError, match='already registered'):
        registry.add('甲', Role.OPERATOR)
    with pytest.raises(EnvelopeError):
        registry.add('a/b', Role.CLIENT)
    with pytest.raises(ValueError):
        registry.add('乙', 'king')


def test_rotating_replaces_the_token_and_keeps_the_identity(registry):
    old = registry.add('甲', Role.CLIENT)
    new = registry.rotate('甲')
    assert registry.authenticate(old) is None
    assert registry.authenticate(new) == registry.get('甲')


def test_a_disabled_principal_cannot_authenticate_until_enabled(registry):
    token = registry.add('甲', Role.CLIENT)
    registry.disable('甲')
    assert registry.authenticate(token) is None and registry.get('甲').disabled
    registry.enable('甲')
    assert registry.authenticate(token).name == '甲'
    with pytest.raises(RegistryError):
        registry.disable('nobody')


def test_the_rules_follow_roles_and_homes(registry):
    for name, role, home in [('甲', 'client', None), ('乙', 'client', None), ('alice', 'client', '甲基地'),
                             ('甲基地', 'base', None), ('營運', 'operator', None)]:
        registry.add(name, role, home)
    p = {name: registry.get(name) for name in ('甲', '乙', 'alice', '甲基地', '營運')}

    def allowed(who, action, sender=None, recipient=None):
        try:
            registry.check(p[who], action, sender=sender, recipient=recipient)
            return True
        except NotAllowed:
            return False

    assert allowed('甲', Action.SUBMIT, '甲', '乙') and not allowed('甲', Action.SUBMIT, '乙', '甲')
    assert allowed('甲基地', Action.SUBMIT, '乙', '甲') and not allowed('營運', Action.SUBMIT, '營運', '甲')
    assert allowed('乙', Action.COLLECT, recipient='乙') and not allowed('甲', Action.COLLECT, recipient='乙')
    assert allowed('甲基地', Action.COLLECT, recipient='alice') and not allowed('甲基地', Action.COLLECT, recipient='乙')
    assert allowed('甲', Action.READ, '乙', '甲') and not allowed('甲', Action.READ, '乙', 'alice')
    assert allowed('營運', Action.READ, '乙', 'alice') and allowed('甲基地', Action.READ, '乙', 'alice')
    assert allowed('甲', Action.UPLOAD, '甲', '乙') and not allowed('乙', Action.UPLOAD, '甲', '乙')
    assert allowed('甲基地', Action.UPLOAD, '乙', '甲')
    assert allowed('營運', Action.OPERATE) and not any(allowed(who, Action.OPERATE) for who in ('甲', '甲基地'))
