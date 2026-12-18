"""Architecture documentation is complete, connected and safe to serve read-only."""
import json
from graphlib import TopologicalSorter
from pathlib import Path

from fastapi.testclient import TestClient

from yt_playlist.controllers.model_admin import graph
from yt_playlist.composition import updatecheck
from yt_playlist.web.app import create_app


ROOT = Path(__file__).resolve().parents[1]


def test_inventory_has_definitions_sources_and_closed_connections():
    inventory = graph()
    nodes = {node['id']: node for node in inventory['nodes']}
    period_titles = {period['id']: period['title'] for period in inventory['periods']}
    periods = set(period_titles)
    assert set(inventory['feature_areas']) == {node['app_area'] for node in nodes.values() if node['area'] == 'feature'}
    assert len(nodes) == len(inventory['nodes'])
    assert period_titles == {'now': 'NOW', 'session': 'TODAY', 'recent': 'RECENT',
                             'durable': 'PERMANENT', 'structural': 'Not tied to listening time'}
    for node in nodes.values():
        assert node['summary'].strip(), node['id']
        if node['area'] == 'feature':
            assert node['ui_location'].strip(), node['id']
        else:
            for field in ('output', 'inputs', 'maintenance', 'temporal'):
                assert node[field].strip(), (node['id'], field)
        assert node['layers'] and set(node['layers']) <= periods
        assert node['sources'] and all((ROOT / path).is_file() for path in node['sources'])
        assert node['incoming'] or node['outgoing'], node['id']
    pairs = {(edge['source'], edge['target']) for edge in inventory['edges']}
    assert len(pairs) == len(inventory['edges'])
    for edge in inventory['edges']:
        assert edge['source'] in nodes and edge['target'] in nodes
        assert edge['detail']
        assert any(link['id'] == edge['source'] for link in nodes[edge['target']]['incoming'])
        assert any(link['id'] == edge['target'] for link in nodes[edge['source']]['outgoing'])


def test_serving_dependencies_are_acyclic_and_vibe_choices_feed_later_learning():
    inventory = graph()
    dependencies = {node['id']: set() for node in inventory['nodes']}
    edges = {(edge['source'], edge['target']): edge for edge in inventory['edges']}
    assert edges['mixtapes', 'recurring-now']['feedback']
    assert not edges['recurring-now', 'now']['feedback']
    for edge in inventory['edges']:
        if not edge['feedback']:
            dependencies[edge['target']].add(edge['source'])
    assert set(TopologicalSorter(dependencies).static_order()) == set(dependencies)


