"""Cluster acquisition, exposure and complete generated-save workflows."""
from yt_playlist.core.activity import check_stopping
from yt_playlist.core.action_errors import ActionInputError
from yt_playlist.rec.cluster_explain import connection_reasons
from yt_playlist.rec.cluster_selection import ring
from yt_playlist.util.genre_catalog import family_labels
from yt_playlist.util.navigation import playlist_url


class ClusterQuery:
    def __init__(self, query, discovery, genres, evidence, *, rank_candidates, geometry, version_policy=None,
                 playable=None):
        self.query, self.discovery, self.genres, self.evidence = query, discovery, genres, evidence
        self.rank_candidates, self.geometry = rank_candidates, geometry
        self.version_policy = version_policy
        self.playable = playable or query.tracks_by_keys

    def expansion(self, body):
        pos, neg, exclude = (body.get(key) or [] for key in ('pos_keys', 'neg_keys', 'exclude'))
        tokens = body.get('allow_genres') or body.get('allow_families') or []
        allow = self.query.keys_in_genre_selection(tokens) if tokens else None
        seeds = body.get('central_seeds') or []
        groups = [s['keys'] for s in seeds if s.get('keys')]
        artists = [s for s in seeds if s.get('kind') == 'artist' and s.get('keys')]
        artist_keys = [set(s['keys']) for s in artists]
        songs = {key for s in seeds if s.get('kind') == 'song' for key in s.get('keys', [])}
        preferred = {key for s in artists for key in s['keys']} - songs
        size = int(body.get('k') or 6)
        playable = self.playable
        include_new = bool(body.get('include_new'))
        versions = self.version_policy() if self.version_policy else None
        basis = body.get('count_keys')
        if basis is None:
            basis = list(set(exclude) - set(neg))
        occupied = songs | set(basis)
        if versions and versions.get('confirmed_memberships'):
            memberships = versions['confirmed_memberships']
            occupied_groups = {group for key in occupied for group in memberships.get(key, ())}
            occupied_peers = sum(
                1 for key, groups in memberships.items()
                if key not in occupied and not occupied_groups.isdisjoint(groups)
            )
        else:
            occupied_peers = 0
        topn = len(preferred) + max(size * 4, size + 12) + occupied_peers
        neighbors = self.rank_candidates(pos_keys=pos, neg_keys=neg, exclude=exclude,
            topn=topn, allow=allow, include_new=include_new,
            seed_groups=groups, candidate_seed_keys=preferred, artist_groups=artist_keys)
        existing = playable(basis)

        def _project(cands):
            keys = [key for key, _ in cands]
            metadata = playable(keys)
            discovered = self.discovery.playable_discoveries_by_keys(keys) if include_new else {}
            genres = self.query.track_genres(keys)
            axes = self.genres.feature_axes([*genres.values(), *(m.get('genre') for m in discovered.values())])
            check_stopping()
            return ring(body, cands, metadata, discovered, genres, axes, existing, version_policy=versions,
                        occupied_keys=occupied)

        result = _project(neighbors)
        payload, _offered = result
        if (versions and len(payload['ring']) < size and len(neighbors) == topn
                and payload.get('version_notice')):
            expanded = self.rank_candidates(pos_keys=pos, neg_keys=neg, exclude=exclude,
                topn=topn * 4, allow=allow, include_new=include_new,
                seed_groups=groups, candidate_seed_keys=preferred, artist_groups=artist_keys)
            if len(expanded) > len(neighbors):
                result = _project(expanded)
        return result

    def explanation(self, body):
        key = (body.get('key') or '').strip()
        path = [k for k in (body.get('path_keys') or []) if k and k != key]
        if not key:
            return {'key': '', 'title': '', 'artist': '', 'headline': '',
                    'reasons': [], 'score': None, 'match_pct': None}, None
        reasons = connection_reasons(self.evidence.connection(key, path))
        geometry = self.geometry(key, path)
        if not reasons and geometry['bridge']:
            bridge = self.playable([geometry['bridge']]).get(geometry['bridge'])
            if bridge:
                reasons.append({'kind': 'bridge', 'text':
                    f"Linked through “{bridge['title']}” by {bridge['artist']}, a song similar to both."})
        metadata = self.playable([key]).get(key, {})
        score = geometry['score']
        return {'key': key, 'title': metadata.get('title', ''), 'artist': metadata.get('artist', ''),
            'headline': reasons[0]['text'] if reasons else 'Similar to the music you chose.',
            'reasons': reasons, 'score': round(score, 4) if score is not None else None,
            'match_pct': round(max(0., score) * 100) if score is not None else None}, None


