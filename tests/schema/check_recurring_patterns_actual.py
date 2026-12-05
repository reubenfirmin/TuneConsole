"""Inspect the current library's developing patterns on a private test snapshot."""

from contextlib import closing
from datetime import datetime, timedelta
import json
import socket
from time import time
from zoneinfo import ZoneInfo

import pytest
import uvicorn
from fastapi.testclient import TestClient
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store
from yt_playlist.rec import rec_params
from yt_playlist.library import recurring_choice_composition
from yt_playlist.library.listening_window import choice_timezone
from yt_playlist.rec import choice_attribution, recurring_choice_display, recurring_choice_fit, recurring_choices
from yt_playlist.rec import recurring_vibe_selections
from yt_playlist.web.app import create_app


@pytest.mark.browser
def test_actual_library_vibe_choices_develop_only_after_separate_mornings(monkeypatch, page):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        monkeypatch.setattr(recurring_vibe_selections, 'active_session', lambda *_: None)
        # Keep the real catalog and listening context, but isolate this two-day
        # choice sequence from any Home Vibe choices already in the snapshot.
        with store.conn.atomic(join=True):
            store.conn.execute(
                "DELETE FROM player_events WHERE kind='taste_steering' "
                "AND json_extract(payload, '$.kind')='home_vibe_selection'")
        now = time()
        local_now = datetime.fromtimestamp(now, ZoneInfo(choice_timezone(store)))
        second_morning = local_now.replace(hour=7, minute=59, second=0, microsecond=0)
        night = second_morning.replace(hour=23, minute=59)
        if night.timestamp() + 120 >= now:
            second_morning -= timedelta(days=1)
            night -= timedelta(days=1)
        first_morning = second_morning - timedelta(days=1)
        first_at, second_at = first_morning.timestamp(), second_morning.timestamp()
        since = first_at - 1

        recurring_vibe_selections.record(store, 'relax', None, first_at)
        recurring_choice_composition.prepare(store, now)
        assert 'Home Vibe choices' not in {
            source['title'] for source in recurring_choice_display.view(store, now)['sources']}
        monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.0.0.dev0')
        app = create_app(store, lambda: {}, now_fn=lambda: now,
                         background_work=False)
        assert 'Home Vibe choices' not in TestClient(app).get('/taste/panels/patterns').text
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 900})
                page.goto(f'http://127.0.0.1:{port}/taste#patterns')
                patterns = page.get_by_role('region', name='Listening patterns', exact=True)
                expect(patterns.get_by_role('region', name='Home Vibe choices patterns')).to_have_count(0)
                patterns.screenshot(path=report_file('vibe-one-choice-hidden.png'))

        recurring_vibe_selections.record(store, 'relax', 'relax', second_at)
        rows = recurring_vibe_selections.observations(store, since, now)
        assert recurring_vibe_selections.developing(rows) == [
            {'preset': 'relax', 'situation': 'hour_wide=6', 'choices': 2, 'days': 2}]

        # The clear crosses 8 AM's context boundary without a playback session.
        recurring_vibe_selections.record(store, '', 'relax', second_at + 120)
        rows = recurring_vibe_selections.observations(store, since, now)
        assert len(rows) == 1 and rows[0].at == first_at
        assert not recurring_vibe_selections.developing(rows)

        recurring_vibe_selections.record(store, 'relax', None, second_at + 180)
        # A separate late-night choice must also disappear when explicitly
        # cleared just after midnight, preserving both uncleared mornings.
        recurring_vibe_selections.record(store, 'energize', None, night.timestamp())
        recurring_vibe_selections.record(store, '', 'energize', night.timestamp() + 120)
        rows = recurring_vibe_selections.observations(store, since, now)
        assert [row.at for row in rows] == [first_at, second_at + 180]
        recurring_choice_composition.prepare(store, now)
        view = recurring_choice_display.view(store, now)
        vibe = next(source for source in view['sources'] if source['title'] == 'Home Vibe choices')
        assert len(vibe['candidates']) == 1
        assert vibe['candidates'][0]['lead'] == 'Relax selected here on separate days'
        assert vibe['candidates'][0]['status'] == 'Developing'
        assert vibe['candidates'][0]['support_days'] == 2
        assert not vibe['patterns']

        html = TestClient(app).get('/taste/panels/patterns').text
        assert '2 separate days' in html
        assert 'Home Vibe choices' in html
        assert 'Later Vibe choices' not in html
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 900})
                page.goto(f'http://127.0.0.1:{port}/taste#patterns')
                patterns = page.get_by_role('region', name='Listening patterns', exact=True)
                expect(patterns).to_contain_text('Relax')
                vibe_box = patterns.get_by_role('region', name='Home Vibe choices patterns', exact=True)
                expect(vibe_box).to_contain_text('2 selections')
                expect(vibe_box).to_contain_text('2 separate days')
                expect(vibe_box).not_to_contain_text('Still needed')
                expect(vibe_box.locator('.listening-pattern-meter')).to_have_count(0)
                expect(vibe_box.locator('.listening-pattern-vibe-row')).to_have_count(1)
                patterns.screenshot(path=report_file('vibe-choices-two-mornings.png'))


