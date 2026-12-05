"""Inspect retained listening-choice counts without changing the installed library."""
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import json

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.library.listening_window import choice_timezone
from yt_playlist.rec import choice_attribution, choice_summary, rec_params
from yt_playlist.repos.listening_writes import machine_timezone


def test_inspect_listening_choices_actual_library(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        report['container_timezone'] = machine_timezone()
        # Match the owner's device calendar; the isolated runtime defaults to UTC.
        monkeypatch.setenv('TZ', 'America/Costa_Rica')
        saved = store.rec_proposals.get_proposals('listening_choices')
        assert saved and saved['formats']
        now = saved['at']
        ledger = store.rec_ledger.evidence()
        offers = {row['id']: row for row in ledger.records('opportunity')
                  if row['at'] <= now and row['observed_at'] <= now}
        raw = ledger.records('response')
        responses = choice_attribution.observed_responses(raw, now)
        counts = {kind: Counter() for kind in ('albums', 'mixes', 'radio')}
        seen, episodes = set(), {kind: set() for kind in counts}
        saved_events, explicit_returns = [], []
        for event in responses:
            offer = offers.get(event['opportunity_id'])
            if offer is None or event['at'] < offer['at']:
                continue
            kind, format = event['kind'], offer['format']
            unit = (offer['id'], kind, None if kind == 'visible' else event['option_id'])
            if kind == 'choice' or unit not in seen:
                counts[format][kind] += 1
            seen.add(unit)
            if kind == 'choice':
                episodes[format].add(offer['episode_id'])
            if kind in ('save', 'return'):
                option = next((value for value in offer['options']
                               if str(value['id']) == event['option_id']), {})
                entry = dict(event=event, format=format, episode=offer['episode_id'],
                             option={key: option[key] for key in
                                     ('id', 'title', 'name', 'label', 'intent', 'mode_id') if key in option})
                video = (event.get('details') or {}).get('video_id')
                if video:
                    metadata = store.tracks.metadata_for_video(video) or {}
                    entry['track'] = {key: metadata[key] for key in ('title', 'artist') if key in metadata}
                (saved_events if kind == 'save' else explicit_returns).append(entry)
        horizon = rec_params.get_param(store, 'choice_attribution_h') * 3600
        decisions = choice_attribution.actions(offers, responses, horizon)
        calendars = store.history.listening_calendars()
        zone = choice_timezone(store)
        days = {item['choice']['id']: choice_attribution.calendar_day(
            item['choice']['at'], choice_attribution.provenance(item), zone, calendars)
            for item in decisions}
        returns, first, visits = {}, {}, set()
        for decision in decisions:
            if not any(event['kind'] == 'start' for event in decision['outcomes']):
                continue
            offer, option, event = (decision[key] for key in ('offer', 'option', 'choice'))
            identity = (offer['format'], str(option['id']))
            visit = (*identity, offer['episode_id'])
            day = days[event['id']]
            entry = dict(format=identity[0], option={key: option[key] for key in
                         ('id', 'title', 'name', 'label', 'intent', 'mode_id') if key in option},
                         day=day, choice=event, episode=offer['episode_id'],
                         starts=[value for value in decision['outcomes'] if value['kind'] == 'start'])
            metadata = store.tracks.metadata_for_video(str(option['id'])) or {}
            entry['track'] = {key: metadata[key] for key in ('title', 'artist') if key in metadata}
            if visit not in visits and identity in first and first[identity]['day'] < day:
                returns[(*identity, day)] = dict(first=first[identity], later=entry)
            first.setdefault(identity, entry)
            visits.add(visit)
        outcomes = choice_summary.summarize(decisions, counts, days)
        fields = dict(visible='visible', opens='open', choices='choice', starts='start', saves='save')
        mismatches = []
        for format, values in saved['formats'].items():
            for field, kind in fields.items():
                if values[field] != counts[format][kind]:
                    mismatches.append([format, field, values[field], counts[format][kind]])
            actual_returns = counts[format]['return'] + sum(key[0] == format for key in returns)
            if values['returns'] != actual_returns:
                mismatches.append([format, 'returns', values['returns'], actual_returns])
            assert outcomes[format]['return_days'] == sum(key[0] == format for key in returns)
            if values['independent_episodes'] != len(episodes[format]):
                mismatches.append([format, 'sessions', values['independent_episodes'], len(episodes[format])])
        dates = [event['at'] for event in responses if event['opportunity_id'] in offers]
        report.update(prepared={key: saved[key] for key in ('at', 'formats', 'refresh') if key in saved},
                      mismatches=mismatches, raw_response_count=len(raw), retained_offers=len(offers),
                      listening_timezone=zone, account_calendars=calendars,
                      response_counts=counts, observed_formats=sorted({row['format'] for row in offers.values()}),
                      prepared_utc=datetime.fromtimestamp(now, timezone.utc).isoformat(),
                      earliest_response_utc=datetime.fromtimestamp(min(dates), timezone.utc).isoformat(),
                      latest_response_utc=datetime.fromtimestamp(max(dates), timezone.utc).isoformat(),
                      saved_events=saved_events, explicit_returns=explicit_returns,
                      derived_returns=list(returns.values()),
                      parameters={name: rec_params.get_param(store, name) for name in
                                  ('choice_retention_d', 'choice_attribution_h', 'choice_halflife_d')})
        report_file('listening-choices-inspection.json').write_text(json.dumps(report, indent=2) + '\n')
        assert not mismatches, mismatches


@pytest.mark.browser
def test_listening_intent_actual_library_page(page, monkeypatch):
    import hashlib
    from pathlib import Path
    import socket
    import uvicorn
    from playwright.sync_api import expect
    from tests.live_server import LiveServer
    from yt_playlist.core import updatecheck
    from yt_playlist.library.local_music import LocalMusic
    from yt_playlist.rec import choice_evidence
    from yt_playlist.web.app import create_app

    evidence = {}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setenv('TZ', 'America/Costa_Rica')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.0.0.dev0')
    monkeypatch.setattr(LocalMusic, 'schedule_identification', lambda self, **kwargs: None)
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        now = store.rec_proposals.get_proposals('listening_choices')['at']
        ledger = store.rec_ledger.evidence()
        offers = {event['id']: event for event in ledger.records('opportunity')}
        responses = choice_attribution.observed_responses(ledger.records('response'), now)
        hearts = {format: set() for format in ('albums', 'mixes', 'radio', 'search')}
        selections = Counter()
        for event in responses:
            offer = offers.get(event['opportunity_id'])
            if not offer or event['at'] < offer['at']:
                continue
            format = offer['format']
            selections[format] += event['kind'] == 'choice'
            if event['kind'] == 'save' and event['id'].startswith('rating:'):
                details = event['details']
                recording = details.get('recording_id') or store.tracks.recording_for_source(details.get('video_id'))
                assert recording is not None
                track = store.tracks.recording_detail(recording)
                assert track is not None
                hearts[format].add(track['recording_id'])
        report = choice_evidence.compile_report(store, now)
        assert store.rec_proposals.get_proposals('listening_choices')['intent'] == report['intent']
        for format, row in report['intent']['rows'].items():
            assert row['liked'] == len(hearts[format])
            assert row['chosen'] >= selections[format]
            assert row['played'] <= row['chosen']
        assert report['intent']['rows']['radio']['liked'] == 7
        assert report['intent']['rows']['search'] == dict(chosen=0, played=0, liked=0)
        evidence.update(intent=report['intent'], raw_choices=selections,
                        heart_recordings={format: sorted(values) for format, values in hearts.items()},
                        build=updatecheck._raw_version(), entry_point='Playlists > Tools > Taste model > Listening choices')
        app = create_app(store, dict, now_fn=lambda: now, background_work=False)
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.route('https://**', lambda route: route.abort())
        page.route('**/bridge/status', lambda route: route.fulfill(json={'connected': False}))
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 1000})
                page.goto(f'http://127.0.0.1:{port}/playlists')
                page.get_by_role('button', name='Tools', exact=True).click()
                expect(page.locator('.tools-pop')).to_have_css('opacity', '1')
                page.get_by_role('link', name='Taste model', exact=True).click()
                with page.expect_response('**/taste/panels/generated', timeout=90000) as loaded:
                    page.get_by_role('tab', name='Listening choices', exact=True).click()
                rendered = loaded.value
                report_file('listening-intent-generated.html').write_text(rendered.text())
                assert rendered.ok and 'listening-intent-table' in rendered.text()
                section = page.get_by_role('region', name='Recorded listening choices')
                table = section.get_by_role('table')
                expect(table.locator('thead th')).to_have_text(['Music', 'Play/save requests', 'Played', 'Songs liked'])
                expect(table.locator('tbody th')).to_have_text(['Albums', 'Mix tapes', 'On Air', 'Search'])
                expect(section.locator('.section-note')).to_have_text(report['intent']['dates'])
                expect(section.locator('details, a')).to_have_count(0)
                for row, values in zip(table.locator('tbody tr').all(), report['intent']['rows'].values()):
                    expect(row.locator('td')).to_have_text([str(values[key]) for key in ('chosen', 'played', 'liked')])
                for width, height in ((1440, 1000), (1024, 900), (1920, 1080)):
                    page.set_viewport_size({'width': width, 'height': height})
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    assert table.locator('th').first.evaluate('el => parseFloat(getComputedStyle(el).paddingLeft)') >= 16
                    page.screenshot(path=report_file(f'listening-intent-full-{width}.png'), full_page=True)
                    section.screenshot(path=report_file(f'listening-intent-{width}.png'))
                response = page.request.get(f'http://127.0.0.1:{port}/static/app-styles.css')
                digest = hashlib.sha256(response.body()).hexdigest()
                assert digest == hashlib.sha256(Path('src/yt_playlist/web/static/app-styles.css').read_bytes()).hexdigest()
                evidence['served_css_sha256'] = digest
                evidence['browser'] = page.context.browser.version
        assert not errors, errors
    report_file('listening-intent-actual.json').write_text(json.dumps(evidence, indent=2) + '\n')
