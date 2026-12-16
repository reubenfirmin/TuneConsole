"""Read complete performing credits for catalog version matching."""
from collections import defaultdict
from yt_playlist.core.metadata_values import has_corrected_field
from yt_playlist.util.matching import artist_key, candidate_name
from yt_playlist.core.sql import chunked, in_placeholders


def source_credits(conn, source_ids):
    current, retained, bound = defaultdict(list), defaultdict(list), defaultdict(list)
    current_providers = defaultdict(set)
    for batch in chunked(source_ids):
        placeholders = in_placeholders(batch)
        for row in conn.execute(f'''
            SELECT entry_id,artist_id,credit,source FROM entry_artists
            WHERE entry_id IN ({placeholders}) ORDER BY entry_id,position
        ''', batch):
            current[row['entry_id']].append((row['artist_id'], row['credit']))
            current_providers[row['entry_id']].add(row['source'])
        observations = {}
        for row in conn.execute(f'''
            SELECT o.id,o.entry_id,o.source,m.artist_id,m.name FROM artist_credit_observations o
            JOIN artist_credit_members m ON m.credit_id=o.credit_id
            WHERE o.entry_id IN ({placeholders}) AND o.retired=0
              AND o.source IN ('youtube', 'confirmed_recording_credit')
            ORDER BY o.id,m.position
        ''', batch):
            obs = observations.get(row['id'])
            if obs is None:
                target = retained if row['source'] == 'youtube' else bound
                obs = []
                observations[row['id']] = obs
                target[row['entry_id']].append(obs)
            obs.append((row['artist_id'], row['name']))
    captures = [*current.values(), *(credit for values in (*retained.values(), *bound.values()) for credit in values)]
    identities = {identity for credit in captures for identity, _ in credit if identity is not None}
    if not identities:
        return {}
    profiles = {}
    for batch in chunked(identities):
        placeholders = in_placeholders(batch)
        for row in conn.execute(f'''
            SELECT original.id AS original_id,a.id,a.name,a.contextual_credit,
                   p.provider,p.provider_id
            FROM artists original
            JOIN artists a ON a.id=COALESCE(original.redirect_artist_id,original.id)
            LEFT JOIN artist_provider_ids p ON p.artist_id=a.id
            WHERE original.id IN ({placeholders}) ORDER BY original.id,p.provider,p.provider_id
        ''', batch):
            member = profiles.setdefault(row['original_id'], {
                'artist_id': row['id'],
                'name': row['name'],
                'ambiguous': bool(row['contextual_credit']), 'providers': []})
            if row['provider']:
                member['providers'].append((row['provider'], row['provider_id']))
    def resolve(credit):
        return [{**profiles.get(identity, {'artist_id': identity, 'ambiguous': True, 'providers': []}),
                 'credit': label} for identity, label in credit]
    result = {}
    for source, credit in current.items():
        selected = resolve(credit)
        captures = [resolve(value) for value in retained[source]]
        signature = sorted((member['artist_id'], member['credit']) for member in selected)
        if _complete(selected) and any(
                sorted((member['artist_id'], member['credit']) for member in resolve(value)) == signature
                for value in bound[source]):
            # Exact copies resolved this source's historical literal credit.
            # Rebind only its unidentified members, preserving every known
            # contributor and the raw captures. No global artist redirect.
            identified = {member['credit']: member for member in selected}
            captures = [[identified.get(member['credit'], member) if not member['providers'] else member
                         for member in capture] for capture in captures]
        if not captures or not current_providers[source] <= {'deezer', 'discogs', 'musicbrainz', 'lastfm'}:
            if not _complete(selected):
                continue
            captures.insert(0, selected)
        # Another provider can add a remixer/DJ to the displayed credit or
        # represent a collaboration as separate artists. That projection does
        # not replace this exact video's captured YouTube performing credit.
        # Keep every YouTube capture below, including shortened, conflicting
        # and unidentified contributors. Listener corrections still veto the
        # automatic matcher; this read never reconciles artist identities.
        # An omitted collaborator does not retract their retained identity.
        # Require one actual complete credit containing every attributable
        # performer; unioning conflicting captures would invent a collaboration.
        required = {member['artist_id'] for capture in captures for member in capture}
        result[source] = next((capture for capture in captures if _complete(capture)
            and required <= {member['artist_id'] for member in capture}), [])
    return result


