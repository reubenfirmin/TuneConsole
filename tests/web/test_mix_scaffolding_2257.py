"""Mix tape scaffolding picks fresh high-contrast concert/club palettes (#2257)."""
import random
import re

from fastapi.testclient import TestClient

from tests.home_fixture_support import returning_listener
from tests.onboarding_support import publish_live_mix_inputs
from tests.template_support import web_templates
from yt_playlist.web.app import create_app
from yt_playlist.web.mix_scaffolding import HARMONIES, mix_scaffold_swatches


def _hue_distance(a: float, b: float) -> float:
    diff = abs(a - b) % 360.0
    return min(diff, 360.0 - diff)


def test_scaffold_palette_has_16_squares_and_strong_per_card_and_hue_contrast():
    for seed in range(50):
        palette = mix_scaffold_swatches(random.Random(seed))
        assert palette.harmony in HARMONIES
        assert len(palette.cards) == 4
        assert len(palette.swatches) == 16
        for card in palette.cards:
            assert len(card) == 4
            lightnesses = [swatch.l for swatch in card]
            assert max(lightnesses) - min(lightnesses) >= 0.35, 'Every card needs real tonal contrast'
            for swatch in card:
                assert 0.16 <= swatch.l <= 0.76
                assert 0.05 <= swatch.c <= 0.22
                assert 0.0 <= swatch.h < 360.0
                assert swatch.hi_l > swatch.l
                assert 0.0 <= swatch.hi_h < 360.0
        # Hue span across the 16 squares must include genuine chromatic contrast.
        hues = [swatch.h for swatch in palette.swatches]
        max_hue_gap = max(_hue_distance(a, b) for a in hues for b in hues)
        assert max_hue_gap >= 90.0


def test_scaffold_palette_varies_across_renders_and_covers_the_full_hue_wheel():
    quadrants = set()
    harmonies = set()
    signatures = set()
    for seed in range(200):
        palette = mix_scaffold_swatches(random.Random(seed))
        quadrants.add(int(palette.anchor_hue // 90.0))
        harmonies.add(palette.harmony)
        signatures.add(tuple((s.l, s.c, s.h) for s in palette.swatches))
    assert quadrants == {0, 1, 2, 3}
    assert harmonies == set(HARMONIES)
    assert len(signatures) == 200

    # Unseeded fresh calls vary from render to render.
    first = mix_scaffold_swatches()
    second = mix_scaffold_swatches()
    assert first.swatches != second.swatches


def test_home_skeleton_template_paints_16_varying_squares():
    env = web_templates().env
    template = env.get_template('_partials/home_skeleton.html')
    first = template.render(area='directions')
    second = template.render(area='directions')
    pattern = re.compile(
        r'home-skeleton-swatch"\s+style="--scaffold-l:\s*([0-9.]+);\s*--scaffold-c:\s*([0-9.]+);\s*--scaffold-h:\s*([0-9.]+)deg;')
    first_tiles = pattern.findall(first)
    second_tiles = pattern.findall(second)
    assert len(first_tiles) == 16
    assert len(second_tiles) == 16
    assert first_tiles != second_tiles
    assert len(set(first_tiles)) == 16


def test_fresh_home_renders_deliver_distinct_16_square_mix_scaffolding(store):
    publish_live_mix_inputs(store, now=1)
    returning_listener(store, 'mixes', now=1)
    store.settings.set_setting('home_format', 'mixes')
    app = create_app(store, lambda: None, now_fn=lambda: 1.0, background_work=False)
    pattern = re.compile(r'--scaffold-h:\s*([0-9.]+)deg;')
    with TestClient(app) as client:
        first = client.get('/')
        second = client.get('/')
    assert first.status_code == 200 and second.status_code == 200
    assert 'data-home-skeleton' in first.text
    first_hues = pattern.findall(first.text)
    second_hues = pattern.findall(second.text)
    assert len(first_hues) == 16 and len(second_hues) == 16
    assert first_hues != second_hues