def test_taste_horizons_show_direct_evidence_and_consumers():
    inventory = graph()
    horizons = ('now', 'session', 'recent', 'durable')
    assert tuple(period['id'] for period in inventory['periods'][:4]) == horizons
    nodes = {node['id']: node for node in inventory['nodes']}
    for name in ('prepared-mix-listening', 'mix-tape-preparation', 'mixtapes'):
        assert nodes[name]['layers'] == ('now', 'session', 'recent')
    edges = {(edge['source'], edge['target']) for edge in inventory['edges']}
    assert {(a, b) for a, b in edges if a == "listening-evidence" and b in horizons} == {("listening-evidence", "now")}
    assert {("now", "session"), ("session", "recent"), ("recent", "durable")} <= edges
    assert {a for a, b in edges if b == 'listener-calibration'} == set(horizons)
    assert nodes['listener-confidence']['layers'] == horizons
    assert nodes['response-forecasts']['layers'] == horizons
    assert {a for a, b in edges if b == 'response-forecasts'} == {
        'listener-calibration', 'listener-affinity', 'listener-appetite', 'listener-fatigue',
        'listener-familiarity', 'listener-confidence'}
    assert {a for a, b in edges if b == 'listener-confidence'} == {*horizons, 'listener-calibration'}
    assert nodes['listener-familiarity']['layers'] == horizons
    assert {a for a, b in edges if b == 'listener-familiarity'} == {*horizons, 'choice-response', 'listener-confidence'}
    assert {a for a, b in edges if b == 'listener-affinity'} == {*horizons, 'listener-calibration', 'listener-confidence'}
    for model in ('listener-appetite', 'listener-fatigue'):
        assert nodes[model]['layers'] == horizons[:3]
        assert {a for a, b in edges if b == model} == {*horizons[:3], 'listener-calibration', 'listener-confidence'}
    assert {target for source, target in edges if source == 'choices'} == {
        "contexts", "now", "taste-page"}
    for layer in ('now', 'session'):
        assert ('content', layer) not in edges
        assert ('groups', layer) in edges
        assert ("track-svd", layer) not in edges
    assert ("track-svd", "recent") in edges
    assert ('listening-evidence', 'stories') in edges
    assert ('listening-evidence', 'mix-tape-preparation') in edges
    assert {target for source, target in edges if source == "session"} == {
        "recent", "group-choice", "prepared-mix-listening", "taste-page", "listener-calibration", "listener-affinity",
        "listener-appetite", "listener-fatigue", "listener-familiarity", "listener-confidence"}
    assert {target for source, target in edges if source == 'recent'} == {
        "group-choice", "personalized-track-scoring", 'durable', 'stories', 'prepared-artist-selections',
        'prepared-mix-listening', 'taste-page', 'listener-calibration', 'listener-affinity', 'listener-appetite',
        'listener-fatigue', 'listener-familiarity', 'listener-confidence'}
    assert {target for source, target in edges if source == 'durable'} == {
        "group-choice", 'contexts', 'taste-page', 'mix-tape-preparation', 'fresh-ranker', 'completion',
        'listener-calibration', 'listener-affinity', 'listener-familiarity', 'listener-confidence'}
    assert {'album-ranker', 'on-air-ranker', 'personalized-track-scoring',
            'prepared-artist-selections', 'taste-page',
            'group-choice'} <= {target for source, target in edges if source == 'now'}
    assert {target for source, target in edges if source == 'prepared-mix-listening'} == {
        'mix-tape-preparation'}


