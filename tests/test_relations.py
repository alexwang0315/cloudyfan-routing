"""How a sender stands to the one asking (ADR 0045), the question an HCA asks before taking a request relayed
from another household (ADR 0049): same household, same family, a bonded family, or someone else."""
from urllib.parse import urlencode

import pytest
from test_bonds import api, portal  # noqa: F401  (the fixture: 王家族, 林家族, 陳家族)

from cloudyfami_portal.http_link import PortalError


@pytest.fixture
def families(portal):  # noqa: F811
    for name, household in (('王阿公', '王老家'), ('hca-王老家', '王老家'), ('hca-王家', '王家')):
        portal.token(name, customer=household)
        portal.registry.place(name, family='王家族')
    portal.registry.place('王阿公', title='爸')
    portal.token('mrc', customer=None, service=True)
    portal.token('路人', customer='路人家')
    return portal


def by_name(relations):
    return {item['name']: item for item in relations}


def test_an_hca_learns_who_its_family_is_and_where_they_live(families):
    query = urlencode([('with', name) for name in ('hca-王家', '王阿公', 'hca-王老家')])
    reply = api(families, 'hca-王老家', 'GET', f'/v1/relations?{query}')
    assert reply['me'] == {'name': 'hca-王老家', 'family': '王家族', 'household': '王老家'}
    found = by_name(reply['relations'])
    assert found['hca-王家'] == {'name': 'hca-王家', 'hca': True, 'relation': 'family', 'family': '王家族',
                                'household': '王家', 'title': None, 'external': False}
    assert found['王阿公']['relation'] == 'household' and found['王阿公']['title'] == '爸'
    assert found['hca-王老家']['relation'] == 'self'


def test_a_bonded_family_is_known_and_strangers_only_by_name(families):
    asked = api(families, '王先生', 'POST', '/v1/bonds', {'with': '林小姐'})
    found = by_name(families.client('hca-王家').relations('林小姐', '陳一', 'mrc', '沒有這個人'))
    assert found['林小姐']['relation'] == 'other' and set(found['林小姐']) == {'name', 'hca', 'relation'}
    api(families, '林小姐', 'POST', f'/v1/bonds/{asked["id"]}/accept')
    found = by_name(families.client('hca-王家').relations('林小姐', '陳一', 'mrc', '沒有這個人'))
    assert found['林小姐']['relation'] == 'bonded' and found['林小姐']['household'] == '林家'
    assert found['陳一'] == {'name': '陳一', 'hca': False, 'relation': 'other'}
    assert found['mrc'] == {'name': 'mrc', 'hca': False, 'relation': 'service'}
    assert found['沒有這個人'] == {'name': '沒有這個人', 'relation': 'unknown'}


def test_a_switched_off_client_looks_unknown(families):
    families.registry.disable('王阿公')
    [found] = families.client('hca-王家').relations('王阿公')
    assert found == {'name': '王阿公', 'relation': 'unknown'}


def test_the_question_must_name_someone_and_not_too_many(families):
    with pytest.raises(PortalError, match="1 to 50"):
        api(families, 'hca-王家', 'GET', '/v1/relations')
    with pytest.raises(PortalError, match="1 to 50"):
        families.client('hca-王家').relations(*[f'人{index}' for index in range(51)])
