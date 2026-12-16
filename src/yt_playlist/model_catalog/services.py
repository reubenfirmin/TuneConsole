"""Provider evidence, non-taste inference, and model maintenance policies."""
from .contracts import Edge, Node


MODELS = (
    Node("metadata", "Metadata reconciliation", "Metadata & external services", "Evidence policy",
         "Resolve identity, credits, genre, date and source observations",
         "Canonical recording/artist/release identities and reconciled metadata, retaining provider evidence and conflicts. Verified equivalent recordings carry selected genre identities and their original attribution without reinterpreting historical labels through changed aliases. This is conservative matching and reconciliation, not a learned enjoyment model.",
         "Verified sources share their recording's metadata and artwork. Identified files can request covers from their MusicBrainz releases through the ordinary artwork worker; existing YouTube and other provider artwork remains available across sources. "
         "An identified local source retains the exact MusicBrainz response. Supported title, artist, album and year values use the ordinary metadata selection and provider audit history; file tags and user corrections retain their values. "
         "Filename formats can capture {version} separately from {title}, including Mixed, Unmixed and named versions. The complete version remains part of comparison and provider searches; a broad title format cannot erase an explicit qualifier. MusicBrainz's recording disambiguation can corroborate a version omitted from its title. Catalog association compares complete provider-backed performer identities when both sources have them, with exact artist-name comparison otherwise; a conflicting identity or listener correction vetoes the match. "
         "Provider answers retain the exact input source for each field across storage upgrades and partial responses. Recording-wide facts can be shared; release years, album details and other source-specific fields remain with the supplying YouTube video or local source. YouTube release years are retained as reported evidence for the exact album browse ID, or video when no release is identified. Background source grooming captures missing release dates, including confirmed responses without a year. The ordinary enrichment and conflict passes compare those dates with other providers and offer disagreements in the existing year resolver, including dates acquired after enrichment finished. Capturing a release date does not replace a listener correction or change provider selection. "
         "Artist credit readers return each ordered performer once with all retained YouTube artist IDs. Multiple provider pages for one canonical artist do not add performers; album metadata validation accepts any of that artist's retained IDs. "
         "The shared recording matcher can corroborate a documented artist alias against a MusicBrainz recording's own title, release and duration. Spotify playlist comparison can also recognize original/remaster membership when both source descriptions fit their separate provider recordings, with the same performers, release, whole work and an explicit remaster. This does not join their recording identities or relax audio association's duration checks. Temporary provider failures remain retryable. "
         "Unresolved import matches use a separate evidence pass: pure assessments identify useful missing facts, acquisition shares recording, artist and release lookups, and selection reassesses retained candidates without repeating searches. Clear matches and conflicting versions need no additional provider investigation. The MusicBrainz access object owns endpoint handling and response projection. Corroborated aliases stay scoped to their recording; label and genre annotations can be omitted only from attributed upload titles with matching provider evidence. Exact external album links identify source editions before complete ordered tracklists distinguish competing releases. Confirmed misses are reused and temporary failures remain unfinished. "
         "The YouTube integration retains explicit provider credit roles, separates uploaders from performers and leaves unspecified roles unclassified. Only an explicit uploader credit without performer credits permits interpreting a performer followed by a dash and the recording title as a search description. Matching that inferred description requires measured durations on both sides. Raw titles, uploader credits and recording qualifiers remain retained evidence; the description never supplies a verified MusicBrainz identity. Spotify retrieval and local metadata fallback use the same description, including when replaying saved searches. Genuine performer credits are preserved regardless of video type. Mixed and Mix Cut describe mixed excerpts, distinct from full or unmixed versions. A parenthesized credit containing every independently supplied performer can be compared without repeating that credit in the title; named remix qualifiers remain. Collaboration credits separated by x retain each performer. Multiple uploads with agreeing titles, performers and measured durations can supply one recording when their release agrees or the source supplies a corroborating duration. Official credits are preferred over title-inferred credits when choosing between supported uploads; separate canonical recordings remain distinct. "
         "Local files are fingerprinted directly for AcoustID and verified against MusicBrainz recording details. Embedded tags take precedence; otherwise enabled filename formats supply title, version and artist. Featured performers are credits; remix, live and edit names remain recording qualifiers. These names can corroborate a credible fingerprint just below the automatic score cutoff. When fingerprints are inconclusive, a unique MusicBrainz name and duration match can identify the file. Metadata-only YouTube searches can also supply attributable names. Catalog association is independent of MusicBrainz identification: parsed names, tags or retained YouTube names can link a file to an existing catalog upload when its version title and complete performer identities agree, or its normalized artist name agrees when complete identities are unavailable, and measured durations agree under the shared recording-duration policy. Spotify imports, local association and historical attribution share title/version, individual-credit and alias comparisons. The matcher reads the catalog once per operation, uses release and duration evidence to distinguish recordings, and retrieves unresolved YouTube descriptions through full and quoted searches, Videos and album tracklists. Equivalent uploads can supply one recording; separate canonical identities and conflicting named versions stay distinct. Spotify public track metadata supplies available source duration and separate credits, without audio downloads or fingerprint claims. A missing or tied local MusicBrainz result does not block that association or manufacture an ID for either source. Ambiguous catalog recordings, contradictory metadata and explicit unlink decisions prevent association. The saved metadata link uses the existing Unlink and Undo actions. The identified local source keeps the recording's available release year and release choices; an album title is published only when those choices agree. Saved identifications missing these details are completed from their verified recording ID without repeating audio matching. Imports and metadata updates check for copies; existing sources are checked in background work at startup. Associations retain their evidence and preserve ratings and listening history. Other named versions remain references in recording review. The application does not download YouTube audio or compare video fingerprints. "
         "Spotify imports check the selected YouTube source's current playability before saving it, trying equivalent uploads after a confirmed unavailable source. Incomplete source reads remain retryable. Dotted initialisms and numbered Pt/Part spelling share identity; part numbers and other recording qualifiers remain distinct. Album and recording comparisons share complete performer credits, including equivalent provider grouping with independent release or duration support. Playlist comparison uses complete performer credits; unidentified or deleted destination occurrences leave comparison unfinished instead of authorizing duplicate creation. Album matching recognizes numbered remasters and a redundant credited-artist title prefix, and compares complete, duration-supported tracklists before treating regional release IDs as distinct albums. Unidentified deleted/private album entries prevent album admission before the provider save. "
         "Folder availability and retry-only updates preserve registered sources without repeating identity lookup or catalog association. Existing copies are reconciled by the startup background job; changed file evidence still triggers matching during publication. "
         "MusicBrainz recording and release IDs, artist credits, ranked recording genres and release years. Local files also supply AcoustID fingerprint candidates, file duration and embedded tags. Other inputs include YouTube Music identities, Last.fm, Discogs, Deezer, Wikidata, Spotify imports, retained audio observations and user corrections. Each recording receives its own genre lookups. Last.fm checks exact track tags when its track information has no tags; Deezer retries an empty fielded search with a plain query and still verifies track identity. Deezer single genres can classify the verified title track when release type, artist, title/version and tracklist agree; equivalent uploads sharing an ISRC can supply that single. Album, EP, compilation and B-side genres stay release-scoped context. AcousticBrainz contributes recording classifier winners as one provider through normal genre reconciliation, retaining native distributions and model versions. Discogs can supply genre/style labels from an exact artist/title single whose tracklist verifies the requested version, or an identity-matched one-track release; album, EP and compilation genres remain excluded. The native tags retain release scope and the supporting match evidence. Matched iTunes songs supply one raw genre label. iTunes, Deezer and Last.fm keep bounded query retry waits; provider outages use broader cooldowns. "
         "Wikidata checks the exact MusicBrainz recording first. Without a recognized recording genre it can use one verified whole-song work, matching recording title and artist and work title. A standalone Mixed label describes DJ-mix membership and may use the core song's genre; exact recording identity remains unchanged. Identified remixes, covers, live performances, medleys and partial performances are excluded using relationship attributes, title qualifiers and recording disambiguation. It reuses an accepted work relationship or MusicBrainz's retained work relationships, title, artist and disambiguation, including a completed absence. These provider facts survive restarts in the existing native metadata files. A fallback fetch also retains its MusicBrainz facts, even if Wikidata has no genre or its work lookup fails temporarily. Work claims retain work scope, both MusicBrainz IDs and the performance evidence, and contribute one Wikidata vote. Lookup outcomes distinguish no item, no genre, unmapped and ambiguous results. Its check waits for a recording ID; the ordinary enrichment worker retries temporary failures and revisits existing answers when the lookup policy changes. "
         "Discogs search uses a personal token saved in Setup. The waterfall maps each provider's ranked labels against the enabled MusicBrainz-derived catalog. It favors a label supported by multiple providers, including a documented broad parent, and uses provider order to break equal support. A sole genre-bearing provider can supply the choice. Unknown labels remain in source observations. Rechecks preserve existing genres until a supported replacement arrives, and explicit user choices remain authoritative. New Discovery tracks never inherit album or artist guesses; albums may summarize their current tracks' genres. "
         "Source, composition and artist sweeps check the shared Library and Discovery scope for each candidate instead of rebuilding the full scope for each poll. "
         "Song-family, work and artist investigations read on background connections. Checkpoint publication checks those inputs before advancing the saved sweep; relationship updates and their cursor commit together. Bounded caches reuse pure title and artist-name normalization across catalog passes; relationship decisions still use current evidence. "
         "One recording queue covers the shared Library and Discovery scope. Visible On Air songs run first, with at most 24 taking priority slots in a normal 40-song batch; the remaining slots advance ordinary work. Queued refreshes preserve provider retry deadlines and completed partial answers across restart, including when a pending job retains an earlier cycle. Credential rejections for Last.fm and Discogs search persist a credential-scoped cooldown that clears immediately when the saved credential changes, while public Discogs reads remain unaffected. AcousticBrainz and Wikidata avoid cascading retries during MusicBrainz cooldowns, and AcousticBrainz completes cleanly without repeating MusicBrainz search after MusicBrainz finishes with no recording ID. When every healthy provider has answered and only credential-rejected or sustained-outage providers remain, recordings still record whole-recording completion while keeping the degraded provider jobs queued for later backfill and leaving open conflict retirement strict. Deferred priority songs yield to due ordinary work. Coverage checks use the maintained recording scope, and visible-song selection restricts its scope before loading metadata. The worker also grooms every addressable open conflict, including older catalog references. It reuses compact retained provider answers and confirmed misses, fetches missing evidence with the ordinary provider retries, and rebuilds disagreement evidence through the same waterfall. Only existing agreement rules settle conflicts; missing answers do not erase competing offers or user choices. Release evidence stays with its exact source. Artwork retries keep a separate schedule; malformed artwork state cannot abort metadata work.",
         "The recording owns musical identity. Each playable source stores its explicit kind, availability and YouTube ID or registered local file locator. Local paths, revisions and identification evidence belong to that source; a single-file edit updates only affected sources and cached groups. Recording selections, source choices, ordered artist-credit members, association events, provider check outcomes, source artwork release candidates, integer-keyed musical sources and metadata audit rows live in relational tables, while provider answer payloads and extended repair or observation proof live in managed files. Native genre suggestions retain their provider, run, source entity, subject scope, and match evidence, with up to 128 tags per source. Wikidata keeps each genre QID beside its label, iTunes keeps the matched song details, and Discogs keeps the release match basis. Local files retain fingerprint candidates per audio revision and retry MusicBrainz verification separately. Provider outages postpone identification with paced, persisted retry deadlines; retries continue across restarts until the lookup resolves. A single high-confidence candidate with verified MusicBrainz details can identify the file automatically. For untagged files, enabled filename formats can distinguish strong, duration-verified fingerprint candidates: prefer an exact title, named mix and artist, then equivalent Nordic spelling. Genuine ties remain unidentified. Either embedded artist or title prevents filename parsing. Setup > Local music controls standard and custom literal formats; saving formats reconsiders unresolved candidates without repeating fingerprints. Local Tracks shows identification status and offers recording review, rejection, unlink and undo. Recording review for YouTube sources stays in Track Info. Candidate title, artist, version, release year and duration come from MusicBrainz in the background. Candidate covers come from those releases or a separately confirmed catalog identity; they do not become the file's artwork before identification. Review lists only distinguishable, confirmable recordings, ordered by filename agreement. A fingerprint similarity score is not identity confidence. Each source needs its own exact recording evidence before offering it as an alternative. Source choices and native observations retain provenance across relational rows and runtime files. Import hints and artist credits retain their captured evidence.",
         "Catalog facts persist until better evidence or correction. Local fingerprint and MusicBrainz lookups run in the background and retry deferred provider reads. Admission, verification and review share a duration tolerance of three seconds or two percent of the file length, whichever is larger. Wrong artists, conflicting named versions and incompatible lengths remain excluded. Saved unresolved fingerprints and completed metadata misses are reconsidered when the matching policy changes without repeating fingerprinting; confirmed identities and user rejections are preserved. Completed metadata searches are retained across provider retries. Candidate cover failures retain a retry deadline across restart and reuse saved release IDs; a confirmed no-cover result completes the lookup. Recording choices stay usable while artwork waits. Provider freshness is separate from the four listener time layers. Among matching filename candidates, artist agreement comes first, then exact title spelling, then closeness to the measured file duration. Close matches can be selected automatically even when MusicBrainz lists distinct mixes under the same matching title; an equal best match stays unresolved. A complete filename match can proceed while unrelated named candidates wait for details. Unfinished candidates with matching or unknown names still require comparison.",
         ("src/yt_playlist/core/enrichment_selection_policy.py", "src/yt_playlist/providers/enrichment_genres.py",
          "src/yt_playlist/integrations/deezer.py", "src/yt_playlist/integrations/itunes.py",
          "src/yt_playlist/integrations/lastfm.py", "src/yt_playlist/integrations/retry_bookkeeping.py",
          "src/yt_playlist/integrations/youtube_music_access.py", "src/yt_playlist/integrations/youtube_music_search.py",
          "src/yt_playlist/repos/discovery.py",
          "src/yt_playlist/repos/catalog_metadata.py", "src/yt_playlist/repos/artist_credit_storage.py",
          "src/yt_playlist/repos/recording_metadata.py", "src/yt_playlist/repos/track_sources.py", "src/yt_playlist/repos/metadata_runtime.py",
          "src/yt_playlist/repos/metadata_runtime_files.py", "src/yt_playlist/repos/metadata_selections.py",
          "src/yt_playlist/repos/runtime_metadata_choices.py", "src/yt_playlist/repos/metadata_history.py", "src/yt_playlist/providers/waterfall.py",
          "src/yt_playlist/providers/enrichment_attempts.py", "src/yt_playlist/controllers/enrichment.py",
          "src/yt_playlist/util/artist_credits.py", "src/yt_playlist/providers/musicbrainz.py",
          "src/yt_playlist/integrations/musicbrainz.py", "src/yt_playlist/core/recording_evidence.py",
          "src/yt_playlist/controllers/recording_evidence.py", "src/yt_playlist/controllers/recording_matching.py",
          "src/yt_playlist/providers/lastfm.py", "src/yt_playlist/providers/discogs.py",
          "src/yt_playlist/providers/deezer.py", "src/yt_playlist/providers/itunes.py",
          "src/yt_playlist/providers/wikidata.py",
          "src/yt_playlist/controllers/enrichment_drain.py", "src/yt_playlist/controllers/enrichment_queue.py",
          "src/yt_playlist/repos/enrichment_queue.py", "src/yt_playlist/repos/enrichment_state.py",
          "src/yt_playlist/repos/recording_library.py", "src/yt_playlist/repos/catalog_source_grooming.py",
          "src/yt_playlist/repos/catalog_grooming.py", "src/yt_playlist/repos/artists.py",
          "src/yt_playlist/library/local_identification.py", "src/yt_playlist/library/local_filename_formats.py",
          "src/yt_playlist/providers/coverart.py", "src/yt_playlist/providers/cover_art.py",
          "src/yt_playlist/library/local_identification_fallback.py",
          "src/yt_playlist/library/local_catalog_matching.py",
          "src/yt_playlist/util/recording_names.py", "src/yt_playlist/repos/catalog_artist_evidence.py",
          "src/yt_playlist/core/local_source_policy.py", "src/yt_playlist/core/track_policy.py",
          "src/yt_playlist/controllers/recording_associations.py", "src/yt_playlist/controllers/tracks.py",
          "src/yt_playlist/library/local_music.py", "src/yt_playlist/library/local_music_review.py",
          "src/yt_playlist/library/local_music_identification.py",
          "src/yt_playlist/repos/local_sources.py")),
    Node("taxonomy", "Genre taxonomy & priors", "Metadata & external services", "Curated knowledge model",
         "Shared genre identity, hierarchy and weak sound priors",
         "Canonical genre relationships, family distances and deliberately weak engineering priors for missing musical dimensions.",
         "Versioned taxonomy data, genre families and reviewed aliases, plus explicit dimension priors. Match external descriptive tags against stable genre keys and resolve retired keys through their catalog rows. Retained provider labels are compared with independent recording evidence before adding aliases; release tags stay release scoped.",
         "Versioned source data and bounded parent traversal. Add unambiguous aliases to the shared catalogue after review of raw provider labels and subject scope. Curated/inherited priors retain provenance and weak support; they never masquerade as measured audio or train new measurement cohorts.",
         "Structural musical knowledge. Song era is a catalog property, not a listener time layer.",
         ("src/yt_playlist/util/genre_catalog.py", "src/yt_playlist/repos/genre_identity.py",
          "src/yt_playlist/providers/genres.py", "src/yt_playlist/rec/musical_profiles.py")),
    Node("lastfm", "Last.fm artist similarity", "Metadata & external services", "External relationship model",
         "Provider-supplied related-artist edges",
         "Weighted artist-similarity edges from Last.fm; the provider's model is externally maintained. Local scoring determines whether those candidates fit this listener.",
         "Last.fm name lookups require a uniquely identified seed. Candidate names resolve to canonical local artist identities when unambiguous.",
         "Cache returned names and weights in a file per seed artist (normally 14 days). SQLite keeps fetch times and resolved links for ranking. Recheck names for ambiguity when using them. Outages preserve eligible cached matches.",
         "Provider cache age, outside the four taste layers.",
         ("src/yt_playlist/providers/lastfm.py", "src/yt_playlist/controllers/artist_similarity.py", "src/yt_playlist/rec/artist_model.py")),
    Node("provider-radio", "YouTube Music track radio", "Metadata & external services", "External recommender",
         "Related track candidates from a seed track",
         "Candidate recordings from YouTube Music watch playlists. Provider order affects which recordings make the intake cap.",
         "YouTube Music video IDs of frequently played songs and the connected account.",
         "The background scan runs when radio_discovery_enabled is set to 1 and defaults off. It caps seeds and tracks per seed, records the seed video as provenance, and retains completed fetches on each discovery origin.",
         "Provider output and local discovery refresh, outside the four taste layers.",
         ("src/yt_playlist/controllers/discovery_catalog.py", "src/yt_playlist/composition/discovery_composition.py")),
    Node("acousticbrainz-match", "AcousticBrainz recording match", "Metadata & external services", "Provider evidence lookup",
         "Join frozen audio observations to the library recording",
         "Retained original recording-level measurements and classifier results with matching provenance.",
         "A known MusicBrainz recording ID or a MusicBrainz lookup by recording title and artist.",
         "Read the matched recording's frozen low- and high-level results under the enrichment budget.",
         "Frozen features keyed by recording identity.",
         ("src/yt_playlist/providers/acousticbrainz.py", "src/yt_playlist/providers/musicbrainz.py")),
    Node("ytm-related-artists", "YouTube Music related artists", "Metadata & external services", "External relationship model",
         "Provider-listed neighbors for a seed artist",
         "YouTube Music's ordered artist list provides ranked evidence to the artist similarity ensemble.",
         "The seed artist's browse ID and the ordered related section of that artist's page.",
         "Bounded artist-page reads provide available evidence. Onboarding caches pages briefly and Road Trip retains the ranked neighborhood with each seed in the draft.",
         "Provider artist relationships, outside the four taste layers.",
         ("src/yt_playlist/rec/artist_model.py", "src/yt_playlist/library/artist_neighbors.py")),
    Node("deepseek", "DeepSeek album descriptions", "Metadata & external services", "External language model",
         "Optional short editorial copy for albums",
         "Generated album descriptions, clearly attributed as generated copy. It supplies prose, not candidate ranking or a taste score.",
         "A bounded album description request containing release metadata. Listening history is not sent; the external model's training corpus is not maintained locally.",
         "One reservation authorizes one billed attempt. The paid request ledger counts the daily budget and identifies attempts by album and prompt and model configuration. Relational access rows retain host cooldowns and credential-specific blocks. Provider owns model training.",
         "Reuse a successful description by album across changes to the prompt or model. Outside the taste stack.",
         ("src/yt_playlist/providers/deepseek.py", "src/yt_playlist/integrations/deepseek.py",
          "src/yt_playlist/rec/album_descriptions.py", "src/yt_playlist/repos/paid_description_access.py")),
    Node("wikipedia-summaries", "Wikipedia summaries", "Metadata & external services", "Provider data",
         "Article summaries for artists and genres",
         "Cached article text, links and available thumbnails for matching subjects.",
         "Artist names, the genres of recently played recordings, and genre topics chosen by the story worker.",
         "The background worker fetches and caches summaries. It uses Wikipedia's article categories to resolve same-name artists against the genres of recently played recordings. It skips ambiguous matches. Home reads the prepared story groups.",
         "Cache freshness governs when the worker looks up an article again.",
         ("src/yt_playlist/controllers/story_preparation.py", "src/yt_playlist/composition/story_composition.py",
          "src/yt_playlist/providers/wikipedia.py", "src/yt_playlist/repos/wiki.py")),
    Node("tv-provider-evidence", "TV provider video evidence", "Metadata & external services", "Provider data",
         "Find YouTube videos and inspect available preview frames",
         "Video search results for music seeds and storyboard sheets for specific videos.",
         "Recording search terms or the video ID to inspect.",
         "Bound search and storyboard requests. An unavailable storyboard yields an unknown motion verdict.",
         "Availability and properties of the current provider video.",
         ("src/yt_playlist/rec/tv.py", "src/yt_playlist/rec/tv_visual.py",
          "src/yt_playlist/controllers/visual_inspection.py")),
    Node("video-motion", "TV visual motion check", "Metadata & external services", "Visual evidence policy",
         "Distinguish changing video from static artwork",
         "A static, moving or unknown verdict from a deterministic storyboard comparison. TV uses it during video preparation, queue drawing and in-session look-ahead.",
         "Adequate timeline frames near 20 and 60 seconds, their actual timestamps and pixel differences. Uniform placeholders and missing samples remain unknown.",
         "Versioned thresholds, bounded storyboard acquisition and an inspection cache on the TV preparation publication. Recheck eligible unknown observations after the retry interval. Hidden video playback is never used for inspection.",
         "Within-video visual change and inspection freshness, outside the listener taste stack.",
         ("src/yt_playlist/rec/storyboard_frames.py", "src/yt_playlist/rec/tv_visual.py")),
    Node("daily-selection", "Daily embedding selection", "Maintenance & evaluation", "Model selection policy",
         "Choose a supported embedding method and dimension",
         "A guarded selection among track embedding configurations based on shared historical holdout retrieval evidence. It selects a representation; it does not predict love, skulls or skips.",
         "Listening before the cutoff sets the context, identifies previously heard tracks and can weight training. "
         "Listening in the next 30 days identifies first-time plays of tracks already in the training baskets. "
         "Generated-only playback does not count. Exact organic plays use their timestamps. "
         "Date-only observations qualify when their entire local day fits within the window and they were captured before it ended. "
         "All candidates use the same inputs and targets.",
         "A managed schedule file holds the next comparison time. Run records identify active and displayed comparisons and pending restore requests. Files hold results, forecast series and previous vectors for restoration; SQLite keeps run kind and first forecast time for maintenance queries. Promotion requires comparison evidence and a guarded fit on current inputs.",
         "Daily maintenance schedule and a 30-day evaluation horizon, outside the listener's four time layers.",
         ("src/yt_playlist/rec/daily_model_selection.py", "src/yt_playlist/rec/model_setup.py", "src/yt_playlist/rec/model_selection.py"),
         caution="Retrieval of held-out listening is not calibrated recommendation satisfaction. Historical comparisons depend on reconstructable evidence."),
    Node("choice-response", "Choice outcome attribution", "Maintenance & evaluation", "Shared evidence policy",
         "Connect offers, choices and confirmed outcomes",
         "One attributed episode can inform listener taste. Exposure carries zero preference weight. Missing outcomes remain unknown.",
         "Retained mix, album and On Air offers, with exact options, actions, timestamps and episode identities. Every offer, response and explicit heart is captured in the FAO journal. An independent evidence reader prepares bounded batches while the coordinator gives frontend writes priority over short worker finalizers.",
         "Join verified playback, endings and durably captured Likes to the original action. Local rating publication precedes independent provider delivery; a disconnected provider leaves delivery pending. The player event stream keeps dated rating changes with the exact account, YouTube video and captured playlist. Album starts can be verified by playlist or browse ID. The selection time distinguishes a newly verified album start from an earlier play of the same video. Fixed heuristic weights let related outcomes strengthen one choice. A directly chosen On Air song supplies track evidence after its own confirmed start. Shared file receipts select evidence revisions. Settings hold the active choice window for each format and the retention checkpoint.",
         "Original action times feed the four listener windows.",
         ("src/yt_playlist/rec/choice_attribution.py", "src/yt_playlist/controllers/playback_choices.py",
          "src/yt_playlist/rec/choice_statistics.py", "src/yt_playlist/composition/home_query_composition.py",
          "src/yt_playlist/core/playback_inbox_file.py", "src/yt_playlist/library/observation_projection.py"),
         ("durable", "recent", "session", "now")),
    Node("story-impressions", "Visible story impressions", "Maintenance & evaluation", "Observed behavior",
         "Which story headings appeared on screen",
         "A view count and last shown time for each story subject.",
         "Home reports headings that stay visible in the active tab. Fetching the Home fragment leaves the counts unchanged.",
         "The server accepts only subjects from the prepared story pool. Settings hold each surface's counts and last shown times so the next edition gives other subjects a turn.",
         "Each new edition reads the latest impressions. Refreshes within the six-hour edition keep using the same impression snapshot.",
         ("src/yt_playlist/web/static/home-discovery.js", "src/yt_playlist/controllers/home_navigation.py",
          "src/yt_playlist/repos/rec_ledger.py", "src/yt_playlist/controllers/story_preparation.py")),
)

