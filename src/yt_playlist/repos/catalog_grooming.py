"""Small, resumable catalog sweeps for source mix labels and song evidence."""
from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
import json
import re
from uuid import uuid4

from yt_playlist.repos import catalog_artist_evidence, catalog_source_grooming, metadata_native
from yt_playlist.repos import recording_relationships, recording_versions, worker_settings
from yt_playlist.repos.base import Repo, lookup_read, snapshot_read, synchronized
from yt_playlist.core.metadata_values import CORRECTED_FIELD_BITS, has_corrected_field
from yt_playlist.repos.catalog_query import enrichment_recordings_sql
from yt_playlist.util.matching import normalize
from yt_playlist.util.song_versions import TITLE_QUALIFIER, song_family, song_title as _song_title
from yt_playlist.core.sql import chunked, in_placeholders


STATE = 'catalog_relationship_groom_v1'
WORK_STATE = 'catalog_provider_work_sweep'
CREDIT_STATE = 'catalog_youtube_credits_sweep'
BATCH_SIZE = 200
REVISIT_SECONDS = 3600
WORK_REVISIT_SECONDS = 7 * 24 * 3600
MIX_LABEL = re.compile(r'(?i)[\[(]\s*(unmixed|mixed)(?:\s+(?:version|edit))?\s*[\])]')
ALBUM_MIX_LABEL = re.compile(
    r'(?i)(?:(?:the\s+)?(?:full\s+)?(un[- ]?mixed|mixed)(?:\s+(?:version|edit|track)s?)?'
    r'|(?:continuous\s+)?dj\s+mix(?:\s+by\s+\S.*)?)')
ALBUM_MIX_CREDIT = re.compile(r'(?i)\bmixed(?:\s*&\s*compiled)?\s+by\s+\S')
SONG_SOURCE_FIELDS = ('video_id', 'orig_title', 'orig_artist', 'album', 'duration_s',
                      'video_type', 'artist_browse_id', 'album_browse_id')


def _state(conn):
    return json.loads(worker_settings.read(conn, STATE, '{}'))


def due(conn, now):
    state = _state(conn)
    return not state.get('song_versions_done') or now >= state.get('next_at', 0)


def revisit_song(conn, recording, title):
    """Reconsider both sides of a song after new attributable source evidence."""
    earliest = conn.execute('SELECT min(recording_id) FROM track_sources WHERE groom_song_family(orig_title)=?',
                            (song_family(title or ''),)).fetchone()[0]
    first = min(recording, earliest or recording) - 1
    state = _state(conn)
    state['version_cursor'] = min(state.get('version_cursor', first), first)
    state.update(song_versions_done=False, album_done=False)
    state.pop('next_at', None)
    worker_settings.save(conn, STATE, json.dumps(state))


def _mix_context(source):
    """Read explicit version labels, not incidental words in a song title.

    Releases also label discs with suffixes such as Berlin/Unmixed. Require
    the complete final album segment; Mixed Emotions is not a version label.
    Explicit DJ Mix labels can include Continuous and the credited DJ's name.
    Contradictory explicit labels leave the source unclassified.
    """
    labels = {match.group(1).casefold()
              for field in ('orig_title', 'album')
              for match in MIX_LABEL.finditer(source[field] or '')}
    album = source['album'] or ''
    segments = [match.group(1) for match in TITLE_QUALIFIER.finditer(album)]
    segments.append(re.split(r'[/|:]|\s[-–—]\s', album)[-1])
    for segment in segments:
        label = ALBUM_MIX_LABEL.fullmatch(segment.strip())
        if label:
            labels.add('unmixed' if (label.group(1) or '').casefold().startswith('un') else 'mixed')
    if ALBUM_MIX_CREDIT.search(album):
        labels.add('mixed')
    return next(iter(labels)) if len(labels) == 1 else None


