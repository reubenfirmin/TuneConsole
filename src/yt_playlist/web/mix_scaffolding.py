"""Algorithmic concert/nightclub/disco color palettes for Home mix tape scaffolding."""
from __future__ import annotations

from dataclasses import dataclass
import random


HARMONIES = ('stage_arc', 'duo_gel', 'split_spot')

# Four distinct OKLCH tonal bands calibrated for TuneConsole's dark studio ground:
# deep velvet stage shadows beside rich gels and glowing spotlight highlights.
_TONAL_ROLES = (
    (0.18, 0.25, 0.06, 0.11),  # deep stage shadow
    (0.31, 0.40, 0.11, 0.16),  # moody mid-wash
    (0.46, 0.56, 0.14, 0.19),  # saturated concert gel
    (0.62, 0.72, 0.12, 0.17),  # luminous stage spotlight
)


@dataclass(frozen=True)
class ScaffoldSwatch:
    l: float
    c: float
    h: float
    hi_l: float
    hi_c: float
    hi_h: float
    delay: float


@dataclass(frozen=True)
class ScaffoldPalette:
    harmony: str
    anchor_hue: float
    cards: tuple[tuple[ScaffoldSwatch, ...], ...]

    @property
    def swatches(self) -> tuple[ScaffoldSwatch, ...]:
        return tuple(swatch for card in self.cards for swatch in card)


def _range_hues(rng: random.Random, anchor: float, harmony: str, direction: int) -> list[list[float]]:
    """Allocate 16 hues across 4 cards from one cohesive stage-lighting range."""
    if harmony == 'stage_arc':
        # Continuous 80-105 deg sweep across the 4 cards plus 2 opposing spotlights.
        arc = rng.uniform(80.0, 105.0) * direction
        accent = (anchor + rng.uniform(150.0, 200.0) * direction) % 360.0
        cards = []
        for card_index in range(4):
            center = (anchor + arc * (card_index / 3.0)) % 360.0
            hues = [
                (center + rng.uniform(-14.0, 14.0)) % 360.0,
                (center + direction * rng.uniform(8.0, 24.0)) % 360.0,
                (center - direction * rng.uniform(8.0, 24.0)) % 360.0,
                (center + rng.uniform(-20.0, 20.0)) % 360.0,
            ]
            cards.append(hues)
        for spot_card in rng.sample(range(4), 2):
            cards[spot_card][rng.randrange(4)] = (accent + rng.uniform(-12.0, 12.0)) % 360.0
        return cards

    if harmony == 'duo_gel':
        # Classic two-gel concert lighting (e.g. cobalt/amber, crimson/teal):
        # dominant main gel with a bold complementary counter-gel.
        counter = (anchor + rng.uniform(145.0, 195.0) * direction) % 360.0
        counts = [1, 1, 2, 2]
        rng.shuffle(counts)
        cards = []
        for counter_count in counts:
            hues = [(anchor + rng.uniform(-26.0, 26.0)) % 360.0 for _ in range(4 - counter_count)]
            hues.extend((counter + rng.uniform(-22.0, 22.0)) % 360.0 for _ in range(counter_count))
            rng.shuffle(hues)
            cards.append(hues)
        return cards

    # split_spot: tight analogous wash anchored by two split-complement rim lights.
    rim_a = (anchor + rng.uniform(135.0, 160.0) * direction) % 360.0
    rim_b = (anchor + rng.uniform(200.0, 225.0) * direction) % 360.0
    rims = [rim_a, rim_b, rim_a, rim_b]
    rng.shuffle(rims)
    cards = []
    for card_index in range(4):
        drift = direction * (card_index - 1.5) * rng.uniform(8.0, 14.0)
        base = (anchor + drift) % 360.0
        hues = [
            (base + rng.uniform(-12.0, 12.0)) % 360.0,
            (base + direction * rng.uniform(10.0, 26.0)) % 360.0,
            (base - direction * rng.uniform(10.0, 26.0)) % 360.0,
            (rims[card_index] + rng.uniform(-10.0, 10.0)) % 360.0,
        ]
        rng.shuffle(hues)
        cards.append(hues)
    return cards


def mix_scaffold_swatches(rng: random.Random | None = None) -> ScaffoldPalette:
    """Pick a fresh high-contrast concert/club color range and 16 compatible tiles."""
    source = rng if rng is not None else random.SystemRandom()
    anchor = source.uniform(0.0, 360.0)
    harmony = source.choice(HARMONIES)
    direction = source.choice((-1, 1))
    card_hues = _range_hues(source, anchor, harmony, direction)

    cards = []
    for card_index, hues in enumerate(card_hues):
        roles = list(_TONAL_ROLES)
        source.shuffle(roles)
        tiles = []
        for tile_index, ((l_lo, l_hi, c_lo, c_hi), hue) in enumerate(zip(roles, hues, strict=True)):
            l_val = round(source.uniform(l_lo, l_hi), 3)
            c_val = round(source.uniform(c_lo, c_hi), 3)
            h_val = round(hue, 1) % 360.0
            hi_l = round(min(0.82, l_val + source.uniform(0.07, 0.11)), 3)
            hi_c = round(min(0.22, c_val + source.uniform(0.01, 0.035)), 3)
            hi_h = round((h_val + direction * source.uniform(14.0, 26.0)) % 360.0, 1) % 360.0
            slot = card_index * 4 + tile_index
            delay = round(-0.15 * slot, 2)
            tiles.append(ScaffoldSwatch(l=l_val, c=c_val, h=h_val,
                                        hi_l=hi_l, hi_c=hi_c, hi_h=hi_h, delay=delay))
        cards.append(tuple(tiles))

    return ScaffoldPalette(harmony=harmony, anchor_hue=round(anchor, 1) % 360.0, cards=tuple(cards))
