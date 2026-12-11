"""Bounded provider acquisition; provider policies consume returned envelopes."""

from yt_playlist.core.activity import WorkBudgetExceeded, WorkClosing
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.util.matching import lookup_title, primary_artist


def musicbrainz_search(policy, search, title, artist):
    matches = getattr(policy, '_matches_recording', None) or policy.matches_recording
    cleaned = lookup_title(title) or title
    recs = [row for row in search(cleaned, artist) if matches(row, cleaned, artist)]
    if not recs:
        stripped = policy._strip_parens(cleaned)
        if stripped and stripped != cleaned:
            recs = [row for row in search(stripped, artist) if matches(row, cleaned, artist)]
    if not recs and ',' in (artist or ''):
        lead = primary_artist(artist)
        if lead and lead != artist.strip():
            query_title = lookup_title(title, strip_feat=True) or cleaned
            recs = [row for row in search(query_title, lead) if matches(row, query_title, lead)]
    return recs


def wikidata_enrich(track, recording, lookup, *, project, linked_entity,
                    work_candidate, work_observation, recording_details, saved_work, recognized):
    """Prefer direct claims, then a verified whole-song genre for this version.

    Work evidence stays scoped to the song. Remixes, live performances, covers,
    medleys and identified partial recordings cannot borrow it. This remains one
    provider vote in the normal waterfall, and an unavailable work lookup must
    remain retryable.
    """
    import urllib.error
    from yt_playlist.providers.base import EnrichmentResult

    entity = linked_entity(track.get('wikidata_recording_id'))
    rows = lookup('recording', recording, entity=entity)
    direct = project(rows, recording, entity=entity)
    if recognized(direct.genre_tags):
        return direct
    candidate = saved_work()
    if candidate is None:
        try:
            payload = recording_details(recording)
        except IntegrationUnavailable:
            # The IAO records the retry. Preserve the completed recording check
            # rather than discarding its observations with the failed fallback.
            return EnrichmentResult('wikidata', {}, direct.observations)
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise
            error.close()
            payload = {}
        # A fallback can fill missing MusicBrainz evidence too. Publish it under
        # its actual provider through the normal sink, even if Wikidata is empty
        # or temporarily unavailable. It is not a second genre vote.
        if payload.get('id') == recording:
            observation = work_observation(payload)
            if observation is not None:
                direct.supporting_observations['musicbrainz'] = (observation,)
        candidate = work_candidate(track, recording, payload)
    if not candidate:
        return direct
    try:
        rows = lookup('work', candidate['work_reference'])
    except IntegrationUnavailable:
        return EnrichmentResult('wikidata', {}, direct.observations,
                                supporting_observations=direct.supporting_observations)
    work = project(rows, recording, scope='work', work=candidate)
    return EnrichmentResult('wikidata', {}, direct.observations + work.observations,
                            genre_tags=work.genre_tags, supporting_observations=direct.supporting_observations)


def discogs_enrich(policy, search, details, title, artist, tok, *, observations=None, credits=None,
                   genre_tags=None):
    cleaned_title = lookup_title(title) or title
    attempts = [(cleaned_title, artist)]
    fallback_title = lookup_title(title, strip_feat=True) or cleaned_title
    fallback_artist = primary_artist(artist) or artist
    if fallback_title != cleaned_title or fallback_artist != (artist or '').strip():
        attempts.append((fallback_title, fallback_artist))
    results = []
    artist_credits = []
    matched_title, matched_artist = cleaned_title, artist
    try:
        for attempt_title, attempt_artist in attempts:
            query = ' '.join(value for value in (attempt_artist, attempt_title) if value).strip()
            for candidate in search(query, tok):
                release = None
                if not policy._matches_release(candidate, attempt_title, attempt_artist):
                    if not policy.needs_tracklist(candidate, attempt_title, attempt_artist):
                        continue
                    try:
                        release = details(int(candidate['id']), tok=tok) or {}
                    except (WorkClosing, WorkBudgetExceeded):
                        raise
                    except Exception as error:
                        policy._record_failure(error)
                        continue
                if policy._matches_release(candidate, attempt_title, attempt_artist, release=release):
                    if release is None and candidate.get('id') and (credits is not None or genre_tags is not None):
                        try:
                            release = details(int(candidate['id']), tok=tok) or {}
                        except (WorkClosing, WorkBudgetExceeded):
                            raise
                        except Exception as error:
                            policy._record_failure(error)
                    results.append((candidate, release))
                    if credits is not None:
                        from yt_playlist.util.artist_credits import discogs
                        artist_credits.append(discogs(release or {}, attempt_title))
            if results:
                matched_title, matched_artist = attempt_title, attempt_artist
                break
    except (WorkClosing, WorkBudgetExceeded):
        raise
    except Exception as error:
        policy._record_failure(error)
        policy.logger.warning('Discogs search failed for %r / %r: %s', title, artist, error)
        return None
    if credits is not None:
        from yt_playlist.util.artist_credits import consensus
        credits.extend(consensus(artist_credits))
    return policy.project(results, matched_title, matched_artist, observations=observations, genre_tags=genre_tags)