def test_inventory_covers_audio_external_and_non_recommendation_models(monkeypatch):
    from yt_playlist.model_catalog.audio import SPECIALISTS
    from yt_playlist.model_catalog.services import ACOUSTIC_HEADS
    from yt_playlist.rec.audio_vibe_specialists import SPECIALISTS as RUNTIME_SPECIALISTS

    nodes = {node['id']: node for node in graph()['nodes']}
    # Distinct artifacts and externally fitted heads must not disappear inside
    # a single vague "audio" node when the production inventory changes.
    assert {'shared-vibe', 'ytm-artist-catalog'}.isdisjoint(nodes)
    assert {'musicnn', 'vibe-intensity', 'joint-vibe', 'acousticbrainz-vibes', 'audio-descriptors',
            'deepseek', 'metadata', 'taxonomy', 'lastfm', 'provider-radio',
            'ytm-related-artists',
            'track-svd', 'video-motion'} <= nodes.keys()
    assert len(SPECIALISTS) == 6
    assert 'audio-research' not in nodes
    assert all(not key.startswith('mood-') for key in nodes)
    assert all('vibe-' + entry[0] in nodes for entry in SPECIALISTS)
    assert all('ab-' + key in nodes for key, _ in ACOUSTIC_HEADS)
    for name in ('mixtapes', 'on-air', 'tv', 'stories', 'album-notes', 'vibe-feedback',
                 'enrichment', 'analytics', 'model-maintenance'):
        assert nodes[name]['area'] == 'feature'
    assert {node['id'] for node in nodes.values() if node['feature_type'] == 'backend'} == {
        'model-maintenance', 'enrichment'}
    assert all(node['feature_type'] == 'interactive' for node in nodes.values()
               if node['area'] == 'feature' and node['id'] not in {'model-maintenance', 'enrichment'})
    assert nodes['deepseek']['layers'] == ('structural',)
    assert nodes['mixtapes']['app_area'] == nodes['on-air']['app_area'] == nodes['tv']['app_area'] == 'Home & listening'
    assert nodes['albums']['app_area'] == nodes['album-notes']['app_area'] == 'Albums'
    assert nodes['completion']['app_area'] == 'Playlists'
    assert nodes['playlist-sequencing']['area'] == 'model'
    assert nodes['model-maintenance']['app_area'] == nodes['enrichment']['app_area'] == 'Backend'
    assert 'heuristic' in nodes['choice-response']['maintenance']
    edges = {(edge['source'], edge['target']): edge for edge in graph()['edges']}
    assert {source for source, target in edges if target == 'choice-response'} == {
        'mixtapes', 'albums', 'on-air', 'listening-evidence'}
    assert {source for (source, target), edge in edges.items()
            if target == 'choice-response' and edge['feedback']} == {'mixtapes', 'albums', 'on-air'}
    assert ('choice-response', 'choices') in edges
    assert {'legacy-comparison', 'saved-trial-evaluation'}.isdisjoint(nodes)
    assert {'daily-selection', 'item2vec', 'track-cooccurrence'}.isdisjoint(nodes)
    assert {source for source, target in edges if target == 'vibe-feedback'} == {
        'musicnn', 'audio-descriptors', *('vibe-' + key for key, *_ in SPECIALISTS)}
    for key, _ in ACOUSTIC_HEADS:
        head = 'ab-' + key
        assert ('acousticbrainz-match', head) in edges
        assert (head, 'musical-profile') in edges
        assert (head, 'acousticbrainz-vibes') in edges
        assert (head, 'joint-vibe') not in edges
    assert ('acousticbrainz-vibes', 'musical-profile') in edges
    assert ('acousticbrainz-vibes', 'vibe-intensity') not in edges
    assert ('acousticbrainz-vibes', 'taste-page') in edges
    assert ('joint-vibe', 'taste-page') in edges
    assert all(('ab-' + key, 'metadata') not in edges for key, _ in ACOUSTIC_HEADS)
    for key in ('genre_dortmund', 'genre_rosamerica', 'genre_tzanetakis', 'genre_electronic'):
        assert ('acousticbrainz-match', 'ab-' + key) in edges
        assert ('ab-' + key, 'ab-genres') in edges
    assert ('ab-genres', 'metadata') in edges
    assert ('metadata', 'acousticbrainz-match') not in edges
    assert ('metadata', 'musical-profile') in edges
    for target in ('content', 'artist-content'):
        assert ('musical-profile', target) in edges
        assert ('joint-vibe', target) not in edges
    for key, *_ in SPECIALISTS:
        assert {source for source, target in edges if target == 'vibe-' + key} == {'musicnn'}
        assert 'Artifact provenance' in nodes['vibe-' + key]['maintenance']
        assert ('vibe-' + key, 'musical-profile') in edges
        assert ('vibe-' + key, 'recording-likeness') in edges
        assert ('vibe-' + key, 'sparse-neighbors') in edges
        assert 'Retrieve bounded nearby measured Vibe fit buckets' in edges[
            'vibe-' + key, 'sparse-neighbors']['detail']
        assert ('vibe-' + key, 'acousticbrainz-vibes') in edges
        assert 'higher scoring range' in edges['vibe-' + key, 'taste-page']['detail']
    for vibe, module in RUNTIME_SPECIALISTS:
        supported = []
        for mode in ('active', 'shadow', 'off'):
            monkeypatch.setenv(module.MODE_KEY, mode)
            if module.mode() == mode:
                supported.append(mode)
        key = 'focus' if vibe == 'concentrate' else vibe
        assert f"Supported modes are {'/'.join(supported)}." in nodes['vibe-' + key]['maintenance']
    assert nodes['related-artists']['area'] == 'model'
    assert {source for source, target in edges if target == 'related-artists'} == {
        'artist-svd', 'artist-content', 'lastfm', 'ytm-related-artists'}
    assert {target for source, target in edges if source == 'related-artists'} == {
        'artist-discovery-ranker', 'completion', 'road-trip-ranker', 'onboarding', 'cold-projection'}
    assert {source for source, target in edges if target == 'cold-projection'} == {
        'track-svd', 'metadata', 'taxonomy', 'musical-profile', 'related-artists'}
    assert {target for source, target in edges if source == 'ytm-related-artists'} == {'related-artists'}
    assert all('ytm-artist-catalog' not in edge for edge in edges)
    assert ('groups', 'ppr') in edges
    assert {'modes', 'mode-choice'}.isdisjoint(nodes)


