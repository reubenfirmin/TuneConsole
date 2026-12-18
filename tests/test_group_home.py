"""Directions selects from current group membership when the page is served."""

import pytest

from tests.group_support import library
from tests.derived_rating_support import seed_dislike
from tests.home_fixture_support import prepared_client, returning_listener
from yt_playlist.rec import group_home, rec_params, taste_analysis
from yt_playlist.repos.base import GENERATED_GROUP


def test_directions_open_and_refresh_follow_new_membership_without_prepared_menus(
        store, unlocked_home_controls, caplog):
    store.accounts.upsert_account('main', None, True)
    returning_listener(store, 'mixes', now=1100)
    store.settings.set_setting('last_sync_at', '1050')
    store.settings.set_setting('home_format', 'mixes')
    library(store)
    taste_analysis.prepare_library_summary(store, 1100)
    retired = ('home_prepared', 'home_tuned', 'home_choice')

    def group_cards(response):
        assert response.status_code == 200
        cards = response.context['protos']
        selected = [(card['group_id'], track['key']) for card in cards
                    if card.get('group_id') for track in card['tracks']]
        assert selected
        membership = dict(store.conn.execute('''
            SELECT r.identity_key, g.external_key
            FROM group_members m
            JOIN recordings r ON r.id=m.recording_id
            JOIN taste_groups g ON g.id=m.group_id
        '''))
        assert all(membership[key] == group for group, key in selected)
        return set(selected)

    with prepared_client(store, now=1100, background_work=False) as client:
        with caplog.at_level('DEBUG', logger='yt_playlist.home'):
            opened = group_cards(client.get('/?panel=directions&fragment=1'))
        timings = [record.args[-1] for record in caplog.records if record.name == 'yt_playlist.home'
                   and record.msg.startswith('Home opening:')]
        assert timings and {'read_admission', 'reader_acquire', 'reader_pin'} <= timings[-1].keys()
        assert all(store.rec_proposals.get_proposals(name) is None for name in retired)

        # Swap the two live partitions while the published candidate ranks stay fixed.
        groups = [row[0] for row in store.conn.execute(
            'SELECT DISTINCT group_id FROM group_members WHERE group_id IS NOT NULL ORDER BY group_id')]
        assert len(groups) == 2
        with store.conn:
            store.conn.execute('''UPDATE group_members SET group_id=CASE group_id
                WHEN ? THEN ? ELSE ? END WHERE group_id IN (?,?)''',
                (groups[0], groups[1], groups[0], *groups))

        reopened = group_cards(client.get('/home/cards'))
        refreshed = group_cards(client.post('/home/refresh-cards'))
        assert opened.isdisjoint(reopened)
        assert opened.isdisjoint(refreshed)
        assert all(store.rec_proposals.get_proposals(name) is None for name in retired)


@pytest.mark.parametrize('by_group', [False, True])
def test_current_group_cards_recheck_feedback_without_republishing_ranks(store, by_group):
    library(store)
    published = store.recommendations.pool('home', 'all', 'wheelhouse')

    def offered():
        context = group_home.inputs(store, 1100)
        cards = group_home.assemble(store, 1100, 0, context, by_group=by_group)
        assert cards and all(card['group_id'] for card in cards)
        return {track['key'] for card in cards for track in card['tracks']}

    before = offered()
    chosen = next(iter(before))
    account = store.accounts.upsert_account('main', None, True)
    playlist = store.playlists.upsert_playlist(account, 'PLGEN', 'Generated mix', 1, 'h', 1100)
    entry = store.tracks.track_ids_for_videos([store.rec_query.tracks_by_keys([chosen])[chosen]['video_id']])
    store.playlists.set_playlist_tracks(playlist, list(entry.values()))
    store.playlists.set_playlist_group('PLGEN', GENERATED_GROUP)
    store.playlists.mark_generated_playlist('PLGEN')
    assert chosen in offered(), 'generated membership alone does not reject an eligible song'

    seed_dislike(store, chosen, until=None, now=1100)
    assert chosen not in offered()
    assert store.recommendations.pool('home', 'all', 'wheelhouse') == published


@pytest.mark.parametrize('by_group', [False, True])
def test_current_group_cards_recheck_artist_credits_without_republishing_ranks(store, by_group):
    library(store)
    published = store.recommendations.pool('home', 'all', 'wheelhouse')

    def offered():
        with store.read_view(pinned=True) as reader:
            context = group_home.inputs(reader, 1100)
            cards = group_home.assemble(reader, 1100, 0, context, by_group=by_group)
            assert cards and all(len(card['tracks']) == 12 for card in cards)
            return cards

    before = offered()
    corrected = {track['key'] for track in before[0]['tracks']}
    for recording, key in store.conn.execute('SELECT id,identity_key FROM recordings'):
        if key in corrected:
            store.artists.observe(recording, 'Shared performer',
                [{'name': 'Shared performer', 'id': 'shared-performer'}], source='user_correction', now=1100)
    shared = store.artists.track_keys(keys=list(corrected))
    identity, = set().union(*shared.values())

    after = offered()
    cap = rec_params.get_param(store, 'modes_artist_cap')
    assert after[0]['group_id'] == before[0]['group_id']
    assert sum(identity in track['artist_ids'] for track in after[0]['tracks']) <= cap
    assert corrected - {track['key'] for track in after[0]['tracks']}
    for card in after:
        current = store.artists.track_keys(keys=[track['key'] for track in card['tracks']])
        assert all(set(track['artist_ids']) == current[track['key']] for track in card['tracks'])
    assert store.recommendations.pool('home', 'all', 'wheelhouse') == published


def test_current_group_cards_use_live_genre_evidence_for_explicit_steering(store):
    library(store)
    context = group_home.inputs(store, 1100)
    cards = group_home.assemble(store, 1100, 0, context, include=('house',), avoid=('jazz',))
    assert cards
    assert all(track['genre'].lower() == 'house' for card in cards for track in card['tracks'])
    assert all(card['group_id'] for card in cards)


def test_group_lookup_matches_full_pool_draw_rotation_and_genre_filters(store):
    library(store)
    with store.read_view(pinned=True) as reader:
        data = group_home.inputs(reader, 1100)

        def draw(by_group):
            cards = group_home.assemble(reader, 1100, epoch, data, include=include, avoid=avoid, by_group=by_group)
            return [(card['group_id'], card['lane'], card['allocation_evidence'],
                     [(track['key'], track['score'], track['pool_rank'], track['serving_context'])
                      for track in card['tracks']]) for card in cards]

        for epoch, include, avoid in [(0, (), ()), (2, ('house',), ()), (7, (), ('house',))]:
            expected = draw(False)
            assert expected and draw(True) == expected


def test_avoided_genre_never_backfills_a_group_card_or_changes_its_attribution(store):
    from yt_playlist.repos import live_group_queries

    library(store)
    membership = live_group_queries.member_keys(store.conn)
    context = group_home.inputs(store, 1100)
    cards = group_home.assemble(store, 1100, 0, context, avoid=('house',))
    assert cards
    for card in cards:
        assert card['group_id']
        assert len(card['tracks']) >= 4
        assert all(track['genre'].lower() == 'jazz' for track in card['tracks'])
        assert all(membership[track['key']] == card['group_id'] for track in card['tracks'])
