"""Suggestion queries, exposure and feedback with explicit application capabilities."""
from yt_playlist.rec.suggestion_policy import feedback_axis, feedback_change, mood_window


class Suggestions:
    def __init__(self, playlists, query, discovery, model, *, complete, neighbors, record,
                 membership=None, memberships=None):
        self.playlists, self.query, self.discovery, self.model = playlists, query, discovery, model
        self.complete, self.neighbors = complete, neighbors
        self.record = record
        self.membership = membership
        self.memberships = memberships

    def completion(self, playlist_id, now):
        if self.playlists.get_playlist(playlist_id) is None:
            raise LookupError('playlist not found')
        items, version_short = self.complete(playlist_id, now)
        self.record('playlist_completion', items, now, lane='complete', ranker='artist-genre',
                    provenance={'playlist_id': playlist_id})
        return {'suggestions': items, 'pid': playlist_id, 'version_short': version_short}

    def similar(self, video, playlist_id, now, *, key=None):
        key = key or self.query.key_for_video(video)
        neighbors = self.neighbors(key, topn=12) if key else []
        keys = [k for k, _ in neighbors]
        meta = self.query.tracks_by_keys(keys + ([key] if key else []), include_local=True)
        pool = self.discovery.playable_discoveries_by_keys([k for k in keys if k not in meta])
        items = [(k, item) for k in keys if (item := meta.get(k) or pool.get(k))]
        scores = dict(neighbors)
        self.record('similar', [{**item, 'key': k, 'score': scores[k]} for k, item in items], now, lane='similar',
            ranker='blended-neighbors', provenance={'seed': key})
        rendered = [dict(item) for _, item in items]
        if playlist_id is None and (self.memberships is not None or self.membership is not None):
            vids = [item.get('video_id') for item in rendered if item.get('video_id')]
            states = self.memberships(vids) if (self.memberships is not None and vids) else {}
            for item in rendered:
                vid = item.get('video_id')
                if not vid:
                    continue
                state = states[vid] if vid in states else (
                    self.membership(vid) if self.membership is not None else {'owned': False, 'retained': False})
                owned = bool(state['owned'])
                retained = bool(state['retained'])
                query = ' '.join(part for part in (item.get('title'), item.get('artist')) if part).strip()[:80]
                if len(query) < 2:
                    query = vid
                item.update(owned=owned, retained=retained, can_add=True,
                            can_remove=owned and not retained, query=query)
        return {'items': rendered,
                'seed': meta.get(key, {}), 'have_model': self.model.rec_vectors_count() > 0,
                'pid': playlist_id, 'seed_vid': video}

class SuggestionFeedback:
    def __init__(self, model, signals, playlists, recipes, *, facts, parameter, lanes, sound, vote, write):
        self.model, self.signals, self.playlists, self.recipes = model, signals, playlists, recipes
        self.facts, self.parameter, self.lanes = facts, parameter, lanes
        self.sound, self.vote, self.write = sound, vote, write

    def steer(self, axis, factor, now):
        current = self.model.get_weights(now=now).get(axis, 1.)
        if current > 0:
            self.model.set_session_weight(axis, current * factor, now)

    def feedback(self, item, kind, reason, surface, scope, lane, explicit_axis, now):
        change = feedback_change(kind, reason, lane, now, self.lanes)
        playlist = self.playlists.get_playlist(int(scope)) if surface == 'suggest' and str(scope).isdecimal() else None
        axis = None
        if reason != 'own_it':
            facts = {} if explicit_axis and explicit_axis.split(':', 1)[0] in ('genre', 'era', 'artist', 'pop') else self.facts(reason, item)
            axis = feedback_axis(explicit_axis, reason, **facts)
        with self.write():
            self.model.record_feedback(surface, item, kind, reason=reason, scope=scope,
                                       until=change['until'], now=now)
            if playlist and axis and reason in ('vibe', 'era', 'artist', 'mainstream') and change['factor']:
                self.vote(axis, f'playlist_{reason}', int(change['signed']), now, playlist, scoped=True)
            elif not (surface == 'suggest' and scope) and axis:
                self.steer(axis, 1.15 if change['signed'] > 0 else .85, now)
            if change['lane'] and change['factor'] and not (surface == 'suggest' and scope):
                self.steer(f"lane:{change['lane']}", change['factor'], now)

    def mood(self, keys, signed, now, *, playlist_id=None):
        playlist = None
        if playlist_id is not None:
            playlist = self.playlists.get_playlist(playlist_id)
            keys = self.playlists.get_playlist_track_keys(playlist_id)
        if not keys:
            return
        keys = list(keys)
        if not self.sound(keys, signed, now, playlist):
            self.signals.record_mood(keys, signed, now,
                prune_before=mood_window(now, self.parameter('mood_halflife_d')))

    def journey(self, playlist_id, direction, now):
        playlist = self.playlists.get_playlist(playlist_id)
        recipe = self.recipes.get_recipe(playlist.playlist_scope_id) if playlist else None
        if journey := (recipe or {}).get('journey'):
            axis = f'journey:{journey}'
            with self.write():
                self.vote(axis, 'playlist_flow', 1 if direction >= 0 else -1, now, playlist)
                self.steer(axis, 1.15 if direction >= 0 else .85, now)
