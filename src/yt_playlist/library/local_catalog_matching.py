"""Names that can associate a local file with an existing YouTube source.

MusicBrainz identifies local audio independently. YouTube supplies metadata,
never a verified MusicBrainz recording ID or audio fingerprint.
"""
from yt_playlist.core.local_source_policy import metadata_conflicts, verified_identification
from yt_playlist.core.recording_matching import title_key
from yt_playlist.core.track_policy import equivalent_recording_metadata
from yt_playlist.library import local_filename_formats, local_identification
from yt_playlist.util.matching import fuzzy_ratio, recording_title
from yt_playlist.util.recording_names import described, identified_title_agrees, title_parts


_CONTRASTING_VERSION_MARKERS = frozenset({
    'mixed', 'unmixed', 'live', 'acoustic', 'instrumental',
    'radio', 'club', 'extended', 'dub', 'demo',
})


def _qualified_version_typo(option, identified):
    if (option.get('artist') and local_identification._artist_rank(
            option['artist'], identified.get('artist') or '') is None):
        return False
    option_base, option_version = title_parts(option)
    ident_base, ident_version = title_parts(identified)
    if not option_version or not ident_version:
        return False
    if title_key({'title': option_base}) != title_key({'title': ident_base}):
        return False
    opt_words = set(recording_title(option_version).split())
    ident_words = set(recording_title(ident_version).split())
    if (opt_words ^ ident_words) & _CONTRASTING_VERSION_MARKERS:
        return False
    return (len(opt_words) == len(ident_words)
            and fuzzy_ratio(recording_title(option_version), recording_title(ident_version)) >= 0.85)


def names(row, source, patterns):
    if local_filename_formats.tagged(row):
        options = [local_filename_formats.embedded_names(row)]
        basis = 'file_tags'
    else:
        options = local_filename_formats.options(row, patterns)
        options = [option for option in options if option.get('artist')] or options
        basis = 'filename'
    corrections = row.get('metadata', {})
    result = [{**option, **corrections, 'duration': row.get('duration'), 'basis': basis}
              for option in options if option.get('artist') or corrections.get('artist')]
    if 'title' in corrections:
        for option in result:
            option.pop('version', None)
    if identified := verified_identification(row):
        # Identification supplies the artist and base title, but its bare title
        # must not discard a named filename version or the MB description.
        qualified = [option for option in options if title_parts(option)[1]]
        choices = qualified or [described({**identified, **source})]
        def _collect(candidate_options):
            collected = []
            for option in candidate_options:
                if (option.get('artist') and local_identification._artist_rank(
                        option['artist'], identified.get('artist') or '') is None):
                    continue
                named = {**source, 'title': option['title'], 'basis': 'identified_local_metadata'}
                if option.get('version'):
                    named['version'] = option['version']
                named.update(corrections)
                if 'artist' in corrections:
                    named.pop('performer_ids', None)
                    named.pop('performer_profiles', None)
                if 'title' in corrections:
                    named.pop('version', None)
                if (identified_title_agrees(identified, named)
                        and not metadata_conflicts(row, named, named=named)):
                    collected.append(named)
            return collected
        result = _collect(choices)
        if not result and qualified and 'title' not in corrections and any(
                _qualified_version_typo(option, identified) for option in qualified):
            # Filename typos (e.g. "Seperation Mix" vs verified "Separation Mix")
            # must not block an acoustically verified match, while distinct mixes stay separate.
            result = _collect([described({**identified, **source})])
        return result
    for option in result:
        if source.get('performer_ids') and 'artist' not in corrections:
            option['performer_ids'] = source['performer_ids']
    # A title-only file needs an attributable artist. Retained YouTube search
    # results can supply it, but cannot override tags, an artist prefix, a named
    # version or the listener's corrections. Recheck saved hints against today's
    # enabled filename formats instead of trusting their old search position.
    if not result and not local_filename_formats.tagged(row) and not corrections:
        for hint in row.get('identity_evidence', {}).get('fallback', {}).get('youtube_hints', ()):
            candidate = {**hint, 'musicbrainz_duration': hint.get('duration_s')}
            if local_identification.filename_candidate_rank(candidate, row, patterns=patterns) is None:
                continue
            for credit in hint.get('credits') or [{'name': hint.get('artist')}]:
                named = {'title': hint.get('title'), 'artist': credit.get('name'),
                         'duration': row.get('duration'), 'basis': 'youtube_metadata',
                         'video_id': hint.get('video_id')}
                if equivalent_recording_metadata(named, {**named, 'duration': hint.get('duration_s')}):
                    result.append(named)
    return result
