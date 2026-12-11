from dataclasses import replace
from datetime import datetime, timezone
from math import exp
import json
from types import SimpleNamespace

import pytest

from experiments.investigations import recurring_choice_live
from tests.conftest import seed_catalog_track
from yt_playlist.controllers.recommendation_jobs import MaintenanceCommands
from yt_playlist.composition.playback_feedback import drain
from yt_playlist.composition.store import Store
from yt_playlist.composition import recurring_choice_composition
from yt_playlist.rec import choice_evidence, group_learning, recurring_choice_display
from yt_playlist.rec import recurring_choice_fit as learning, recurring_choices
from yt_playlist.rec import recurring_listening_fit, recurring_vibe_selections


FIRST_DAY = datetime(2026, 10, 1, tzinfo=timezone.utc).timestamp()
CUES = {'jazz': {'genre:jazz': 1.}, 'electronic': {'genre:electronic': 1.}}


@pytest.mark.parametrize('context, label', [('source_genre', 'Last track'),
                                           ('previous_genre', 'Two tracks back')])
def test_pattern_context_expands_the_genre_family_name(context, label):
    assert recurring_choice_display._situation(f'{context}=electro-synth', {}) == (
        f'{label} was Electronic & Synth')


def test_home_vibe_repeats_keep_context_and_clear_does_not_support_pattern(store, monkeypatch):
    monkeypatch.setattr(recurring_vibe_selections, 'active_session', lambda *_: None)
    monkeypatch.setattr(recurring_vibe_selections, 'choice_timezone', lambda *_: 'UTC')
    morning = FIRST_DAY + 8 * 3600
    recurring_vibe_selections.record(store, 'relax', None, morning)
    recurring_vibe_selections.record(store, 'relax', 'relax', morning + 60)
    rows = recurring_vibe_selections.observations(store, FIRST_DAY, morning + 60)
    assert len(rows) == 1
    assert recurring_vibe_selections.developing(rows) == []
    recurring_vibe_selections.record(store, 'relax', None, morning + learning.DAY)
    rows = recurring_vibe_selections.observations(store, FIRST_DAY, morning + learning.DAY)
    ideas = recurring_vibe_selections.developing(rows)
    assert ideas == [{'preset': 'relax', 'situation': 'hour_wide=6', 'choices': 2, 'days': 2}]
    fitted = recurring_vibe_selections.fit(rows, now=morning + learning.DAY, half_life=30)
    assert fitted['contexts'] == {}
    source = recurring_choice_display._vibe_source({'decisions': {'home_vibe': fitted},
        'vibe_selections': {'choices': len(rows), 'days': 2, 'developing': ideas}}, {})
    assert len(source['candidates']) == 1
    assert source['candidates'][0]['lead'] == 'Relax selected here on separate days'
    assert source['candidates'][0]['contrast'] is None
    recurring_vibe_selections.record(store, '', 'relax', morning + learning.DAY + 10)
    assert recurring_vibe_selections.developing(recurring_vibe_selections.observations(
        store, FIRST_DAY, morning + learning.DAY + 10)) == []


def test_home_vibe_separate_mornings_survive_one_continuous_playback_session(store, monkeypatch):
    account = store.accounts.upsert_account('main', None, True)
    session = SimpleNamespace(account=account, started_at=FIRST_DAY + 7 * 3600)
    monkeypatch.setattr(recurring_vibe_selections, 'active_session', lambda *_: session)
    monkeypatch.setattr(recurring_vibe_selections, 'choice_timezone', lambda *_: 'UTC')
    morning = FIRST_DAY + 8 * 3600
    recurring_vibe_selections.record(store, 'relax', None, morning)
    recurring_vibe_selections.record(store, 'energize', 'relax', morning + 10)
    recurring_vibe_selections.record(store, 'relax', 'energize', morning + 20)
    recurring_vibe_selections.record(store, 'relax', 'relax', morning + learning.DAY)

    rows = recurring_vibe_selections.observations(store, FIRST_DAY, morning + learning.DAY)
    assert [row.day for row in rows] == ['2026-10-01', '2026-10-02']
    assert rows[0].at == morning + 20
    assert recurring_vibe_selections.developing(rows) == [
        {'preset': 'relax', 'situation': 'hour_wide=6', 'choices': 2, 'days': 2}]
    recurring_vibe_selections.record(store, '', 'relax', morning + learning.DAY + 10)
    assert [row.day for row in recurring_vibe_selections.observations(
        store, FIRST_DAY, morning + learning.DAY + 10)] == ['2026-10-01']


