"""Repository admission and retention after the last five guard cutovers."""
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.core.artist_credits import Credit, Member
from yt_playlist.repos import album_tracklists, artist_credit_storage, mix_choices
from yt_playlist.repos.album_descriptions import AlbumDescriptionsRepo

def test_album_admission_head_selection_and_retention(store):
    entry = store.tracks.upsert_track('publication', 'Song', 'Artist')
    store.collection.cache_album_tracklist('publication-album', 'Album', 'Artist', None, [], entries=[{'entry_id': entry}])
    album = store.collection.album_id('publication-album')
    head = store.conn.execute('SELECT current_tracklist_id FROM albums WHERE id=?', (album,)).fetchone()[0]
    with pytest.raises(ValueError, match='building'), store.conn.atomic():
        album_tracklists.occurrence(store.conn, head, entry_id=entry, position=1)
    with pytest.raises(ValueError, match='retained'), store.conn.atomic():
        store.collection.repository.delete_tracklists((head,))
    with pytest.raises(ValueError, match='provider representation'), store.conn.atomic():
        album_tracklists.begin(store.conn, album, 'another-provider')
    with store.conn.atomic():
        invalid = album_tracklists.begin(store.conn, album, 'publication-album', expected_count=2)
        album_tracklists.occurrence(store.conn, invalid, entry_id=entry, position=1)
    with pytest.raises(ValueError, match='incomplete'), store.conn.atomic():
        album_tracklists.finish(store.conn, invalid, complete=True)
    assert store.conn.execute('SELECT status FROM album_tracklists WHERE id=?', (invalid,)).fetchone()[0] == 'building'
    with store.conn.atomic():
        album_tracklists.occurrence(store.conn, invalid, entry_id=entry, position=0)
        album_tracklists.finish(store.conn, invalid, complete=True)
        assert album_tracklists.delete(store.conn, (head,))
        legacy = album_tracklists.begin(store.conn, album, 'publication-album', capture_kind='legacy_full',
                                        order_status='unknown', expected_count=1)
        album_tracklists.occurrence(store.conn, legacy, entry_id=entry)
        album_tracklists.finish(store.conn, legacy, complete=True)
        album_tracklists.select(store.conn, album, invalid)
    with pytest.raises(ValueError, match='retained'), store.conn.atomic():
        album_tracklists.delete(store.conn, (legacy,))
    assert store.collection.repository.album_share_inputs('publication-album')['layout'] == 'occurrences'


def test_recovery_progress_keeps_backup_creation_and_completion(store):
    action = store.actions.record_action('merge', '{}', '[]', 'planned', '{}', 1.)
    repo = store.actions.repository
    with pytest.raises(ValueError, match='retained'), repo.transaction():
        repo.delete_action(action)
    with pytest.raises(ValueError, match='status transition'):
        store.actions.update_action(action, 'undone', 2.)
    identity = repo.next_action_id() + 100
    backup = ('backup', 'a'*64, 12, 'verified')
    evidence = ('evidence', 'b'*64, 12)
    def save(*, phase='pending', marker='created-once', backup=backup, operation='merge_plan'):
        repo.store_step(identity, action, None, 0, operation, {'marker': marker}, phase, 'complete' if phase == 'complete' else 'not_sent',
                        'unrecorded', backup, evidence, 2.)
    with repo.transaction():
        save()
    for changes, message in (({'marker': 'different'}, 'marker'),
                             ({'backup': ('relocated', 'c'*64, 12, 'verified')}, 'backup'),
                             ({'operation': 'delete_copy'}, 'identity')):
        with pytest.raises(ValueError, match=message), repo.transaction():
            save(**changes)
    with repo.transaction():
        save(phase='complete', backup=('relocated', 'a'*64, 12, 'verified'))
    with pytest.raises(ValueError, match='step transition'), repo.transaction():
        repo.mark_step(identity, 'pending', 'not_sent')
    assert repo.header(action)['status'] == 'planned'