def test_current_library_shows_developing_patterns_separately_from_serving_patterns(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        now = time()
        before = recurring_choices.publication(store)
        ledger = store.rec_ledger.evidence()
        opportunities = ledger.records('opportunity')
        responses = ledger.records('response')
        half_life = rec_params.get_param(store, 'choice_halflife_d')
        since = now - 4 * half_life * 86400
        recent_offers = [row for row in opportunities if row.get('recurring') and since <= row['at'] <= now]
        recent_choice_ids = {row['opportunity_id'] for row in responses
                             if row['kind'] == 'choice' and since <= row['at'] <= now}
        observed = choice_attribution.observed_responses(responses, now)
        matched = [row for row in recent_offers if row['id'] in recent_choice_ids]
        grouped = choice_attribution.by_offer(observed)
        traced = [decision for offer in matched
                  for decision in choice_attribution.trace(offer, grouped.get(offer['id'], ()),
                      rec_params.get_param(store, 'choice_attribution_h') * 3600)[2]]
        fitted = recurring_choice_fit.observations(recent_offers, responses, now,
            attribution=rec_params.get_param(store, 'choice_attribution_h') * 3600,
            since=since)
        selected_offers = [ledger.get('opportunity', identity) for identity in recent_choice_ids]
        selected_offers = [row for row in selected_offers if row is not None]
        selected_fitted = recurring_choice_fit.observations(selected_offers, responses, now,
            attribution=rec_params.get_param(store, 'choice_attribution_h') * 3600,
            since=since)
        vibe_rows = recurring_vibe_selections.observations(store, since, now)
        report['choice_ledger'] = {
            'now': now, 'half_life_days': half_life, 'current_timezone': choice_timezone(store),
            'calendars': store.history.listening_calendars(),
            'opportunities': len(opportunities), 'responses': len(responses),
            'recurring_opportunities': sum(bool(row.get('recurring')) for row in opportunities),
            'recent_recurring_opportunities': len(recent_offers),
            'recent_recurring_timezones': sorted({row['recurring']['timezone'] for row in recent_offers}),
            'recent_choices': sum(row['kind'] == 'choice' and since <= row['at'] <= now for row in responses),
            'recent_choice_offers': len(recent_choice_ids),
            'recent_choice_offers_found': sum(ledger.get('opportunity', identity) is not None
                                             for identity in recent_choice_ids),
            'recent_recurring_choice_offers': len(matched),
            'observed_choices': sum(row['kind'] == 'choice' for row in observed),
            'recent_visible_responses': sum(row['kind'] == 'visible' and row['opportunity_id'] in
                                             {offer['id'] for offer in matched} for row in observed),
            'traced_decisions': len(traced),
            'traced_shown': sum(row['shown'] for row in traced),
            'fitted_choices': {key: len(value) for key, value in fitted.items()},
            'selected_fitted_choices': {key: len(value) for key, value in selected_fitted.items()},
            'selected_recurring_offers': sum(bool(row.get('recurring')) for row in selected_offers),
            'choice_responses': sum(row['kind'] == 'choice' for row in responses),
            'previous_at': before['document']['at'] if before else None,
            'previous_timezone': before['document']['timezone'] if before else None,
            'previous_report': ({key: {'choices': value['choices'], 'days': value['days']}
                                 for key, value in before['document']['decisions'].items()}
                                if before else None),
        }
        recurring_choice_composition.prepare(store, now)
        publication = recurring_choices.publication(store)
        assert publication is not None
        report['choice_ledger']['new_report'] = {
            key: {'choices': value['choices'], 'days': value['days']}
            for key, value in publication['document']['decisions'].items()}
        expected_choices = {key: len(value) for key, value in selected_fitted.items()}
        expected_choices['home_vibe'] = len(vibe_rows)
        assert {key: value['choices'] for key, value in publication['document']['decisions'].items()} == expected_choices
        panel = recurring_choice_display.view(store, now)
        reports = [publication['document']['listening'], *(value for key, value in
                   publication['document']['decisions'].items() if key != 'home_vibe')]
        candidate_count = sum(len(source.get('candidates', {})) for source in reports)
        candidate_count += sum(item['situation'] not in
                               publication['document']['decisions']['home_vibe']['contexts']
                               for item in publication['document']['vibe_selections']['developing'])
        established_count = sum(len(source['contexts']) for source in reports)
        established_count += len(publication['document']['decisions']['home_vibe']['contexts'])
        # Candidates are descriptive findings. They must never enter the serving
        # contexts merely because the page displays them.
        assert sum(len(source['candidates']) for source in panel['sources']) == candidate_count
        assert sum(len(source['patterns']) for source in panel['sources']) == established_count
        # The managed library container imports the checkout without installed
        # package metadata; the package version has no bearing on this panel.
        monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.0.0.dev0')
        app = create_app(store, lambda: {}, now_fn=lambda: now,
                         updater=object(), background_work=False)
        html = TestClient(app).get('/taste/panels/patterns').text
        assert 'Listening patterns' in html
        assert ('Explore all' in html) == bool(candidate_count or established_count)
        assert html.count('listening-pattern-row--preview') <= 3 * sum(
            bool(source['patterns'] or source['candidates']) for source in panel['sources'])
        report.update({
            'state': panel['state'],
            'candidate_count': candidate_count,
            'established_count': established_count,
            'sources': [{'title': source['title'], 'evidence': source['evidence'],
                         'candidates': [{'situation': candidate['situation'],
                         'evidence': candidate['evidence'],
                         'more': candidate['more'], 'less': candidate['less']}
                                        for candidate in source['candidates']]}
                        for source in panel['sources']],
        })
        report_file('recurring-patterns.json').write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps({key: value for key, value in report.items() if key != 'sources'}, indent=2))


