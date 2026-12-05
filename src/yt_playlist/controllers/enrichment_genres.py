"""Map ranked recording tags into the enabled genre catalog for the waterfall."""

from yt_playlist.core.enrichment_selection_policy import selected_genre
from yt_playlist.providers import genres
from yt_playlist.util import genre_catalog


def ranked_labels(tags, matcher):
    labels, seen = [], set()
    for tag in tags:
        label = genres.match_tag(tag, matcher)
        if label and label not in seen:
            labels.append(label)
            seen.add(label)
    return labels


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