def _official_album_track_inputs(conn, recordings):
    """Read only the requested song families and their provider-backed credits."""
    # The cursor bounds the recordings being judged, not their peers. Read each
    # requested family in full: a listener split or contrary composition evidence
    # on a later recording must constrain its peers too. Nothing outside these
    # families is materialized or reconciled by this batch.
    placeholders = in_placeholders(recordings)
    families = {song_family(row['orig_title'] or '')
                for row in conn.execute(f'''
                    SELECT orig_title FROM track_sources
                    WHERE recording_id IN ({placeholders}) AND source_type='youtube'
                ''', recordings)}
    families = sorted(title for title in families if title)
    if not families:
        return [], {}
    requested = ','.join('(?)' for _ in families)
    scope = enrichment_recordings_sql('''
        SELECT DISTINCT r.id,r.identity_key FROM recordings r
        JOIN matched m ON m.recording_id=r.id
    ''')
    sources = [dict(row) for row in conn.execute(f'''
        WITH requested_families(title) AS (VALUES {requested}),
        matched AS MATERIALIZED (
            SELECT s.id,s.recording_id,s.video_id,s.orig_title,s.orig_artist,s.album,s.duration_s,
                   s.artist_browse_id,s.album_browse_id,s.video_type,s.corrected_fields_mask
            FROM track_sources s JOIN requested_families f
              ON groom_song_family(s.orig_title)=f.title
            WHERE s.source_type='youtube' AND s.video_type='MUSIC_VIDEO_TYPE_ATV'
              AND s.effective_available IS NOT 0
              AND s.orig_title IS NOT NULL AND s.orig_artist IS NOT NULL
              AND s.album IS NOT NULL AND s.album_browse_id IS NOT NULL
        ), scope AS ({scope})
        SELECT s.id AS source_id,s.recording_id,s.video_id,s.orig_title,s.orig_artist,s.album,s.duration_s,
               s.artist_browse_id,s.album_browse_id,s.video_type,s.corrected_fields_mask
        FROM matched s JOIN scope ON scope.recording_id=s.recording_id
        ORDER BY s.id
    ''', families)]
    if not sources:
        return [], {}
    credits = catalog_artist_evidence.source_credits(conn, [row['source_id'] for row in sources])
    return sources, credits