@pytest.mark.browser
def test_current_library_patterns_render_with_actual_candidate_count(page, monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        now = time()
        recurring_choice_composition.prepare(store, now)
        monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.0.0.dev0')
        app = create_app(store, lambda: {}, now_fn=lambda: now,
                         background_work=False)
        panel = recurring_choice_display.view(store, now)
        count = sum(len(source['candidates']) for source in panel['sources'])
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 900})
                page.goto(f'http://127.0.0.1:{port}/taste#patterns')
                patterns = page.get_by_role('region', name='Listening patterns', exact=True)
                expect(patterns).to_be_visible()
                expect(patterns.locator('.listening-pattern-group-items .listening-pattern-row')).to_have_count(count)
                expect(patterns.locator('.listening-pattern-row--preview')).to_have_count(
                    sum(len(source['preview']) for source in panel['sources']))
                patterns.screenshot(path=report_file('listening-patterns-actual.png'))
                page.screenshot(path=report_file('taste-page-actual.png'), full_page=True)
                if panel['sources'][0]['groups']:
                    played = patterns.get_by_role('region', name='Songs played patterns')
                    played.get_by_text(f"Explore all {len(panel['sources'][0]['patterns']) + len(panel['sources'][0]['candidates'])} situations").click()
                    group = panel['sources'][0]['groups'][0]
                    played.locator('.listening-pattern-group').first.locator('summary').click()
                    expect(played.locator('.listening-pattern-group').first.locator('.listening-pattern-row')).to_have_count(
                        len(group['items']))
                    patterns.screenshot(path=report_file('listening-patterns-explored.png'))
