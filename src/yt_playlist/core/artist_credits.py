"""Validation and normalization for ordered artist credits."""
from dataclasses import dataclass, replace
import hashlib
import json

MAX_MEMBERS = 128
MAX_BYTES = 1024 * 1024


@dataclass(frozen=True)
class Member:
    artist_id: int | None
    credit_text: str
    provider: str | None = None
    raw_id: str | None = None
    raw_browse_id: str | None = None
    role: str | None = None
    presence: int = 0


@dataclass(frozen=True)
class Credit:
    display_credit: str
    members: tuple[Member, ...]

    def document(self):
        return ['artist-credit-1', self.display_credit,
                [[m.artist_id, m.credit_text, m.provider, m.raw_id, m.raw_browse_id, m.role, m.presence]
                 for m in self.members]]

    def digest(self):
        if (not isinstance(self.display_credit, str) or not 1 <= len(self.members) <= MAX_MEMBERS
                or any(not isinstance(m, Member) or (m.artist_id is not None and type(m.artist_id) is not int)
                       or not isinstance(m.credit_text, str) or not m.credit_text
                       or any(value is not None and not isinstance(value, str)
                              for value in (m.provider, m.raw_id, m.raw_browse_id, m.role))
                       or m.provider == ''
                       or type(m.presence) is not int or not 0 <= m.presence <= 7
                       or any(not m.presence & bit and value is not None
                              for bit, value in ((1, m.raw_id), (2, m.raw_browse_id), (4, m.role)))
                       or bool(m.provider) != bool(m.raw_id or m.raw_browse_id) for m in self.members)):
            raise ValueError('Invalid normalized ordered artist credit')
        encoded = json.dumps(self.document(), ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
        if len(encoded) > MAX_BYTES:
            raise ValueError('Artist credit exceeds its content budget')
        return hashlib.sha256(encoded).hexdigest()


def normalize_credit(display_credit, structured, source):
    """Validate provider credit text without consulting artist identities."""
    if (not isinstance(display_credit, str) or not isinstance(source, str) or not source
            or not isinstance(structured, list) or not 1 <= len(structured) <= MAX_MEMBERS):
        raise ValueError('Invalid ordered artist credit')
    members = []
    for value in structured:
        if (not isinstance(value, dict) or value.keys() - {'name', 'id', 'browseId', 'role', 'provider'}
                or not isinstance(value.get('name'), str) or not value['name']
                or any(value.get(key) is not None and not isinstance(value[key], str)
                       for key in ('id', 'browseId', 'role', 'provider'))
                or 'provider' in value and not value['provider']):
            raise ValueError('Unsupported structured artist credit; original evidence retained')
        provider_id = value.get('id') or value.get('browseId')
        # v21 captured YouTube browse IDs under the literal-credit source label.
        provider = (value.get('provider') or ('youtube' if source == 'legacy_literal' else source)) if provider_id else None
        members.append(Member(None, value['name'], provider, value.get('id'), value.get('browseId'),
                              value.get('role'), sum(1 << i for i, k in enumerate(('id', 'browseId', 'role')) if k in value)))
    result = Credit(display_credit, tuple(members))
    result.digest()
    return result


def bind_credit(credit, artist_ids):
    if len(artist_ids) != len(credit.members) or any(type(identity) is not int for identity in artist_ids):
        raise ValueError('A selected artist credit needs exact artist identities')
    result = replace(credit, members=tuple(replace(member, artist_id=identity)
                                          for member, identity in zip(credit.members, artist_ids)))
    result.digest()
    return result