def _official_album_track_groups(conn, recordings):
    """Derive song groups from official YouTube release and version evidence.

    Album names never constrain song identity. Matching durations corroborate
    unlabelled official tracks; explicit track or release version labels also
    support different lengths. Require attributable releases, exact underlying
    titles and complete, provider-backed performing credits. Compilations can
    omit contributor IDs; an already provider-backed canonical credit can
    supply a missing raw ID. Names alone cannot supply identity, and conflicting
    identified artists remain unresolved.
    Different complete credits additionally require the same attributed writer
    set from both exact official videos and a shared verified performer, or
    unambiguous attribution of those writers to verified original performers.
    Dated version titles additionally require identical exact-video writers
    and the same complete performer credit before crossing title families.
    These are song relationships, never permission to merge exact recordings.
    """
    sources, credits = _official_album_track_inputs(conn, recordings)
    supported = defaultdict(list)
    written = defaultdict(list)
    rec_ids = sorted({row['recording_id'] for row in sources})
    corrected_recordings = dict.fromkeys(rec_ids, False)
    if rec_ids:
        latest_ops = {}
        for batch in chunked(rec_ids):
            marks = in_placeholders(batch)
            for rec_id, field, operation, rn in conn.execute(
                f'''SELECT recording_id, field, operation,
                           ROW_NUMBER() OVER (PARTITION BY recording_id, field ORDER BY id DESC) AS rn
                    FROM recording_metadata_events
                    WHERE recording_id IN ({marks})
                      AND operation IN ('edit','resolve','reset')
                      AND field IN ('title','artist')''',
                batch,
            ):
                if rn == 1:
                    latest_ops.setdefault(rec_id, {})[field] = operation
        for rec_id, ops in latest_ops.items():
            corrected_recordings[rec_id] = any(op != 'reset' for op in ops.values())
    for row in sources:
        # A listener correction is contrary evidence. Do not restore a provider
        # guess over it; explicit relationship review remains available.
        if corrected_recordings[row['recording_id']]:
            continue
        if has_corrected_field(
            row['corrected_fields_mask'],
            'orig_title', 'orig_artist', 'album', 'duration_s',
            'artist_browse_id', 'album_browse_id',
        ):
            continue
        title, artist, album = (row[field].strip().casefold() for field in
                                ('orig_title', 'orig_artist', 'album'))
        if not all((title, artist, album, row['album_browse_id'].strip())):
            continue
        base, title_labelled = _song_title(title)
        _, release_labelled = _song_title(album)
        if base:
            credit = catalog_artist_evidence.supported_credit(row, credits)
            # Partition by the complete supported identities. An unrelated
            # homonym cannot veto a valid subgroup; two identified contributors
            # can share a name. An unidentified YouTube source supplies no identity.
            if credit is not None:
                labels = [field for field, labelled in
                          (('orig_title', title_labelled), ('album', release_labelled)) if labelled]
                source = {**dict(row), 'version_labels': labels}
                supported[base, credit].append(source)
                proof = metadata_native.source_values(conn, ('youtube', 'item', row['video_id'])).get('song_credits')
                proof = proof['value'] if proof else None
                if (proof and proof['source_metadata'] == {field: row[field] for field in SONG_SOURCE_FIELDS}
                        and proof['performing_artists'] == list(credit) and proof['writers']):
                    # A date widens discovery, not identity. Offshore '97 and
                    # Offshore can join only with the same attributed writers
                    # on both exact videos and the same complete artist credit.
                    # Do not strip years from ordinary composition comparisons.
                    family = song_family(title)
                    if base == family or title_labelled:
                        supported[family, ('dated', tuple(proof['writers']), credit)].append(
                            {**source, 'songwriter_credit': proof})
                    written[base, tuple(proof['writers'])].append({**source, 'songwriter_credit': proof})
                    # A shared verified performer plus the same exact-video
                    # writing credits can corroborate a song across differing
                    # complete performer credits. Never discard those credits.
                    for performer in credit:
                        supported[base, ('writers', tuple(proof['writers']), performer)].append(
                            {**source, 'songwriter_credit': proof})
    for (title, writers), family in written.items():
        # An original's own writing credit attributes the composer to its
        # verified performing identity. A cover must explicitly credit those
        # same writers on its exact video. Multiple identified namesakes leave
        # this attribution ambiguous, rather than joining their compositions.
        authors = {writer: {member['artist_id'] for source in family
                           for member in credits[source['source_id']] if normalize(member['credit']) == writer}
                   for writer in writers}
        if all(len(identities) == 1 for identities in authors.values()):
            author_ids = tuple(sorted({next(iter(values)) for values in authors.values()}))
            supported[title, ('composition', writers, author_ids)] = family
    groups, identities = {}, {}
    for (title, credit), family in supported.items():
        composition = credit[0] == 'composition'
        dated = credit[0] == 'dated'
        writer_match = composition or credit[0] == 'writers' or dated
        if dated and len({_song_title(source['orig_title'])[0] for source in family}) < 2:
            continue  # Exact-title comparisons already cover these sources.
        if (composition or credit[0] == 'writers') and len({
                tuple(source['songwriter_credit']['performing_artists']) for source in family}) < 2:
            continue  # The ordinary complete-credit comparison already covers these.
        labelled = any(source['version_labels'] for source in family)
        corroborated = defaultdict(list)
        for source in family:
            duration = source['duration_s']
            if composition or labelled or duration and duration > 0:
                corroborated[None if composition or labelled else duration].append(source)
        for duration, sources in corroborated.items():
            members = {source['recording_id'] for source in sources}
            if len(members) < 2:
                continue
            identity = (title, credit) if composition or labelled else (title, credit, duration)
            digest = sha256(json.dumps(identity, ensure_ascii=False).encode('utf-8')).hexdigest()
            group = 'youtube-song-version:' + digest
            groups[group] = members
            identities[group] = {
                'source': 'YouTube official song versions', 'title': title,
                'artist': sources[0]['orig_artist'].strip().casefold(),
                'performing_artists': sorted({member['artist_id'] for source in sources
                                              for member in credits[source['source_id']]}),
                'matching_evidence': 'attributed_songwriter' if composition else
                    'attributed_dated_version' if dated else
                    'explicit_version_label' if labelled else 'matching_duration',
                'sources': [{key: source[key] for key in (
                    'recording_id', 'video_id', 'orig_title', 'orig_artist', 'album',
                    'album_browse_id', 'artist_browse_id', 'duration_s', 'version_labels')} |
                    {'performing_credit': credits[source['source_id']]} |
                    ({'songwriter_credit': source['songwriter_credit']} if writer_match else {}) for source in sources]}
    return {group: (members, identities[group]) for group, members in
            recording_versions.compatible_album_track_groups(conn, groups).items()
            if members}


def _official_album_track_memberships(conn, recordings):
    placeholders = in_placeholders(recordings)
    return conn.execute(f'''
        SELECT l.recording_id,l.version_group_id FROM recording_relationships l
        WHERE l.kind='version_group' AND l.source='youtube_album_track'
          AND l.status='accepted' AND l.recording_id IN ({placeholders})
          AND {recording_relationships.CURRENT}
    ''', recordings).fetchall()


def _groom_official_album_tracks(conn, recordings, desired, current, now):
    changed = False
    for recording, group in current:
        if group not in desired or recording not in desired[group][0]:
            changed |= recording_relationships._add(
                conn, recording, 'version_group', 'version_group_id', group, 'withdrawn',
                {'reason': 'Provider album-track evidence changed'}, uuid4().hex, now,
                source='youtube_album_track', matcher_version='official-album-track-v1')
    for group, (members, identity) in desired.items():
        evidence = {**identity, 'identity_boundary': 'same song, exact recording unresolved'}
        for recording in members.intersection(recordings):
            changed |= recording_relationships._add(
                conn, recording, 'version_group', 'version_group_id', group, 'accepted',
                evidence, uuid4().hex, now, source='youtube_album_track',
                matcher_version='official-song-version-v6')
    return changed