# Each externally fitted classifier used from the frozen AcousticBrainz dataset
# has its own node. The app does not have its original training corpus.
ACOUSTIC_HEADS = (
    ("danceability", "danceable"), ("mood_party", "party"),
    ("mood_aggressive", "aggressive"), ("mood_happy", "happy"),
    ("mood_sad", "sad"), ("mood_relaxed", "relaxed"),
    ("mood_acoustic", "acoustic"), ("voice_instrumental", "instrumental"),
)
ACOUSTIC_GENRES = (
    ('genre_dortmund', 'Dortmund genres'), ('genre_rosamerica', 'Rosamerica genres'),
    ('genre_tzanetakis', 'Tzanetakis genres'), ('genre_electronic', 'Electronic genres'),
)
MODELS += tuple(Node(
    'ab-' + key, 'AcousticBrainz · ' + label, 'Provider audio models', 'External frozen classifier',
    'Recording-level genre probabilities',
    'A native genre distribution for the matched recording. These are predictions, not release tags.',
    'Frozen Essentia high-level results for a known or independently looked-up MusicBrainz recording ID.',
    'Retain the full distribution and original classifier/provider versions. Missing or failed reads remain distinct.',
    'Frozen recording properties, outside the listener time stack.',
    ('src/yt_playlist/providers/acousticbrainz.py', 'src/yt_playlist/integrations/acousticbrainz.py')
) for key, label in ACOUSTIC_GENRES)
MODELS += (Node(
    'ab-genres', 'AcousticBrainz genre suggestions', 'Metadata & external services', 'Classifier reconciliation',
    'Rank the matched recording’s predicted genres',
    'One provider’s ranked suggestions for the ordinary metadata genre reconciliation.',
    'Winners of the Dortmund, Rosamerica and Tzanetakis classifiers, with electronic subgenres for an electronic/dance result.',
    'Rank broad winners by agreement, then summed probabilities. Refine electronic/dance with the electronic classifier. Combined labels and tied winners remain native evidence; nonzero alternatives are not positive tags. Recheck saved provider answers automatically when this projection changes.',
    'Recording properties, outside the listener time stack.',
    ('src/yt_playlist/providers/acousticbrainz.py', 'src/yt_playlist/providers/enrichment_genres.py')
),)
MODELS += tuple(Node(
    "ab-" + key, "AcousticBrainz · " + label, "Provider audio models", "External frozen classifier",
    "Recording-level " + label + " evidence",
    "The source classifier's " + label + " probability for a matched recording. Source probability and local evidence support are kept distinct.",
    "AcousticBrainz's frozen Essentia high-level dataset, keyed by MusicBrainz recording MBID. Original provider training data is external to TuneConsole.",
    "Retain the original probability, provider and classifier versions, and recording match evidence. Coverage is fixed by the frozen dataset.",
    "Frozen recording properties, outside the listener time stack. A lookup date is not a recent listening signal.",
    ("src/yt_playlist/providers/acousticbrainz.py", "src/yt_playlist/integrations/acousticbrainz.py")
) for key, label in ACOUSTIC_HEADS)

