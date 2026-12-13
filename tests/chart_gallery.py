"""Render the development gallery locally with uv run python -m tests.chart_gallery."""

from base64 import b64encode
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from yt_playlist.rec.chart_series import comparison_paths, frequency_polygon
from yt_playlist.rec.eclecticism import AXES
from yt_playlist.rec.rose import preference_geometry
from yt_playlist.rec.ticker import candle_geometry
from yt_playlist.web.enrichment_chart import history_chart


ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "src/yt_playlist/web"


def fingerprint_layer(recordings, values):
    axes = [dict(key=key, label=label, value=value, known=recordings if value is not None else 0)
            for (key, label, _), value in zip(AXES, values, strict=True)]
    return dict(axes=axes, recordings=recordings)


def listening_sample():
    series = [
        dict(day=f'2026-10-{i:02}', plays=n, sightings=n, rated=n, liked=n // 2,
             hearts=songs, skulls=artists, clears=0, artist_plays=n, new_tracks=songs, new_artists=artists)
        for i, (n, songs, artists) in enumerate([
            (8, 3, 1), (5, 0, 0), (0, 0, 0), (9, 4, 2), (0, 0, 0), (7, 1, 1), (4, 2, 0)
        ], 1)
    ]
    total = {key: sum(row[key] for row in series) for key in series[0] if key != 'day'}
    return dict(
        series=series, total=total, historyMetric='plays', measure='counts', period='day',
        modules=dict(discovery=True), discovery=dict(series=series, total=total, period='day'),
        overlays=[dict(id=name, name=name, count=sum(values), values=values) for name, values in [
            ('Jazz', [6, 1, 0, 4, 0, 5, 1]), ('House', [2, 4, 0, 5, 0, 2, 3])]],
        cohorts=dict(introduced=10,
                     columns=[dict(start=i, end=i, observed=n) for i, n in enumerate([10, 8, 7, 6])],
                     rows=[dict(start=0, end=0, cells=[9, 5, 3, 2]),
                           dict(start=1, end=1, cells=[1, 3, 3, 2]),
                           dict(start=2, end=None, cells=[0, 0, 1, 2])]),
    )