def _work_subject(conn, recording):
    scoped = enrichment_recordings_sql('SELECT id,identity_key FROM recordings WHERE id=?')
    if conn.execute(f'SELECT 1 FROM ({scoped})', (recording,)).fetchone() is None:
        return {'recording_id': recording, 'references': [], 'sources': []}
    sources = []
    latest = {}
    for field, operation in conn.execute(
        '''SELECT field, operation FROM recording_metadata_events
           WHERE recording_id=? AND operation IN ('edit','resolve','reset')
             AND field IN ('title','artist')
           ORDER BY id DESC''',
        (recording,),
    ):
        latest.setdefault(field, operation)
    if not any(operation != 'reset' for operation in latest.values()):
        for row in conn.execute('''
            SELECT video_id,orig_title,orig_artist,album,duration_s,video_type,
                   artist_browse_id,album_browse_id,corrected_fields_mask
            FROM track_sources WHERE recording_id=? AND source_type='youtube'
              AND effective_available IS NOT 0
              AND orig_title IS NOT NULL AND orig_artist IS NOT NULL AND album IS NOT NULL
              AND duration_s>0 ORDER BY video_id
        ''', (recording,)):
            source = dict(row)
            mask = source.pop('corrected_fields_mask') or 0
            if (all(source[field].strip() for field in
                    ('orig_title', 'orig_artist', 'album'))
                    and not any(mask & CORRECTED_FIELD_BITS.get(field, 0) for field in source)):
                sources.append(source)
    references = {row[0]: [] for row in conn.execute('''
        SELECT DISTINCT value FROM recording_identifiers
        WHERE recording_id=? AND scheme='musicbrainz' AND entity_type='recording'
          AND source='musicbrainz' AND status IN ('candidate','conflicting')
        ORDER BY value
    ''', (recording,))}
    for row in conn.execute('''
        SELECT i.value AS reference,s.video_id,s.orig_title,s.orig_artist,s.album,
               s.duration_s,s.video_type,s.artist_browse_id,s.album_browse_id,
               s.corrected_fields_mask
        FROM recording_identifiers i JOIN track_sources s
          ON s.recording_id=i.recording_id AND s.video_id=i.input_video_id
        WHERE i.recording_id=? AND i.scheme='musicbrainz' AND i.entity_type='recording'
          AND i.source='musicbrainz' AND i.status='candidate'
          AND s.source_type='youtube' AND s.effective_available IS NOT 0
        ORDER BY i.value,s.video_id
    ''', (recording,)):
        source = dict(row)
        reference = source.pop('reference')
        mask = source.pop('corrected_fields_mask') or 0
        if has_corrected_field(mask, 'orig_title', 'orig_artist', 'album', 'duration_s'):
            continue
        if source not in references[reference]:
            references[reference].append(source)
    # General enrichment may retain a work suggestion from a more recent
    # recording lookup than its selected recording identifier. Investigate
    # that reference as a lead, corroborating it against each source as usual.
    from yt_playlist.util.musicbrainz_ids import recording_id_from_reference
    rel_ids = [row[0] for row in conn.execute(f'''
        SELECT l.id FROM recording_relationships l
        WHERE l.recording_id=? AND l.kind='performance_of' AND l.source='musicbrainz'
          AND l.status='candidate' AND {recording_relationships.CURRENT}
    ''', (recording,))]
    if rel_ids:
        ev_doc = recording_relationships.recording_evidence(conn, recording)
        for rel_id in rel_ids:
            reference = recording_id_from_reference((ev_doc.get(str(rel_id)) or {}).get('recording_reference'))
            if reference and reference not in references:
                references[reference] = sources.copy()
    return {'recording_id': recording,
            'references': [{'reference': reference, 'sources': captures}
                           for reference, captures in sorted(references.items())],
            'sources': sources}


def _album_work_inputs(conn, recordings):
    """Read the retained work proof and current subjects for this batch."""
    placeholders = in_placeholders(recordings)
    current = conn.execute(f'''
        SELECT l.id,l.recording_id FROM recording_relationships l
        WHERE l.kind='performance_of' AND l.status='accepted'
          AND l.source='musicbrainz'
          AND l.matcher_version IN ('official-album-work-v1','youtube-writer-work-v1')
          AND l.recording_id IN ({placeholders}) AND {recording_relationships.CURRENT}
    ''', recordings).fetchall()
    ev_cache = {}
    return [(recording, recording_relationships.relationship_evidence(conn, recording, rel_id, cache=ev_cache),
             _work_subject(conn, recording))
            for rel_id, recording in current]