def test_home_vibe_clear_later_that_morning_without_session_removes_choice(store, monkeypatch):
    monkeypatch.setattr(recurring_vibe_selections, 'active_session', lambda *_: None)
    monkeypatch.setattr(recurring_vibe_selections, 'choice_timezone', lambda *_: 'UTC')
    morning = FIRST_DAY + 7 * 3600
    recurring_vibe_selections.record(store, 'relax', None, morning)
    recurring_vibe_selections.record(store, '', 'relax', morning + 3900)
    recurring_vibe_selections.record(store, 'relax', None, morning + learning.DAY)
    rows = recurring_vibe_selections.observations(store, FIRST_DAY, morning + learning.DAY)
    assert len(rows) == 1
    assert recurring_vibe_selections.developing(rows) == []


def test_home_vibe_clear_just_after_midnight_removes_previous_day_choice(store, monkeypatch):
    monkeypatch.setattr(recurring_vibe_selections, 'active_session', lambda *_: None)
    monkeypatch.setattr(recurring_vibe_selections, 'choice_timezone', lambda *_: 'UTC')
    first_night = FIRST_DAY + 23 * 3600 + 55 * 60
    recurring_vibe_selections.record(store, 'relax', None, first_night)
    recurring_vibe_selections.record(store, '', 'relax', first_night + 10 * 60)
    recurring_vibe_selections.record(store, 'relax', None, first_night + learning.DAY)
    rows = recurring_vibe_selections.observations(store, FIRST_DAY, first_night + learning.DAY)
    assert [row.at for row in rows] == [first_night + learning.DAY]
    assert recurring_vibe_selections.developing(rows) == []


@pytest.mark.parametrize('selected_hour', [15, 23])
def test_home_vibe_repeated_clear_only_removes_the_latest_episode(store, monkeypatch, selected_hour):
    monkeypatch.setattr(recurring_vibe_selections, 'active_session', lambda *_: None)
    monkeypatch.setattr(recurring_vibe_selections, 'choice_timezone', lambda *_: 'UTC')
    morning = FIRST_DAY + 7 * 3600
    afternoon = FIRST_DAY + selected_hour * 3600
    recurring_vibe_selections.record(store, 'relax', None, morning)
    recurring_vibe_selections.record(store, 'energize', None, afternoon)
    recurring_vibe_selections.record(store, '', 'energize', afternoon + 3900)
    recurring_vibe_selections.record(store, '', 'energize', afternoon + 4000)
    rows = recurring_vibe_selections.observations(store, FIRST_DAY, afternoon + 4000)
    assert [(row.at, row.selected) for row in rows] == [
        (morning, recurring_vibe_selections.PRESETS.index('relax'))]
    recurring_vibe_selections.record(store, 'energize', None, afternoon + 4100)
    rows = recurring_vibe_selections.observations(store, FIRST_DAY, afternoon + 4100)
    assert [row.at for row in rows] == [morning, afternoon + 4100]


@pytest.mark.parametrize('playing_at_selection', [False, True])
def test_home_vibe_clear_follows_the_control_when_playback_context_changes(
        store, monkeypatch, playing_at_selection):
    account = store.accounts.upsert_account('main', None, True)
    morning = FIRST_DAY + 7 * 3600
    session = SimpleNamespace(account=account, started_at=morning - 60)
    current = [session if playing_at_selection else None]
    monkeypatch.setattr(recurring_vibe_selections, 'active_session', lambda *_: current[0])
    monkeypatch.setattr(recurring_vibe_selections, 'choice_timezone', lambda *_: 'UTC')
    recurring_vibe_selections.record(store, 'relax', None, morning)
    current[0] = None if playing_at_selection else session
    recurring_vibe_selections.record(store, '', 'relax', morning + 3900)
    assert recurring_vibe_selections.observations(store, FIRST_DAY, morning + 3900) == []


def test_home_vibe_keeps_different_evidence_with_equal_day_and_choice_counts():
    rows = []
    for day, hour, preset in ((0, 8, 'relax'), (1, 8, 'relax'),
                              (2, 16, 'relax'), (3, 16, 'relax'),
                              (0, 8, 'energize'), (1, 8, 'energize')):
        at = FIRST_DAY + day * learning.DAY + hour * 3600
        captured = recurring_choices.context(at, 'UTC')
        rows.append(learning.Choice(captured['day'], at, f'{day}/{hour}/{preset}',
            captured['contexts'], recurring_vibe_selections.OPTIONS,
            recurring_vibe_selections.PRESETS.index(preset), 1., at))
    ideas = recurring_vibe_selections.developing(rows)
    assert {(item['preset'], item['situation']) for item in ideas} >= {
        ('relax', 'hour_wide=6'), ('relax', 'hour_wide=12'), ('energize', 'hour_wide=6')}
    assert recurring_vibe_selections.developing(list(reversed(rows))) == ideas