def test_track_cooccurrence_serving_consumers_share_one_fit():
    edges = {(edge['source'], edge['target']): edge for edge in graph()['edges']}
    assert {target for source, target in edges if source == 'relationship-baskets'} == {
        'track-svd', 'artist-svd', 'ppr', 'model-maintenance'}
    assert {target for source, target in edges if source == 'track-svd'} == {
        'taste-page', 'model-maintenance', 'contexts', 'cold-projection', 'recent', 'track-neighbor-ranker',
        'cluster-expansion', 'cluster-connections', 'personalized-track-scoring', 'album-ranker',
        'artist-discovery-ranker', 'guest-taste-snapshot',
    }


def test_seeded_exploration_map_traces_ranks_before_their_consumers():
    inventory = graph()
    nodes = {node['id']: node for node in inventory['nodes']}
    edges = {(edge['source'], edge['target']): edge for edge in inventory['edges']}
    assert 'journeys' not in nodes
    assert {source for source, target in edges if target == 'similar-songs'} == {'track-neighbor-ranker'}
    assert {target for source, target in edges if source == 'track-neighbor-ranker'} == {'similar-songs'}
    assert {source for source, target in edges if target == 'clusters'} == {
        'cluster-expansion', 'cluster-connections', 'taxonomy', 'playlist-sequencing',
        'metadata', 'discovered-track-pool', 'version-groups'}
    for target in ('track-neighbor-ranker', 'cluster-expansion', 'cluster-connections'):
        assert ('track-svd', target) in edges
    assert ('metadata', 'track-neighbor-ranker') in edges
    assert ('content', 'track-neighbor-ranker') in edges
    assert ('content', 'cluster-expansion') in edges
    assert ('content', 'cluster-connections') not in edges
    assert {('playlist-sequencing', target) for target in
            ('mix-tape-preparation', 'road-trip-allocation', 'clusters')} <= edges.keys()
    assert ('playlist-sequencing', 'road-trip') not in edges
    assert edges['playlist-sequencing', 'clusters']['condition'] == 'When saving the mix'
    assert edges['playlist-sequencing', 'on-air-ranker']['condition'] == 'DJ style selected'
    assert {('road-trip-ranker', 'road-trip-allocation'), ('road-trip-allocation', 'road-trip')} <= edges.keys()
    assert ('road-trip-allocation', 'playlist-sequencing') not in edges
    assert {(source, 'road-trip-ranker') for source in
            ('related-artists', 'content', 'personalized-track-scoring')} <= edges.keys()
    assert ('now', 'road-trip-ranker') not in edges