def _unsupported_album_works(conn, recordings):
    """Read provider links whose local evidence no longer supports them."""
    unsupported = set()
    for recording, evidence, subject in _album_work_inputs(conn, recordings):
        if evidence.get('lookup') in ('source-metadata', 'source-writer-credits'):
            if not subject['sources'] or subject['sources'] != evidence.get('source_metadata'):
                unsupported.add(recording)
            continue
        references = [item['reference'] for item in subject['references']]
        support = evidence.get('support') or {}
        # Provider evidence retains title/artist; source rows use orig_*.
        # Compare the same fields without rewriting the retained evidence.
        source_fields = {'title': 'orig_title', 'artist': 'orig_artist'}
        support_fields = {source_fields.get(key, key): value for key, value in support.items()
                          if key != 'musicbrainz_length_ms'}
        supported = any(all(source.get(key) == value for key, value in support_fields.items())
                        and source.get('video_type') == 'MUSIC_VIDEO_TYPE_ATV'
                        for item in subject['references']
                        if item['reference'] == evidence.get('recording_reference')
                        for source in item['sources'])
        if (not support_fields or references != evidence.get('candidate_recording_references')
                or not supported):
            unsupported.add(recording)
    return unsupported


def _sweep_state(conn, state_key):
    state = json.loads(worker_settings.read(conn, state_key, '{}'))
    # The former queue only traversed saved enrichment IDs. Start the expanded
    # metadata queue once, even when that old cursor has a future weekly deadline.
    if state_key == WORK_STATE and not state.get('metadata_search'):
        return {'metadata_search': True}
    return state


def _work_state(conn):
    return _sweep_state(conn, WORK_STATE)


def _eligible_work_cte(*, official_only=False):
    scope = enrichment_recordings_sql('SELECT id,identity_key FROM recordings')
    official = "AND s.video_type='MUSIC_VIDEO_TYPE_ATV'" if official_only else ''
    return f'''
        WITH scoped AS MATERIALIZED ({scope}),
        scoped_sources AS MATERIALIZED (
            SELECT s.recording_id, s.video_type, groom_song_family(s.orig_title) AS family
            FROM track_sources s
            JOIN scoped ON scoped.recording_id=s.recording_id
            WHERE s.source_type='youtube' AND s.effective_available IS NOT 0
              AND s.duration_s>0
              AND s.orig_title IS NOT NULL AND s.orig_artist IS NOT NULL AND s.album IS NOT NULL
              AND trim(s.orig_title)!='' AND trim(s.orig_artist)!='' AND trim(s.album)!=''
        ),
        shared_families AS MATERIALIZED (
            SELECT family FROM scoped_sources
            WHERE family!=''
            GROUP BY family
            HAVING COUNT(DISTINCT recording_id)>=2
        ),
        eligible_recordings AS (
            SELECT DISTINCT s.recording_id
            FROM scoped_sources s
            WHERE 1=1 {official}
              AND (
                  s.family IN (SELECT family FROM shared_families)
                  OR EXISTS (
                      SELECT 1 FROM recording_relationships l
                      WHERE l.recording_id=s.recording_id
                        AND l.kind='performance_of' AND l.status='accepted'
                        AND {recording_relationships.CURRENT}
                  )
              )
        )
    '''


def _eligible_work_recording_ids(conn, *, official_only=False):
    cte = _eligible_work_cte(official_only=official_only)
    return {row[0] for row in conn.execute(f'{cte} SELECT recording_id FROM eligible_recordings')}


def _next_sweep_recording_id(conn, state, now, *, official_only=False):
    if now < state.get('next_at', 0):
        return None
    retries = {int(recording) for recording in state.get('retries', {})}
    cursor = 0 if 'next_at' in state else state.get('cursor', 0)
    cte = _eligible_work_cte(official_only=official_only)
    for (recording_id,) in conn.execute(
            f'{cte} SELECT recording_id FROM eligible_recordings WHERE recording_id>? ORDER BY recording_id',
            (cursor,)):
        if recording_id not in retries:
            return recording_id
    return None


def _has_next_sweep_subject(conn, now, *, state_key, official_only=False):
    state = _sweep_state(conn, state_key)
    retries = state.get('retries', {})
    if retries:
        due_ids = {int(recording) for recording, deadline in retries.items() if deadline <= now}
        if due_ids and due_ids & _eligible_work_recording_ids(conn, official_only=official_only):
            return True
    return _next_sweep_recording_id(conn, state, now, official_only=official_only) is not None