def test_home_vibe_source_is_omitted_until_choices_form_a_theory(store, monkeypatch):
    monkeypatch.setattr(recurring_vibe_selections, 'active_session', lambda *_: None)
    monkeypatch.setattr(recurring_vibe_selections, 'choice_timezone', lambda *_: 'UTC')
    morning = FIRST_DAY + 8 * 3600
    recurring_choice_composition.prepare(store, morning)
    assert 'Home Vibe choices' not in {
        source['title'] for source in recurring_choice_display.view(store, morning)['sources']}
    recurring_vibe_selections.record(store, 'relax', None, morning)
    recurring_choice_composition.prepare(store, morning)
    assert 'Home Vibe choices' not in {
        source['title'] for source in recurring_choice_display.view(store, morning)['sources']}
    recurring_vibe_selections.record(store, 'relax', 'relax', morning + learning.DAY)
    recurring_choice_composition.prepare(store, morning + learning.DAY)
    source = next(source for source in recurring_choice_display.view(store, morning + learning.DAY)['sources']
                  if source['title'] == 'Home Vibe choices')
    assert source['evidence'] == '2 deliberate Vibe selections across 2 days'
    assert len(source['candidates']) == 1


def test_home_vibe_requires_later_contextual_choices_before_serving():
    rows = []
    for day in range(16):
        for hour, preset in ((8, 'relax'), (16, 'energize')):
            at = FIRST_DAY + day * learning.DAY + hour * 3600
            captured = recurring_choices.context(at, 'UTC')
            rows.append(learning.Choice(captured['day'], at, f'{day}/{hour}', captured['contexts'],
                                        recurring_vibe_selections.OPTIONS,
                                        recurring_vibe_selections.PRESETS.index(preset), 1., at))
    early = recurring_vibe_selections.fit(rows[:8], now=rows[7].at, half_life=30)
    assert not early['contexts']
    later = recurring_vibe_selections.fit(rows, now=rows[-1].at, half_life=30)
    assert any(estimate['effects'].get('vibe:relax', 0) > 0
               and estimate['gain'] > 0 for estimate in later['contexts'].values())


def test_home_vibe_event_keeps_account_session_and_local_calendar(store):
    account = store.accounts.upsert_account('main', None, True)
    at = FIRST_DAY + 8 * 3600
    store.history.record_play_event(account, 'first', 'first', at, source_timezone='UTC')
    recurring_vibe_selections.record(store, 'relax', None, at + 1)
    row = store.player_events.steering_observations(at, at + 2)[0]
    captured = json.loads(row['payload'])['captured']
    assert row['account_id'] == account and row['session_started_at'] == at
    assert captured['timezone'] == 'UTC'
    assert captured['day'] == '2026-10-01'
    assert captured['contexts']['hour'] == '8'


def test_pattern_evidence_bar_follows_independent_choice_days_not_music_difference():
    def idea(choices, days, difference):
        return {'choices': choices, 'days': days, 'episodes': days, 'started': 1,
                'effects': {'genre:jazz': difference}, 'aliases': {}}

    report = {'choices': 11, 'days': 3, 'contexts': {}, 'candidates': {
        'hour=8': idea(2, 2, .37),
        'day_type=weekday': idea(9, 3, .26),
    }}
    source = recurring_choice_display._source('On Air starting songs', report, {})
    by_situation = {item['situation']: item for item in source['candidates']}
    assert by_situation['8 AM to noon']['evidence_width'] == 67
    assert by_situation['Weekdays']['evidence_width'] == 100
    assert by_situation['8 AM to noon']['contrast'] > by_situation['Weekdays']['contrast']


def test_recurring_correction_can_serve_flat_current_groups(monkeypatch):
    from yt_playlist.rec import musical_character
    from yt_playlist.util import genre_catalog

    document = {'generation': None, 'audio_version': musical_character.VERSION,
                'taxonomy_version': genre_catalog.REVISION, 'timezone': 'UTC',
                'at': 100., 'expires_at': 200., 'mix_facets': {},
                'decisions': {'mix_card': {'contexts': {'hour=8': {
                    'effects': {'genre:jazz': .5}, 'days': 14, 'aliases': {}}}}}}
    monkeypatch.setattr(recurring_choices, 'publication', lambda _store: {
        'id': 'flat-fit', 'document': document})
    captured = {'timezone': 'UTC', 'contexts': {'hour': '8'}}
    correction = recurring_choices.correction(None, 150., 'mix_card', None, captured)
    assert correction is not None and correction.publication_id == 'flat-fit'
    assert recurring_choices.correction(None, 150., 'mix_card', 'old-generation', captured) is None


