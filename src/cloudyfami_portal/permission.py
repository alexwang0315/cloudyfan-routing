"""Messaging permission (ADR 0039, decision 2, rule 2, first layer; #98): whether two clients may
exchange any message at all.

Clients of the same household (`customer`) message freely. Across households both sides must have
consented to the other, like adding a friend; either side withdrawing ends it. An external agent, one
Cloudyfami does not run, cannot get a consent across households yet. A Cloudyfami platform service such
as `mrc` is reachable by everyone and may answer anyone.

`permitted` is the whole rule. It is pure: the registry looks the parties and consents up and hands
them in. Research mode (#104) plugs in here.
"""
from dataclasses import dataclass

from .envelope import check_name

SERVICE = 'service'
SAME_HOUSEHOLD = 'same_household'
MUTUAL = 'mutual'
EXTERNAL = 'external'
NO_CONSENT = 'no_consent'
UNKNOWN = 'unknown'
I_ASKED = 'i_asked'
ASKED_ME = 'asked_me'


@dataclass(frozen=True)
class Party:
    """A client as the rule sees it. A `customer` of None is no household yet: it shares one with nobody."""
    name: str
    customer: str | None
    external: bool = False
    service: bool = False

    def to_json(self):
        return {'name': self.name, 'customer': self.customer, 'external': self.external, 'service': self.service}

    @classmethod
    def from_json(cls, data):
        """A Party from `to_json`'s shape, as another portal sent it. Raises KeyError, TypeError or
        ValueError if it is not one."""
        check_name('name', data['name'])
        if data['customer'] is not None:
            check_name('customer', data['customer'])
        if not isinstance(data['external'], bool) or not isinstance(data['service'], bool):
            raise TypeError('external and service must be true or false')
        return cls(data['name'], data['customer'], data['external'], data['service'])


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    reason: str
    explanation: str


class Refused(Exception):
    """The rule does not let these two clients message each other, or link up."""

    def __init__(self, verdict):
        super().__init__(verdict.explanation)
        self.verdict = verdict


def permitted(sender, recipient, consents):
    """May `sender` message `recipient`? Both are Parties; `consents` holds (granter, peer) pairs.

    The rule is symmetric: if one may message the other, the other may answer."""
    s, r = sender, recipient
    if s.service or r.service:
        return Verdict(True, SERVICE, '平台服務誰都能互傳')
    if s.name == r.name or (s.customer is not None and s.customer == r.customer):
        return Verdict(True, SAME_HOUSEHOLD, '同一戶，可以互傳')
    if s.external or r.external:
        agent = s.name if s.external else r.name
        return Verdict(False, EXTERNAL, f'{agent} 是外部代理，目前只能和自己同一戶的成員互傳訊息')
    missing = [granter for granter, peer in ((s.name, r.name), (r.name, s.name)) if (granter, peer) not in consents]
    if not missing:
        return Verdict(True, MUTUAL, '雙方都同意了，可以互傳')
    return Verdict(False, NO_CONSENT, f'{s.name} 和 {r.name} 不同戶，要雙方都同意才能互傳；'
                                      f'還沒同意的是 {"、".join(missing)}')


def relation(client, peer, consents):
    """How `client` stands with `peer`: the reason they may message each other, I_ASKED or ASKED_ME
    while only one side consented, or None."""
    verdict = permitted(client, peer, consents)
    if verdict.allowed:
        return verdict.reason
    if verdict.reason == NO_CONSENT:
        if (client.name, peer.name) in consents:
            return I_ASKED
        if (peer.name, client.name) in consents:
            return ASKED_ME
    return None


RELATION_TEXT = {
    SAME_HOUSEHOLD: '同一戶，本來就能互傳',
    SERVICE: '平台服務，本來就能互傳',
    MUTUAL: '雙方都同意了，可以互傳',
    I_ASKED: '你已同意，等對方也同意後就能互傳',
    ASKED_ME: '對方已同意，你也同意後就能互傳',
    None: '雙方都還沒同意，不能互傳',
}
