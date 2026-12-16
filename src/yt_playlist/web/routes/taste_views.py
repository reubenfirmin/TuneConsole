"""Template values for Taste panels and settings."""
from datetime import datetime, timezone

from yt_playlist.controllers.taste_experiments import PARAMETERS
from yt_playlist.rec import rec_params
from yt_playlist.util import genre_catalog
from yt_playlist.web import chart_series, rose


def profile_context(profiles):
    current = profiles.current()
    saved = sorted(profiles.profiles().values(), key=lambda profile: profile['name'].casefold())
    return {'profile_parameters': PARAMETERS, 'current_parameters': current, 'profiles': saved}


def viz_context(viz):
    genres = rose.preference_geometry(viz["genres"][:10], petals=True)
    for row in genres:
        row["name"] = genre_catalog.family_label(row["name"])
    return {"viz": {**viz, "genres": genres,
                    "eras": rose.preference_geometry(viz["eras"][:10], petals=True),
                    "artists": rose.preference_geometry(viz["artists"][:12], petals=False)}}


def _param_view(spec, controls):
    value = controls['values'][spec.name]
    def display(number):
        return f"{100 * (number - spec.min) / (spec.max - spec.min):g}%" if spec.percentage else number
    param = {"name": spec.name, "label": spec.label, "help": spec.explanation,
            "min": spec.min, "max": spec.max, "step": spec.step, "default": spec.default,
            "value": value, "value_label": display(value),
            "default_label": display(spec.default), "percentage": spec.percentage,
            "low": spec.low, "high": spec.high}
    if spec.name.startswith('album_menu_'):
        tuning = controls['tuning']
        effective = display(tuning['values'][spec.name.removeprefix('album_menu_')])
        duration = f"temporary · {max(1, round(tuning['remaining'] / 60))} min left" if tuning['remaining'] else 'standing setting'
        param['effective_note'] = f'Effective in Albums: {effective} · {duration}'
        param['effective_reset'] = bool(tuning['remaining']) and spec.name == 'album_menu_novelty'
    return param


def _settings_sections(definitions, param_groups, controls):
    sections = []
    adaptive = controls['adaptive']
    for key, title, tone, note, groups in definitions:
        rendered_groups = []
        for group_title, prefixes in groups:
            params = []
            for spec in rec_params.PARAMS:
                if spec.name in rec_params.LEGACY_MODE_PARAMS or adaptive and spec.name.startswith('modes_menu_'):
                    continue
                if (spec.group in param_groups and spec.name.startswith(prefixes)
                        and spec.name not in rec_params.SEMANTIC_PARAMS):
                    param = _param_view(spec, controls)
                    # The feature and subgroup already provide this context.
                    label = spec.label.split(": ", 1)[-1] if param_groups == ("discovery",) else spec.label
                    param["label"] = label[0].upper() + label[1:]
                    params.append(param)
            rendered_groups.append({"title": group_title, "params": params})
        if not any(group['params'] for group in rendered_groups):
            continue
        sections.append({"key": key, "title": title, "tone": tone, "note": note,
                         "groups": rendered_groups,
                         "count": sum(len(g["params"]) for g in rendered_groups)})
    return sections


def _feature_sections(controls):
    tuning = controls['tuning']
    genres = ', '.join(genre_catalog.family_label(genre.removeprefix('other:').title())
                       for genre in tuning['genres']) or 'All genres'
    return _settings_sections([
        ("album-menus", "Album menus", "teal",
         "Standing defaults for Home Albums. The Albums tuner overrides them for four hours and does not change lasting taste. "
         f"Current genre filter: {genres}.", [
             ("Menu choices", ("album_menu_",)),
             ("Album fit", ("album_collab_",)),
         ]),
        ("home", "Home cards", "teal",
         "Choose how often Home changes and how much variety fits on each card. Limits that are too strict can leave fewer suggestions available.", [
             ("Refresh & preparation", ("erosion_", "candidate_", "modes_pool_", "modes_cand_")),
             ("Cards & variety", ("modes_menu_", "modes_artist_", "modes_album_", "fresh_")),
             ("Track length", ("max_track_",)),
             ("Comfort listening", ("comfort_",)),
         ]),
        ("discovery", "Finding new music", "blue",
         "Choose how widely Discover searches and how long unadded suggestions stay available. Your library is kept.", [
             ("", ("discovery_",)),
         ]),
        ("preferences", "Ranking & feedback", "amber",
         "Set how strongly stated preferences affect rankings, how long dislikes exclude tracks, and what counts as mainstream for feedback.", [
             ("", ("breadth_gain", "axis_weight_cap", "dislike_suppress_", "pop_")),
             ("Album interests · shared, standing support", ("album_saved_", "album_feedback_", "album_return_")),
             ("Listening choice measurement", ("choice_",)),
             ("Mix menu allocation", ("bandit_",)),
         ]),
        ("artists", "Related artists", "blue",
         "Choose how the app finds connections between artists. These settings affect related-artist suggestions.", [
             ("", ("artist_",)),
         ]),
        ("clusters", "Clusters", "violet",
         "Choose how Clusters finds its next suggestions. Changes apply when you grow a branch.", [
             ("", ("cluster_",)),
         ]),
        ("ranking", "Experimental ranking", "violet",
         "Try a different way of ordering listening-style cards. It can produce worse picks; use a share of 0 to use standard ranking everywhere.", [
             ("", ("ppr_",)),
         ]),
        ("cleanup", "Generated playlist cleanup", "danger",
         "One play within this period keeps a generated playlist.", [
             ("", ("generated_",)),
         ]),
    ], ("discovery",), controls)


