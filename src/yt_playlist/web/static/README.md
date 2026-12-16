# Asset ownership and cascade

`app-styles.css` is the single application CSS source and served stylesheet.
Every page, story reel and playlist launch window loads it directly. There is no
CSS build step, server concatenation, import or per-page stylesheet loader.
Navigation and Home tab changes reuse the loaded stylesheet.

Edit the named sections in that file. Preserve their cascade order: palette and
semantic tokens first, then the document frame and shared controls, followed by
their feature consumers. Keep feature selectors scoped to their component or page
and responsive rules beside the rules they modify. Shared artwork rules follow
the library sections. Use semantic tokens for colors and shared control sizes.
Template `page_assets` blocks load scripts only.

`base.html` selects scripts from the request path. `home.js` owns Home's arrival
and sync status; `home-board.js` owns board focus, regeneration and animation;
`home-tuning.js` owns temporary genre, vibe and fingerprint controls; and
`home-discovery.js` measures visible tiles and stories. Their corresponding sections
in the stylesheet own presentation. Board transitions dispatch `home:mix-settled`
so tuning can refresh displayed genres without calling another owner's implementation.

`visualization-tooltips.js` owns delegated pointer and keyboard readouts.
`album-listening.js` opens the persistent artwork view after the shared playback
snapshot confirms a deliberately started album. That view and the player dock use
`_partials/playback_controls.html` in the same `playerStatus` scope; presentation
adds no playback commands or polling. Road Trip and Setup own their script files.
Radio's session controls live in `radio.js`; `radio-artwork.js` owns contour and junction
geometry, history/queue measurements, motion listeners and saved drawings. The session
adapter supplies the documented `RadioArtworkView` (drawing identity, visibility, motion,
preview slot and direction count). Artwork does not read session payloads or issue requests.
The adapter composes artwork property descriptors to preserve reactive geometry getters.
Song selection immediately animates the requested cover and names it in the stream
header, with preceding songs grayed out as a skip preview. This feedback follows the
latest click until matching unpaused playback, failure or a session change; accepting
the selection request alone does not establish playback.
The preview retains removed rows while playback is pending. A stale selection is
refreshed and retried only while the same song remains in that stream and session;
uncertain deliveries are never retried. Genuine failures appear inside the stream.
Clusters loads `cluster-state.js`, `cluster-storage.js` and `cluster-renderer.js` before
the classic `clusterCanvas` factory in `cluster.js`, all before deferred Alpine.
`ClusterGraph` computes topology, ring placement, pruning, genre filtering and branch
separation from explicit graph inputs. `ClusterCanvases` owns the v1 snapshot schema,
legacy migration and multi-canvas storage. The renderer receives a view containing raw
simulation nodes, topology, visual controls and overlay targets; it owns drawing, picking,
image/palette caches and force-graph setup. The adapter commits graph results onto surviving
simulation objects, owns UI events and requests, and retains every revision/token check
before publishing an async result. Camera movement remains outside the curation signature.

Scripts remain classic globals because server-rendered Alpine expressions call their factories.
`app.js` is the shell entry: topbar measurement, auth banner, omni-search and HTMX
confirmation/error handling. `playback-sources.js`, `playback-storage.js`, and
`playback-radio.js` load before `playback-controller.js`, which owns playback
commands, queue state, and handoff between browser audio and YouTube.
`playback-status.js` reads extension
telemetry. The dock, playback links, keyboard shortcuts and media keys use the controller.
`song-actions.js` owns the shared song dialogs, metadata editing and genre lookup progress.
Only library/table pages load `table-controls.js`; playlist detail pages load
`playlist-modals.js`, and playlist/Move pages load `library-playlists.js`.
Detail pages load `enrichment-panel.js`, and track surfaces load `track-tables.js`
for suggestion staging, current-row highlighting and metadata refresh.
`playlist-generation.js` loads only on Home and Road Trip. Non-Home routes load
the shared core shell bundle (`app-shell.js`) instead of individual shell tags;
Home loads `home-shell.js` (which extends `app-shell.js`). Taste, Setup, and
Story Reel own `taste-page.js`, `setup.js`, and `story-reel.js` instead of
inline template scripts. Each owner contains the implementation, with no shell
forwarding wrappers or secondary playback poller.
Load feature factories before deferred Alpine. In-app navigation preserves the player;
HTMX swaps fragments within their owning page. Use `htmx.swap`/`htmx.process` for injected
controls so HTMX and Alpine initialize replacements. Alpine components close SSE connections,
clear timers, and destroy Sortable instances in `destroy()`. Home's delegated listeners are
registered once per document; fragment cleanup releases observers and animation state.
Preserve rejected HTMX requests when processing inline action validation outcomes, so optimistic controls can roll back.

