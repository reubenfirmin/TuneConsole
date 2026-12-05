"""Named settings for controlled recommendation previews."""
from uuid import uuid4

from yt_playlist.rec import parameter_specs


PREFIX = 'taste_experiment:'
PARAMETERS = tuple(parameter_specs.PARAMS_BY_NAME[name] for name in (
    'breadth_bias', 'breadth_gain', 'axis_weight_cap', 'weight_revert_halflife_d',
    'facet_gain', 'facet_mult_min', 'facet_mult_max', 'pop_mainstream_min', 'candidate_pool_factor',
    'now_gain', 'now_min_events', 'now_window_h', 'session_alpha', 'session_halflife_h',
    'recent_horizon_days', 'play_transient_w', 'like_transient_w',
    'skip_transient_w', 'audio_transient_w', 'play_halflife_d', 'like_halflife_d',
    'skip_halflife_d', 'mood_halflife_d', 'choice_recent_w', 'choice_halflife_d',
    'choice_saved_w', 'choice_saved_days', 'album_saved_weight', 'album_return_weight',
    'album_feedback_weight',
))


class ProfileSelectionError(ValueError):
    """The requested starting points cannot be selected."""


class TasteExperiments:
    def __init__(self, settings, model):
        self.settings, self.model = settings, model

    def current(self):
        keys = [parameter_specs.SETTING_PREFIX + spec.name for spec in PARAMETERS]
        values = self.model.parameter_values(keys)
        return {spec.name: parameter_specs.parameter_value(spec.name, values.get(key))
                for spec, key in zip(PARAMETERS, keys)}

    def profiles(self):
        rows = self.settings.get_settings_with_prefix(PREFIX)
        by_id = {}
        for key, value in rows.items():
            identity, separator, field = key.removeprefix(PREFIX).partition(':')
            if separator:
                by_id.setdefault(identity, {})[field] = value
        return {identity: {'id': identity, 'name': row['name'],
                'values': {spec.name: parameter_specs.parameter_value(spec.name, row.get(spec.name))
                           for spec in PARAMETERS}}
                for identity, row in by_id.items() if 'name' in row}

    def save(self, name, identity=None):
        profiles = self.profiles()
        if identity and identity not in profiles:
            raise ValueError('This starting point has already been removed.')
        name = name.strip()
        if not 1 <= len(name) <= 64:
            raise ValueError('Enter a name of up to 64 characters.')
        if name.casefold() == 'current settings' or any(
                p['name'].casefold() == name.casefold() and p['id'] != identity for p in profiles.values()):
            raise ValueError('Choose a different name for this starting point.')
        prefix = PREFIX + (identity or uuid4().hex) + ':'
        saved = {prefix + 'name': name}
        if identity is None:
            saved.update({prefix + name: str(value) for name, value in self.current().items()})
        self.settings.set_values(saved)

    def captured_values(self, identity):
        profile = self.profiles().get(identity)
        if profile is None:
            raise ProfileSelectionError('This starting point has already been removed.')
        return profile['values']

    def delete(self, identity):
        if identity in self.profiles():
            prefix = PREFIX + identity + ':'
            self.settings.replace_keys([prefix + 'name', *(prefix + spec.name for spec in PARAMETERS)], {})