def comparisons(*, position_only=False, late=False):
    for day in range(16):
        for hour in (8, 16):
            for episode in range(4):
                at = FIRST_DAY + day * learning.DAY + hour * 3600 + episode * 60
                captured = recurring_choices.context(at, 'UTC')
                order = ('jazz', 'electronic') if (episode + day) % 2 else ('electronic', 'jazz')
                preferred = 'jazz' if (hour == 8) == (episode != 0) else 'electronic'
                yield learning.Choice(captured['day'], at, f'{day}/{hour}/{episode}', captured['contexts'],
                    tuple((position, CUES[key]) for position, key in enumerate(order, 1)),
                    0 if position_only else order.index(preferred), 1.,
                    at + 16 * learning.DAY if late and day < 9 else at)


def test_replay_preserves_multiple_directions_and_requires_predictive_evidence():
    now = FIRST_DAY + 18 * learning.DAY
    report = learning.fit(list(comparisons()), now=now, half_life=30)
    assert report['days'] == 16
    morning, afternoon = (report['contexts'][f'hour={hour}'] for hour in (8, 16))
    assert morning['shares']['genre:jazz'] > afternoon['shares']['genre:jazz']
    assert morning['effects']['genre:jazz'] > 0 > afternoon['effects']['genre:jazz']
    assert .5 < morning['shares']['genre:jazz'] < 1.
    assert all(0. < weight < 1. for weight in morning['shares'].values())
    assert sum(morning['shares'].values()) == pytest.approx(1.)
    assert morning['gain'] > 0 and morning['days'] == 16
    for rows in (list(comparisons())[:32], list(comparisons(position_only=True)), list(comparisons(late=True))):
        assert learning.fit(rows, now=now, half_life=30)['contexts'] == {}


def test_developing_theories_are_saved_without_becoming_serving_patterns():
    now = FIRST_DAY + 6 * learning.DAY
    choices = learning.fit(list(comparisons())[:40], now=now, half_life=30)
    assert choices['contexts'] == {}
    assert choices['candidates']['hour=8']['days'] == 5
    assert choices['candidates']['hour=8']['effects']['genre:jazz'] > 0

    plays = []
    for day in range(5):
        for hour, cue in ((8, 'jazz'), (16, 'electronic')):
            at = FIRST_DAY + day * learning.DAY + hour * 3600
            captured = recurring_choices.context(at, 'UTC')
            plays.append(recurring_listening_fit.Play(captured['day'], at, at, (day, hour),
                captured['contexts'], CUES[cue], .5 if day % 2 else 1.))
    listening = recurring_listening_fit.fit(plays, now=now, half_life=30)
    assert listening['contexts'] == {}
    assert listening['candidates']['hour=8']['days'] == 5
    assert listening['candidates']['hour=8']['effects']['genre:jazz'] > 0
    assert listening['candidates']['hour=8']['direct_days'] == 3


def test_equivalent_cues_share_one_weight_and_separable_cues_keep_their_own():
    rows = list(comparisons())
    now = FIRST_DAY + 18 * learning.DAY

    def add_family(*, separable):
        return [replace(row, options=tuple((position, cues | {'family:jazz': 1.}
                       if 'genre:jazz' in cues and (not separable or index % 3 != 0) else cues)
                       for position, cues in row.options)) for index, row in enumerate(rows)]

    original = learning.fit(rows, now=now, half_life=30)['contexts']['hour=8']
    duplicate = learning.fit(add_family(separable=False), now=now, half_life=30)['contexts']['hour=8']
    assert duplicate['aliases'] == {'genre:jazz': ['family:jazz']}
    assert duplicate['effects'] == original['effects']
    assert duplicate['shares'] == original['shares']
    learned = recurring_choices.Correction(1, 'hour=8', duplicate['effects'], 1., {}, duplicate['aliases'])
    assert learned.score({'family:jazz': 1.}) == 0.
    assert learned.score({'family:jazz': 1., 'genre:jazz': 1.}) > 0.

    separate = learning.fit(add_family(separable=True), now=now, half_life=30)['contexts']['hour=8']
    assert separate['aliases'] == {}
    assert {'genre:jazz', 'family:jazz'} <= separate['shares'].keys()


