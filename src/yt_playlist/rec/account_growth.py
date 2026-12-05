"""Present saved onboarding evidence without querying music or building offers."""
import math

from yt_playlist.rec import artist_start, festival_layout, growth_access, home_format_rules as home_preferences
from yt_playlist.rec.growth_access import MAIN_PATH, has_access  # noqa: F401 (re-exported for existing callers)

MAIN_UNLOCKS_GRACE_S = 3 * 86400


def integration_recommendations(store, now):
    """Read notice dates without assembling unrelated listening destinations."""
    facts = store.onboarding_progress.read()['facts']
    return _integration_dates(now, facts.get('first_live_at'), facts.get('lastfm_available', False),
                              facts.get('takeout_imported', False))


def _integration_dates(now, first, lastfm_available, takeout_imported):
    dates = {}
    for identity, days, complete in (('lastfm', 1, lastfm_available), ('takeout', 2, takeout_imported)):
        due = first + days * 86400 if first is not None else None
        dates[identity] = due if not complete and due is not None and now >= due else None
    return dates


# Revisit is an early optional detour: a pool-only account may have nothing to
# revisit yet. Its absence must never block the listening formats.
PARENTS = dict(zip(MAIN_PATH[1:], MAIN_PATH)) | {
    'rediscover': 'listening', 'takeout': 'foundation', 'lastfm': 'foundation',
    'deepseek': 'recent', 'milestones': 'vibes'}


def _node(identity, label, *, ready=False, used=False, bonus=False, optional=False, started=False,
          connected=False, detail='', how_to='', href='', x=0, y=0):
    state = 'explored' if ready and used else 'ready' if ready else 'preparing' if started else 'untouched'
    return {'id': identity, 'label': label, 'ready': ready, 'usable': ready, 'used': used,
            'optional': optional or bonus, 'unlocked': False, 'state': state, 'bonus': bonus,
            'connected': connected, 'upcoming': False,
            'status': ('Done' if bonus else 'Explored') if state == 'explored' else
                      'Ready to try' if state == 'ready' else
                      'Getting ready' if state == 'preparing' else 'Not started',
            'detail': detail, 'how_to': how_to, 'href': href, 'x': x, 'y': y}


def _connect_paths(nodes, *, resume=(), unlocked=()):
    """Project one fixed journey; preparation ahead of it never skips a stop."""
    stops = {node['id']: node for node in nodes}
    previous = True
    historical = max((MAIN_PATH.index(identity) for identity in resume if identity in MAIN_PATH), default=-1)
    for index, identity in enumerate(MAIN_PATH):
        stop = stops[identity]
        stop['unlocked'] = identity in unlocked or index <= historical or bool(previous and stop['usable'])
        stop['ready'] = bool(stop['unlocked'] and stop['usable'])
        frontier = previous and not stop['unlocked']
        stop['upcoming'] = bool(frontier)
        stop['state'] = ('explored' if stop['ready'] and stop['used'] else 'ready' if stop['ready']
                         else 'preparing' if stop['unlocked'] or frontier and (identity != 'first' or stop['state'] == 'preparing')
                         else 'untouched')
        previous = stop['unlocked']
    for identity in set(stops) - set(MAIN_PATH):
        stop = stops[identity]
        # Optional setup remains independently actionable; Revisit still needs
        # the main path to reach its early detour and its own usable output.
        stop['unlocked'] = bool(identity in unlocked or stop['bonus'] or stops[PARENTS[identity]]['unlocked'])
        stop['ready'] = bool(stop['unlocked'] and stop['usable'])
        if not stop['ready'] and not stop['bonus']:
            stop['state'] = 'untouched'
    for stop in nodes:
        stop['href'] = stop['href'] if (stop['ready'] or stop['bonus']
            or stop['id'] in MAIN_PATH and stop['unlocked']) else ''
        stop['status'] = (('Done' if stop['bonus'] else 'Explored') if stop['state'] == 'explored'
                          else 'Ready to try' if stop['ready'] else
                          'Getting ready' if stop['state'] == 'preparing' else 'Not started')
    # Preparation changes lighting, never the illustrated route or its parent.
    for stop in nodes:
        layout = festival_layout.LANDMARKS[stop['id']]
        stop.update(shape=layout['shape'],
                    sign_x=layout['sign'][0], sign_y=layout['sign'][1],
                    x=layout['entrance'][0] / 15.36, y=layout['entrance'][1] / 10.24)
        if stop['id'] in PARENTS:
            stop['parent'] = PARENTS[stop['id']]


