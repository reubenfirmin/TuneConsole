"""Catalog-first recording lookup; provider access is metadata only.

Each operation owns one catalog index and query cache. Local association,
Spotify library transfers and history attribution share the evidence policy.
Failed requests are never cached as successful empty searches.
"""
from collections import defaultdict
import logging
import re

from yt_playlist.core import recording_matching as policy
from yt_playlist.core.work_budget import WorkClosing, check_stopping
from yt_playlist.core.recording_evidence import (
    assess_recording, recording_query, required_evidence, select_recording, upload_title,
)
from yt_playlist.controllers.recording_evidence import MatchingEvidence, lookup_failure
from yt_playlist.providers import musicbrainz
from yt_playlist.util.matching import artist_key, normalize
from yt_playlist.util.recording_names import full_title, title_parts
from yt_playlist.util.retry import with_retry
from yt_playlist.util.song_versions import VERSION_LABEL

logger = logging.getLogger(__name__)


def _upload_descriptions(row):
    """Yield raw metadata plus an 'Artist - Title' upload split when present."""
    yield row
    title = row.get('title')
    if not isinstance(title, str):
        return
    parts = re.split(r'\s+[-–—]\s+', title, maxsplit=1)
    if len(parts) != 2:
        return
    performer, song = (part.strip() for part in parts)
    if not performer or not song or VERSION_LABEL.fullmatch(song):
        return
    base = {k: v for k, v in row.items() if k not in ('credits', 'performer_ids', 'performer_profiles')}
    yield {**base, 'title': song, 'artist': performer, 'artists': [{'name': performer}], 'version': ''}