def test_recommendation_consumers_trace_preparation_and_serving_boundaries():
    inventory = graph()
    nodes = {node['id']: node for node in inventory['nodes']}
    edges = {(edge['source'], edge['target']): edge for edge in inventory['edges']}
    for consumer, sources in {
        'mixtapes': {'mix-tape-preparation', 'starter-artists'},
        'tv': {'tv-queue-selection', 'video-motion'},
        'tv-queue-selection': {'published-video-pool', 'video-motion', 'metadata', 'tv', 'taxonomy'},
        'published-video-pool': {'tv-video-preparation'},
        'albums': {'prepared-album-candidates'},
        'artist-discovery': {'prepared-artist-selections', 'metadata'},
        'track-discovery': {'prepared-track-selections', 'taxonomy', 'now'},
        'revisit': {'revisit-preparation'},
        'on-air': {'on-air-ranker'},
    }.items():
        assert {source for source, target in edges if target == consumer} == sources

    assert not edges['mix-tape-preparation', 'mixtapes'].get('condition')
    assert {target for source, target in edges if source == 'version-groups'} == {
        'mix-tape-preparation', 'on-air-ranker', 'road-trip-ranker', 'road-trip-allocation', 'clusters', 'completion'}
    assert 'published-menus' not in nodes
    assert edges['provider-radio', 'discovery-intake']['condition'] == 'radio_discovery_enabled (default off)'
    for consumer in ('prepared-track-selections', 'tv-video-preparation'):
        assert edges['prepared-fresh-pool', consumer]['condition'] == 'No Home Vibe active'
        assert edges['prepared-vibe-fresh-pool', consumer]['condition'] == 'Home Vibe active'
    assert {source for source, target in edges if target == 'prepared-vibe-fresh-pool'} == {
        'fresh-ranker', 'musical-profile', 'ranked-library-pools', 'taxonomy'}
    assert {target for source, target in edges if source == 'prepared-vibe-fresh-pool'} == {
        'prepared-track-selections', 'tv-video-preparation', 'vibe-mixes', 'mix-tape-preparation'}
    assert {source for source, target in edges if target == 'vibe-mixes'} == {
        'mix-tape-preparation', 'prepared-vibe-fresh-pool'}
    for path in (
        ('groups', 'group-choice', 'mix-tape-preparation', 'mixtapes'),
        ('provider-radio', 'discovery-intake', 'discovered-track-pool', 'content',
         'personalized-track-scoring', 'fresh-ranker', 'prepared-fresh-pool',
         'mix-tape-preparation'),
        ('cold-projection', 'personalized-track-scoring', 'fresh-ranker', 'prepared-fresh-pool'),
        ('personalized-track-scoring', 'road-trip-ranker', 'road-trip-allocation', 'road-trip'),
        ('prepared-fresh-pool', 'prepared-track-selections', 'track-discovery'),
        ('fresh-ranker', 'prepared-vibe-fresh-pool', 'prepared-track-selections', 'track-discovery'),
        ('related-artists', 'artist-discovery-ranker', 'discovered-artists', 'prepared-artist-selections', 'artist-discovery'),
        ('contexts', 'album-ranker', 'prepared-album-candidates', 'albums'),
        ('listening-evidence', 'revisit-preparation', 'revisit'),
        ('listening-evidence', 'ranked-library-pools', 'prepared-radio-pools', 'on-air-ranker', 'on-air'),
        ('ppr', 'prepared-radio-pools', 'on-air-ranker', 'on-air'),
        ('prepared-fresh-pool', 'on-air-ranker', 'on-air'),
        ('listening-evidence', 'on-air-session-inputs', 'on-air-ranker', 'on-air'),
    ):
        assert set(zip(path, path[1:])) <= edges.keys()
    assert edges['on-air', 'on-air-session-inputs']['feedback']
    assert ('musical-profile', 'vibe-intensity') in edges
    assert ('vibe-intensity', 'musical-profile') not in edges
    intensity = edges['vibe-intensity', 'on-air-ranker']['detail']
    assert 'Balance Relax against Energize and Release for Chill' in intensity
    assert 'separate raw-intensity veto' in intensity
    assert 'initial choices, Apply, fill, continuation, exploration and fallbacks' in intensity
    assert 'search bands' in edges['vibe-intensity', 'prepared-radio-pools']['detail']
    assert {target for source, target in edges if source == 'personalized-track-scoring'} == {
        'fresh-ranker', 'road-trip-ranker'}
    assert ('listener-affinity', 'ranked-library-pools') in edges
    assert 'negative' not in nodes
    assert not {'ranked-library-pools', 'ppr'} & {
        source for source, target in edges if target == 'on-air-ranker'}
    assert {'mix-tape-preparation', 'prepared-radio-pools', 'tv-video-preparation'} <= {
        target for source, target in edges if source == 'prepared-fresh-pool'}
    assert 'comfort-pool' not in nodes
    assert {target for source, target in edges if source == 'ranked-library-pools'} == {
        'mix-tape-preparation', 'prepared-radio-pools', 'tv-video-preparation', 'prepared-vibe-fresh-pool',
        'library-taste-summary'}
    assert ('library-taste-summary', 'mix-tape-preparation') in edges
    assert ('prepared-fresh-pool', 'library-taste-summary') in edges
    assert {target for source, target in edges if source == 'video-motion'} == {
        'tv-video-preparation', 'tv-queue-selection', 'tv'}
    assert edges['tv', 'tv-queue-selection']['feedback']
    assert edges['discovered-artists', 'discovered-albums']['feedback']
    assert nodes['revisit']['title'] == 'Revisit'
    assert nodes['artist-discovery']['app_area'] == nodes['track-discovery']['app_area'] == 'Discovery & exploration'
    version_notes = nodes['version-groups']['technical_notes']
    assert 'non-HTTP server errors and gated access' in version_notes
    assert 'HTTP failures other than 404, provider unavailability and transport failures retain the pending provider lookup.' in version_notes
    assert 'Other server errors, gated access and transport failures retain the pending provider lookup.' not in version_notes