def view(store, now):
    """Read only the bounded FAO progress file, then apply the existing presentation."""
    saved = store.onboarding_progress.read()
    facts = dict(total=0, processed=0, imported=False, mixes=False, albums=False, radio_ready=False,
        usage={}, format_usage={}, has_starts=False, has_collection=False, has_artist_picks=False,
        first_ready=False, foundation_ready=False, discover_ready=False, revisit_ready=False,
        recent_ready=False, tv_ready=False, tv_used=False, takeout=0, takeout_started=False,
        lastfm_config=None, lastfm_available=False, lastfm_done=0, lastfm_ready=False,
        measured=0, predicted=0, vibes_ready=False, deep={'configured': False, 'enabled': False, 'status': None},
        descriptions=0, descriptions_pending=0, home_choice=None, explicit_home=False,
        achievements=achievements(0, 0, 0), achievements_done=False, first_live_at=None, takeout_imported=False)
    facts.update({key: value for key, value in saved['facts'].items() if key in facts})
    facts['usage'] = {**facts['usage'], **{format: True for format, stop in (
        ('mixes', 'listening'), ('albums', 'albums'), ('radio', 'radio')) if stop in saved['used']}}
    facts['format_usage'] = {**facts['format_usage'],
        'vibe_episodes': bool(facts['format_usage'].get('vibe_episodes') or 'vibes' in saved['used'])}
    facts['tv_used'] = bool(facts['tv_used'] or 'tv' in saved['used'])
    for stop, field in (('first', 'first_ready'), ('foundation', 'foundation_ready'), ('albums', 'albums'),
            ('discover', 'discover_ready'), ('listening', 'mixes'), ('radio', 'radio_ready'),
            ('tv', 'tv_ready'), ('vibes', 'vibes_ready'), ('recent', 'recent_ready'), ('rediscover', 'revisit_ready')):
        facts[field] = stop in saved['usable']
    state = journey(now=now, **facts, unlocked=saved['unlocked'])
    state['trails'] = festival_layout.trails(state['nodes'])
    state['main_unlocks_complete_at'] = saved['complete_at']
    state['complete'] = saved['complete_at'] is not None
    state['unlock_retired'] = bool(saved['complete_at'] is not None
                                  and now - saved['complete_at'] >= MAIN_UNLOCKS_GRACE_S)
    return state


def retained_access(store, area):
    destination = growth_access.RETAINED_DESTINATIONS.get(area, area)
    return destination in store.onboarding_progress.read()['unlocked']


def achievements(created, likes, measured):
    items = [
        {'id': 'playlist', 'label': 'Make it yours', 'count': created, 'goal': 1,
         'detail': 'Save your first playlist from a set you enjoy.'},
        {'id': 'likes', 'label': 'A set of favorites', 'count': likes, 'goal': 12,
         'detail': 'Like twelve songs as you listen.'},
        {'id': 'audio', 'label': 'Hear the detail', 'count': measured, 'goal': 12,
         'detail': 'Play music with TuneConsole open while we learn how twelve songs sound.'}]
    for item in items:
        item['complete'] = item['count'] >= item['goal']
    return items


