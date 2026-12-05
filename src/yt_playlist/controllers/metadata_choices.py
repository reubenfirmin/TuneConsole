"""Publish explicit metadata decisions before installing their SQL head."""
from dataclasses import replace
from contextlib import nullcontext

from yt_playlist.core.metadata_contract import clock
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.core import metadata_values, enrichment_selection_policy
from yt_playlist.core.metadata_file_contract import describe
from yt_playlist.util.genre_catalog import normalize
from yt_playlist.core.provider_queries import recording_mbid


class MetadataChoices:
    def __init__(self, repository, files):
        self.repository, self.files = repository, files

    def _prepare(self, field, value):
        prepared = metadata_values.prepare_value(field, value,
            unit=metadata_values.DEFAULT_UNIT.get(field) if value not in (None, '') else None)
        if field == 'genre' and prepared.kind == 'value':
            matches = self.repository.genre_matches(value, normalize(value))
            prepared = replace(prepared, genre_key=next(iter(matches)) if len(matches) == 1 else None,
                resolution_reason=None if len(matches) == 1 else 'ambiguous_genre' if matches else 'unknown_genre')
        return prepared

    @finalizer
    def choose(self, entry, field, value=None, *, withdraw=False, source='user', now=None):
        with self.files.retained():
            choice = self._reserve_choice(entry, field, value, withdraw=withdraw, source=source, at=clock(now))
            with self.files.write_reserved([choice['file']]) if choice['file'] else nullcontext():
                with self.repository.transaction():
                    return self._store_choice(choice)

    def _reserve_choice(self, entry, field, value, *, withdraw, source, at):
        metadata_values.scope(field)
        if type(withdraw) is not bool or not isinstance(source, str) or not source:
            raise ValueError('Invalid metadata choice operation or source')
        prepared = metadata_values.Value('withdrawn') if withdraw else self._prepare(field, value)
        with self.repository.reservation():
            inputs = self.repository.input(entry, field)
            track = inputs['track']
            previous = inputs['choice']
            identity = previous['id'] if previous else self.repository.reserve_identity()
            revision = previous['revision'] + 1 if previous else 1
            record = describe('choices', (identity,), revision, {
                'entry_id': track['id'], 'recording_id': track['recording_id'],
                'input_video_id': track['video_id'], 'field': field, 'value': value,
                'withdrawn': withdraw, 'source': source, 'at': at})
            record['file_id'] = self.repository.reserve_file(record)
            return dict(inputs=inputs, field=field, value=value, prepared=prepared, withdraw=withdraw,
                        source=source, at=at, identity=identity, revision=revision, file=record)

    def _store_choice(self, choice):
        record = choice['file']
        result = self.repository.store(choice['inputs'], choice['field'], choice['value'], choice['prepared'],
            withdraw=choice['withdraw'], source=choice['source'], at=choice['at'],
            identity=choice['identity'], revision=choice['revision'],
            **({'file_record': record} if record else {}))
        self._resume_query(choice['field'], choice['inputs']['track'])
        return result

    def select(self, entry, field, value, source, *, now=None, observation_id=None):
        self.select_fields(entry, {field: value}, source, now=now, observations={field: observation_id})

    @finalizer
    def select_fields(self, entry, fields, source, *, now=None, observations=None, evidence=None):
        """Select one captured import together, preserving each field's exact evidence."""
        if not fields:
            return
        at = clock(now)
        prepared = {field: (value, self._prepare(field, value)) for field, value in fields.items()}
        inputs = self.repository.selection_input(entry)
        with self.repository.transaction():
            self.repository.store_bases(inputs, prepared, source, at, evidence=evidence)
            if fields.keys() & {'title', 'artist'}:
                self._resume_query('title', inputs['track'])
            if 'mb_recording_id' in fields:
                self._resume_query('mb_recording_id', inputs['track'])

    @finalizer
    def reuse_recording_selections(self, previous, target):
        inputs = self.repository.recording_reuse_inputs(previous, target)
        for field in enrichment_selection_policy.reusable_recording_fields(inputs):
            value, prepared, source, at, evidence = enrichment_selection_policy.reused_recording_selection(inputs, field)
            target_input = self.repository.selection_input(inputs['target_entry'])
            with self.repository.transaction():
                self.repository.store_base(target_input, field, value, prepared, source, clock(at), evidence=evidence)
                self._resume_query(field, target_input['track'])

    def fill_import(self, entry, fields, source, *, hint_source, now=None):
        at = clock(now)
        inputs = self.repository.import_inputs(entry, hint_source)
        for field, value in fields.items():
            if value is not None and inputs['track'][field] is None:
                self.select(entry, field, value, source, now=at)

    def restore(self, entry, field, value, *, now=None):
        self.select(entry, field, value, 'youtube', now=now)
        return self.choose(entry, field, withdraw=True, now=now)

    def edit(self, entry, edits):
        """Commit one metadata edit; capture provider evidence before its SQL unit."""
        edits = list(edits)
        if not edits:
            return
        restored = {}
        at = clock(None)
        for field, operation, value in edits:
            if operation != 'restore':
                continue
            prepared = self._prepare(field, value)
            inputs = self.repository.input(entry, field)
            restored[field] = inputs, prepared
        with self.files.retained():
            choices = [self._reserve_choice(entry, field, None if operation == 'restore' else value,
                        withdraw=operation == 'restore', source='user', at=at)
                       for field, operation, value in edits]
            records = [choice['file'] for choice in choices if choice['file']]
            with self.files.write_reserved(records) if records else nullcontext():
                with self.repository.transaction():
                    for (field, operation, value), choice in zip(edits, choices, strict=True):
                        if operation == 'restore':
                            inputs, prepared = restored[field]
                            self.repository.store_base(inputs, field, value, prepared, 'youtube', at)
                            self._resume_query(field, inputs['track'])
                        self._store_choice(choice)

    def _resume_query(self, field, track):
        if field == 'mb_recording_id':
            current = self.repository.query_identity(track['id'], field)
            previous = (track['recording_id'], recording_mbid(track.get(field)))
            if current is not None and current[1] and current != previous:
                self.repository.resume_provider_query(current[0], 'wikidata')
        if field in ('title', 'artist'):
            current = self.repository.query_identity(track['id'])
            if current is not None and current != (track['recording_id'], track['title'], track['artist']):
                self.repository.resume_provider_query(current[0], 'lastfm', status='retry')