def test_resource_renders_inventory_and_navigation_without_preparation(store, monkeypatch):
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '1.0.0.dev1')
    # An empty catalog and no connected providers still give the full map.
    with TestClient(create_app(store, lambda: {}, background_work=False),
                    base_url='http://127.0.0.1') as client:
        response = client.get('/model-admin')
    assert response.status_code == 200
    assert 'href="/model-admin"' in response.text
    assert 'aria-label="Audit sections"' in response.text
    assert 'href="/schema-admin"' in response.text
    assert 'href="/network"' in response.text
    assert 'href="/actions"' in response.text
    assert 'model-admin.js' in response.text
    encoded = response.text.split('<script type="application/json" id="mm-data">', 1)[1].split('</script>', 1)[0]
    inventory = json.loads(encoded)
    assert len(inventory['nodes']) == len(graph()['nodes'])
    assert 'Maintenance & grooming' in response.text
    assert 'Time horizon' in response.text


def test_release_hides_model_map_and_omits_its_route(store, monkeypatch):
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '1.0.0')
    monkeypatch.setattr(updatecheck, '_is_editable_install', lambda: False)
    with TestClient(create_app(store, lambda: {}, background_work=False),
                    base_url='http://127.0.0.1') as client:
        home = client.get('/')
        assert home.status_code == 200
        assert 'href="/model-admin"' not in home.text
        assert 'href="/taste"' in home.text
        assert '>Audit</a>' in home.text
        network = client.get('/network').text
        tabs = network.split('aria-label="Audit sections"', 1)[1].split('</nav>', 1)[0]
        assert 'href="/model-admin"' not in tabs
        assert 'href="/schema-admin"' not in tabs
        assert 'href="/network"' in tabs
        assert 'href="/actions"' in tabs
        assert client.get('/model-admin').status_code == 404