def story_samples():
    days = [f'2026-10-{i:02}' for i in range(1, 8)]
    songs = [dict(name=name, artist='The Arches', video_id=key, thumbnail=f'/static/vibes/{key}.webp',
                  counts={day: n for day, n in zip(days, counts, strict=True) if n})
             for name, key, counts in [
                 ('Tide Pool', 'cruise', [2, 3, 0, 1, 6, 2, 0]),
                 ('After Rain', 'natural', [0, 1, 2, 1, 0, 4, 3]),
                 ('High Pass', 'uplift', [3, 1, 2, 0, 0, 0, 3])]]

    def story(visual, title, **data):
        return dict(visual=visual, title=title, since=days[0], until='2026-10-08', **data)

    minutes = [(5, 20, 8), (12, 9, 2), (17, 5, 9), (6, 2, 8), (8, 14, 13), (12, 20, 9), (6, 5, 6)]
    days_by_format = [dict(day=day, album=a * 60, mix=m * 60, radio=r * 60)
                      for day, (a, m, r) in zip(days, minutes, strict=True)]
    # The first four also form the mixed edition exercised on Charts Home.
    return [
        story('formats', 'Listening time by format',
              bands=[dict(key=key, name=name, seconds=sum(row[key] for row in days_by_format))
                     for key, name in [('album', 'Albums'), ('mix', 'Mix Tapes'), ('radio', 'On Air')]],
              band_days=days_by_format),
        story('returns', 'Returning songs', timeline=songs),
        story('decisions', 'Plays before a heart', timeline=songs[:1], decision='heart', decision_day=days[5]),
        story('score', 'Song timelines', timeline=songs),
        story('returns', 'Returning artist', timeline=[dict(name='The Arches', counts=songs[0]['counts'],
              songs={day: songs[i % len(songs)] for i, day in enumerate(days)})]),
        story('decisions', 'Plays before a skull', timeline=songs[1:2], decision='skull'),
        story('discovery', 'First listens', discovery_days=[
            dict(day=day, plays=12, artist_plays=10, new_tracks=n, new_artists=n // 2)
            for day, n in zip(days, [4, 8, 1, 0, 2, 3, 7], strict=True)]),
        story('rating_actions', 'Ratings and skips', rating_counts=dict(hearts=9, skulls=3, clears=1, skips=7),
              rating_days=[dict(day=days[0], hearts=3, skulls=0, clears=1, skips=2),
                           dict(day=days[3], hearts=4, skulls=2, clears=0, skips=1),
                           dict(day=days[5], hearts=2, skulls=1, clears=0, skips=4)]),
        story('rating_genres', 'Retained ratings', rating_counts=dict(hearts=34, skulls=17),
              rating_genres=[dict(name='Jazz', hearts=22, skulls=4), dict(name='House', hearts=10, skulls=5),
                             dict(name='Soul', hearts=2, skulls=8)]),
        story('rating_share', 'Ratings at the start of playback', stat=75,
              rating_counts=dict(liked=30, not_liked=10, unknown=12)),
    ]


def render_gallery(output: Path) -> None:
    env = Environment(
        loader=FileSystemLoader([WEB / "templates", ROOT / "tests"]),
        autoescape=True,
        undefined=StrictUndefined,
    )
    static = WEB / "static"
    css = (static / "app-styles.css").read_text()
    # A file:// preview has no /static mount. Embed the same fonts for layout fidelity.
    for font in (static / "vendor/fonts").glob("*"):
        if font.suffix in {".woff2", ".ttf"}:
            data = b64encode(font.read_bytes()).decode()
            css = css.replace(f"/static/vendor/fonts/{font.name}", f"data:font/{font.suffix[1:]};base64,{data}")
    ticker = dict(cat="Jazz", open=.10, low=.05, high=.35, close=.25,
                  corpus_share=.20, ratio=1.25, trend="up")
    ticker["geo"] = candle_geometry(ticker, .40)
    preferences = [
        dict(name=name, share=share, permanent_weight=saved, standing_lean=1., lasting=saved,
             transient_mult=recent, transient_lean=recent - 1, effective=saved * recent,
             graduation=dict(score=0))
        for name, share, saved, recent in [
            ('House', .32, 1.18, 1.05), ('Jazz', .26, .90, 1.17), ('Soul', .21, 1.12, .82),
            ('Folk', .15, .84, .94), ('Techno', .06, 1.002, 1.08), ('Ambient', 0, 1., 1.)]
    ]
    start = 1790856000
    day = 86400
    runs = [dict(id=i, started_at=t, finished_at=t + 3600, count=n,
                 points=[dict(t=t, n=1), dict(t=t + 3600, n=n)])
            for i, t, n in [(1, start + day, 12), (2, start + 6 * day, 150)]]
    timeline = [dict(t=start + i * day, n=n) for i, n in enumerate([1, 50, 120, 390, 420, 920, 1100])]
    model = [dict(at=i, previous_score=a, score=b)
             for i, a, b in [(0, 0, .1), (1, .45, .4), (3, .3, .6), (6, .5, .75)]]
    page = env.get_template("chart_gallery.html").render(
        listening=listening_sample(),
        stories=story_samples(),
        covers={key: 'data:image/webp;base64,' + b64encode((static / f'vibes/{key}.webp').read_bytes()).decode()
                for key in ('cruise', 'natural', 'uplift')},
        track_times=[start + i * day + j * 3600 for i, n in [(0, 1), (2, 3), (3, 2), (9, 4)]
                     for j in range(n)],
        enrichment=history_chart(timeline, runs, 1100),
        comparison=dict(trials=80, updated_date='Oct 7', **comparison_paths(model, 0, 6)),
        polygon=dict(label='Measured from audio', style='sample',
                     **frequency_polygon([0, 0, 2, 5, 8, 3, 0, 1, 0, 0])),
        series_scripts=[(static / name).read_text() for name in
                        ('chart-series.js', 'listening-analytics.js', 'track-detail.js', 'enrichment-runs.js',
                         'chart-stories.js', 'listening-editorial.js')],
        petals=preference_geometry(preferences, petals=True),
        weights=preference_geometry(preferences, petals=False),
        fingerprint=dict(layers=dict(
            combined=fingerprint_layer(90, [78, 82, 61, 92, 49, 67]),
            likes=fingerprint_layer(30, [63, 90, None, 81, 34, 53]),
            listening=fingerprint_layer(60, [76, 62, 61, 88, 54, 75]))),
        taste=(static / "taste-page.js").read_text(),
        radar=(static / "taste-eclecticism.js").read_text(),
        css=css, ticker=ticker, tooltips=(static / "visualization-tooltips.js").read_text(),
        alpine=(static / "vendor/alpine.min.js").read_text(),
        baseline=output.with_name("index.html").exists(),
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(page)


if __name__ == "__main__":
    destination = ROOT / "build/chart-reference/live.html"
    render_gallery(destination)
    print(destination.as_uri())
