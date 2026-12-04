"""Messaging permission (ADR 0039, decision 2, rule 2, first layer; #98): whether two clients may
exchange any message at all.

Clients of the same household (`customer`) message freely. Across households both sides must have
consented to the other, like adding a friend; either side withdrawing ends it. An external agent, one
Cloudyfami does not run, cannot get a consent across households yet. A Cloudyfami platform service such
as `mrc` is reachable by everyone and may answer anyone. A household's HCA sends no files at all (#99).

Research mode (#104, ADR 0039 decision 2, rule 14): the researcher's own clients keep phase 1's
openness among themselves (any of them may send anything, files included, to any other), and between
a research client and any other client nothing passes, either way.

Phase one open (#129, ADR 0043): while the operator switches it on, every registered client may send
anything to every other, across households and the research boundary, HCA files included. Tokens and
end-to-end encryption still hold: an unregistered or disabled client is refused before this rule.

`permitted` is the whole rule. It is pure: the registry looks the parties and consents up and hands
them in.
"""
from dataclasses import dataclass

from .envelope import FILE_KINDS, check_name

SERVICE = 'service'
SAME_HOUSEHOLD = 'same_household'
MUTUAL = 'mutual'
EXTERNAL = 'external'
NO_CONSENT = 'no_consent'
UNKNOWN = 'unknown'
HCA_FILE = 'hca_file'
RESEARCH = 'research'
RESEARCH_BOUNDARY = 'research_boundary'
DISABLED = 'disabled'
PHASE_ONE_OPEN = 'phase_one_open'
SAME_FAMILY = 'same_family'
BONDED = 'bonded'
I_ASKED = 'i_asked'
ASKED_ME = 'asked_me'


@dataclass(frozen=True)
class Party:
    """A client as the rule sees it. A `customer` of None is no household yet: it shares one with nobody."""
    name: str
    customer: str | None
    external: bool = False
    service: bool = False
    hca: bool = False
    research: bool = False
    family: str | None = None              # ADR 0045
    bonded: frozenset = frozenset()        # families bonded with this one's family, as the registry knows them

    def to_json(self):
        data = {'name': self.name, 'customer': self.customer, 'external': self.external, 'service': self.service,
                'hca': self.hca, 'research': self.research}
        return {**data, 'family': self.family} if self.family is not None else data

    @classmethod
    def from_json(cls, data):
        """A Party from `to_json`'s shape, as another portal sent it. Raises KeyError, TypeError or
        ValueError if it is not one."""
        check_name('name', data['name'])
        if data['customer'] is not None:
            check_name('customer', data['customer'])
        # A portal from before research mode sends no `research`, and has no research clients.
        research = data.get('research', False)
        if not all(isinstance(value, bool) for value in (data['external'], data['service'], data['hca'], research)):
            raise TypeError('external, service, hca and research must be true or false')
        family = data.get('family')   # a portal from before ADR 0045 sends none
        if family is not None:
            check_name('family', family)
        return cls(data['name'], data['customer'], data['external'], data['service'], data['hca'], research, family)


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


def permitted(sender, recipient, consents, kind=None, *, phase_one_open=False):
    """May `sender` message `recipient`? Both are Parties; `consents` holds (granter, peer) pairs.
    With `kind`, may it send a message of that Kind? `phase_one_open` lets through what the phase two
    rules would refuse; what they allow keeps its reason, so a service still shows as one.

    Apart from what kind of message, the rule is symmetric: if one may message the other, the other
    may answer."""
    verdict = _phase_two(sender, recipient, consents, kind)
    if phase_one_open and not verdict.allowed:
        return Verdict(True, PHASE_ONE_OPEN, '第一階段全開，已登記的客戶端之間都能互傳')
    return verdict


def _phase_two(sender, recipient, consents, kind):
    s, r = sender, recipient
    if s.research or r.research:
        if s.research and r.research:
            return Verdict(True, RESEARCH, '研究模式的客戶端之間全開')
        outside = r.name if s.research else s.name
        return Verdict(False, RESEARCH_BOUNDARY, f'研究模式與一般客戶端之間不能互傳（{outside} 不是研究模式的另一邊）')
    if s.hca and kind in FILE_KINDS:
        return Verdict(False, HCA_FILE, f'{s.name} 是 HCA，不能送檔案類訊息；研究用的錄製檔改由研究模式的客戶端搬運')
    if s.service or r.service:
        return Verdict(True, SERVICE, '平台服務誰都能互傳')
    if s.name == r.name or (s.customer is not None and s.customer == r.customer):
        return Verdict(True, SAME_HOUSEHOLD, '同一戶，可以互傳')
    if s.external or r.external:
        agent = s.name if s.external else r.name
        return Verdict(False, EXTERNAL, f'{agent} 是外部代理，目前只能和自己同一戶的成員互傳訊息')
    if s.family is not None and s.family == r.family:
        return Verdict(True, SAME_FAMILY, '同一家族，可以互傳')
    if s.family is not None and r.family is not None and (r.family in s.bonded or s.family in r.bonded):
        return Verdict(True, BONDED, '兩個家族有紐帶，可以互傳')
    missing = [granter for granter, peer in ((s.name, r.name), (r.name, s.name)) if (granter, peer) not in consents]
    if not missing:
        return Verdict(True, MUTUAL, '雙方都同意了，可以互傳')
    return Verdict(False, NO_CONSENT, f'{s.name} 和 {r.name} 不同戶，要雙方都同意才能互傳；'
                                      f'還沒同意的是 {"、".join(missing)}')


def relation(client, peer, consents, *, phase_one_open=False):
    """How `client` stands with `peer`: the reason they may message each other, I_ASKED or ASKED_ME
    while only one side consented, or None."""
    verdict = permitted(client, peer, consents, phase_one_open=phase_one_open)
    if verdict.allowed:
        return verdict.reason
    if verdict.reason == NO_CONSENT:
        if (client.name, peer.name) in consents:
            return I_ASKED
        if (peer.name, client.name) in consents:
            return ASKED_ME
    return None


RELATION_TEXT = {
    PHASE_ONE_OPEN: '第一階段全開，可以互傳',
    RESEARCH: '研究模式，彼此全開',
    SAME_HOUSEHOLD: '同一戶，本來就能互傳',
    SAME_FAMILY: '同一家族，本來就能互傳',
    BONDED: '兩個家族有紐帶，可以互傳',
    SERVICE: '平台服務，本來就能互傳',
    MUTUAL: '雙方都同意了，可以互傳',
    I_ASKED: '你已同意，等對方也同意後就能互傳',
    ASKED_ME: '對方已同意，你也同意後就能互傳',
    None: '雙方都還沒同意，不能互傳',
}