def _prepare_sweep_subject(conn, now, *, state_key, official_only=False):
    state = _sweep_state(conn, state_key)
    checkpoint = None
    retries = state.get('retries', {})
    if retries:
        eligible = _eligible_work_recording_ids(conn, official_only=official_only)
        pruned = {recording: deadline for recording, deadline in retries.items()
                  if int(recording) in eligible}
        if len(pruned) != len(retries):
            state = state.copy()
            if pruned:
                state['retries'] = pruned
            else:
                state.pop('retries', None)
            checkpoint = state
            retries = pruned
        due = [(deadline, int(recording)) for recording, deadline in retries.items() if deadline <= now]
        if due:
            return _work_subject(conn, min(due)[1]), checkpoint
    if now >= state.get('next_at', 0):
        recording_id = _next_sweep_recording_id(conn, state, now, official_only=official_only)
        if recording_id is not None:
            if 'next_at' in state:
                state = state.copy()
                state.pop('next_at')
                state.pop('cursor', None)
                checkpoint = state
            return _work_subject(conn, recording_id), checkpoint
        state = state.copy()
        state.pop('cursor', None)
        state['next_at'] = now + WORK_REVISIT_SECONDS
        checkpoint = state
    return None, checkpoint


def _defer_sweep_subject(conn, state_key, recording, now):
    state = _sweep_state(conn, state_key)
    state.setdefault('retries', {})[str(recording)] = now + REVISIT_SECONDS
    if 'next_at' not in state:
        state['cursor'] = max(state.get('cursor', 0), recording)
    worker_settings.save(conn, state_key, json.dumps(state))


def _finish_sweep_state(conn, state_key, recording):
    state = _sweep_state(conn, state_key)
    if str(recording) in state.get('retries', {}):
        del state['retries'][str(recording)]
        if not state['retries']:
            state.pop('retries')
    else:
        state['cursor'] = recording
        state.pop('next_at', None)
    worker_settings.save(conn, state_key, json.dumps(state))


def has_next_work_subject(conn, now):
    """Concrete write-validity check: whether any eligible recording remains in the sweep."""
    return _has_next_sweep_subject(conn, now, state_key=WORK_STATE, official_only=False)


def prepare_work_subject(conn, now):
    """Read the next subject and any sweep checkpoint without holding the writer."""
    return _prepare_sweep_subject(conn, now, state_key=WORK_STATE, official_only=False)


def defer_work_subject(conn, subject, now):
    """Keep proof untouched and retain a retry without blocking later recordings."""
    _defer_sweep_subject(conn, WORK_STATE, subject['recording_id'], now)


def finish_work_subject(conn, subject, candidate, now):
    """Commit a provider result only if its captured catalog input still agrees."""
    recording = subject['recording_id']
    if _work_subject(conn, recording) != subject:
        changed = recording_relationships.sync_supported_work(conn, recording, None, now)
        if changed:
            recording_relationships._changed(conn)
        # Retain the cursor so the new input is examined on the next pass.
        return changed
    changed = recording_relationships.sync_supported_work(conn, recording, candidate, now)
    if changed:
        recording_relationships._changed(conn)
    _finish_sweep_state(conn, WORK_STATE, recording)
    return changed


def has_next_credit_subject(conn, now):
    """Whether any eligible official YouTube recording remains in the song-credits sweep."""
    return _has_next_sweep_subject(conn, now, state_key=CREDIT_STATE, official_only=True)


def prepare_credit_subject(conn, now):
    """Read the next official YouTube recording for songwriter-credit capture."""
    return _prepare_sweep_subject(conn, now, state_key=CREDIT_STATE, official_only=True)


def defer_credit_subject(conn, subject, now):
    """Retain a per-recording YouTube credit retry without blocking later recordings."""
    _defer_sweep_subject(conn, CREDIT_STATE, subject['recording_id'], now)


def finish_credit_subject(conn, subject, now):
    """Advance the YouTube credits sweep only if its captured catalog input still agrees."""
    recording = subject['recording_id']
    if _work_subject(conn, recording) != subject:
        return False
    _finish_sweep_state(conn, CREDIT_STATE, recording)
    return True


def credit_retry_pending(conn, recording, now):
    """Whether the independent YouTube credit sweep already deferred this recording."""
    deadline = _sweep_state(conn, CREDIT_STATE).get('retries', {}).get(str(recording))
    return isinstance(deadline, (int, float)) and deadline > now


def credit_sweep_current(conn, recording, now):
    """Whether the independent YouTube credit sweep already verified this recording in this cycle."""
    state = _sweep_state(conn, CREDIT_STATE)
    if not state or str(recording) in state.get('retries', {}):
        return False
    if 'next_at' in state:
        return now < state['next_at']
    return recording <= state.get('cursor', 0)