def issue(store, identity, at, *, decision='radio_seed', reuse=False, order=('jazz', 'electronic')):
    format_name = 'mixes' if decision == 'mix_card' else 'radio'
    return choice_evidence.issue(store, format_name,
        [{'id': key, 'position': position, 'label': key} for position, key in enumerate(order, 1)],
        at, context={}, opportunity_id=identity, reuse=reuse,
        recurring=recurring_choices.snapshot(decision, recurring_choices.context(at, 'UTC'),
            {key: {'cues': CUES[key]} for key in order}))


def project_choices(store):
    pending = len(list(store.choice_capture.file.rows()))
    assert drain(store, limit=pending) == pending


def test_ledger_requires_visible_alternatives_and_keeps_the_original_offer(store):
    start = FIRST_DAY
    at = start + 60
    issue(store, 'same', start)
    assert issue(store, 'same', at, reuse=True, order=('electronic', 'jazz')) == 'same'
    assert choice_evidence.opportunity(store, 'same')['recurring']['day'] == '2026-10-01'
    assert choice_evidence.opportunity(store, 'same')['options'][0]['id'] == 'jazz'
    issue(store, 'partial', start, decision='mix_card')
    choice_evidence.respond(store, 'partial', 'visible', at, visible=['jazz'])
    choice_evidence.respond(store, 'partial', 'choice', at + 1, option_id='jazz')
    choice_evidence.respond(store, 'partial', 'visible', at + 2, visible=['electronic'])
    choice_evidence.respond(store, 'same', 'visible', at, visible=list(CUES))
    choice_evidence.respond(store, 'same', 'choice', at + 1, option_id='jazz')
    choice_evidence.respond(store, 'same', 'choice', at + 2, option_id='electronic')
    choice_evidence.respond(store, 'same', 'start', at + 3, option_id='jazz')
    ledger = store.rec_ledger.evidence()

    def compile_at(now):
        project_choices(store)
        return learning.observations(ledger.records('opportunity'), ledger.records('response'), now,
                                     attribution=3600, since=start)

    by_decision = compile_at(at + 4)
    assert by_decision['mix_card'] == by_decision['radio_switch'] == []
    assert len(by_decision['radio_seed']) == 1
    only = by_decision['radio_seed'][0]
    assert only.selected == 0 and only.corroborated_at == at + 3
    choice_evidence.respond(store, 'same', 'withdraw', at + 5,
                             details={'action_id': 'same:choice:jazz'})
    assert compile_at(at + 4)['radio_seed'][0].selected == 0
    assert compile_at(at + 6)['radio_seed'][0].selected == 1


def test_replay_keeps_local_choice_evidence_when_calendar_changes(store, monkeypatch):
    start = FIRST_DAY + 12 * 3600
    issue(store, 'older-calendar', start)
    choice_evidence.respond(store, 'older-calendar', 'visible', start + 1, visible=list(CUES))
    choice_evidence.respond(store, 'older-calendar', 'choice', start + 2, option_id='jazz')
    project_choices(store)
    monkeypatch.setattr(recurring_choice_composition, 'choice_timezone', lambda _: 'UTC')
    recurring_choice_composition.prepare(store, start + 3)
    before = recurring_choices.publication(store)['document']
    assert before['decisions']['radio_seed']['choices'] == 1

    monkeypatch.setattr(recurring_choice_composition, 'choice_timezone',
                        lambda _: 'America/Costa_Rica')
    recurring_choice_composition.prepare(store, start + 4)
    after = recurring_choices.publication(store)['document']
    assert after['timezone'] == 'America/Costa_Rica'
    assert after['decisions']['radio_seed']['choices'] == 1
    assert after['decisions']['radio_seed']['days'] == 1
    assert after['live_checks']['radio_seed']['choices'] == 0