## Chart components

Pages select and order rows, choose the comparison period and supply denominators.
Import the drawing macros from [charts/bars.html](../templates/charts/bars.html)
and [charts/meters.html](../templates/charts/meters.html). Keep visual styles in
`app-styles.css` and use the shared tooltip handlers. The [live examples](../../../../tests/chart_gallery.html)
use the same templates and scripts. See [how to run them](../../../../tests/README.md#commands).

### Bars and meters

| Input | Component | Example |
| --- | --- | --- |
| Fraction of a whole | `share_bar(share)` | `share_bar(0.2)` fills 20%. |
| Value and leader in the same units | `ranked_bar(value, maximum, precision=…)` | `ranked_bar(20, 40, precision=1)` fills 50%. |
| Prepared percentage | `percent_bar(percent, track, fill)` | Pass 20 for 20%. The last two arguments are CSS classes. |
| Period series | `ticker_bar(row, dimension, close_days, span_days, compare)` | Prepare `row.geo` with `candle_geometry` using the axis shared by all rows. |
| Relative weight | `layer_meter(label, value, maximum, neutral=…)` | A neutral value of 1 marks the unchanged multiplier. |
| Before and after percentages | `paired_rates(before, after, before_width, after_width)` | Taste supplies rates for the labels and separately scaled widths for the bars. |
| Percentage and raw counts | `provider_rate(percent, count, total)` | Enrichment keeps each period's denominator. Pass `None` for an unavailable rate. |
| Ordered fractional shares | `mode_ribbon(segments, palette, layer, scale, note)` | Taste groups pass a label, share and color index per focusable segment. |
| Fraction of a whole | `coverage_meter(share)`, `fit_meter(share, style)` | Model health and Vibes pass the share for each population. |
| Position or direction | `bipolar_scale(left, right, position)`, `range_marker(left, right, percent)`, `transition_curve(direction)` | Recap uses a fraction, the fingerprint uses a percentage and Taste Overview shows direction only. |
| Rating and source maximum | `fractional_stars(value, scale)` | Album ratings fill five stars in proportion to the original scale. |

[Top songs](../templates/charts.html) ranks by days heard. The [ticker](../templates/_partials/ticker.html)
uses a common share axis for the period. A missing opening share omits the
diamond. A measured zero places it at the origin. Rows own menus and playback.

### Radial charts and comparisons

[Radial charts](../templates/charts/radial.html) take percentages for the single
ring and segment boundaries for the support donut. The influence donut and its
ranked buttons use the same ordered segments inside one `influence_state` scope.
Pass percentage offsets and lengths to [Taste influences](../templates/_partials/taste_playlist_influence.html).
Hover and focus preview a segment, click pins it and Escape clears it.
The learning dial reads the active row and fraction from `learningCard`.
The fingerprint radar takes six percentages per evidence layer and leaves
null axes open when switching between Combined, Likes and Listening.

Pass only the displayed rows to `web.rose.preference_geometry`. Set `petals=True`
for roses or `False` for signed bars. Each call computes one scale for all three
multiplier layers, centered on 1 with a minimum span of 0.15 on each side.
See [Taste profile](../templates/_partials/taste_viz.html) for both uses.
In [comparisons.html](../templates/charts/comparisons.html),
`signed_bar` takes a signed fraction, `paired_shares` and `interval_dot` take
fractions of a whole, and `signed_pair` takes percentage positions or `None`.

### Time series and distributions

Load [chart-series.js](chart-series.js) before the page's Alpine components.
The [listening macros](../templates/charts/listening.html) read the active
analytics or feedback scope. The page owns the worker, filters and cursor.

| Drawing function | Input and scale |
| --- | --- |
| `tcSeries.alignedSparks(rows, height)` | Each row has ordered `values`. The returned plots share one maximum. |
| `tcSeries.discoveryLines(series, curves)` | Each curve names its field and observation denominator. A missing observation breaks the line. An isolated one draws a stem. |
| `tcSeries.countBars(values)`, `tcSeries.stackedBars(series, describe)` | Ordered counts or liked and rated counts per bin. Both use the same 600-unit time axis. |
| `tcSeries.cohortGrid(cohort, count)` | Pass the worker's columns and repeat bands with a count formatter. Each column keeps its observed total. |
| `tcSeries.stemTimeline(entries)` | Sorted pairs of local calendar day and listen times. Encode the calendar date as UTC midnight so daylight saving leaves day widths constant. |

[Series macros](../templates/charts/series.html) scale learning trends to
each source's peak over its horizon in days. `web.chart_series.comparison_paths`
uses elapsed time and a fixed 0–1 score scale for both models.
[Enrichment](../templates/_partials/enrich_stats.html) passes logarithmic
run coordinates from `web.enrichment_chart.history_chart`. The page restores
the inspected run by ID after a refresh.

[Distribution macros](../templates/charts/distributions.html) take ten counts
via `web.chart_series.frequency_polygon` and draw markers only on occupied
bands. [Vibe accuracy](../templates/_partials/taste_vibe_accuracy.html)
divides each error band by the paired count. Coverage uses eligible counts
against one peak and period offsets to preserve gaps. `choice_tiles` takes
named categories with counts and percentages.

### Listening stories

Load [chart-stories.js](chart-stories.js) after `chart-series.js`. Each
`tcStories` function returns SVG and any accompanying key. For dated
charts, pass `calendar(since, until)` as the first argument. It includes
the first day and excludes the last. The thumbnail callback takes a song,
CSS class and optional date label and returns trusted artwork markup.

| Drawing function | Input |
| --- | --- |
| `wovenStreams(days, bands, observations)` | Named format totals in seconds and daily seconds keyed by format. |
| `returnOrbit(days, subjects, {value, label, thumbnail})` | Ordered subjects with daily counts. A single subject can supply a song per day. |
| `decisionEngraving(days, song, {heart, decisionDay, thumbnail})` | Daily play counts, rating type and optional heart date. |
| `songThreads(days, rows, thumbnail)` | Ordered songs with daily play counts on a shared scale. |
| `discoveryBars(days, rows)`, `ratingBars(days, rows, kinds, counts)` | Daily discoveries with play denominators, or daily actions with ordered field/label pairs and totals. |
| `genreShares(genres, counts)`, `startingShares(counts, stat)` | Retained ratings by genre, or starting ratings and the heart percentage among known starts. |

[Charts Home](listening-editorial.js) selects subjects and genre groups,
supplies playback and records exposure. The [live gallery](../../../../tests/chart_gallery.html)
calls `listeningStory(story, thumbnail)` with local artwork and no exposure observer.

### Dense matrix and interactive graphs

Load [chart-canvas.js](chart-canvas.js) before the Canvas renderers.
`watchChartCanvas(elements, draw, refreshColors)` batches resize and paint
requests per frame. Call `request()` after a view change and `destroy()` on
unmount to disconnect observers and cancel the pending frame.

- [createLikenessMatrix(canvas, nodes, edgeAt)](chart-matrix.js) takes ordered
  groups with like counts. Return `{likeness, support}` for a measured
  cell, including zero likeness, and `undefined` for a missing crossing. The matrix
  caches density and projects the bitmap, margins and selection through one
  viewport. [Taste](taste-liked-heatmap.js) orders groups and ranks comparisons
  for the selected row. Use `select(row, col, 'nearest')` for keyboard steps
  and `'center'` for a ranking click. `zoom(0.5)` halves the visible span.
- [createClusterRenderer()](cluster-renderer.js) and
  [createModelMapRenderer(container, data, events)](model-admin-renderer.js)
  share the Canvas lifecycle. Clusters owns the warped grid and artwork.
  Model Admin uses its dependency layout and routed feedback paths.
- [createSchemaDiagram(root, drawing, links, options)](schema-admin-renderer.js)
  draws the laid-out boxes and foreign keys as SVG. Supply selection and
  formatting callbacks and an abort signal. The [page](schema-admin.js) owns
  search and details.
