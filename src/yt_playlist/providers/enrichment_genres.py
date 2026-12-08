"""Map ranked recording tags into the enabled genre catalog for the waterfall."""

from yt_playlist.core.enrichment_selection_policy import selected_genre
from yt_playlist.providers import genres
from yt_playlist.util import genre_catalog, genre_map
from yt_playlist.util.matching import artist_key, is_remix

_COMPILATION_ARTISTS = frozenset({'various', 'various artists'})
_ARTIST_FALLBACK_PROVIDERS = frozenset({'lastfm', 'musicbrainz', 'wikidata'})


def ranked_labels(tags, matcher):
    labels, seen = [], set()
    for tag in tags:
        label = genres.match_tag(tag, matcher)
        if label and label not in seen:
            labels.append(label)
            seen.add(label)
    return labels


def _match_fallback_tag(tag, matcher):
    """Map a single tag, allowing safe slash-compound provider buckets only in last-resort fallback."""
    direct = genres.match_tag(tag, matcher)
    if direct:
        return direct
    if not isinstance(tag, str) or '/' not in tag or ',' in tag:
        return None
    parts = [part.strip() for part in tag.split('/') if part.strip()]
    if len(parts) < 2:
        return None
    resolved = [genres.match_tag(part, matcher) for part in parts]
    if not all(resolved):
        return None
    unique = list(dict.fromkeys(resolved))
    if len(unique) == 1:
        return unique[0]
    families = {genre_map.family(label) for label in unique}
    if len(families) == 1:
        return unique[0]
    if 'Experimental' in unique and len(unique) == 2:
        return next(label for label in unique if label != 'Experimental')
    return None


def fallback_labels(tags, matcher):
    """Ranked catalog labels for last-resort fallback, including safe slash-compound provider tags."""
    labels, seen = [], set()
    for tag in tags:
        label = _match_fallback_tag(tag, matcher)
        if label and label not in seen:
            labels.append(label)
            seen.add(label)
    return labels


def _extract_tag_names(value):
    if not isinstance(value, (list, tuple)):
        return []
    names = []
    for item in value:
        name = item.get('name') if isinstance(item, dict) else item
        if isinstance(name, str) and name.strip():
            names.append(name.strip())
    return names


def _iter_tag_observations(results, stored_observations):
    """Yield unified (provider, scope, match_evidence, tag_names, run_id) from run results and stored evidence."""
    for result in results or ():
        for obs in getattr(result, 'observations', ()) or ():
            if getattr(obs, 'field', None) != 'tags':
                continue
            names = _extract_tag_names(getattr(obs, 'value', None))
            if names:
                yield (result.provider, obs.scope, obs.match_evidence or {}, names,
                       getattr(result, 'source_run_id', None))
    for row in stored_observations or ():
        if row.get('field') != 'tags':
            continue
        prov = row.get('provider')
        provenance = row.get('provenance') or {}
        scope = provenance.get('scope')
        match_evidence = provenance.get('match_evidence') or {}
        names = _extract_tag_names(row.get('value'))
        if prov and scope and names:
            yield (prov, scope, match_evidence, names, provenance.get('delivery_id'))


def _is_non_compilation_release(provider, match_evidence, artist):
    if provider == 'discogs':
        if match_evidence.get('basis') not in ('verified_tracklist', 'exact_release_title'):
            return False
        if match_evidence.get('compilation'):
            return False
        release_title = match_evidence.get('release_title') or ''
        release_artist, sep, _ = release_title.partition(' - ')
        if sep:
            rel_key = artist_key(release_artist)
            if not rel_key or rel_key in _COMPILATION_ARTISTS:
                return False
            wanted_key = artist_key(match_evidence.get('input_artist') or artist)
            if wanted_key and rel_key != wanted_key:
                return False
        return True
    if provider == 'deezer':
        if match_evidence.get('method') != 'verified_track' or not match_evidence.get('title_artist_match'):
            return False
        record_type = str(match_evidence.get('record_type') or '').casefold()
        if record_type in ('compile', 'compilation'):
            return False
        return True
    return False