@pytest.mark.parametrize('song, coherent', [
    (None, True), (None, False), ('different-song', True),
])
def test_stream_switch_compares_only_visible_destinations(store, song, coherent):
    now = FIRST_DAY
    options = [{'id': 'active', 'position': 1, 'active': True},
               {'id': 'jazz', 'position': 2}, {'id': 'electronic', 'position': 3},
               {'id': 'hidden', 'position': 4}]
    captured = recurring_choices.snapshot('radio_switch', recurring_choices.context(now, 'UTC'), {
        'jazz': {'cues': CUES['jazz'], 'baseline': .2, 'projected': .6},
        'electronic': {'cues': CUES['electronic'], 'baseline': .4, 'projected': .4},
        'hidden': {'cues': CUES['jazz'], 'baseline': .7, 'projected': .8},
        'active': {'cues': CUES['jazz'], 'baseline': .9, 'projected': .9},
    }, recurring_choices.Correction(31, 'hour=0', {'genre:jazz': 1.}, 1., {}))
    captured['source'] = 'active'
    if coherent:
        for option in ('jazz', 'electronic'):
            captured['options'][option]['score_offer'] = 'stream-offer'
    oid = choice_evidence.issue(store, 'radio', options, now, context={},
                               opportunity_id='stream-offer', recurring=captured)
    captured['projection'] = {'publication_id': 32, 'context': 'hour=0'}
    assert choice_evidence.issue(store, 'radio', options, now + .25, context={}, opportunity_id=oid,
                                 reuse=True, recurring=captured) == oid
    choice_evidence.respond(store, oid, 'visible', now + .5, visible=[option['id'] for option in options],
                            details={'panel_only': True})
    for option in ('active', 'jazz', 'electronic'):
        choice_evidence.respond(store, oid, 'visible', now + 1, option_id=option, visible=[option])
    details = {'video_id': song, 'sequence_position': 2} if song else None
    choice_evidence.respond(store, oid, 'choice', now + 2, option_id='jazz', details=details)
    project_choices(store)
    ledger = store.rec_ledger.evidence()
    compiled = learning.observations(ledger.records('opportunity'), ledger.records('response'), now + 3,
                                     attribution=3600, since=now)
    audit = recurring_choice_live.audit(ledger, now + 3, since=now, horizon=3600, timezone='UTC')['radio_switch']
    assert audit['offers_with_option_visibility'] == audit['offers_with_deliberate_choices'] == 1
    assert compiled['radio_seed'] == compiled['mix_card'] == []
    if song:
        assert ledger.get('response', f'{oid}:choice:jazz')['details'] == details
        assert compiled['radio_switch'] == []
        assert audit['paired_choices'] == 0
        assert 'hour=0' in audit['unresolved_contexts']
        return
    switch, = compiled['radio_switch']
    assert switch.options == ((2, CUES['jazz']), (3, CUES['electronic']))
    assert switch.selected == 0
    if not coherent:
        assert audit['paired_choices'] == 0 and audit['chosen_rank'] is None
        assert switch.baseline == switch.projected == ()
        assert learning.live_check([switch])['choices'] == 0
        return
    assert audit['paired_publications'] == [31]
    assert audit['offered_dates_by_context']['hour=0'] == audit['paired_dates_by_context']['hour=0'] == 1
    assert 'hour=0' not in audit['unresolved_contexts']
    assert audit['chosen_rank_by_date'][switch.day] == {'choices': 1, 'ordinary_now': 2, 'recurring_now': 1}
    assert audit['chosen_rank'] == {'ordinary_now': 2., 'recurring_now': 1.}
    assert learning.live_check([switch]) == {
        'choices': 1, 'days': 1, 'ordinary_rank': 2., 'pattern_rank': 1., 'offered_options': 2.}


def test_mix_correction_uses_visible_cues_to_adjust_group_mass_once(store):
    axes = {'jazz': ('jazz', 'jazz'), 'house': ('electronic', 'house')}
    shown = {'label': 'Mellow Jazz', 'note': 'From the 1980s', 'genres': ['jazz', 'house']}
    cues = recurring_choices.mix_cues(shown, axes)
    assert cues['genre:jazz/intensity:low'] == 1.
    assert cues['era:1980'] == 1.
    assert 'genre:house' not in cues
    groups = [{'group_id': identity, 'genres': []} for identity in ('quiet', 'loud')]
    correction = recurring_choices.Correction(1, 'hour=8', {'intensity:low': 1.}, 1.,
                                               {'quiet': {'intensity:low': .9}})
    allocation = group_learning.recurring_mix_allocation(store, {'groups': groups},
                                                         {'quiet': .5, 'loud': .5}, correction)
    assert sum(allocation.values()) == pytest.approx(1.)
    assert allocation['quiet'] / allocation['loud'] == pytest.approx(exp(.18))


