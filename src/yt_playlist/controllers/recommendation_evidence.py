"""Compose eligibility and relationship evidence into training baskets."""
from typing import NamedTuple

from yt_playlist.rec import evidence_baskets


class RelationshipBaskets(NamedTuple):
    """Keep provenance when identical sets occur in several sources."""
    playlists: list
    albums: list
    artists: list
    listening_days: list
    content: list


class RecommendationEvidence:
    def __init__(self, repository, eligibility, genres, *, read_view, read_only):
        self.repository = repository
        self.eligibility = eligibility
        self.genres = genres
        self.read_view = read_view
        self.read_only = read_only

    def _eligible(self):
        return self.repository.eligible_keys(maximum_duration=self.eligibility.maximum_duration(),
            excluded_video_types=evidence_baskets.EXCLUDED_VIDEO_TYPES) - self.eligibility.generated_only_keys()

    def eligible_keys(self):
        """Current track identities admitted to collaborative training groups."""
        return self._eligible()

    def _excluded_playlists(self):
        return self.eligibility.excluded_playlist_ids() | self.eligibility.catchall_playlist_ids()

    def _excluded_playlists_for_current(self, *, good=None, key_genres=None, axes=None):
        """Exclude quarantined playlists and non-coherent large catchalls; retain genre-coherent large playlists."""
        quarantined = self.eligibility.excluded_playlist_ids()
        catchalls = self.eligibility.catchall_playlist_ids() - quarantined
        if not catchalls:
            return quarantined
        if good is not None and key_genres is not None:
            seen = {}
            for pid, key in sorted(self.repository.playlist_memberships(included=catchalls)):
                if key in good and key in key_genres and (pid, key) not in seen:
                    seen[(pid, key)] = key_genres[key]
            pl_genres = {}
            for (pid, _key), genre in seen.items():
                pl_genres.setdefault(pid, []).append(genre)
            if axes is None:
                axes = self.genres.feature_axes({genre for genres in pl_genres.values() for genre in genres})
        else:
            rows = self.repository.catchall_playlist_genres(
                catchalls,
                maximum_duration=self.eligibility.maximum_duration(),
                excluded_video_types=evidence_baskets.EXCLUDED_VIDEO_TYPES,
                excluded_keys=self.eligibility.generated_only_keys(),
            )
            seen = {}
            for pid, key, genre in rows:
                if (pid, key) not in seen:
                    seen[(pid, key)] = genre
            pl_genres = {}
            for (pid, _key), genre in seen.items():
                pl_genres.setdefault(pid, []).append(genre)
            axes = self.genres.feature_axes({genre for genres in pl_genres.values() for genre in genres})
        coherent = evidence_baskets.coherent_playlist_ids(pl_genres, axes)
        return quarantined | (catchalls - coherent)

    @staticmethod
    def _facet_maps(facets):
        years = {}
        key_genres = {}
        for row in sorted(facets, key=lambda r: (r['key'], r['genre'] or '', r['year'] or '')):
            key = row['key']
            if row['year'] and key not in years:
                years[key] = row['year']
            if row['genre'] and key not in key_genres:
                key_genres[key] = row['genre']
        return years, key_genres

    def rec_baskets(self, max_album=30, max_session=120):
        if not self.read_only:
            with self.read_view() as reader:
                return reader.rec_evidence.rec_baskets(max_album, max_session)
        return [basket for source in self.relationship_baskets(max_album, max_session) for basket in source]

    def relationship_baskets(self, max_album=30, max_session=120):
        """Capture one eligible population for fitting and matched retrieval checks."""
        if not self.read_only:
            with self.read_view() as reader:
                return reader.rec_evidence.relationship_baskets(max_album, max_session)
        good = self._eligible()
        facets = self.repository.content_facets()
        years, key_genres = self._facet_maps(facets)
        axes = self.genres.feature_axes({row['genre'] for row in facets if row['genre']})
        excluded = self._excluded_playlists_for_current(good=good, key_genres=key_genres, axes=axes)
        return RelationshipBaskets(
            evidence_baskets.grouped(self.repository.playlist_memberships(excluded=excluded), good),
            evidence_baskets.split_grouped(self.repository.album_memberships(), good, years, cap=max_album),
            evidence_baskets.split_grouped(self.repository.artist_memberships(), good, years,
                                           cap=evidence_baskets.ARTIST_CAP),
            evidence_baskets.grouped(self.repository.session_memberships(), good, cap=max_session),
            evidence_baskets.content(facets, good, axes))

    def basket_summary(self, unmodeled_keys=(), max_album=30, max_session=120):
        """Count training baskets and classify unmodeled keys without materializing full basket lists."""
        if not self.read_only:
            with self.read_view() as reader:
                return reader.rec_evidence.basket_summary(unmodeled_keys, max_album, max_session)
        missing = set(unmodeled_keys)
        excluded_playlists = self._excluded_playlists_for_current()
        (collab_count, missing_eligible, missing_grouped, facets,
         oversized_albums, oversized_artists) = self.repository.basket_group_summary(
            maximum_duration=self.eligibility.maximum_duration(),
            excluded_video_types=evidence_baskets.EXCLUDED_VIDEO_TYPES,
            excluded_keys=self.eligibility.generated_only_keys(),
            excluded_playlists=excluded_playlists,
            max_album=max_album,
            artist_cap=evidence_baskets.ARTIST_CAP,
            max_session=max_session,
            unmodeled_keys=missing,
        )
        years, _ = self._facet_maps(facets)
        for keys in oversized_albums.values():
            collab_count += len(evidence_baskets.split_group(keys, years, cap=max_album))
        for keys in oversized_artists.values():
            collab_count += len(evidence_baskets.split_group(keys, years, cap=evidence_baskets.ARTIST_CAP))
        axes = self.genres.feature_axes({row['genre'] for row in facets if row['genre']}) if facets else {}
        content_count, content_missing_grouped = evidence_baskets.content_summary(
            facets, axes, missing_eligible - missing_grouped)
        grouped = missing_grouped | content_missing_grouped
        return collab_count + content_count, {
            'excluded': len(missing - missing_eligible),
            'no_group': len(missing_eligible - grouped),
            'awaiting_model': len(grouped),
        }

    def rec_baskets_as_of(self, cutoff, max_album=30, max_session=120, *, session_memberships=None):
        if not self.read_only:
            with self.read_view() as reader:
                return reader.rec_evidence.rec_baskets_as_of(cutoff, max_album, max_session,
                                                             session_memberships=session_memberships)
        safe = self.repository.unchanged_playlists(cutoff) - self._excluded_playlists()
        memberships = self.repository.playlist_memberships(included=safe)
        proven = {key for _, key in memberships}
        good = (self.repository.dated_keys(cutoff) | proven) & self._eligible()
        baskets = evidence_baskets.grouped(memberships, good)
        sessions = (self.repository.dated_session_memberships(cutoff)
                    if session_memberships is None else session_memberships)
        baskets += evidence_baskets.grouped(sessions, good, cap=max_session)
        coverage = evidence_baskets.historical_coverage(eligible=good, safe_playlists=safe,
            known_playlists=self.repository.known_playlist_count(cutoff),
            session_groups=len({group for group, key in sessions if key in good}))
        return baskets, coverage

    def evaluation_history_bounds(self):
        return self.repository.evaluation_history_bounds()

    def evaluation_listening(self, end, *, start=None):
        return self.repository.evaluation_listening(end, start=start)

    def generated_only_keys_between(self, start_ts, end_ts, group='Generated'):
        return self.repository.generated_only_keys_between(start_ts, end_ts, group)