def journey(*, total, processed, imported, mixes, albums, radio_ready, usage, format_usage,
            has_starts, has_collection, has_artist_picks, first_ready, foundation_ready,
            discover_ready, revisit_ready, recent_ready, tv_ready, tv_used, takeout,
            takeout_started, lastfm_config, lastfm_available, lastfm_done, lastfm_ready,
            measured, predicted, vibes_ready, deep, descriptions, descriptions_pending,
            home_choice, explicit_home, achievements, achievements_done, now, first_live_at,
            takeout_imported, unlocked=()):
    """Detached progression and presentation over one captured readiness model."""

    # Explain the listener's inputs, rather than the worker's output thresholds.
    # Generated starter tracks are not an imported collection. Existing playlists
    # and saved albums supply interests without requiring new plays or ratings.
    music_input = ('Your saved playlists and albums give us a starting point.' if has_collection else
                   'The artists you chose give us a starting point.' if has_artist_picks else
                   f'Choose {artist_start.MIN_ARTISTS} artists you like for your first set.')
    nodes = [
        _node('first', 'First sounds', ready=first_ready, used=has_starts,
              started=bool(imported or has_collection or has_artist_picks),
              detail='Start listening to your saved music, or try a first set from artists you choose.',
              how_to=('Play a song from your collection.' if has_collection else
                      'Play your first set from the artists you chose.' if has_artist_picks else
                      f'Choose {artist_start.MIN_ARTISTS} artists you like, then play your first set.'),
              x=6, y=75),
        _node('foundation', 'Your music', ready=foundation_ready, started=first_ready,
              detail='Your music is the starting point for finding more artists, songs and records you might enjoy.',
              how_to=('We are currently syncing your playlists, listening history, and preferences from YouTube Music.'
                      if not imported and not foundation_ready else
                      music_input + ' Keep TuneConsole open while we look up artists and genres and find more music for you.'),
              href='/playlists', x=21, y=62),
        _node('listening', 'Mix tapes', ready=mixes, used=bool(usage.get('mixes')), started=bool(total),
              detail='Mixes bring together familiar songs and new finds. Adjust a mix before you play it.',
              how_to=(music_input + ' Keep TuneConsole open while we find songs and put your mixes together.'
                      if has_collection else music_input + ' Play your first set while we find more songs for your mixes.'),
              href='/#directions',
              x=25, y=38),
        _node('albums', 'Long play', ready=albums, used=bool(usage.get('albums')), started=radio_ready,
              detail='Choose a recommended record and play it from the beginning.',
              how_to=(
                  'Your saved playlists and albums tell us which artists to look for. '
                  'Keep TuneConsole open while we find their albums and choose records that fit your music.'
                  if has_collection else music_input +
                  ' Play your first set while we look for albums by those artists.'),
              href='/#album-choices',
              x=84, y=46),
        _node('radio', 'On air', ready=radio_ready, used=bool(usage.get('radio')), started=bool(mixes),
              detail='Choose a song to start a station. Your listening and ratings help choose what plays next.',
              how_to=music_input + ' Keep TuneConsole open while we find songs to start your stations.',
              href='/#radio', x=56, y=34),
        _node('vibes', 'Vibes', ready=bool(vibes_ready), used=bool(format_usage.get('vibe_episodes')),
              started=radio_ready, detail='Choose a mood for your mixes, from relaxed to energetic.',
              how_to='Play a variety of music in YouTube Music with TuneConsole open. '
                     'As you listen, we work out which songs suit each mood.',
              href='/#directions', x=73, y=16),
        _node('tv', 'TV', ready=tv_ready, used=tv_used, started=radio_ready,
              detail='Watch music videos picked from your recommendations, with moving pictures rather than still covers.',
              how_to='Keep TuneConsole open while we find music videos for your recommendations and check that they play.',
              href='/#tv', x=7, y=26),
        _node('discover', 'Discover', ready=discover_ready, started=bool(mixes),
              detail='Explore recommended songs, artists and albums beyond your collection.',
              how_to=music_input + ' Keep TuneConsole open while we explore albums by those artists and find music you haven’t saved.',
              href='/#discover', x=44, y=53),
        _node('rediscover', 'Revisit', ready=revisit_ready, started=albums, optional=True,
              detail='Return to saved playlists and rediscover records and songs you haven’t heard in a while.',
              how_to=('Keep playlists and albums you like saved in YouTube Music. ' if has_collection else
                      'Save playlists or albums you enjoy in YouTube Music. ')
                     + 'Add your past listening in Setup to help us find albums and songs you haven’t heard in a while, '
                     'or let us learn what you play as you listen.',
              href='/#rediscover', x=86, y=75),
        _node('recent', 'Into recently', ready=recent_ready, started=discover_ready,
              detail='Read about artists and genres you’ve been exploring, with songs to play alongside the stories.',
              how_to='Try artists and genres beyond your usual favorites. As you listen, '
                     'we look for articles about the music you’re getting into.',
              href='/#recent', x=30, y=72),
        _node('takeout', 'Your past listening', ready=bool(takeout), used=bool(takeout), bonus=True,
              started=takeout_started, detail=f'{takeout:,} past plays added' if takeout else 'Add your past YouTube Music listening from Google Takeout.',
              how_to='Download your YouTube Music listening history from Google Takeout. '
                     'In Setup, choose Import and open the file.',
              href='/setup?tab=import#setup-takeout', x=54, y=79),
        _node('lastfm', 'Richer music details', ready=lastfm_ready, used=lastfm_ready, bonus=True,
              started=lastfm_available, connected=lastfm_available,
              detail=(f'{lastfm_done:,} of {total:,} songs checked' if lastfm_available else
              'Find more accurate genres for your music with Last.fm.'),
              how_to=('Leave Last.fm turned on in Setup. ' if lastfm_available else
                      'Add your Last.fm API key in Setup and turn Last.fm on. ')
                     + 'Leave TuneConsole open while we find genres for your songs.',
              href='/setup?tab=enrichment#setup-lastfm', x=71, y=61),
        _node('deepseek', 'Stories behind the records', ready=bool(descriptions), used=bool(descriptions), bonus=True,
              started=deep['configured'] and deep['enabled'], detail=(f'{descriptions:,} album descriptions' if descriptions else
                  'Paused in Setup' if deep['configured'] and not deep['enabled'] else
                  'Writing album descriptions' if descriptions_pending else
                  'Open an album to try descriptions' if deep['configured'] else 'Read a short AI introduction when you open a record.'),
              how_to='Add credit to your DeepSeek account and paste its API key into Setup. '
                     'Turn album descriptions on, choose a daily limit of at least one, then open an album.',
              href='/setup?tab=enrichment', x=68, y=81),
        _node('milestones', 'Little victories', ready=achievements_done, used=achievements_done,
              bonus=True, started=any(item['count'] for item in achievements),
              detail='Save a playlist, heart songs and keep listening to earn these optional achievements.',
              how_to='Save a playlist from a set you enjoy, heart twelve songs, '
                     'and play music with TuneConsole open while we learn how twelve songs sound.'),
    ]
    # Confirmed prior use keeps access earned even when its current output is
    # temporarily unavailable. A remembered preference alone proves no unlock.
    # An incidental live play is not evidence of reaching First sounds. Its
    # playable starter remains the admission condition; deliberate later use
    # can still restore the preceding path.
    resume = {node['id'] for node in nodes if node['used'] and node['id'] in MAIN_PATH[1:]}
    _connect_paths(nodes, resume=resume, unlocked=unlocked)
    order = list(MAIN_PATH)
    order.insert(order.index('radio'), 'rediscover')
    nodes.sort(key=lambda node: order.index(node['id']) if node['id'] in order else len(order))
    stops = {node['id']: node for node in nodes}
    # Recommend optional integrations after real listening has begun. Their
    # setup links stay open, and completion still requires actual results.
    for identity, due in _integration_dates(now, first_live_at, lastfm_available, takeout_imported).items():
        stops[identity]['recommendation_at'] = due
    mixes, albums, radio_ready = (stops[identity]['ready'] for identity in ('listening', 'albums', 'radio'))
    return {'nodes': nodes, 'trails': festival_layout.trails(nodes),
            'foundation_ready': foundation_ready, 'achievements': achievements,
            'vibes_ready': None if vibes_ready is None else stops['vibes']['ready'],
            'health': {'total': total, 'processed': processed,
            'percent': math.floor(processed * 100 / total) if total else 0,
            'label': 'Getting to know your music' if processed < total else 'Ready to keep growing' if total else 'Waiting for music',
            'measured': measured, 'predicted': predicted},
            'home_choice_available': bool(mixes and albums and radio_ready and not explicit_home),
            'home_choice': home_choice,
            'ready_formats': {'mixes': mixes, 'albums': albums, 'radio': radio_ready},
            'ready_areas': {'directions': mixes, 'album-choices': albums, 'radio': radio_ready,
                            'tv': stops['tv']['ready'], 'discover': stops['discover']['ready'],
                            'rediscover': stops['rediscover']['ready'], 'recent': stops['recent']['ready']},
            'provider_status': {'lastfm': lastfm_config[0] if lastfm_config else None, 'deepseek': deep['status']}}