EDGES = (
    # The match reads an existing ID or calls MusicBrainz itself. It does not
    # depend on completing reconciliation, which also consumes its genre result.
    Edge('ab-genres', 'metadata', 'Supply ranked recording genre predictions as one provider, retaining source evidence.'),
    Edge("tv-provider-evidence", "video-motion", "Compare timed frames cropped from provider storyboard sheets."),
    Edge("tv-provider-evidence", "tv-video-preparation", "Resolve bounded video searches for the worker's recording seeds."),
    Edge("listening-evidence", "provider-radio", "Choose frequently played recordings with eligible provider video IDs as search seeds.", "Radio discovery enabled"),
    Edge("listening-evidence", "daily-selection", "Use earlier plays for context and optional training weights. "
         "Use first-time plays in the 30-day holdout as evaluation targets."),
    Edge("track-svd", "daily-selection", "Compare supported SVD dimensions using shared historical retrieval targets."),
    Edge("item2vec", "daily-selection", "Compare supported Item2Vec configurations against the incumbent on common evidence."),
    Edge("daily-selection", "track-cooccurrence", "Update the active method and dimension after publishing a successful current-library fit.", "New configuration promoted"),
    Edge("metadata", "content", "Resolved catalog metadata and available provider audio populate the shared feature space."),
    Edge("metadata", "artist-content", "Canonical credits associate recording metadata and audio with every stored artist."),
    Edge("taxonomy", "content", "Encode the recorded genre's family and specific style."),
    Edge("taxonomy", "artist-content", "Build resolved genre and style profiles for credited recordings."),
    Edge("metadata", "artist-svd", "Canonical artist relationships reduce eligible track baskets to distinct artists."),
    Edge("metadata", "musical-profile", "Use resolved fields, retained observations and user corrections. Native AcousticBrainz measurements retain independent provenance."),
    Edge("metadata", "joint-vibe", "Provide the song's artists, albums, genres and known audio details. Do not use the missing score to predict itself."),
    Edge("taxonomy", "joint-vibe", "Identify specific subgenres and related genres. What those genres suggest about the sound is supporting evidence, not an audio measurement."),
    Edge("taxonomy", "metadata", "Match provider tags to maintained genre identities."),
    Edge("taxonomy", "musical-profile", "Weak curated genre priors fill supported gaps; never new measurement evidence."),
    Edge("taxonomy", "groups", "Specific style and family identity support musical graph edges."),
    Edge("metadata", "groups", "Supply canonical Library recordings, genre and performer facts for musical likeness and group descriptions. Enrichment runs in separate coordinator turns; queued work does not block or reorder grooming."),
    Edge("mixtapes", "choice-response", "Visible cards and the selected recipe identify the mix offered and chosen.", feedback=True),
    Edge("albums", "choice-response", "Visible recommendations and selected album IDs identify the release and its playback context.", feedback=True),
    Edge("on-air", "choice-response", "Retained directions, seed offers and explicit song choices identify what the listener selected.", feedback=True),
    Edge("listening-evidence", "choice-response", "Verified starts, observed endings and durably captured Likes credit the playback episode they came from."),
    Edge("choice-response", "choices", "Verified episodes ground bounded deliberate-interest contexts."),
    Edge("choice-response", "group-choice", "Learn from stable group identities on new Mix Tape offers, saved descriptions on older offers, visible alternatives and downstream responses across group changes."),
    Edge("ab-danceability", "musical-profile", "A matched recording's danceability score contributes to its groove dimension."),
    Edge("ab-mood_acoustic", "musical-profile", "A matched recording's acoustic mood score contributes to its acoustic dimension."),
    Edge("ab-mood_aggressive", "musical-profile", "Supply native aggression and an input to recording intensity."),
    Edge("ab-mood_party", "musical-profile", "Contribute a native classifier component to recording intensity."),
    Edge("ab-mood_relaxed", "musical-profile", "Supply native relaxation and an inverse component of recording intensity."),
    Edge("ab-mood_happy", "musical-profile", "Supply native happiness evidence for the matched recording."),
    Edge("ab-mood_sad", "musical-profile", "Supply native sadness evidence for the matched recording."),
    Edge("ab-voice_instrumental", "musical-profile", "Supply native instrumentalness for the matched recording."),
) + tuple(
    edge for key, _ in ACOUSTIC_GENRES for edge in (
        Edge('acousticbrainz-match', 'ab-' + key, 'Read this frozen genre classifier for the matched recording.'),
        Edge('ab-' + key, 'ab-genres', 'Retain this distribution and rank its supported winner.'))
) + tuple(
    Edge("acousticbrainz-match", "ab-" + key, "Read the frozen classifier output for the matched recording ID.")
    for key, _ in ACOUSTIC_HEADS
) + tuple(
    Edge("ab-" + key, "acousticbrainz-vibes",
         "Supply this native classifier probability to the fitted Vibe estimates.",
         "Verified recording match and complete classifier inputs")
    for key, _ in ACOUSTIC_HEADS
)