def musicbrainz_genre_year(policy, get, recordings, *, includes, title='', observations=None):
    if not recordings:
        return [], None
    rec = recordings[0]
    full = {}
    mbid = rec.get('id')
    if mbid:
        try:
            full = get(f'recording/{mbid}', {'inc': includes, 'fmt': 'json'})
        except IntegrationUnavailable:
            return policy.project(recordings, full, observations=observations)
        except (WorkClosing, WorkBudgetExceeded):
            raise
        except Exception as error:
            policy.logger.debug('MB lookup failed for %s: %s', mbid, error)
    # The controller supplies the detail's ISRCs to the outer result; the pure
    # projection never mutates its search envelope.
    if full.get('isrcs'):
        rec['isrcs'] = list(full['isrcs'])
    return policy.project(recordings, full, observations=observations)


def lastfm_enrich(policy, get, page, title, artist, key, *, observations=None):
    from yt_playlist.core import provider_queries
    if not provider_queries.lastfm_ready(title, artist):
        return [], None
    common = {'api_key': key, 'format': 'json', 'autocorrect': '1'}
    try:
        info = get({'method': 'track.getinfo', 'artist': artist, 'track': title, **common})
    except (WorkClosing, WorkBudgetExceeded):
        raise
    except Exception as error:
        policy._record_failure(error)
        if isinstance(error, IntegrationUnavailable) and error.deferred:
            policy.logger.debug('Last.fm getInfo deferred for %r / %r: %s', title, artist, error)
        else:
            policy.logger.warning('Last.fm getInfo failed for %r / %r: %s', title, artist, error)
        return [], None
    result = policy.project(info, title, artist, observations=observations)
    tags, year = result['genre_tags'], result['year']
    if not tags and result['match']['title_artist_match']:
        try:
            tags = get({'method': 'track.gettoptags', 'artist': artist, 'track': title, **common})
            tags = policy.project_top_tags(tags, result, observations=observations)
        except (WorkClosing, WorkBudgetExceeded):
            raise
        except Exception as error:
            policy._record_failure(error)
            policy.logger.info('Last.fm track top tags unavailable for %r / %r: %s', title, artist, error)
    if not year and result['album_url']:
        try:
            year = policy._page_release_year(page(result['album_url']))
        except (WorkClosing, WorkBudgetExceeded):
            raise
        except Exception as error:
            policy._record_failure(error)
            policy.logger.debug('Last.fm album page unavailable: %s', error)
    return tags, year


def acousticbrainz_read(mbid, read, record_failure, logger):
    """Acquire both bounded endpoints independently; retain either successful half."""
    result = []
    for endpoint in ('low-level', 'high-level'):
        data = {}
        if mbid:
            try:
                data = read(mbid, endpoint)
            except (WorkClosing, WorkBudgetExceeded):
                raise
            except Exception as error:
                record_failure(error)
                logger.debug('AcousticBrainz %s miss for %s: %s', endpoint, mbid, error)
        result.append(data)
    return tuple(result)


def lastfm_artist_genre(policy, get, artist, key, *, matcher=None):
    if not key or not artist:
        return None
    try:
        tags = get({'method': 'artist.gettoptags', 'artist': artist, 'api_key': key,
                    'format': 'json', 'autocorrect': '1'})
    except (WorkClosing, WorkBudgetExceeded):
        raise
    except Exception as error:
        policy._record_failure(error)
        if isinstance(error, IntegrationUnavailable) and error.deferred:
            policy.logger.debug('Last.fm artist top tags deferred for %r: %s', artist, error)
        else:
            policy.logger.warning('Last.fm artist top tags failed for %r: %s', artist, error)
        return None
    return policy.genres.pick_genre(policy._tag_names(tags), matcher)