def _complete(members):
    return bool(members) and all(not member['ambiguous'] and member['providers'] for member in members)


def recording_credit(conn, source):
    """Recover an unidentified credit from confirmed copies of this exact recording.

    Names only align the complete credits within an already shared recording;
    they never associate recordings or identify a verified namesake.
    """
    own = [dict(row) for row in conn.execute('''
        SELECT c.credit,a.provisional,
               EXISTS(SELECT 1 FROM artist_provider_ids p WHERE p.artist_id=a.id) identified
        FROM entry_artists c JOIN artists a ON a.id=c.artist_id
        WHERE c.entry_id=? ORDER BY c.position
    ''', (source['id'],))]
    if not own or any(not row['provisional'] or row['identified'] for row in own):
        return None
    if has_corrected_field(source.get('corrected_fields_mask'), 'artist', 'orig_artist', 'artist_browse_id'):
        return None
    labels = sorted(row['credit'] for row in own)
    if len(set(labels)) != len(labels):
        return None
    peers = [dict(row) for row in conn.execute('''
        SELECT id,corrected_fields_mask FROM track_sources WHERE recording_id=? AND id<>?
    ''', (source['recording_id'], source['id']))]
    credits = source_credits(conn, [row['id'] for row in peers])
    candidates = []
    for peer in peers:
        members = credits.get(peer['id'], [])
        if (not _complete(members) or sorted(member['credit'] for member in members) != labels
                or has_corrected_field(peer['corrected_fields_mask'], 'artist', 'orig_artist', 'artist_browse_id')):
            continue
        candidates.append((peer['id'], sorted(members, key=lambda member: member['credit'])))
    if not candidates or len({tuple(member['artist_id'] for member in members)
                              for _, members in candidates}) != 1:
        return None
    peer, members = candidates[0]
    structured = []
    for member in members:
        reference = next(((provider, identity) for provider, identity in member['providers']
                          if provider in ('musicbrainz', 'discogs', 'deezer', 'youtube')), None)
        if reference is None:
            return None
        provider, identity = reference
        structured.append(dict(name=member['credit'], provider=provider, id=identity))
    return dict(source_id=peer, recording_id=source['recording_id'], members=structured)


def _chosen_capture(source, credits):
    members = credits.get(source['source_id'], [])
    if not _complete(members):
        return ()
    browse_id = source['artist_browse_id']
    if browse_id and not any(('youtube', browse_id) in member['providers'] for member in members):
        return ()
    return tuple(members)


def supported_credit(source, credits):
    """Identify every contributor to this YouTube source without using displayed names.

    A missing scalar or raw provider ID can use an already provider-backed
    canonical credit. Matching a counterpart's name cannot identify a performer.
    Two identified homonyms remain different artists.
    Neither one shared collaborator nor the scalar primary ID proves the whole
    performing credit. This function never changes artist identity.
    """
    members = _chosen_capture(source, credits)
    if not members:
        return None
    return tuple(sorted({member['artist_id'] for member in members}))


def supported_performer_profiles(source, credits):
    """Performer keys and provider namespaces alongside supported_credit."""
    members = _chosen_capture(source, credits)
    if not members:
        return ()
    by_artist = {}
    for member in members:
        artist_id = member['artist_id']
        providers = {provider for provider, _ in member['providers']}
        entry = by_artist.get(artist_id)
        if entry is None:
            by_artist[artist_id] = {
                'artist_id': artist_id,
                'key': artist_key(member.get('name') or member.get('credit') or ''),
                'providers': providers,
            }
        else:
            entry['providers'].update(providers)
    return tuple(
        {'artist_id': entry['artist_id'], 'key': entry['key'], 'providers': frozenset(entry['providers'])}
        for _, entry in sorted(by_artist.items())
    )
