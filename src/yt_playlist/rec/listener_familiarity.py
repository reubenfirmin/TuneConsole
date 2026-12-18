"""Unsigned listening frequency and visible opportunities for each subject."""
from bisect import bisect_left
from copy import deepcopy

from yt_playlist.core.rec_model_policy import PERMANENT_SURFACE
from yt_playlist.library.listening_evidence import exposure_subjects
from yt_playlist.library.listening_window import listening_window
from yt_playlist.rec import listener_affinity, listener_confidence, rec_params
from yt_playlist.repos import listener_state


def _levels():
    return dict(recording={}, artist={}, release={})


def _counts():
    return dict(plays=0, dates=[], sources={}, layers={}, views=0, device_views=0)


def observe_listen(levels, row, artist, layer='permanent'):
    """Keep dates distinct even across page, time zone and live-window boundaries."""
    for level, key in exposure_subjects(row, artist):
        counts = levels[level].setdefault(key, _counts())
        counts['plays'] += 1
        dates = counts['dates']
        index = bisect_left(dates, row['day'])
        episode = row.get('episode', row['id'])
        continued = counts.get('last_episode') == episode
        counts['last_episode'] = episode
        # Preserve the actual date count when a session crosses midnight.
        # A later independent session can still qualify the new day.
        linked = counts.setdefault('linked_dates', [])
        if index == len(dates) or dates[index] != row['day']:
            dates.insert(index, row['day'])
            if continued:
                linked.append(row['day'])
        elif not continued and row['day'] in linked:
            linked.remove(row['day'])
        for field, item in (('sources', row['origin']), ('layers', layer)):
            counts[field][item] = counts[field].get(item, 0) + 1
        counts.setdefault('first_at', row['at'])
        counts['last_at'] = row['at']


def archive_listen(history, row, artist):
    observe_listen(history.setdefault(str(row['account']), _levels()), row, artist)


def advance_history(history, current, since):
    """Roll only the departing tail into the archived counts, once."""
    if not current['responses'] or current['responses'][0]['at'] >= since:
        return history
    result = deepcopy(history)
    for row in current['responses']:
        if row['at'] >= since:
            break
        archive_listen(result, row, current['listener_artists'].get(row['key']))
    return result


def prepare_views(reader, offers, responses, albums, songs, now):
    """Fold the choice worker's admitted visibility receipts and Discovery views once."""
    totals, seen = {}, set()

    def add(owner, level, key, count, at):
        subjects = totals.setdefault(owner, _levels())[level]
        previous, latest = subjects.get(key, (0, at))
        subjects[key] = [previous + count, max(latest, at)]

    for event in responses:
        if event['kind'] != 'visible':
            continue
        offer = offers.get(event['opportunity_id'])
        if not offer or event['at'] < offer['at'] or offer['format'] not in ('albums', 'search'):
            continue
        account = (event.get('details') or {}).get('account_id')
        owner = 'device' if account is None else str(account)
        known = max(offer['observed_at'], event['at'], event['observed_at'])
        visible = set(event['visible'])
        for option in offer['options']:
            identity = str(option['id'])
            if identity not in visible:
                continue
            if offer['format'] == 'albums':
                level, key = 'release', albums[identity]
            else:
                recording = option.get('recording_id')
                if str(recording) != identity or recording not in songs:
                    continue
                level, key = 'recording', songs[recording][1]
            marker = (owner, offer['id'], key)
            if marker not in seen:
                seen.add(marker)
                add(owner, level, key, 1, known)
    for level, key, count, at in listener_state.discovery_views(reader.conn, now):
        add('device', level, key, count, at)
    # A visible recording can identify its artist, never its listening context.
    shown = {key for levels in totals.values() for key in levels['recording']}
    artists = listener_state.visible_artists(reader.conn, shown)
    for owner, levels in totals.items():
        for key, (count, at) in list(levels['recording'].items()):
            if key not in artists:
                del levels['recording'][key]
            elif artist := artists[key]:
                add(owner, 'artist', artist, count, at)
    return totals


def for_listener(store, account, now, *, publication=None):
    """Absent subjects are unseen. A view-only subject has zero plays and days."""
    def read():
        document = publication if publication is not None else store.rec_proposals.get_proposals(PERMANENT_SURFACE) or {}
        current = document.get('current', {})
        levels = _levels()
        if 'familiarity' in document and current['through'] <= now:
            levels = deepcopy(document['familiarity'].get(str(account), levels))
            window = listening_window(store, now)
            for row in current['responses']:
                if row['account'] != account or row['known_at'] > now:
                    continue
                timing = window.temporary_evidence(row['at'], account, current['horizon'])
                observe_listen(levels, row, current['listener_artists'].get(row['key']),
                               timing['layer'] if timing else 'permanent')
        offers = listener_affinity.choice_support(store).get('visible_offers', {})
        for owner, field in ((str(account), 'views'), ('device', 'device_views')):
            for level, subjects in offers.get(owner, {}).items():
                for key, (count, latest) in subjects.items():
                    if latest <= now:
                        levels[level].setdefault(key, _counts())[field] = count
        params = rec_params.get_params(store, listener_confidence.PARAMETERS)
        for subjects in levels.values():
            for counts in subjects.values():
                counts['days'] = len(counts.pop('dates'))
                days = counts['days'] - len(counts.pop('linked_dates', ()))
                counts.pop('last_episode', None)
                # Certainty of exposure is unsigned. Hearing a song is still
                # a fact after the response to it has faded.
                detail = listener_confidence.reliability(days, 1., params)
                counts.update(confidence=detail['confidence'], reliability=detail)
        return levels
    return read() if publication is not None else store.memoized_read(('listener-familiarity', account, now), read)