def test_credit_owners_and_replay_preserve_historical_identity(store):
    entry = store.tracks.upsert_track('credit', 'Song', 'Artist')
    artist = store.artists.track_credits(entry)[0]['artist_id']
    with pytest.raises(sqlite3.IntegrityError, match='unknown artist'), store.conn.atomic():
        artist_credit_storage.intern(store.conn, Credit('Missing', (Member(999999, 'Missing'),)))
    credit = Credit('Artist', (Member(artist, 'Artist'),))
    with store.conn.atomic():
        identity = artist_credit_storage.intern(store.conn, credit)
        observation, _ = artist_credit_storage.capture(store.conn, entry, identity, 'provider', 20., delivery_key='stable')
        again, _ = artist_credit_storage.capture(store.conn, entry, identity, 'provider', 10., delivery_key='stable')
    assert again == observation
    assert tuple(store.conn.execute('SELECT first_seen,last_seen,processing_count FROM artist_credit_observations '
                                    'WHERE id=?', (observation,)).fetchone()) == (10., 20., 2)


def test_mix_menu_replay_and_retained_dictionary(store):
    plan = dict(id='guard-menu', context='context', source_context='source', source_digest=b'd'*32,
                context_at=10., options=[dict(id='one', label='Mix', genres=['ambient'])])
    with store.conn.atomic():
        mix_choices.insert_menu(store.conn, plan)
        identity = mix_choices.projection_facts(store.conn, plan['id'], 'context', mixes=True)['options']['one']['descriptor_id']
        mix_choices.insert_menu(store.conn, plan)
        mix_choices.collect_dictionary(store.conn)
        assert mix_choices.read_descriptor(store.conn, identity)['genres'] == ['ambient']
    with pytest.raises(ValueError, match='source changed'), store.conn.atomic():
        mix_choices.insert_menu(store.conn, dict(plan, source_digest=b'changed'))
    with pytest.raises(ValueError, match='genres'), store.conn.atomic():
        mix_choices.insert_menu(store.conn, dict(plan, id='invalid', options=[dict(id='bad', genres=[''])]))
    store.rec_proposals.put_proposals('choice_interests', {'contexts': [
        {'format': 'mixes', 'at': 10., 'days': 1, 'episode_support': 1, 'descriptor_id': identity}]}, 10.)
    with store.conn.atomic():
        mix_choices.retire(store.conn, (plan['id'],))
        mix_choices.collect_dictionary(store.conn)
        assert mix_choices.read_descriptor(store.conn, identity)['genres'] == ['ambient']
    store.rec_proposals.put_proposals('choice_interests', {}, 11.)
    with store.conn.atomic():
        mix_choices.collect_dictionary(store.conn)
        assert not store.conn.execute('SELECT 1 FROM mix_choice_descriptors WHERE id=?', (identity,)).fetchone()


def test_paid_request_ownership_attempts_success_and_stale_completion(store):
    store.collection.cache_album_tracklist('paid-owner', 'Paid album', 'Artist', None, [])
    album = store.collection.album_id('paid-owner')
    repo = AlbumDescriptionsRepo(store)
    with repo.transaction():
        identity = repo.reserve(album, 'prompt', 'request-key', None, 1, 'token', 'credential', 100., 0, 1.,
                                initial_status='pending', claimed_status='claimed')
    for owner, attempt, message in ((album+999, 2, 'ownership'), (album, 0, 'reset')):
        with pytest.raises(ValueError, match=message), repo.transaction():
            repo.reserve(owner, 'prompt', 'request-key', identity, attempt, 'token', 'credential', 100., 0, 2.,
                         initial_status='pending', claimed_status='claimed')
    with pytest.raises(ValueError, match='actual request attempt'), repo.transaction():
        repo._usage(identity, 2, 0, 'prompt_tokens', 5, 3.)
    decision = dict(status='ready', token=None, retry_at=0, access=None)
    with pytest.raises(ValueError, match='stale worker'), repo.transaction():
        repo.complete(identity, 1, 'other', decision, '{}', {'prompt_tokens': 5}, 0, 4.)
    with repo.transaction():
        repo.complete(identity, 1, 'token', decision, '{"status":"ready","description":"Retained"}',
                      {'prompt_tokens': 5}, 0, 4.)
    with pytest.raises(ValueError, match='cannot be replaced'), repo.transaction():
        repo.expire_request(identity, 'pending', False, 5.)
    assert repo.request(identity)['status'] == 'ready'
    assert repo.usage(0) == 1