@dataclass
class CatalogBatch:
    checkpoint: dict
    state: dict
    waiting: bool
    recordings: list
    groups: dict
    memberships: list
    unsupported: set


def prepare_batch(conn, now):
    """Read song families before taking the serving writer."""
    checkpoint = _state(conn)
    state = checkpoint.copy()
    waiting = now < state.get('next_at', 0)
    if waiting and state.get('song_versions_done'):
        return None
    if 'next_at' in state and not waiting:
        state = {}
    recordings, groups, memberships, unsupported = [], {}, [], set()
    if not state.get('song_versions_done'):
        # This independent cursor also starts an expanded matcher immediately
        # when an older source/recording sweep has a future next_at checkpoint.
        recordings = [row[0] for row in conn.execute('''
            SELECT id FROM recordings WHERE id>? AND redirect_recording_id IS NULL ORDER BY id LIMIT ?
        ''', (state.get('version_cursor', 0), BATCH_SIZE))]
        if recordings:
            groups = _official_album_track_groups(conn, recordings)
            memberships = _official_album_track_memberships(conn, recordings)
            unsupported = _unsupported_album_works(conn, recordings)
    return CatalogBatch(checkpoint, state, waiting, recordings, groups, memberships, unsupported)


def _batch_current(conn, batch):
    """Keep write targets and listener decisions valid; revisit new evidence next pass."""
    if _state(conn) != batch.checkpoint:
        return False
    if not batch.recordings:
        return True
    targets = set(batch.recordings)
    for members, _ in batch.groups.values():
        targets.update(members)
    current = {row[0] for row in conn.execute(
        f"SELECT id FROM recordings WHERE id IN ({in_placeholders(targets)}) "
        'AND redirect_recording_id IS NULL', tuple(targets))}
    if current != targets or _official_album_track_memberships(conn, batch.recordings) != batch.memberships:
        return False
    members = {group: recordings for group, (recordings, _) in batch.groups.items()}
    return recording_versions.compatible_album_track_groups(conn, members) == members


def groom_batch(conn, now, batch):
    """Advance each ID cursor in the same transaction as its derived writes."""
    if batch is None or not _batch_current(conn, batch):
        return False
    state, waiting, recordings = batch.state.copy(), batch.waiting, batch.recordings
    changed = False
    if not state.get('song_versions_done'):
        if recordings:
            changed |= _groom_official_album_tracks(conn, recordings, batch.groups, batch.memberships, now)
            for recording in batch.unsupported:
                changed |= recording_relationships.sync_supported_work(conn, recording, None, now)
            state['version_cursor'] = recordings[-1]
        state['song_versions_done'] = len(recordings) < BATCH_SIZE
        state['album_done'] = state['song_versions_done']
    if not waiting and not state.get('sources_done'):
        sources = conn.execute('''
            SELECT id,orig_title,album,mix_context,corrected_fields_mask FROM track_sources
            WHERE id>? ORDER BY id LIMIT ?
        ''', (state.get('source_cursor', 0), BATCH_SIZE)).fetchall()
        for source in sources:
            context = _mix_context(source)
            if (not has_corrected_field(source['corrected_fields_mask'], 'mix_context')
                    and source['mix_context'] != context):
                conn.execute('UPDATE track_sources SET mix_context=? WHERE id=?',
                             (context, source['id']))
                changed = True
        if sources:
            state['source_cursor'] = sources[-1]['id']
        state['sources_done'] = len(sources) < BATCH_SIZE
    if not waiting and not state.get('recordings_done'):
        recordings = conn.execute('''
            SELECT id FROM recordings WHERE id>? AND redirect_recording_id IS NULL
            ORDER BY id LIMIT ?
        ''', (state.get('recording_cursor', 0), BATCH_SIZE)).fetchall()
        for (recording,) in recordings:
            changed |= recording_relationships.accept_confirmed_musicbrainz_work(conn, recording, now)
        if recordings:
            state['recording_cursor'] = recordings[-1][0]
        state['recordings_done'] = len(recordings) < BATCH_SIZE
    if (not waiting and state['song_versions_done'] and state['sources_done']
            and state['recordings_done']):
        state = {'next_at': now + REVISIT_SECONDS, 'album_done': True, 'song_versions_done': True}
    if changed:
        recording_relationships._changed(conn)
    worker_settings.save(conn, STATE, json.dumps(state, sort_keys=True))
    return changed