def _pick_from_tier(tier_tags, matcher, providers):
    answers = {}
    raw_by_provider = {}
    run_by_provider = {}
    for provider, names, run_id in tier_tags:
        labels = fallback_labels(names, matcher)
        if not labels:
            continue
        existing = answers.setdefault(provider, [])
        for label in labels:
            if label not in existing:
                existing.append(label)
        raw_list = raw_by_provider.setdefault(provider, [])
        for tag in names:
            if tag not in raw_list:
                raw_list.append(tag)
        if provider not in run_by_provider and run_id:
            run_by_provider[provider] = run_id
    if not answers:
        return None
    ordered_providers = tuple(dict.fromkeys([*providers, *answers]))
    choice = selected_genre(answers, ordered_providers)
    if choice is None:
        return None
    label, provider = choice
    raw_tag = next((tag for tag in raw_by_provider.get(provider, ())
                    if _match_fallback_tag(tag, matcher) == label), None)
    return label, provider, raw_tag, run_by_provider.get(provider)


def fallback_choice(results, stored_observations, matcher, providers, *, title='', artist=''):
    """Last-resort genre selection when zero track-level genre exists across all providers.

    Tier 1: verified non-compilation single-artist release tags (Discogs, Deezer), plus slash-compound
    recording tags (e.g. iTunes 'IDM/Experimental' or Deezer 'Rap/Hip Hop').
    Tier 2: verified canonical artist tags (Last.fm, MusicBrainz, Wikidata), skipped for remixes.
    """
    recording_tier = []
    release_tier = []
    artist_tier = []
    for result in results or ():
        if result.genre_tags:
            recording_tier.append((result.provider, list(result.genre_tags), getattr(result, 'source_run_id', None)))
    for provider, scope, match_evidence, names, run_id in _iter_tag_observations(results, stored_observations):
        if scope == 'recording':
            recording_tier.append((provider, names, run_id))
        elif scope == 'release' and _is_non_compilation_release(provider, match_evidence, artist):
            release_tier.append((provider, names, run_id))
        elif scope == 'artist' and provider in _ARTIST_FALLBACK_PROVIDERS:
            artist_tier.append((provider, names, run_id))
    for tier in (recording_tier, release_tier):
        chosen = _pick_from_tier(tier, matcher, providers)
        if chosen is not None:
            return chosen
    if not is_remix(title):
        return _pick_from_tier(artist_tier, matcher, providers)
    return None


def provider_choice(result, earlier, matcher, providers):
    """Choose this provider's best supported tag while retaining its full list."""
    options = ranked_labels(result.genre_tags, matcher)
    if not options:
        return None
    answers = {prior.provider: ranked_labels(prior.genre_tags, matcher)
               if prior.genre_tags else prior.fields.get('genre') for prior in earlier}
    answers[result.provider] = options
    chosen = selected_genre(answers, providers)
    if chosen and any(label == chosen[0] or genre_catalog.is_subgenre(label, chosen[0])
                      for label in options):
        return chosen[0]
    return options[0]


def agreed_choice(results, matcher, providers):
    """Return a selected label and a provider that reported it as a field or ranked tag."""
    answers = {result.provider: ranked_labels(result.genre_tags, matcher)
               if result.genre_tags else result.fields.get('genre') for result in results}
    choice = selected_genre(answers, providers)
    if choice is None:
        return None
    label, _ = choice
    for provider in providers:
        if any(result.provider == provider and result.fields.get('genre') == label for result in results):
            return label, provider
    for provider in providers:
        if any(result.provider == provider and label in ranked_labels(result.genre_tags, matcher)
               for result in results):
            return label, provider
    return None


def supports(result, label, matcher):
    options = (ranked_labels(result.genre_tags, matcher) if result.genre_tags else
               [result.fields['genre']] if result.fields.get('genre') else [])
    return any(option == label or genre_catalog.is_subgenre(option, label) for option in options)
