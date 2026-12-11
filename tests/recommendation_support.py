"""Publish controlled candidate rankings through the ordinary current owner."""
from copy import deepcopy
import json

from tests.conftest import seed_catalog_track
from yt_playlist.core.db_writes import atomic_write
from yt_playlist.rec import mode_inputs as mode_surfaces


def mark_video_unavailable(store, video, *, now):
    track = store.tracks.track_detail(video)
    assert track is not None
    store.tracks.observe_track_entry(video, track['title'], track['artist'], available=False, now=now)


def seed_library_favorites(store, tracks, *, now=1):
    """Retain Liked Music membership without configuring a live account."""
    account = store.conn.execute('SELECT id FROM accounts WHERE label=?',
                                 ('prepared favorites',)).fetchone()
    if account is None:
        account_id = store.accounts.upsert_account('prepared favorites', None, False)
        with store.conn:
            store.conn.execute('UPDATE accounts SET active=0 WHERE id=?', (account_id,))
    else:
        account_id = account['id']
    playlist = store.playlists.get_playlist_for_account(account_id, 'LM')
    ids = store.playlists.get_playlist_track_ids(playlist.id) if playlist else []
    keys = list(dict.fromkeys(track['key'] for track in tracks))
    if keys:
        marks = ','.join('?' for _ in keys)
        entries = dict(store.conn.execute(
            f'SELECT identity_key,min(id) FROM catalog_tracks WHERE identity_key IN ({marks}) GROUP BY identity_key',
            keys))
        ids.extend(entries[key] for key in keys)
    ids = list(dict.fromkeys(ids))
    playlist_id = store.playlists.upsert_playlist(account_id, 'LM', 'Liked Music', len(ids),
                                                 'prepared-favorites', now)
    store.playlists.set_playlist_tracks(playlist_id, ids)


def seed_compact_group_history(store):
    """Seed current group identities below recommendation consumers."""
    with store.conn:
        store.conn.executemany('INSERT INTO recordings(id,identity_key,has_saved_source) VALUES (?,?,1)',
                               [(1, 'one'), (2, 'two')])
    if any(row[1] == 'current_definition' for row in store.conn.execute('PRAGMA table_info(taste_groups)')):
        with store.conn:
            store.conn.executemany('''INSERT INTO taste_groups(external_key,created_at,current_definition)
                VALUES(?,?,?)''', [('first-leaf', 1, json.dumps({'name': 'first', 'rep_keys': ['one']})),
                                  ('second-leaf', 2, json.dumps({'name': 'second', 'rep_keys': ['two']}))])
            groups = dict(store.conn.execute('SELECT external_key,id FROM taste_groups '
                                             "WHERE external_key IN ('first-leaf','second-leaf')"))
            store.conn.executemany('INSERT INTO group_members(recording_id,group_id) VALUES (?,?)',
                                   [(1, groups['first-leaf']), (2, groups['second-leaf'])])
        return {'generation': None, 'groups': []}
    for generation, at in (('first', 1), ('second', 2)):
        groups = []
        for key, parent, members in (
                ('parent', None, [('one', .9, .8), ('two', .7, .6)]),
                ('leaf', generation + '-parent', [('one', .9, .8)])):
            groups.append(dict(group_id=key, version=generation + '-' + key,
                parent_version=parent, legacy_mode_id=None, members=members,
                payload=json.dumps(dict(name=key, leaf=key == 'leaf', legacy=False,
                    membership_known=True, size=len(members), depth=int(key == 'leaf'),
                    rep_keys=['one'], naming_policy='naming-1', genres=[['House', 1.0]]))))
        prepared = dict(generation=generation, policy='{"algorithm":"grouping-1"}',
            fingerprint='input-fingerprint', at=at, serial=at, groups=groups,
            payload=json.dumps(dict(recording_inputs={
                'one': '1' * 64, 'two': '2' * 64, 'unknown-old-key': '3' * 64},
                last_structure_at=1, diagnostics={'at': at})),
            unknown=[('unknown-old-key', 'unmeasured')],
            edges=[('one', 'two', .8, .7), ('one', 'unknown-old-key', .6, .5)],
            lineage=[('first-leaf', 'second-leaf', 'continuation', json.dumps(dict(
                old_share=1, new_share=1, overlap=1, compatible=True)))] if at == 2 else [],
            _stage_parent='first' if at == 2 else None)
        store.taste_groups.publish(prepared)
    return prepared


