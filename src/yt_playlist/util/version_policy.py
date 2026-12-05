"""Detached playlist exclusion using confirmed recording memberships."""
from typing import TypedDict


class VersionPolicy(TypedDict):
    confirmed_memberships: dict[str, list[str]]
    destination_recordings: list[str]
    membership_revision: str


def freshness_key(policy):
    return policy.get('membership_revision') if policy else None


class VersionSelection:
    """Tracks the groups occupied by a destination or an in-progress selection."""

    def __init__(self, policy=None, *, existing=()):
        policy = policy or {}
        self.memberships = policy.get('confirmed_memberships', {})
        self.occupied = {group for key in (*policy.get('destination_recordings', ()), *existing)
                         for group in self.memberships.get(key, ())}

    def permits(self, key):
        return self.occupied.isdisjoint(self.memberships.get(key, ()))

    def take(self, key):
        groups = self.memberships.get(key, ())
        if not self.occupied.isdisjoint(groups):
            return False
        self.occupied.update(groups)
        return True

    def draw_key(self, key):
        groups = self.memberships.get(key)
        if not groups:
            return 'recording', key
        return 'group', min(groups, key=lambda group: (not group.startswith('work:'), group))


def capture(policy):
    """Retain the membership revision in a preview or recipe."""
    return {**policy, 'confirmed_memberships': {}, 'destination_recordings': []}