def _learning_sections(controls):
    return _settings_sections([
        ("influence", "Recent influence", "blue",
         "Choose how much recent listening, skips, and More/Less requests change your picks. Move a control in the direction described beneath it. Separate controls for plays, likes, and sound are in Settings under Main controls.", [
             ("", ("skip_transient_w", "facet_gain", "mood_alpha", "facet_mult_")),
         ]),
        ("memory", "Recent memory", "teal",
         "Choose how quickly older plays, likes, skips, and More/Less requests matter less. A fade time is how long an event takes to have half as much effect on your picks. The lookback sets the oldest activity that can count at all.", [
             ("", ("play_halflife_d", "mood_halflife_d", "like_halflife_d", "skip_halflife_d",
                   "recent_horizon_days")),
         ]),
        ("session", "Current session", "violet",
         "Choose when the songs you are playing now start changing your picks, and how much earlier listening today still matters.", [
             ("", ("now_min_events", "now_gain", "session_")),
         ]),
        ("lasting", "Lasting preferences", "amber",
         "Set how repeated evidence contributes to lasting genre, artist, and era preferences.", [
             ("", ("theme_threshold", "graduate_", "source_w_")),
         ]),
    ], ("transient", "graduation"), controls)


def feedback_context(data, now):
    tracks = []
    for track in data['bans']:
        until = track['until']
        expiry = datetime.fromtimestamp(until, timezone.utc) if until is not None else None
        tracks.append({**track,
                       "until_iso": expiry.isoformat() if expiry else None,
                       "until_label": ("Expired" if until <= now else expiry.strftime("%b %d, %Y"))
                                      if expiry else "No expiry"})
    return {**data, 'bans': tracks}


def settings_context(data):
    controls = data.pop('controls')
    learning_controls = data.pop('learning_controls')
    return {**data,
        "semantic_params": [_param_view(rec_params.PARAMS_BY_NAME[name], controls)
                            for name in rec_params.SEMANTIC_PARAMS],
        "discovery_sections": _feature_sections(controls),
        "learning_sections": _learning_sections(learning_controls),
    }


def selection_context(data):
    selection = data.get('selection')
    if not selection:
        return data
    enriched, runs = {}, []
    for run in selection.get('runs', []):
        followup = dict(run.get('followup', {}))
        start = run['ran_at']
        followup.update(chart_series.comparison_paths(
            followup.get('points', []), start, followup.get('updated_at', start)))
        item = {**run, 'followup': followup}
        enriched[id(run)] = item
        runs.append(item)
    return {
        **data,
        'selection': {
            **selection,
            'runs': runs,
            'last': enriched.get(id(selection.get('last')), selection.get('last')),
            'latest': enriched.get(id(selection.get('latest')), selection.get('latest')),
        },
    }


def vibe_training_context(data):
    if 'vibe_training' not in data:
        return data
    return {
        **data,
        'vibe_training': [{
            **row,
            'distributions': [
                {'label': label, 'style': style, **chart_series.frequency_polygon(row[f'{style}_distribution'])}
                for label, style in (('Measured from audio', 'sample'), ('Estimated', 'predicted'),
                                     ('Confidence', 'confidence'))
            ],
        } for row in data['vibe_training']],
    }