class RecordingMatcher:
    def __init__(self, rows=(), aliases=None, *, retry=with_retry, metadata=musicbrainz):
        self.by_title = defaultdict(list)
        self.by_video = {}
        for row in rows:
            for key in policy.index_keys(row):
                self.by_title[key].append(row)
            if row.get('video_id'):
                self.by_video.setdefault(row['video_id'], row)
        self.aliases = aliases or {}
        self.searches, self.albums = {}, {}
        self.playability = {}
        self.metadata = metadata
        self.recordings, self.recording_searches = {}, {}
        self.evidence = MatchingEvidence(metadata)
        self.pending = {}
        self._by_second = None
        self.retry = retry

    def catalog(self, row, *, youtube=False, enrich=True):
        candidates = {id(candidate): candidate for key in policy.index_keys(row)
                      for candidate in self.by_title.get(key, ())}
        return self.select(row, candidates.values(), youtube=youtube, enrich=enrich)

    def assessment(self, wanted, candidate, *, require_duration=False):
        described, _ = upload_title(candidate)
        proof = self.evidence.proofs.get(recording_query(candidate, described=described))
        return assess_recording(wanted, candidate, aliases=self.aliases, proof=proof,
                                require_duration=require_duration)

    def acquire_evidence(self, comparisons):
        self.evidence.acquire(required_evidence(comparisons))

    def select(self, row, candidates, *, youtube=False, require_duration=False, enrich=True):
        candidates = tuple(candidates)
        assessments = [self.assessment(row, candidate, require_duration=require_duration)
                       for candidate in candidates]
        result = select_recording(row, assessments, youtube=youtube, aliases=self.aliases)
        if enrich and not result['match'] and result['status'] != 'ambiguous':
            self.acquire_evidence(item for item in assessments
                                  if not youtube or not policy.unavailable_source(item.candidate))
            assessments = [self.assessment(row, candidate, require_duration=require_duration)
                           for candidate in candidates]
            result = select_recording(row, assessments, youtube=youtube, aliases=self.aliases)
        if not result['match'] and result['status'] != 'ambiguous' and any(
                self.evidence.proofs[assessment.request.query].deferred
                for assessment in assessments if assessment.request
                and (not youtube or not policy.unavailable_source(assessment.candidate))
                and assessment.request.query in self.evidence.proofs):
            result['status'] = 'lookup_failed'
        return result

    def details(self, reference):
        if reference not in self.recordings:
            payload = self.metadata.recording_details(reference)
            if payload.get('id') != reference:
                raise ValueError('MusicBrainz returned a different recording reference')
            self.recordings[reference] = payload
        return self.recordings[reference]

    def comparison(self, wanted, candidate):
        # Comparison stays pure. Acquisition is an explicit preceding stage,
        # shared by catalog selection, importer preparation and playlist checks.
        return self.assessment(wanted, candidate).reason

    def match_context(self, playing, entries):
        """Match playing metadata locally against queue entries, including 'Artist - Title' uploads."""
        if not (playing.get('title') and playing.get('artist')):
            return []
        playing_descs = tuple(_upload_descriptions(playing))
        entry_descs = [(entry, tuple(_upload_descriptions(entry))) for entry in entries]
        strict = [
            entry for entry, descs in entry_descs
            if any(self.comparison(left, right) == 'matched'
                   for left in playing_descs for right in descs)
        ]
        if strict:
            return strict
        def _loose_pair(left, right):
            left_title = normalize(full_title(left))
            right_title = normalize(full_title(right))
            if not left_title or not right_title or left_title != right_title:
                return False
            if policy.performer_comparison(left, right, aliases=self.aliases, supported=False) == 'matched':
                return True
            left_artist = artist_key(left.get('artist') or '')
            right_artist = artist_key(right.get('artist') or '')
            return bool(left_artist and left_artist == right_artist)

        return [
            entry for entry, descs in entry_descs
            if any(_loose_pair(left, right) for left in playing_descs for right in descs)
        ]

    def playlist_equivalent(self, wanted, candidate):
        reason = self.comparison(wanted, candidate)
        if reason == 'matched':
            return True
        if (reason != 'different_duration' or not candidate.get('mb_recording_id')
                or not policy.agrees({**wanted, 'duration_s': None, 'duration_seconds': None, 'duration': None},
                                     {**candidate, 'duration_s': None, 'duration_seconds': None, 'duration': None},
                                     aliases=self.aliases)):
            return False
        original = self.recordings.get(candidate['mb_recording_id'])
        if original is None:
            return False
        if not policy.corroborates(candidate, original, aliases=self.aliases):
            return False
        key = policy.description_key(wanted)
        for lead in self.recording_searches.get(key, ()):
            if reference := lead.get('id'):
                if reference in self.recordings and policy.playlist_remaster_equivalent(
                                                       wanted, candidate, self.recordings[reference], original,
                                                       aliases=self.aliases):
                    return True
        return False

    def same_playlist(self, source, target):
        if any(policy.text_key(row.get('title')) in ('deleted video', 'private video')
               or not row.get('title') or not policy.artists(row) for row in target):
            # An unidentified occurrence cannot prove different membership.
            # Leave comparison unfinished instead of creating a duplicate.
            raise ValueError('Existing playlist has unidentified recordings')
        if len(source) != len(target):
            return False
        # A known title/version difference already establishes different
        # contents. Do not make that decision depend on unrelated provider
        # evidence for another song in the same playlist.
        titles = {key for row in target for key in policy.index_keys(row)}
        if any(not policy.index_keys(row) & titles for row in source):
            return False
        pairs = [(left, right) for left in source for right in target
                 if policy.index_keys(left) & policy.index_keys(right)]
        self.acquire_evidence(self.assessment(left, right) for left, right in pairs)
        # An uncertain comparison cannot authorize another playlist creation.
        # Selection can report a deferred lookup; equality must leave the write
        # unfinished until its useful missing evidence can be checked.
        for left, right in pairs:
            item = self.assessment(left, right)
            if item.request and item.request.query in self.evidence.proofs:
                proof = self.evidence.proofs[item.request.query]
                if proof.deferred:
                    raise lookup_failure(proof.error, 'Playlist recording evidence is temporarily unavailable') from proof.error
        self._prepare_remaster_evidence(pairs)
        return policy.same_playlist(source, target, equivalent=self.playlist_equivalent)

    def _prepare_remaster_evidence(self, pairs):
        for wanted, candidate in pairs:
            if (self.comparison(wanted, candidate) != 'different_duration'
                    or not candidate.get('mb_recording_id')
                    or not policy.agrees({**wanted, 'duration_s': None, 'duration_seconds': None, 'duration': None},
                        {**candidate, 'duration_s': None, 'duration_seconds': None, 'duration': None},
                        aliases=self.aliases)):
                continue
            original = self.details(candidate['mb_recording_id'])
            if not policy.corroborates(candidate, original, aliases=self.aliases):
                continue
            key = policy.description_key(wanted)
            if key not in self.recording_searches:
                self.recording_searches[key] = self.metadata.recording_candidates(
                    full_title(wanted), wanted.get('artist') or '', album=policy.album(wanted),
                    duration_s=policy.duration(wanted))
            for lead in self.recording_searches[key]:
                if reference := lead.get('id'):
                    self.details(reference)

    def search(self, client, query, kind):
        key = query, kind
        if key not in self.searches:
            # Quoted alternatives must retain the supplied spelling. YTM can
            # otherwise silently replace rare recording and artist names.
            options = {'ignore_spelling': True} if query.startswith('"') else {}
            self.searches[key] = self.retry(lambda: client.search(query, filter=kind, **options)) or []
        return self.searches[key]

    def _spelling_candidates(self, row, candidates):
        seconds = policy.duration(row)
        if not seconds:
            return
        if self._by_second is None:
            self._by_second = defaultdict(list)
            for item in self.by_video.values():
                if length := policy.duration(item):
                    self._by_second[int(length)].append(item)
        for second in range(int(seconds) - 2, int(seconds) + 3):
            for item in self._by_second.get(second, ()):
                video = item['video_id']
                if video not in candidates and policy.import_spelling_agrees(row, item, self.aliases):
                    candidates[video] = {**item, **policy.youtube_row(item), 'version': ''}

    def _youtube_selection(self, row, client, context, *, spelling=False):
        candidates, rejected, failures = context['candidates'], context['rejected'], context['failures']
        while True:
            check_stopping()
            result = self.select(row, ({**candidate, 'isAvailable': False}
                if video in rejected else candidate for video, candidate in candidates.items()),
                youtube=True, enrich=False)
            if (spelling and result['status'] in ('unmatched', 'lookup_failed', 'unavailable')
                    and 'fallback' not in context):
                self._spelling_candidates(row, candidates)
                def compare(wanted, candidate):
                    return ('matched' if policy.import_spelling_agrees(wanted, candidate, self.aliases)
                            else 'different_title_or_version')
                corrected = policy.select(row, (c for v, c in candidates.items() if v not in rejected),
                                          youtube=True, aliases=self.aliases, compare=compare)
                if corrected['status'] in ('matched', 'ambiguous'):
                    result = corrected
            if not result['match']:
                if failures:
                    return {**result, 'status': 'lookup_failed'}
                return context.get('fallback', result) if result['status'] != 'ambiguous' else result
            selected = result['match']
            video = selected.get('videoId') or selected.get('video_id')
            try:
                if video not in self.playability:
                    payload = self.retry(lambda: client.get_song(video))
                    status = payload.get('playabilityStatus', {}).get('status')
                    if status not in ('OK', 'UNPLAYABLE'):
                        raise ValueError('YouTube source availability is unconfirmed')
                    if status == 'OK' and payload.get('videoDetails', {}).get('videoId') != video:
                        raise ValueError('YouTube returned a different source')
                    self.playability[video] = status == 'OK'
                if self.playability[video]:
                    return result
            except WorkClosing:
                raise
            except Exception as error:
                failures.append(error)
            # Exclude only this source for this operation, then consider another
            # upload. An alias or title proof does not bypass live playability.
            rejected.add(video)

    def enrich_youtube(self, rows, client, *, spelling=False):
        """Batch missing facts, then reassess retained candidates without searching."""
        rows = tuple(rows)
        comparisons = []
        for row in rows:
            context = self.pending[policy.description_key(row)]
            candidates = context['candidates']
            # Extra alias matches cannot resolve two already qualifying
            # recordings. Nor can metadata make a rejected source playable.
            # Investigate only facts that could change the selected outcome.
            ordinary = self.select(row, candidates.values(), youtube=True, enrich=False)
            if ordinary['status'] == 'ambiguous':
                continue
            comparisons.extend(self.assessment(row, candidate) for video, candidate in candidates.items()
                if video not in context['rejected'] and not policy.unavailable_source(candidate))
        self.acquire_evidence(comparisons)
        return {policy.description_key(row): self._youtube_selection(
            row, client, self.pending[policy.description_key(row)], spelling=spelling) for row in rows}

    def youtube(self, row, client, *, enrich=True, spelling=False):
        candidates = {candidate['video_id']: {**candidate, **policy.youtube_row(candidate), 'version': ''}
            for key in policy.index_keys(row) for candidate in self.by_title.get(key, ())
            if candidate.get('video_id')}
        context = {'candidates': candidates, 'rejected': set(), 'failures': []}
        self.pending[policy.description_key(row)] = context
        result = self._youtube_selection(row, client, context, spelling=spelling)
        if result['match']:
            return result
        if result['status'] == 'ambiguous':
            # Catalog selection identifies an existing recording. Retrieval
            # selects a provider source from its own descriptions. Carrying the
            # catalog's duplicate recording IDs into that pool would make even
            # a clear provider result inherit a tie it did not report. Retain
            # the catalog decision if retrieval cannot improve on it.
            context['fallback'] = result
            candidates.clear()
        for results, error in self.retrieve(row, client):
            if error is not None:
                context['failures'].append(error)
                continue
            for candidate in results:
                if isinstance(candidate, dict) and (video := candidate.get('videoId')):
                    # Fresh provider descriptions supersede cached source
                    # descriptions, including old uploader-as-artist metadata.
                    # Do not carry a catalog recording ID onto a search lead.
                    candidates[video] = candidate
            result = self._youtube_selection(row, client, context)
            if result['match']:
                return result
        if enrich:
            return self.enrich_youtube((row,), client, spelling=spelling)[policy.description_key(row)]
        return result

    def retrieve(self, row, client):
        """Supply the same search alternatives to Spotify and local identification."""
        title, artist = full_title(row), row.get('artist') or ''
        titles = dict.fromkeys((title, row.get('provider_title')))
        # A title can carry several separately written qualifiers. Broaden
        # retrieval through each base title while comparison retains them all.
        base = title
        while (shorter := title_parts({'title': base})[0]) != base:
            titles[shorter] = None
            base = shorter
        artist_names = {}
        for credit in (artist, *sorted(policy.artists(row, self.aliases))):
            artist_names.setdefault(policy.text_key(credit), credit)
        queries = list(dict.fromkeys(query for supplied in titles if supplied
            for credit in artist_names.values()
            for query in (f'{supplied} {credit}'.strip(), f'"{supplied}" {credit}'.strip())))
        for query in queries:
            for kind in ('songs', 'videos'):
                check_stopping()
                try:
                    results = self.search(client, query, kind)
                except WorkClosing:
                    raise
                except Exception as exc:
                    yield (), exc
                    continue
                yield results, None
        # Album tracklists recover recordings omitted by song/video search.
        if release := policy.album(row):
            results = {}
            for query in (f'{release} {artist}'.strip(), f'"{release}" {artist}'.strip(), f'"{release}"'):
                try:
                    results.update((item.get('browseId'), item)
                        for item in self.search(client, query, 'albums') if isinstance(item, dict))
                except WorkClosing:
                    raise
                except Exception as exc:
                    yield (), exc
            try:
                for item in results.values():
                    if (policy.text_key(item.get('title')) != policy.text_key(release)
                            or not policy.artists(row, self.aliases) & policy.artists(item, self.aliases)):
                        continue
                    browse = item.get('browseId')
                    if not browse:
                        continue
                    if browse not in self.albums:
                        self.albums[browse] = self.retry(lambda: client.get_album(browse))
                    album = self.albums[browse]
                    tracks = [{**track, 'artists': track.get('artists') or album.get('artists'),
                               'album': {'name': album.get('title') or release, 'id': browse}}
                              for track in album.get('tracks', ())]
                    yield tracks, None
            except WorkClosing:
                raise
            except Exception as exc:
                yield (), exc