def test_publication_survives_reopen_and_revisits_corrected_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(recurring_choice_composition, 'choice_timezone', lambda _: 'UTC')
    path = tmp_path / 'recurring.sqlite'
    store = Store(path)
    store.init_schema()
    try:
        for index, choice in enumerate(comparisons()):
            order = tuple(next(key for key in CUES if CUES[key] == cues) for _, cues in choice.options)
            identity = issue(store, f'offer-{index}', choice.at - 2, order=order)
            choice_evidence.respond(store, identity, 'visible', choice.at - 1, visible=list(order))
            choice_evidence.respond(store, identity, 'choice', choice.at, option_id=order[choice.selected])
        project_choices(store)
        now = FIRST_DAY + 16 * learning.DAY
        recurring_choice_composition.prepare(store, now)
        first = recurring_choices.publication(store)
        assert first and type(first['id']) is int
    finally:
        store.conn.close()

    reopened = Store.open_current(path)
    try:
        morning = now + 8 * 3600
        captured = recurring_choices.context(morning, 'UTC')
        served = recurring_choices.correction(reopened, morning, 'radio_seed', None, captured)
        assert served is not None and served.publication_id == first['id']
        assert served.score(CUES['jazz']) > served.score(CUES['electronic'])
        for guard in ({'steered': True}, {'live': True}):
            assert recurring_choices.correction(reopened, morning, 'radio_seed', None, captured, **guard) is None
        assert recurring_choices.correction(reopened, morning, 'radio_switch', None, captured) is None
        assert recurring_choices.correction(reopened, now + learning.DAY, 'radio_seed', None, captured) is None
        first_choice = next(comparisons())
        first_option = first_choice.options[first_choice.selected][1]
        selected = next(key for key in CUES if CUES[key] == first_option)
        choice_evidence.respond(reopened, 'offer-0', 'withdraw', morning,
                                 details={'action_id': f'offer-0:choice:{selected}'})
        project_choices(reopened)
        recurring_choice_composition.prepare(reopened, morning)
        updated = recurring_choices.publication(reopened)
        assert updated['id'] != first['id']
        assert updated['document']['decisions']['radio_seed']['choices'] == 127
        with reopened.conn:
            reopened.conn.execute('UPDATE settings SET value=? WHERE key=?',
                                  ('invalid', 'choice_learned:recurring_now'))
        assert recurring_choices.publication(reopened) is None
        recurring_choice_composition.prepare(reopened, morning)
        restored = recurring_choices.publication(reopened)
        assert restored['id'] > updated['id']
        assert restored['document'] == updated['document']
    finally:
        reopened.conn.close()


def test_recurring_now_admits_each_qualified_play_once_and_rebuilds_on_completion(file_backed_store, monkeypatch):
    store = file_backed_store
    monkeypatch.setattr(recurring_choice_composition, 'choice_timezone', lambda _: 'UTC')
    account = store.accounts.upsert_account('main', None, True)
    start = FIRST_DAY + 8 * 3600
    queue = 'PLMIX'
    store.playlists.upsert_playlist(account, queue, 'Generated', 3, 'mix', start - 1)
    store.playlists.mark_generated_playlist(queue)
    for i, key in enumerate(('direct', 'generated', 'skipped', 'jazz')):
        seed_catalog_track(store, key, key, 'Artist', video_id=key, duration_s=200, mb_year=str(1970 + i * 10))
        store.history.record_play_event(account, key, key, start + i * 300,
            playlist_ytm_id=queue if key in ('generated', 'skipped') else None, source_timezone='UTC')
    store.player_events.record_player_event(account, 'track_exit', 'skipped', 8, 200, queue, None, start + 608)
    pick = issue(store, 'shown', start + 880)
    choice_evidence.respond(store, pick, 'visible', start + 890, visible=list(CUES))
    choice_evidence.respond(store, pick, 'choice', start + 899, option_id='jazz')
    choice_evidence.respond(store, pick, 'start', start + 900, option_id='jazz')
    project_choices(store)
    store.player_events.record_player_event(account, 'ended', 'jazz', 200, 200, None, None, start + 1100)
    now = start + 1200
    recurring_choice_composition.prepare(store, now)
    before = recurring_choices.publication(store)
    assert before['document']['listening'] == {'direct': 2, 'generated': 0, 'days': 1, 'contexts': {}}
    assert before['document']['decisions']['radio_seed']['choices'] == 1

    store.player_events.record_player_event(account, 'ended', 'generated', 200, 200, queue, None, start + 500)
    store.player_events.record_player_event(account, 'track_exit', 'generated', 198, 200,
                                           'RDAMPL' + queue, None, start + 501)
    assert store.history.import_listening_events(account, [('generated', 'generated', start + 300)],
                                                 source_timezone='UTC') == (0, 0)
    monkeypatch.setattr('yt_playlist.rec.choice_evidence.daily_due', lambda *args: False)
    monkeypatch.setattr('yt_playlist.rec.daily_model_selection.due', lambda *args: False)
    maintenance = MaintenanceCommands(store, lambda: now, None)
    assert maintenance.choices_due()
    assert recurring_choice_composition.prepare(store, now) is False
    after = recurring_choices.publication(store)
    assert after['id'] != before['id']
    assert after['document']['watermark'] == before['document']['watermark']
    assert after['document']['listening'] == {'direct': 2, 'generated': 1, 'days': 1, 'contexts': {}}
    assert after['document']['decisions']['radio_seed']['choices'] == 1
    assert not maintenance.choices_due()

    observations = recurring_choice_composition._listening_observations(store, FIRST_DAY, now, 'UTC')
    assert [(play.cues, play.weight) for play in observations] == [
        ({'era:1970': 1.}, 1.), ({'era:1980': 1.}, .5), ({'era:2000': 1.}, 1.)]
    assert observations[1].available_at == start + 500
    captured = recurring_choices.context(start, 'UTC')
    assert recurring_choices.correction(store, now, 'radio_seed', None, captured) is None


