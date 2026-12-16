"""Story query, provider work and guarded publication over explicit application ports."""
import json

from yt_playlist.core import wiki_cache
from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.core.worker_coordinator import dispatch_finalizer
from yt_playlist.providers.base import LookupUnavailable
from yt_playlist.rec import story_rules as rules
from yt_playlist.util.matching import is_remix


class _PublishCharts:
    """Reuse expensive immutable snapshot chart reads across one publication pass."""

    def __init__(self, inner):
        self._inner = inner
        self._activity = {}
        self._corpus = {}

    def story_activity(self, since):
        if since not in self._activity:
            self._activity[since] = self._inner.story_activity(since)
        return self._activity[since]

    def corpus_distribution(self, dimension):
        if dimension not in self._corpus:
            self._corpus[dimension] = self._inner.corpus_distribution(dimension)
        return self._corpus[dimension]

    def __getattr__(self, name):
        return getattr(self._inner, name)


class StoryPreparation:
    def __init__(self, *, charts, genres, wiki, proposals, ledger, leans, snapshot=None, fetch=None,
                 taxonomy=rules.EMPTY_TAXONOMY, published=None):
        self.charts, self.genres, self.wiki = charts, genres, wiki
        self.rec_proposals, self.rec_ledger, self.leans = proposals, ledger, leans
        self.snapshot, self.fetch = snapshot, fetch
        self.taxonomy = taxonomy
        self.published = published

    def baseline(self):
        corpus = self.charts.corpus_distribution('genre')
        return rules._baseline_genre_shares(corpus, self.genres.feature_axes(corpus))

    def groups(self, cards):
        return rules.story_groups(cards, taxonomy=self.taxonomy)

    def ranked(self, now):
        leans = self.leans(now)
        activity = self.charts.story_activity(now - rules.RECENT_WINDOW_S)
        return rules.ranked_subjects(leans=leans, activity=activity,
            favorites=self.charts.top_artists(limit=rules.FAVORITE_TOP_N), genre_base=self.baseline(),
            axes=self.genres.feature_axes(activity['genre']), taxonomy=self.taxonomy)

    def familiar(self, now):
        return rules._familiar_genres(self.charts.listen_distribution('genre',
            until=now - rules.FAMILIAR_GENRE_AGE_S), taxonomy=self.taxonomy)

    def summary(self, subject, summaries):
        key = subject['subject']
        row = summaries[key] if key in summaries else self.wiki.get(key)
        return rules._matching_summary(subject, row, taxonomy=self.taxonomy)

    def connected(self, subjects, familiar=frozenset(), now=None, *, summaries=None):
        subjects = subjects[:rules.MAX_CANDIDATES * 3]
        rows = {s['subject']: self.summary(s, summaries or {}) for s in subjects}
        misses = {key for key, row in rows.items() if now is not None and row and not row['found']
                  and self.wiki.is_fresh(row, now)}
        return rules._connected_subjects(subjects, rows=rows,
            activity=self.charts.story_activity((now or 0) - rules.RECENT_WINDOW_S),
            familiar=familiar, fresh_misses=misses, taxonomy=self.taxonomy)

    def fetch_plan(self, groups, *, summaries=None):
        rows = {s['subject']: self.summary(s, summaries or {}) for group in groups for s in group}
        return rules._fetch_plan(groups, rows)

    def decorate(self, subject, *, local_thumbnail=True):
        if subject['kind'] == 'artist':
            thumbnail = self.charts.artist_thumbnail(subject.get('artist_id', subject['display'])) if local_thumbnail else None
            return rules.decorate(subject, thumbnail=thumbnail, taxonomy=self.taxonomy)
        token = subject['subject'].split(':', 1)[1]
        return rules.decorate(subject, representative=self.charts.genre_representative(self.genres_in_token(token)),
                              taxonomy=self.taxonomy)

    def genres_in_token(self, token):
        return rules._genres_in_token(self.charts.corpus_distribution('genre'), token, taxonomy=self.taxonomy)

    def songs(self, card, group, now):
        if card['kind'] == 'artist':
            return self.charts.story_tracks(since=now - rules.SONG_WINDOW_S,
                                            artist=card.get('artist_id', card['display']))
        genre = card['subject'].split(':', 1)[1]
        if genre not in rules._UMBRELLA_GENRES:
            return self.charts.story_tracks(since=now - rules.SONG_WINDOW_S, genres=self.genres_in_token(genre))
        songs = {}
        for artist in group:
            if artist['kind'] == 'artist':
                for song in self.charts.story_tracks(since=now - rules.RECENT_WINDOW_S,
                                                     artist=artist.get('artist_id', artist['display'])):
                    if (song['recent_plays'] and not is_remix(song['title'])
                            and rules._genre_key(song['genre'], taxonomy=self.taxonomy) == genre):
                        songs.setdefault(song['key'], song)
        return list(songs.values())[:3]

    def fetch_summary(self, subject, now, fetch_fn=None):
        try:
            payload = self.fetch(subject, now, fetch_fn)
        except LookupUnavailable as exc:
            self.wiki.defer(subject['subject'], now, retry_at=getattr(exc, 'retry_at', 0))
            return
        payload = rules._matching_summary(subject, payload, taxonomy=self.taxonomy)
        return wiki_cache.card(subject['subject'], subject['kind'], subject['display'],
                               payload or {}, now, found=bool(payload))

    def save_summaries(self, summaries):
        for row in summaries.values():
            self.wiki.put(row['subject'], row['kind'], row['display'],
                          row if row['found'] else None, row['fetched_at'])

    def refresh_summary(self, subject, now, fetch_fn=None):
        row = self.fetch_summary(subject, now, fetch_fn)
        if row is not None:
            dispatch_finalizer(self.save_summaries, {row['subject']: row})

    def prewarm(self, now, fetch_fn=None, limit=rules.PREWARM_POOL, *, subjects=None, fetch_limit=None):
        summaries = {}
        try:
            return self.acquire_summaries(now, fetch_fn, limit, subjects=subjects,
                                          fetch_limit=fetch_limit, summaries=summaries)
        finally:
            if summaries:
                dispatch_finalizer(self.save_summaries, summaries)

    def acquire_summaries(self, now, fetch_fn, limit, *, subjects, fetch_limit, summaries):
        fetched = 0
        pool = self.ranked(now) if subjects is None else subjects
        for subject in pool[:limit]:
            check_cancellable_work()
            row = rules._matching_summary(subject, self.wiki.get(subject['subject']), taxonomy=self.taxonomy)
            if not self.wiki.should_refresh(subject['subject'], row, now):
                continue
            row = self.fetch_summary(subject, now, fetch_fn)
            if row is not None:
                summaries[row['subject']] = row
            fetched += 1
            if fetch_limit is not None and fetched >= fetch_limit:
                break
        return fetched

    def publish_pool(self, now, *, summaries=None):
        subjects, pending, published = self._publish_pool(now, summaries=summaries)
        return (subjects, pending) if published else None

    def _publish_pool(self, now, *, summaries=None):
        summaries = summaries or {}
        with self.snapshot() as source:
            reader = source.inputs
            original_charts = getattr(reader, 'charts', None)
            if original_charts is not None:
                reader.charts = _PublishCharts(original_charts)
            try:
                return self._publish_pool_with_reader(source, reader, now, summaries)
            finally:
                if original_charts is not None:
                    reader.charts = original_charts

    def _publish_pool_with_reader(self, source, reader, now, summaries):
            song_choices = {}

            def songs(subject, group):
                # Umbrella examples depend on which artist articles survive.
                # Other song queries can be reused within this publication.
                if (subject['kind'] == 'genre'
                        and subject['subject'].split(':', 1)[1] in rules._UMBRELLA_GENRES):
                    return reader.songs(subject, group, now)
                key = subject['subject']
                if key not in song_choices:
                    check_cancellable_work()
                    song_choices[key] = reader.songs(subject, group, now)
                return song_choices[key]

            ranked = reader.ranked(now)
            previous = reader.rec_proposals.get_proposals(rules.SURFACE) or {}
            if not isinstance(previous, dict):
                previous = {}
            same = previous.get('schema') == rules.SCHEMA and 0 <= now - previous.get('edition_at', 0) < rules.EDITION_HOLD_S
            edition_at = previous['edition_at'] if same else now
            appearances = previous.get('appearances', {}) if same else reader.rec_ledger.story_views()
            familiar = reader.familiar(now)
            groups = reader.connected(rules._variety_order(ranked, appearances, now), familiar, now,
                                      summaries=summaries)
            # Songless groups must not consume article-fetch slots. Keep every
            # companion in a group when at least one subject supplies songs.
            groups = [group for group in groups
                      if any(songs(subject, group) for subject in group)]
            subjects = reader.fetch_plan(groups, summaries=summaries)
            pending = any(self.wiki.should_refresh(s['subject'], reader.summary(s, summaries), now)
                          for s in subjects)
            if pending and not previous.get('pending'):
                available, incomplete, _ = rules.load(previous, now, taxonomy=reader.taxonomy)
                if available and not incomplete:
                    return subjects, pending, True
            cards, seen = [], set()
            for group in groups:
                ready, pages = [], set()
                for subject in group:
                    check_cancellable_work()
                    row = reader.summary(subject, summaries)
                    if (not row or not row['found'] or not row['extract']
                            or not rules._usable_article({**row, **subject}, taxonomy=reader.taxonomy)):
                        continue
                    page = row['url'] or subject['subject']
                    if page in seen or page in pages:
                        continue
                    thumbnail = row['thumbnail']
                    fallback = not thumbnail and not row.get('matched_genres')
                    extras = reader.decorate(subject, local_thumbnail=fallback)
                    if fallback and subject['kind'] == 'artist':
                        thumbnail = extras['thumbnail']
                    if not thumbnail and subject['kind'] == 'artist':
                        continue
                    shown = appearances.get(subject['subject'], {}).get('last_shown')
                    ready.append({**row, **({'artist_id': subject['artist_id']} if 'artist_id' in subject else {}),
                        'thumbnail': thumbnail, 'color': extras['color'],
                        'group': group[0]['subject'], 'seed': extras['seed'], 'genre': extras['genre'],
                        'depth': rules.CLUSTER_DEPTH, 'recently_shown': shown is not None and now - shown < rules.STORY_COOLDOWN_S,
                        'lead_allowed': subject['kind'] == 'artist' or rules._genre_can_lead(
                            subject, row, familiar, taxonomy=reader.taxonomy)})
                    pages.add(page)
                for prepared in rules.story_groups(ready, taxonomy=reader.taxonomy):
                    if len(cards) + len(prepared) > rules.PREWARM_POOL:
                        continue
                    for card in prepared:
                        card['songs'] = songs(card, prepared)
                    if any(card['songs'] for card in prepared):
                        cards.extend(prepared)
                        seen.update(card['url'] or card['subject'] for card in prepared)
                if len(cards) == rules.PREWARM_POOL:
                    break
            payload = {'schema': rules.SCHEMA, 'built_at': now, 'edition_at': edition_at,
                'appearances': {s['subject']: appearances[s['subject']] for s in ranked if s['subject'] in appearances},
                'cards': cards, 'pending': pending}
            if (0 <= now - previous.get('built_at', 0) < rules.MAX_AGE_S
                    and {k: v for k, v in previous.items() if k != 'built_at'} == {k: v for k, v in payload.items() if k != 'built_at'}):
                payload['built_at'] = previous['built_at']
            encoded = json.dumps(payload, separators=(',', ':'))
            applied = False
            def commit():
                nonlocal applied
                current = self.rec_proposals.get_proposals(rules.SURFACE) or {}
                if not isinstance(current, dict):
                    current = {}
                if current != previous:
                    return
                self.rec_proposals.publish_home(publication, input_revision=source.revision)
                applied = True
            with self.rec_proposals.prepare_home(encoded, now, surface=rules.SURFACE) as publication:
                published = bool(source.publish(commit)) and applied
            if not published:
                return subjects, pending, False
            if self.published is not None:
                self.published(now, cards)
            return subjects, pending, True

    def prepare(self, now, fetch_fn=None):
        subjects, pending, published = self._publish_pool(now)
        if pending:
            summaries = {}
            try:
                self.acquire_summaries(now, fetch_fn, rules.MAX_CANDIDATES, subjects=subjects,
                                       fetch_limit=rules.MAX_SUMMARY_FETCHES, summaries=summaries)
                _, pending, published = self._publish_pool(now, summaries=summaries)
            finally:
                if summaries:
                    dispatch_finalizer(self.save_summaries, summaries)
        return (not published) or pending

    def _edition(self, now, epoch=0):
        try:
            payload = self.rec_proposals.get_proposals(rules.SURFACE)
        except (TypeError, ValueError):
            payload = None
        return rules.load(payload, now, epoch, taxonomy=self.taxonomy)

    def refresh_due(self, now):
        return self._edition(now)[2]

    def load(self, now, epoch=0):
        cards, pending, _ = self._edition(now, epoch)
        return cards, pending