def test_model_catalog_documentation_and_connections():
    inventory = graph()
    nodes = {node['id']: node for node in inventory['nodes']}
    by_title = {node['title']: node for node in inventory['nodes']}
    edges = {(edge['source'], edge['target']): edge for edge in inventory['edges']}

    def text_of(node):
        parts = [node.get('summary', ''), node.get('ui_location', ''), node.get('output', ''),
                 node.get('inputs', ''), node.get('maintenance', ''), node.get('temporal', ''),
                 node.get('caveat', ''), node.get('technical_notes', '')]
        for step in node.get('example', ()):
            if isinstance(step, tuple):
                parts.extend(str(item) for item in step)
            else:
                parts.append(str(step))
        for group in ('incoming', 'outgoing'):
            for link in node.get(group, ()):
                parts.append(link.get('detail', ''))
                parts.append(link.get('condition', '') or '')
        return '\n'.join(parts)

    expected_copy = {
        'Metadata reconciliation': (
            'Filename formats can capture {version} separately from {title}',
            "MusicBrainz's recording disambiguation can corroborate a version omitted from its title",
            'Catalog association compares complete provider-backed performer identities',
            'Work claims retain work scope',
            'Identified remixes, covers, live performances, medleys and partial performances are excluded using relationship attributes, title qualifiers and recording disambiguation',
            "MusicBrainz's retained work relationships, title, artist and disambiguation, including a completed absence",
            'Deferred priority songs yield to due ordinary work',
            'The worker also grooms every addressable open conflict',
        ),
        'Discovered-track pool': (
            'returning or reloading does not add another count',
            'without adding to the shown count',
            'CSS-hidden preparing sessions and unseen queues do not count',
        ),
        'Group placement proposals': (
            'Balance takes precedence over perfect coherence',
            'Every completed pass publishes its captured evidence',
            'Later listens, playlist edits and measurements feed subsequent scheduled passes',
            'Publication checks that recording IDs remain canonical and group writes remain valid',
            'Current membership and group sizes prioritize whole-group joins and large-group splits before individual fit improvements',
        ),
        'Likeness groups': (
            'Balancing is its dominant requirement',
            'Complete measurements and perfect coherence are not prerequisites',
            'Scheduled recommendation grooming admits bounded group work through the single WorkerCoordinator at startup and every 15 minutes',
            'Every completed pass publishes; later listens and metadata feed subsequent passes',
            'Canonical Library recordings, current sparse neighbor edges',
        ),
        'Confirmed song versions': (
            'Give related versions one place',
            'Explicit album segments such as Continuous DJ Mix by Anthony Pappa classify source mix context',
            'Listener classifications and contradictory-label handling retain precedence',
            'malformed video details, duration and credit sections',
            'Missing catalog access, non-outage per-recording provider failures',
            'an hourly retry while the forward sweep processes later independent recordings',
            'both survive restarts',
            'so a credits 404 can finish as a miss',
            'while temporary failures retain pending work and allow independent source and artist investigations',
            'The YouTube access object preserves explicit SDK HTTP statuses',
        ),
        'Taste dashboard & controls': (
            'A compact card pairs a canvas heatmap with readable names',
            'Orange heat marks dense neighborhoods of supported relationships',
            'isolated strong pairs stay gray',
            'order the matrix and related groups by supported resemblance',
            'stripes distinguish missing comparisons',
            'select Taste Model, then Vibes',
        ),
        'Mix Tape assembly': (
            'Home reads on its own query-only connection and treats expired temporary tuning as neutral',
            'Needs attention reads notices and reminder dates directly',
        ),
        'Vibe artist evidence rule': (
            'Completed scores publish while inputs continue changing',
            'later passes incorporate newer evidence',
            'Publication checks canonical recording owners, and vectors require their original encoder',
            'Changed direct audio scores refresh affected artists',
            'reuses a read-only evidence index',
            'compare its last two saved pre-audio predictions',
            'The content worker resumes interrupted passes and queues another pass at startup and every fifteen minutes',
            'Store their weighted mean without a catalog prior or confidence shrinkage',
        ),
        'On Air ranker': (
            'Automatic starter suggestions exclude recordings heard at least twice during the past seven days',
            'including generated playback and exact local or YouTube listens',
            'Recheck saved offers against current listening. An explicitly requested song remains playable',
            'Energy sets the share of Full On picks',
            'widens linearly from 0–35 at Chill to 0–100 at Both, then narrows to 65–100 at Full On',
            'allocate familiar, unplayed Library and unheard unowned opportunities before drawing an intensity band',
            'Choose a band with a smooth preference',
            'One rested alternative preserves its ordinary chance',
            'Compare bounded alternatives from nearby groups',
            "Having more songs does not increase a band's chance",
            'Keep the chosen song and its skipped-prefix exclusions through queue recovery',
        ),
        'On Air intensity': (
            'Energize and Release specialist measurements from captured audio',
            'Relax alone can supply positive evidence for Chill',
            'missing activation scores never count as measured zeroes',
            'Apply, background fill, automatic continuation, exploration and fallback selection',
            'average confidence*Relax with the weakest confidence*(1-score)',
            'without a confidence cutoff',
            'A strong Energize or Release score still rules out a song beyond the session range, even with high Relax',
        ),
        'Charts, listening insights & trends': (
            'when this installation first ran Discovery',
            'Completed runs in the worker execution ledger include passes that found no songs',
            'retained app-generated discoveries preserve earlier local activity when the ledger began later',
            'independently of imported listening history',
            'Songs remain in those charts after joining the Library',
        ),
        'Library enrichment & corrections': (
            'prefers the library input when both apply',
        ),
        'Listening patterns': (
            'More than one sound can fit the same situation',
            'Skip patterns that cannot change the odds',
            'visible positions and both ranks',
        ),
        'Listening evidence': (
            'check the displayed playlist occurrence when available',
            'verify playback progress and audio from the selected native media',
            'a new native start of the same video can earn credit after the same checks',
        ),
        'Co-membership evidence': (
            'the same account and local calendar day',
            'Group eligible exact plays and date-only observations by account and local calendar day.',
        ),
        'Track co-occurrence · SVD': (
            'listening-day baskets',
            'Shared listening',
        ),
        'Into recently & discovery stories': (
            'Home reads the prepared story groups.',
            'Confirmed views give other subjects a turn in the next edition.',
        ),
        'Visible story impressions': (
            'Fetching the Home fragment leaves the counts unchanged.',
            'Refreshes within the six-hour edition keep using the same impression snapshot.',
        ),
        'Wikipedia summaries': (
            "uses Wikipedia's article categories to resolve same-name artists",
            'It skips ambiguous matches.',
        ),
        'Revisit preparation': (
            'the coldest playlists qualify without a fixed rest cutoff',
            "the median of each distinct track's latest ordinary play. Unheard tracks count as cold",
            'Saved albums and familiar songs use dated listening',
            'including generated playback. Quiet playlists use ordinary listening.',
            'Use ordinary and generated plays for album and song rest.',
            "Rank playlists by their tracks' latest ordinary plays.",
        ),
    }
    for title, phrases in expected_copy.items():
        haystack = text_of(by_title[title])
        for phrase in phrases:
            assert phrase in haystack, (title, phrase)

    assert {'src/yt_playlist/controllers/playback_commands.py', 'extension/content.js'} <= set(
        nodes['listening-evidence']['sources'])
    assert 'Score only the bounded retrieved candidate pairs' in edges[
        'recording-likeness', 'sparse-neighbors']['detail']
    assert 'context and optional training weights, then scores later organic plays' in edges[
        'listening-evidence', 'model-maintenance']['detail']
    assert 'playlist and listening baskets reconstructed before each cutoff' in edges[
        'relationship-baskets', 'model-maintenance']['detail']
    for identity, required_inputs in (
        ('groups', ('listening-evidence', 'curated-collections')),
        ('enrichment', ('listening-evidence', 'curated-collections', 'discovered-track-pool')),
        ('taste-page', ('vibe-relax', 'vibe-focus', 'vibe-cruise', 'vibe-energize', 'vibe-uplift', 'vibe-release',
                        'joint-vibe', 'acousticbrainz-vibes', 'listening-evidence', 'curated-collections',
                        'discovered-track-pool', 'recurring-now')),
        ('recurring-now', ('choice-response', 'listening-evidence', 'metadata', 'taxonomy', 'musical-profile', 'groups')),
        ('stories', ('listening-evidence', 'recent', 'taxonomy', 'wikipedia-summaries', 'story-impressions')),
        ('wikipedia-summaries', ('metadata',)),
    ):
        actual_inputs = {link['id'] for link in nodes[identity]['incoming']}
        assert set(required_inputs) <= actual_inputs, (identity, required_inputs, actual_inputs)
    assert 'using the current queue' in edges['version-groups', 'on-air-ranker']['detail']
    assert nodes['on-air']['ui_location'] == 'Open Home and select On air.'
    assert 'artist-svd' not in {link['id'] for link in nodes['cold-projection']['incoming']}