def seed_publication_subjects(store, items, *, discoveries=(), unowned=(), now=1):
    """Batch completed catalog inputs for publication/read coordination tests.

    These owners require real catalog membership, identities and metadata,
    rather than provider ingestion, artist inference or metadata delivery files.
    """
    from yt_playlist.repos import discovery_candidates

    items = {item['key']: item for item in items}
    discovered = set(discoveries)
    unowned = set(unowned)
    assert discovered <= items.keys() and unowned <= items.keys()
    assert not discovered & unowned
    genres = {item.get('genre') for item in items.values()}
    resolved = {label: store.genres.resolve(label) for label in genres}
    assert all(reason is None for _key, reason in resolved.values()), resolved
    first = store.conn.execute('SELECT COALESCE(MAX(id),0)+1 FROM recordings').fetchone()[0]
    subjects = [(rid, item) for rid, item in enumerate(items.values(), first)]
    # Empty genre input also serves installed-v79 publication fixtures, before
    # the keyed-genre column existed. Do not add a genre dependency to it.
    genre_input = any(item.get('genre') is not None for item in items.values())
    columns = 'id,identity_key,title,artist,created_at' + (',genre_key' if genre_input else '')
    with atomic_write(store):
        store.conn.executemany('INSERT INTO recordings(' + columns + ') VALUES (' +
            ','.join('?' for _ in columns.split(',')) + ')',
            [(rid, item['key'], item['title'], item['artist'], item.get('created_at')) +
             ((resolved[item.get('genre')][0],) if genre_input else ())
             for rid, item in subjects])
        source_columns = 'video_id,recording_id,title,artist,orig_title,orig_artist,album,mb_year,duration_s,thumbnail'
        sources = [(item['video_id'], rid, item['title'], item['artist'], item['title'], item['artist'],
                    item.get('album'), item.get('year'), item.get('duration_s'), item.get('thumbnail'))
                   for rid, item in subjects]
        library_ids = {rid for rid, item in subjects if item['key'] not in discovered | unowned}
        # These fixtures seed already admitted library sources.
        columns = f'id,{source_columns},library_origin'
        rows = [(source[1], *source, 'fixture' if source[1] in library_ids else None) for source in sources]
        if 'source_type' in {row[1] for row in store.conn.execute('PRAGMA table_info(track_sources)')}:
            columns += ',source_type'
            rows = [(*row, 'youtube') for row in rows]
        store.conn.executemany(
            f'INSERT INTO track_sources({columns}) VALUES ({",".join("?" for _ in columns.split(","))})', rows)
        store.conn.executemany("INSERT INTO recording_aliases VALUES (?,?,'fixture')",
                               [(item['key'], rid) for rid, item in subjects])
        if discovered:
            for rid, item in subjects:
                if item['key'] in discovered:
                    discovery_candidates.admit_track(store.conn, rid, rid, now)
    return {item['key']: rid for rid, item in subjects}


def seed_bundle_subjects(store, bundle, *, fresh=()):
    """Give every playable fixture row its actual library/discovery owner."""
    tracks = {}
    for mode, bucket in bundle.items():
        if mode.startswith('_'):
            continue
        for lane, items in bucket.items():
            for item in items:
                if item.get('key') and 'title' in item and 'artist' in item:
                    previous = tracks.get(item['key'])
                    tracks[item['key']] = (lane != 'fresh' or bool(previous and previous[0]), item)
    for item in fresh:
        tracks.setdefault(item['key'], (False, item))
    owned = store.rec_query.tracks_by_keys(tracks)
    discovered = store.discovery.discovered_tracks_by_keys(tracks)
    for key, (library, item) in tracks.items():
        if key in owned or key in discovered:
            continue
        video = item.get('video_id') or 'fixture-' + key
        existing = store.conn.execute('SELECT r.identity_key FROM track_sources y JOIN recordings r '
                                      'ON r.id=y.recording_id WHERE y.video_id=?', (video,)).fetchone()
        if existing and existing[0] != key:
            video = 'fixture-' + key
        if library:
            seed_catalog_track(store, key, item['title'], item['artist'], video_id=video,
                               album=item.get('album'), genre=item.get('genre'))
        else:
            # Discovery ingestion coordinates committed SQL reservations and
            # metadata files; its controller must own those transactions.
            store.discovery.upsert_discovered_track(key, video, item['title'], item['artist'],
                item.get('album'), item.get('thumbnail'), item.get('genre'), item.get('year'), None, 1)


def publish_bundles(store, bundle, now=1000, *, fresh=(), vibes=False,
                    retain_vibe_readiness=True, genre_reserves=True, retain_payload=True):
    with store.read_snapshot() as snapshot:
        if vibes:
            from yt_playlist.rec import vibe_pools
            vibe_pools.prepare(snapshot.store, bundle, now)
        if not retain_vibe_readiness:
            # Publish genuine prepared candidates without the optional summary
            # in one transition; callers still exercise real typed publication.
            bundle.get('_meta', {}).pop('vibe_readiness', None)
        prepared = bundle
        if '_vibes' in prepared and not genre_reserves:
            prepared = {**prepared, '_vibes': {**prepared['_vibes'], 'genres': {}}}
        from yt_playlist.library import onboarding_evidence
        generation = mode_surfaces._publish_typed_bundles(store, snapshot, prepared,
            list(fresh), {}, now, on_published=onboarding_evidence.ranked)
    assert generation is not None
    if retain_payload:
        retained = bundle
        if not genre_reserves and '_vibes' in bundle:
            retained = {**bundle, '_vibes': {**bundle['_vibes'], 'genres': {}}}
        store._fixture_bundle_payload = deepcopy(retained)
    return generation