class CatalogGroomingRepo(Repo):
    @snapshot_read
    def next_catalog_source_subject(self, cursor, *, retained_only=False, year_only=False):
        return catalog_source_grooming.prepare_subject(self.conn, cursor, retained_only=retained_only,
                                                       year_only=year_only)

    @synchronized
    def catalog_source_subject(self, entry):
        return catalog_source_grooming.subject(self.conn, entry)

    @synchronized
    def finish_catalog_source_subject(self, subject, *, changed, checked_at=None):
        if checked_at is not None:
            self.conn.execute('UPDATE track_sources SET metadata_checked_at=? WHERE id=?', (checked_at, subject['id']))
        if changed:
            # Revisit earlier counterparts as well as the repaired source's labels.
            revisit_song(self.conn, subject['recording_id'], subject['orig_title'])
            state = _state(self.conn)
            state['source_cursor'] = min(state.get('source_cursor', subject['id'] - 1), subject['id'] - 1)
            state['sources_done'] = False
            state.pop('next_at', None)
            worker_settings.save(self.conn, STATE, json.dumps(state))

    def _next_catalog_sweep_subject(self, now, *, state_key, prepare, has_next):
        with self._store.read_snapshot() as snapshot:
            previous = worker_settings.read(snapshot.store.conn, state_key, '{}')
            subject, checkpoint = prepare(snapshot.store.conn, now)
            if checkpoint is not None:
                saved = False

                def save_checkpoint():
                    nonlocal saved
                    with self._lock:
                        if worker_settings.read(self.conn, state_key, '{}') != previous:
                            return
                        if subject is None and has_next(self.conn, now):
                            return
                        worker_settings.save(self.conn, state_key, json.dumps(checkpoint))
                        saved = True

                if not (snapshot.publish(save_checkpoint) and saved):
                    return None
            return subject

    def next_catalog_work_subject(self, now):
        return self._next_catalog_sweep_subject(
            now, state_key=WORK_STATE,
            prepare=prepare_work_subject,
            has_next=has_next_work_subject)

    @synchronized
    def finish_catalog_work_subject(self, subject, candidate, now):
        with self.conn.atomic():
            return finish_work_subject(self.conn, subject, candidate, now)

    @synchronized
    def defer_catalog_work_subject(self, subject, now):
        with self.conn.atomic():
            defer_work_subject(self.conn, subject, now)

    def next_catalog_credit_subject(self, now):
        return self._next_catalog_sweep_subject(
            now, state_key=CREDIT_STATE,
            prepare=prepare_credit_subject,
            has_next=has_next_credit_subject)

    @synchronized
    def finish_catalog_credit_subject(self, subject, now):
        with self.conn.atomic():
            return finish_credit_subject(self.conn, subject, now)

    @synchronized
    def defer_catalog_credit_subject(self, subject, now):
        with self.conn.atomic():
            defer_credit_subject(self.conn, subject, now)

    @lookup_read
    def catalog_credit_retry_pending(self, recording, now):
        return credit_retry_pending(self.conn, recording, now)

    @lookup_read
    def catalog_credit_sweep_current(self, recording, now):
        return credit_sweep_current(self.conn, recording, now)

    @snapshot_read
    def catalog_work_recordings(self, recording):
        payloads = []
        for row in self.conn.execute('''
            SELECT s.id FROM rec_musical_sources s
            JOIN rec_musical_links l ON l.source_id=s.id
            WHERE l.recording_id=? AND s.provider='musicbrainz' AND s.scope='recording'
            ORDER BY s.entity_id
        ''', (recording,)):
            fact = metadata_native.source_values(self.conn, row['id']).get('work_relations')
            if fact and isinstance(fact.get('value'), dict):
                payloads.append(fact['value'])
        return payloads

    @lookup_read
    def catalog_song_performers(self, video):
        row = self.conn.execute('SELECT id,recording_id,artist_browse_id FROM track_sources WHERE video_id=?',
                                (video,)).fetchone()
        if row is None:
            return None
        source = {**dict(row), 'source_id': row['id']}
        credits = catalog_artist_evidence.source_credits(self.conn, [row['id']])
        credit = catalog_artist_evidence.supported_credit(source, credits)
        return {**source, 'identities': credit, 'members': credits.get(row['id'], [])}

    @synchronized
    def revisit_catalog_song(self, recording, title):
        with self.conn.atomic():
            revisit_song(self.conn, recording, title)

    @snapshot_read
    def catalog_groom_due(self, now):
        return due(self.conn, now)

    def groom_catalog_batch(self, now):
        with self._store.read_snapshot() as snapshot:
            batch = prepare_batch(snapshot.store.conn, now)
            if batch is None:
                return False
            changed = False

            def publish():
                nonlocal changed
                with self._lock:
                    changed = groom_batch(self.conn, now, batch)

            # Publish completed work while its targets and decisions remain
            # valid. Later cyclic passes incorporate newly arriving evidence.
            return snapshot.publish(publish, validate_inputs=False) and changed
