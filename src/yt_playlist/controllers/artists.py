"""Choose artist identity evidence while the repository stores its rows."""
import json
from yt_playlist.core import artist_credits, artist_policy
from yt_playlist.core.metadata_contract import clock
from yt_playlist.core.worker_coordinator import finalizer


class Artists:
    def __init__(self, repository, state, reconcile_discovery):
        self.repository = repository
        self.state, self.reconcile_discovery = state, reconcile_discovery

    def next_groom_subject(self, now, *, independent_only=False):
        return self.repository.next_groom_subject(now, independent_only=independent_only)

    @finalizer
    def finish_groom_subject(self, subject, *, independent_only=False):
        with self.repository.transaction():
            if self.repository.groom_subject_unchanged(subject):
                self.repository.finish_groom_subject(subject, independent_only=independent_only)

    @finalizer
    def ensure_artist(self, name, *, provider=None, provider_id=None, previous=None):
        verified = bool(provider and provider_id)
        context = self.repository.identity_inputs(previous) if previous is not None else None
        if context and verified and context['ambiguous']:
            context = None
        with self.repository.transaction():
            identity = (context['id'] if context and not verified else
                        self.repository.provider_id(provider, provider_id) if verified else
                        self.repository.provisional_id(name))
            reconcile = identity is not None and context is not None and verified
            if identity is None:
                if verified and context and context['exists'] and context['provisional'] and not context['identified']:
                    identity = context['id']
                    self.repository.promote(identity)
                else:
                    identity = self.repository.create(name, provisional=not verified)
                if verified:
                    self.repository.add_provider(identity, provider, provider_id)
            if name and not reconcile:
                self.repository.add_alias(identity, name, provider or 'unidentified_credit')
        if reconcile:
            identity = self.reconcile_provisional(context['id'], identity, source=provider)
            if name:
                with self.repository.transaction():
                    self.repository.add_alias(identity, name, provider)
        return identity

    @finalizer
    def reconcile_provisional(self, previous, target, *, source, now=None):
        before = self.repository.identity_inputs(previous)
        after = self.repository.identity_inputs(target)
        previous, target = before['id'], after['id']
        if (previous == target or not before['exists'] or not before['provisional']
                or before['identified'] or before['ambiguous']):
            return target
        if not after['exists'] or after['provisional'] or not after['identified']:
            return previous
        self.reconcile_discovery(previous, target, source=source)
        self.state.reconcile_artist(previous, target, source=source)
        self.repository.reconcile_identity(previous, target, source, clock(now))
        return target

    @finalizer
    def reconcile_provider_identities(self, subject, first, second, lookups, *, now, independent_only=False):
        """Reconcile explicit provider cross-links, retaining their lookup evidence.

        This does not relax provisional/name reconciliation. Distinct attributed
        artists require direct provider evidence, and contradictory independent
        identifiers or an earlier ambiguity decision prevent automatic merging.
        """
        with self.repository.transaction():
            if not self.repository.groom_subject_unchanged(subject):
                return False
            artists = {artist['id']: artist for artist in subject['artists']}
            if first not in artists or second not in artists or first == second:
                return False
            left, right = artists[first], artists[second]
            if left['ambiguous'] or right['ambiguous']:
                return False
            for provider in ('musicbrainz', 'discogs', 'deezer'):
                a = {identity for name, identity in left['providers'] if name == provider}
                b = {identity for name, identity in right['providers'] if name == provider}
                if a and b and not a.intersection(b):
                    return False
            references, evidence = [], []
            for artist in (left, right):
                bound = set(map(tuple, artist['providers']))
                proofs = lookups.get(artist['id'], [])
                linked = set(bound)
                for proof in proofs:
                    if (proof.get('provider'), proof.get('identity')) not in bound:
                        return False
                    for reference in proof.get('links', []):
                        if (not isinstance(reference, (tuple, list)) or len(reference) != 2
                                or reference[0] not in ('youtube', 'youtube_channel', 'musicbrainz', 'discogs')
                                or not isinstance(reference[1], str) or not reference[1]):
                            return False
                        linked.add(tuple(reference))
                references.append(linked)
                evidence.append({'artist_id': artist['id'], 'lookups': proofs})
            shared = references[0] & references[1]
            if not shared:
                return False
            previous, target = max(first, second), min(first, second)
            source = 'catalog_artist_identity'
            proof = json.dumps({'source': source,
                'shared_references': sorted(shared), 'artists': evidence}, sort_keys=True)
            self.reconcile_discovery(previous, target, source=source)
            self.state.reconcile_artist(previous, target, source=source)
            self.repository.move_provider_ids(previous, target)
            self.repository.reconcile_identity(previous, target, source, now, redirect_source=proof)
            self.repository.queue_version_groom(target)
            self.repository.finish_groom_subject(subject, independent_only=independent_only)
            return True

    def credit_subject(self, existing, name):
        candidates = self.repository.credit_subject_candidates(existing, name)
        return next(iter(candidates)) if len(candidates) == 1 else None

    def has_alias(self, identity, name):
        return self.repository.has_alias(identity, name)

    @finalizer
    def release_subject(self, album_id, previous):
        if previous is None:
            return None
        inputs = self.repository.release_context(album_id, previous)
        identity = inputs['identity']
        if not identity['exists'] or not identity['provisional']:
            return previous
        if inputs['other_albums'] or inputs['other_entries']:
            self.repository.mark_ambiguity(previous)
            return None
        return None if identity['ambiguous'] else previous

    def record_credit_choice(self, entry_id, value, *, now=None):
        current = self.repository.credit_inputs(entry_id)
        if len(current['artists']) == 1:
            with self.repository.transaction():
                self.repository.add_alias(current['artists'][0], value, 'user_correction')
        elif not current['artists']:
            structured = [{'name': value, 'id': None}]
            credit = artist_credits.normalize_credit(value, structured, 'user_correction')
            identity = self.ensure_artist(value, provider='user_correction')
            credit = artist_credits.bind_credit(credit, [identity])
            self.repository.store_credit(current['entry_id'], credit, 'user_correction', clock(now))

    @finalizer
    def observe(self, entry_id, credit, credits=None, *, browse_id=None, source='youtube', now=None,
                delivery_key=None):
        inputs = self.repository.credit_observation_inputs(entry_id)
        existing = inputs['credits']
        structured = [value for value in (credits or []) if isinstance(value, dict) and value.get('name')]
        if not structured and existing and (not browse_id or len(existing) != 1
                                           or self.credit_subject(existing, credit) is None):
            return
        if not structured:
            if not credit:
                return
            structured = [{'name': credit, 'id': browse_id}]
        value = artist_credits.normalize_credit(credit or '', structured, source)
        identities = [self.ensure_artist(member['name'], provider=source,
            provider_id=member.get('id') or member.get('browseId'),
            previous=self.credit_subject(existing, member['name'])) for member in structured]
        value = artist_credits.bind_credit(value, identities)
        self.repository.store_credit(inputs['entry_id'], value, source, clock(now),
            delivery_key=delivery_key)

    @finalizer
    def observe_spotify(self, entry_id, credit, credits=None, *, source='spotify_export', now=None):
        """Bind Spotify source credits to canonical artists/aliases before provisional fallback."""
        inputs = self.repository.credit_observation_inputs(entry_id)
        if inputs['credits']:
            return
        structured = [{'name': value['name']} for value in (credits or [])
                      if isinstance(value, dict) and value.get('name')]
        if not structured:
            if not credit:
                return
            structured = [{'name': credit}]
        value = artist_credits.normalize_credit(credit or structured[0]['name'], structured, source)
        identities = []
        for member in structured:
            matched = self.resolve(member['name'])
            if matched is not None and not self.repository.identity_inputs(matched)['ambiguous']:
                identity = matched
                with self.repository.transaction():
                    self.repository.add_alias(identity, member['name'], source)
            else:
                identity = self.ensure_artist(member['name'], provider=source)
            identities.append(identity)
        value = artist_credits.bind_credit(value, identities)
        self.repository.store_credit(inputs['entry_id'], value, source, clock(now))

    def resolve(self, value):
        return self.resolve_many([value])[value]

    @finalizer
    def recover_recording_credit(self, entry, proof, *, now):
        """Bind this source's credit to attributed performers of its exact recording.

        A contextual historical label stays unresolved on other recordings.
        This is not permission to merge that artist identity globally.
        """
        source = 'confirmed_recording_credit'
        display = ' & '.join(member['name'] for member in proof['members'])
        credit = artist_credits.normalize_credit(display, proof['members'], source)
        identities = [self.repository.provider_id(member.provider, member.raw_id) for member in credit.members]
        if any(identity is None for identity in identities):
            return False
        self.repository.store_credit(entry, artist_credits.bind_credit(credit, identities), source, now, proof=proof)
        return True

    @finalizer
    def enrich_credit(self, entry_id, structured, source, *, now=None, delivery_key=None):
        """Refine a matched recording using explicit provider entities, never split its label.

        Existing collaborators must all survive. A name identifies a cross-provider
        subject only within this recording's current credit; conflicting provider
        identities are retained separately rather than merged by name.
        """
        with self.repository.transaction():
            self._enrich_credit(entry_id, structured, source, now=now, delivery_key=delivery_key)

    def _enrich_credit(self, entry_id, structured, source, *, now, delivery_key):
        value = artist_credits.normalize_credit('', structured, source)
        if any(not member.provider or not (member.raw_id or member.raw_browse_id) for member in value.members):
            return
        provider_ids = [(member.provider, member.raw_id or member.raw_browse_id) for member in value.members]
        if len(set(provider_ids)) != len(provider_ids):
            return
        inputs = self.repository.credit_observation_inputs(entry_id)
        existing = inputs['credits']
        resolved = []
        for member in value.members:
            previous = self.credit_subject(existing, member.credit_text)
            known = self.repository.provider_id(member.provider, member.raw_id or member.raw_browse_id)
            if previous is not None and known is not None and previous != known:
                return
            if previous is not None and known is None:
                if (self.repository.identity_inputs(previous)['ambiguous']
                        or member.provider in self.repository.identity_providers(previous)):
                    return
            resolved.append((member, previous, known))
        # A primary-only provider cannot erase YouTube's structured collaboration.
        covered = {previous or known for _, previous, known in resolved}
        if len(existing) > 1 and not {row['artist_id'] for row in existing} <= covered:
            return
        if len(existing) == len(resolved) == 1 and existing[0]['artist_id'] not in covered:
            return
        identities = []
        for member, previous, known in resolved:
            if previous is not None and known is None:
                # The exact matched recording and its unique credited subject
                # supply context, rather than a global name lookup.
                self.repository.add_provider(previous, member.provider, member.raw_id or member.raw_browse_id)
                self.repository.promote(previous)
                identity = previous
            else:
                identity = known or self.ensure_artist(member.credit_text, provider=member.provider,
                    provider_id=member.raw_id or member.raw_browse_id)
            self.repository.add_alias(identity, member.credit_text, source)
            identities.append(identity)
        display = ' & '.join(member.credit_text for member in value.members)
        value = artist_credits.bind_credit(artist_credits.Credit(display, value.members), identities)
        self.repository.store_credit(inputs['entry_id'], value, source, clock(now),
            delivery_key=delivery_key)

    def resolve_exact(self, value):
        return self.resolve_many([value], exact=True)[value]

    def name_matches(self, names):
        """All canonical subjects for provider names, including ambiguous aliases."""
        return artist_policy.normalized_matches(self.repository.alias_rows(), names)

    def resolve_many(self, values, *, exact=False):
        values = list(dict.fromkeys(values))
        references = {value: artist_policy.reference_id(value) for value in values if artist_policy.is_reference(value)}
        names = [value for value in values if value not in references]
        identities, aliases = self.repository.reference_rows(
            [identity for identity in references.values() if identity is not None], names)
        missing = [name for name in names if not aliases[name]]
        if missing and not exact:
            aliases.update(artist_policy.normalized_matches(self.repository.alias_rows(), missing))
        return {value: identities.get(references[value]) if value in references else artist_policy.unique(aliases[value])
                for value in values}

    def state_id(self, value, *, allow_alias=False):
        identity = self.resolve_exact(value)
        if identity is not None:
            return identity
        if artist_policy.is_reference(value):
            raise ValueError(f'Unknown artist reference: {value}')
        if allow_alias:
            resolved = self.resolve(value)
            if resolved is not None and not self.repository.identity_inputs(resolved)['ambiguous']:
                return resolved
        return self.ensure_artist(str(value))

    def get_artist(self, value):
        identity = self.resolve(value)
        row = self.repository.artist_row(identity) if identity is not None else None
        return {**row, 'key': artist_policy.token(identity)} if row else None

    def get_artists(self, values):
        resolved = self.resolve_many(values)
        rows = self.repository.artist_rows([i for i in resolved.values() if i is not None])
        return {
            value: ({**rows[identity], 'key': artist_policy.token(identity)} if identity in rows else None)
            for value, identity in resolved.items()
        }

    def key(self, value):
        identity = self.resolve(value)
        return artist_policy.token(identity) if identity is not None else None

    def public_keys(self, values):
        resolved = self.resolve_many(values)
        identities = {identity for identity in resolved.values() if identity is not None}
        names, aliases = self.repository.public_key_inputs(identities)
        keys = artist_policy.public_keys(names, aliases)
        return {value: keys.get(identity, artist_policy.token(identity)) if identity is not None else value
                for value, identity in resolved.items()}

    def album_credits(self, browse_id):
        return self.repository.album_credits(browse_id)

    def album_navigation_credits(self, browse_ids):
        return self.repository.album_navigation_credits(browse_ids)

    def track_credits(self, entry_id):
        return self.repository.track_credits(entry_id)

    def provider_identity(self, browse):
        return self.repository.provider_id('youtube', browse)

    def video_credits_many(self, video_ids):
        return self.repository.video_credits_many(video_ids)

    def artist_names_many(self, identities):
        return self.repository.artist_names_many(identities)

    def navigation(self, *, name='', identity=None, browse=None, video=None, album=None, credits=(), stored=None,
                   artist_name=None):
        """Use the credited subject, never a provider search for a display name."""
        if identity is not None:
            if artist_name is not None:
                return [{'name': name or artist_name, 'artist_id': identity}]
            artist = self.get_artist(f'@artist:{identity}')
            return [{'name': name or artist['name'], 'artist_id': artist['id']}] if artist else []
        if stored is None:
            stored = (self.album_credits(album) if album else
                      self.repository.video_credits(video) if video else [])
        if stored:
            return [{'name': name if len(stored) == 1 and name else row['credit'] or row['name'],
                     'artist_id': row['artist_id']} for row in stored]
        if credits:
            return [{'name': label, 'artist_id': self.provider_identity(channel) if channel else None,
                     'browse': channel} for label, channel in credits]
        if browse:
            identity = self.provider_identity(browse)
            return [{'name': name, 'artist_id': identity, 'browse': browse}]
        return []

    def track_keys(self, *, library=False, keys=None):
        return {key: {artist_policy.token(identity) for identity in identities} for key, identities
                in self.repository.track_artist_ids(library=library, keys=keys).items()}

    def track_keys_for_artists(self, artist_tokens):
        ids = {}
        for token in artist_tokens:
            if isinstance(token, int):
                ids[token] = token
            elif isinstance(token, str) and artist_policy.is_reference(token):
                ref_id = artist_policy.reference_id(token)
                if ref_id is not None:
                    ids[ref_id] = ref_id
        if not ids:
            return {}
        return {key: {artist_policy.token(identity) for identity in identities} for key, identities
                in self.repository.track_keys_for_artists(ids).items()}

    def credited_rows(self, rows):
        """Attach artist identities in one read while keeping candidate order."""
        rows = list(rows)
        keys = list(dict.fromkeys(row['key'] for row in rows))
        identities = self.track_keys(keys=keys)
        for row in rows:
            yield {**row, 'artist_ids': sorted(identities.get(row['key'], ()))}