def test_listening_contexts_shift_multiple_directions_with_half_weight_and_one_correction(store):
    plays = []
    for day in range(16):
        for hour in (8, 16):
            for index in range(4):
                at = FIRST_DAY + day * learning.DAY + hour * 3600 + index * 60
                captured = recurring_choices.context(at, 'UTC')
                jazz = (hour == 8) == (index != 0)
                generated = jazz and (index == 1 or (index == 2 and day % 2 == 0))
                plays.append(recurring_listening_fit.Play(captured['day'], at, at,
                    (day, hour), captured['contexts'], CUES['jazz' if jazz else 'electronic'], .5 if generated else 1.))
    now = FIRST_DAY + 17 * learning.DAY
    listening = recurring_listening_fit.fit(plays, now=now, half_life=30)
    assert (listening['direct'], listening['generated'], listening['days']) == (104, 24, 16)
    morning, afternoon = (listening['contexts'][f'hour={hour}'] for hour in (8, 16))
    assert 0 < afternoon['shares']['genre:jazz'] < morning['shares']['genre:jazz'] < .75
    assert morning['effects']['genre:jazz'] > 0 > afternoon['effects']['genre:jazz']
    assert morning['validation_days'] >= 2
    assert morning['direct_days'] >= morning['validation_days']
    all_direct = recurring_listening_fit.fit([replace(play, weight=1.) for play in plays], now=now, half_life=30)
    assert all_direct['contexts']['hour=8']['shares']['genre:jazz'] > morning['shares']['genre:jazz']
    all_generated = [replace(play, weight=.5) for play in plays]
    assert not recurring_listening_fit.fit(all_generated, now=now, half_life=30)['contexts']
    later_unavailable = [replace(play, available_at=now) for play in plays]
    assert not recurring_listening_fit.fit(later_unavailable, now=now, half_life=30)['contexts']

    captured = recurring_choices.context(now + 8 * 3600, 'UTC')
    chosen = learning.fit(list(comparisons()), now=now, half_life=30)
    sparse = {'choices': 0, 'days': 0, 'contexts': {}}
    from yt_playlist.core.recurring_choice_contract import CONTEXT_POLICY, SCHEMA, SURFACE
    from yt_playlist.rec import musical_character
    from yt_playlist.util import genre_catalog

    document = {'schema': SCHEMA, 'watermark': 'fixtures', 'generation': 'groups-1', 'timezone': 'UTC',
                'context_policy': CONTEXT_POLICY, 'at': now, 'expires_at': now + learning.DAY,
                'audio_version': musical_character.VERSION, 'taxonomy_version': genre_catalog.REVISION,
                'listening_inputs': [0, 0, 0, 0], 'listening': listening, 'mix_facets': {},
                'vibe_selections': {'choices': 0, 'days': 0, 'developing': []},
                'live_checks': {key: learning.live_check([]) for key in
                                ('mix_card', 'radio_seed', 'radio_switch', 'home_vibe')},
                'decisions': {'radio_seed': chosen, 'radio_switch': sparse, 'mix_card': sparse,
                              'home_vibe': sparse}}
    store.rec_proposals.put_proposals(SURFACE, document, now)
    at = now + 8 * 3600
    for decision in ('mix_card', 'radio_seed', 'radio_switch'):
        correction = recurring_choices.correction(store, at, decision, 'groups-1', captured)
        expected = chosen['contexts']['hour=8'] if decision == 'radio_seed' else morning
        assert correction.effects == expected['effects']
        assert correction.score(CUES['jazz']) > 0 > correction.score(CUES['electronic'])
        for guard in ({'steered': True}, {'live': True}):
            assert recurring_choices.correction(store, at, decision, 'groups-1', captured, **guard) is None
