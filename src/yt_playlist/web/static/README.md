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
confirmation/error handling. `playback-controller.js` owns playback commands, queue state
and handoff between browser audio and YouTube. `playback-status.js` reads extension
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