class Clusters:
    def __init__(self, query, discovery, recipes, evidence, model, *, scans, expand, explain,
                 recipe, record, saved_selection, now, logger, playable=None, save_playlist=None, playback_entry=None):
        self.query, self.discovery, self.recipes, self.evidence, self.model = query, discovery, recipes, evidence, model
        self.scans, self.expand, self.explain = scans, expand, explain
        self.recipe, self.record, self.now, self.logger = recipe, record, now, logger
        self.saved_selection = saved_selection
        self.playable = playable or query.tracks_by_keys
        self.save_playlist, self.playback_entry = save_playlist, playback_entry

    def page(self):
        from yt_playlist.rec import journeys
        return {'have_model': self.model.rec_vectors_count() > 0 or self.model.rec_content_vectors_count() > 0,
                'genre_family_labels': family_labels(),
                'journeys': [{'key': k, 'label': journeys.JOURNEY_LABELS[k], 'hint': journeys.JOURNEY_HINTS[k]}
                             for k in journeys.JOURNEYS]}

    def search(self, query):
        return self.evidence.seed_matches(query, limit=6)

    def canvas(self, playlist):
        return self.recipes.get_cluster_canvas(playlist)

    def genres(self):
        return {'families': self.query.library_genre_families(), 'genres': self.query.library_genres()}

    async def expansion(self, body):
        return await self.scans.run(self.expand, body, self._offered)

    async def explanation(self, body):
        return await self.scans.run(self.explain, body)

    def _offered(self, payload, offered, body):
        now = self.now()
        if offered:
            self.discovery.mark_offered('track', offered, now)
        self.record('clusters', payload['ring'], now, lane='ring', ranker='cluster-expand',
            provenance={'positive_seeds': body.get('pos_keys') or [], 'negative_seeds': body.get('neg_keys') or [],
                        'genre_selection': body.get('allow_genres') or body.get('allow_families') or []})

    def _playable_tracks(self, keys):
        library = self.playable(keys)
        discoveries = self.discovery.playable_discoveries_by_keys([key for key in keys if key not in library])
        return {**discoveries, **library}

    def playable_sources(self, keys):
        return {key: {'videoId': row.get('video_id'), 'localId': row.get('local_id'),
                      'recordingId': row.get('recording_id')}
                for key, row in self._playable_tracks(keys).items()}

    def play(self, key):
        if self.playback_entry:
            # A local source can disappear between scans. Try the other sources
            # of this recording before falling back to Discovery metadata.
            sources = self.query.playback_sources_by_key([key], track_length_limit=True).get(key, ())
            for source in sorted(sources, key=lambda row: row.get('local_id') is None):
                if entry := self.playback_entry(source):
                    return entry
            if sources:
                return None
        row = self._playable_tracks([key]).get(key)
        return self.playback_entry(row) if row and self.playback_entry else None

    def save(self, name, keep, central, labels, families, journey, canvas, *, membership_revision=None):
        keep = list(dict.fromkeys([*keep, *central]))
        metadata = self._playable_tracks(keep)
        if not metadata:
            return {'name': name, 'error': 'Keep at least one track to create a playlist.'}
        recipe, order = self.recipe([key for key in keep if key in metadata], labels, families, journey=journey)
        if membership_revision is not None:
            recipe['version_policy'] = {'membership_revision': membership_revision}
        tracks = [{**metadata[key], 'key': key} for key in order]
        result = {'name': name}
        try:
            pid = self.save_playlist(name, tracks, recipe=recipe,
                                     canvas=canvas, now=self.now())
            self.saved_selection(pid, tracks, recipe)
            return {**result, 'ytm': None, 'pid': pid, 'added': len(tracks), 'destination_url': playlist_url(pid)}
        except ActionInputError as exc:
            result['error'] = str(exc)
        except Exception:
            self.logger.exception('save cluster %r failed', name)
            result['error'] = 'The playlist could not be saved.'
        return result
