"""Artist references and name ambiguity, independent of catalog storage."""
from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.util.matching import normalize


def token(identity):
    return f'@artist:{identity}'


def is_reference(value):
    return isinstance(value, int) or str(value).startswith('@artist:')


def reference_id(value):
    try:
        return int(str(value).removeprefix('@artist:'))
    except ValueError:
        return None


def unique(identities):
    return next(iter(identities)) if len(identities) == 1 else None


class AliasIndex:
    """Immutable artist-alias snapshot with precomputed normalized lookup."""

    def __init__(self, pairs):
        rows = tuple((int(artist_id), alias) for artist_id, alias in pairs)
        by_normalized = {}
        for index, (artist_id, alias) in enumerate(rows):
            if index % 64 == 0:
                check_cancellable_work()
            by_normalized.setdefault(normalize(alias), set()).add(artist_id)
        self._rows = rows
        self.by_normalized = {name: frozenset(ids) for name, ids in by_normalized.items()}

    def __len__(self):
        return len(self._rows)

    def __bool__(self):
        return bool(self._rows)

    def __iter__(self):
        for artist_id, alias in self._rows:
            yield {'artist_id': artist_id, 'alias': alias}

    def __getitem__(self, item):
        if isinstance(item, slice):
            return [{'artist_id': artist_id, 'alias': alias} for artist_id, alias in self._rows[item]]
        artist_id, alias = self._rows[item]
        return {'artist_id': artist_id, 'alias': alias}

    def __eq__(self, other):
        if isinstance(other, AliasIndex):
            return self._rows == other._rows
        if isinstance(other, list):
            return list(self) == other
        return NotImplemented


def normalized_matches(aliases, names):
    names = list(names)
    by_normalized = getattr(aliases, 'by_normalized', None)
    if by_normalized is not None:
        return {name: set(by_normalized.get(normalize(name), ())) for name in names}
    wanted = {normalize(name) for name in names}
    matches = {name: set() for name in wanted}
    for index, row in enumerate(aliases):
        if index % 64 == 0:
            check_cancellable_work()
        name = normalize(row['alias'])
        if name in matches:
            matches[name].add(row['artist_id'])
    return {name: matches[normalize(name)] for name in names}


def public_keys(names, aliases):
    matches = normalized_matches(aliases, names.values())
    return {identity: normalize(name) if len(matches[name]) == 1 else token(identity)
            for identity, name in names.items()}
