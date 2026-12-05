"""Seeded retrieval, Road Trip ranking and shared playlist sequencing."""
from .contracts import Edge, Node


RELATIONSHIPS = "Relationships"
PREPARATION = "Recommendation preparation"

MODELS = (
    Node("version-groups", "Confirmed song versions", RELATIONSHIPS, "Playlist eligibility",
         "Give related versions one place in an automatic selection",
         "Use confirmed composition and version links from Track Info. A remix or edit linked without a group ID follows corrections to its original's composition. Each version keeps its own recording, metadata and feedback. Overlapping memberships can represent a medley without combining its song groups.",
         "Canonical recordings and their exact sources, official YouTube release metadata and explicit version labels, structured songwriter credits from the exact video, complete performing credits with a provider-backed canonical identity for every performer (names alone cannot identify a missing credit), attributed provider identity links, local composition links, typed recording relationships, optional MusicBrainz recording and work references, confirmed version memberships and the destination's existing recordings.",
         "Read current memberships during selection and check again on save or append. A resumable catalog sweep examines at most 200 recordings per batch and reads each complete song family for contrary evidence. Classify explicit mixed/unmixed album labels, including Berlin/Unmixed, bracketed version labels and DJ mix credits; preserve listener classifications and leave conflicting labels unresolved. Compare every performing artist; the scalar YouTube artist ID can identify any contributor. Missing scalar IDs can use stored provider-backed credits. Unidentified videos cannot join or suppress otherwise supported pairs. The same background job repairs one incomplete YouTube video and investigates one artist candidate per pass through exact provider lookups. Repair missing source fields from retained evidence or the exact video/release response, retain the supporting evidence, and revisit affected version candidates. A failed provider request retains its cursor for retry while independent work, video and artist investigations continue in that pass. Missing catalog access keeps unattempted source and artist lookups due, while completed retained source repairs persist and independent artist evidence can still reconcile identities. Within an artist investigation, collect independent exact evidence despite another provider's HTTP or availability failure. Keep failed connected lookups pending; independent sweeps log failures, continue later artists and retry on the next hourly pass. Unknown availability and listener-corrected fields do not nominate source repairs; other missing fetchable fields remain eligible. An album occurrence alone does not prove official-track status. Retain supporting links when reconciling duplicate identities; names alone, a shared collaborator, conflicting provider identities or an ambiguous credit cannot justify reconciliation. Save results with each cursor and revisit hourly. Explicit YouTube versions can span releases and durations without MusicBrainz IDs. Preserve separate recordings, listener corrections and splits; exclude component performances and conflicting compositions. Optional MusicBrainz evidence can establish a whole work while leaving exact recording identity unresolved. Recheck affected selections after membership changes.",
         "Current confirmed links and the destination's current contents.",
         ("src/yt_playlist/repos/catalog_grooming.py", "src/yt_playlist/repos/catalog_artist_evidence.py",
          "src/yt_playlist/rec/catalog_work_grooming.py", "src/yt_playlist/rec/catalog_artist_grooming.py",
          "src/yt_playlist/rec/catalog_source_grooming.py", "src/yt_playlist/repos/catalog_source_grooming.py",
          "src/yt_playlist/controllers/artists.py", "src/yt_playlist/repos/artists.py",
          "src/yt_playlist/core/sqlite_database.py", "src/yt_playlist/providers/artist_identity.py",
          "src/yt_playlist/repos/recording_relationships.py", "src/yt_playlist/controllers/recording_associations.py",
          "src/yt_playlist/util/version_policy.py", "src/yt_playlist/util/song_versions.py",
          "src/yt_playlist/library/generated_acquisition.py"),
         technical_notes="Selection reads exclude superseded relationship history before resolving recording identities. Repeated membership reads share results within one response; the next response reads current data. Destination recordings remain specific to each selection. "
         "Catalog batches prepare matching outside the serving writer, then check canonical recording IDs, current memberships, listener decisions and the saved cursor before committing completed relationships and progress together. New metadata does not discard completed work; subsequent cyclic passes incorporate it. "
         "Explicit album segments such as Continuous DJ Mix by Anthony Pappa classify source mix context, including capitalized By; incidental title words do not. The same bounded sweep classifies saved metadata for YouTube, local and unresolved sources without requiring a playable video. Listener classifications and contradictory-label handling retain precedence. "
         "Playlist creation, Liked Music additions, cross-account readbacks, library sync, Discovery admission, Radio substitutions and new On Air checkpoint videos share source-field handling: preserve supplied artist/release IDs, structured credits and raw or normalized video type. Generated playlist saves retain supplied provider metadata for known as well as newly discovered videos; omitted release details do not erase saved evidence. Catalog recording selections reuse their retained metadata without treating the display projection as a new provider response. Listener corrections retain precedence; absent official status remains unknown. "
         "Version candidates are partitioned by their complete provider-backed artist identities, independently of displayed credit names. Use the exact video's captured YouTube performing credit: another provider's display credit can add a remixer or DJ, or split a collaboration into separate entities, without changing that source evidence. Preserve the enriched display and all artist identities. Later shortened responses do not retract retained YouTube performer identities: one complete captured credit must account for all of them. Conflicting YouTube captures remain unresolved rather than inventing a combined collaboration; a currently unidentified YouTube contributor cannot be ignored by selecting an older credit. An unrelated homonym cannot suppress a supported pair; two contributors with the same name remain distinct identities in the full credit. "
         "Composition investigations search from official source title, performing artist, release and duration; a saved MusicBrainz recording ID is not required or promoted to exact cloud identity. Verify corroborated recording results for a whole-work relationship. When that relationship is missing, read structured writer credits from the exact official YouTube video, checking its title, channel, duration and performing credit. Search compositions by the underlying title and every supplied writer, then verify writing relationships and accept only one matching work. Preserve named parts and other composition qualifiers. Covers and remixes can share that work while retaining separate recordings, artists and sources. No cloud audio is downloaded or fingerprinted. Missing catalog access, temporary provider failures and unreadable YouTube responses retain earlier proof and an hourly retry while the forward sweep processes later independent recordings. This includes malformed video details, duration and credit sections. A provider 404, an absent songwriter section or valid empty credits remain completed misses; malformed supplied sections do not. The YouTube access object preserves explicit SDK HTTP statuses so a credits 404 can finish as a miss while temporary failures retain pending work and allow independent source and artist investigations. The saved retry and forward sweep position both survive restarts. Finish the forward sweep before retrying incomplete investigations; completed work is revisited weekly. "
         "Local sweeps retain MusicBrainz work links while their captured source metadata agrees. Legacy links also retain their original candidate-reference comparison. Compare retained title/artist evidence with the source's original title/artist fields; withdraw the automatic link when its supporting metadata, availability or official status changes. Equivalent provider evidence does not append relationship history. "
         "YouTube song comparisons span albums: album names and release IDs retain provenance without requiring equal albums. Official sources with exact underlying titles and complete verified performer identities can share a version group when their durations agree, or when an explicit track-title or album-title version qualifier supplies evidence across different lengths. Incidental album words, named parts and medleys do not supply version labels. Retain each source's supporting qualifier and match evidence; version groups never authorize exact recording merges. "
         "A trailing abbreviated year on an explicitly labelled version widens candidate discovery only. A dated title and its undated peer additionally need identical attributed writer credits from both exact official videos and the same complete provider-backed performing credit. Ordinary title comparisons retain years, named parts and punctuation. "
         "When complete performer credits differ across releases, a shared verified performer and identical songwriter credits from both exact official videos can corroborate the song. Retain the supplied credits and their video, channel, title and duration attribution as item metadata; normalize joined person credits for comparison without changing performer identities. Completed YouTube evidence persists even when MusicBrainz is unavailable and reopens the existing local song sweep. A confirmed missing credit withdraws its proof; malformed responses and temporary failures preserve earlier proof for retry. "
         "Different artists' covers can share a song group when both exact official videos credit the same writers and those writers are unambiguously attributed to verified performers of the original. Do not require matching durations or an existing cloud MusicBrainz ID for that composition evidence. Multiple identified writer namesakes, conflicting works, components and listener decisions still prevent automatic grouping. Retain separate recordings, artists, feedback and sources. "
         "An unidentified source credit can recover the same complete performing credit from an already confirmed copy of that exact recording. Retain the source attribution and raw captures, preserve conflicting identities and listener corrections, and bind only this source; do not globally merge a contextual artist label. "
         "Repeated YouTube version sweeps compare evidence in its stored JSON form, so equivalent list/tuple credits do not append history or invalidate recommendations. Actual evidence changes still refresh the automatic relationship while preserving listener decisions and undo history. "
         "Title and artist candidate matchers are installed when each database connection opens. Source repairs, version sweeps and artist investigations reuse them while other cursors are reading; storage failures still propagate and roll back the affected transaction. "
         "An exact watch result is retained before a separate release lookup. An album-only retry uses the identified release without repeating the watch request. Unparseable video or album responses, including the SDK's completed empty watch renderer, supply no proof: log the source and lookup, preserve completed repairs, continue later sources and artist investigations, and revisit missing fields on the next hourly sweep, including after restart. Other server errors, gated access and transport failures retain the pending provider lookup. Without catalog access, a separate retained-evidence position examines one video per pass, so an earlier provider-dependent video cannot hide later saved proof. A failed connected watch or release lookup also permits one pass at that retained position while preserving the provider's pending video. The shared YouTube access layer still owns request cooldowns. A no-op retained scan continues the worker promptly while another source is due and sleeps only after the scan is exhausted. Artist investigations likewise use a separate position for candidates with attributed MusicBrainz or Discogs identities when YouTube is disconnected or a connected investigation fails. These positions and hourly deadlines do not consume or delay pending provider work after reconnection, including across restart. Independent provider failures are logged and revisited on the next hourly scan without holding later artists. Unparseable YouTube artist responses supply no identity proof. Log them, continue independent evidence and later artists, and retry on the next hourly sweep; connected transport failures retain the pending subject."),
    Node("track-neighbor-ranker", "Track neighbor ranker", RELATIONSHIPS, "Ranking policy",
         "Rank recordings similar to an explicit seed",
         "Interleave ranked collaborative and content neighbors, deduplicate recordings and keep the requested limit. If the blend is empty and the seed lacks a collaborative vector, try a centroid of modeled recordings sharing its artist credits.",
         "Seed recording, the selected collaborative space, content vectors including encoded discoveries and canonical artist credits.",
         "Read published vectors and stored credits. A seed with insufficient evidence can yield an empty list.",
         "Current request over published structural relationships.",
         ("src/yt_playlist/rec/embed.py", "src/yt_playlist/library/suggestion_composition.py")),
    Node("cluster-expansion", "Clusters expansion ensemble", RELATIONSHIPS, "Ranking policy",
         "Rank eligible candidates for a Cluster ring",
         "Score affinity to positive seeds, discount negative seed affinity, and balance influence across selected artist groups. Blend collaborative and content percentiles and honor the candidate restrictions.",
         "Explicit seed recordings and artists, the selected collaborative space, content vectors, genre eligibility, exclusions and the option to include discoveries. Candidate recordings can have playable local files or YouTube videos.",
         "Read the published spaces during expansion. Use whichever collaborative or content data is available for the seeds and candidates. Resolve current verified audio-source availability in preference order for preview, save and playback; a missing preferred file can fall through to its exact verified YouTube video.",
         "Current exploration over published structural relationships.",
         ("src/yt_playlist/rec/cluster_ranking.py", "src/yt_playlist/library/cluster_composition.py")),
    Node("cluster-connections", "Cluster connection explanations", RELATIONSHIPS, "Explanation policy",
         "Explain a recording's connection to the current branch",
         "Use collaborative cosine for the match score. Describe supported common credits, releases, playlists, listening days, genres and eras. Without direct facts, find a bridge close to both endpoints only when its cosine to both the recording and the branch centroid is positive.",
         "The selected collaborative space, branch recordings and stored catalog and listening evidence.",
         "Read connection facts and vectors when requested. A missing vector can leave the match score unavailable.",
         "Current branch over recorded relationships and history.",
         ("src/yt_playlist/rec/embed.py", "src/yt_playlist/rec/cluster_explain.py",
          "src/yt_playlist/controllers/clusters.py", "src/yt_playlist/repos/cluster_evidence.py")),
    Node("road-trip-ranker", "Road Trip track ranker", PREPARATION, "Ranking policy",
         "Rank driver, passenger and crossover candidates",
         "Weight available passenger seed similarity alongside familiarity, provider popularity and repeat avoidance. Apply shared personalized taste to driver and Blend picks. Passenger relevance uses the stated requests. Versions of the same song share a weighted draw by default.",
         "Eligible Library recordings with playable local files or YouTube videos, passenger requests, recording credits, related artists, content vectors, played and liked songs, provider popularity and shared personalized track scoring. Deezer supplies matched track popularity, duration and release year, while its album genre does not classify a candidate.",
         "Use the same weighting for initial builds, redraws and individual replacements. Missing seed vectors and unavailable driver taste leave the existing signals usable.",
         "Trip-specific intent and the driver's effective taste at draft preparation.",
         ("src/yt_playlist/rec/road_trip_ranking.py", "src/yt_playlist/library/road_trip_composition.py",
          "src/yt_playlist/repos/road_trip_selections.py"), ("now",)),
    Node("road-trip-allocation", "Road Trip allocation", PREPARATION, "Allocation policy",
         "Fill the requested mix, genre and era shares",
         "Fit genre and era shares together within the requested mix and duration. Merge confirmed copies of a recording before counting candidates or allocating shares, using current Library ownership across local files and YouTube uploads. Count Yours and Blend together for library shares. Use weighted draws and artist variety, and select at most one recording from each confirmed version group.",
         "Ranker weights and crossover evidence, explicit party balance, pinned genre and era shares, duration and excluded tracks.",
         "Allocate from the current draft snapshot. A reroll uses the crossed-out slot's side and pinned buckets. Crossed-out recordings stay excluded when their available local or YouTube source changes.",
         "Current draft and its requested duration.",
         ("src/yt_playlist/rec/road_trip_mix.py", "src/yt_playlist/rec/road_trip_rules.py")),
    Node("playlist-sequencing", "Playlist sequencing", PREPARATION, "Ordering policy",
         "Arrange a mix or guide the next track in a live stream",
         "Journey strategies shape energy, era, genre or listening-history arcs. DJ ordering spaces every credited performer, including collaborations, and guides transitions. Road Trip interleaves its two sides and spaces artists within small batches.",
         "Selected tracks or a short list of eligible radio candidates, journey strategy and seed, artist credits, genres, release years, available sound dimensions and listening history.",
         "Seeded ordering runs during Mix Tape assembly, Road Trip construction and Cluster saves. In On Air, an explicit style guides the next choice from competitive tracks.",
         "Within-playlist progression or current stream position. Rediscovery and Deep Dive use prior listening.",
         ("src/yt_playlist/rec/journeys.py", "src/yt_playlist/rec/ordering.py",
          "src/yt_playlist/rec/home_cards.py", "src/yt_playlist/rec/recipes.py")),
)

EDGES = (
    Edge("version-groups", "mix-tape-preparation", "Fill each Mix Tape with at most one recording from each confirmed version group."),
    Edge("version-groups", "on-air-ranker", "Exclude competing versions from new selections using the current queue. Check again before appending."),
    Edge("version-groups", "road-trip-ranker", "Give versions of a song a shared draw while keeping recording-level weights."),
    Edge("version-groups", "road-trip-allocation", "Keep one version per group across Yours, Blend and Theirs. Use the same rule during rerolls and replacement."),
    Edge("version-groups", "clusters", "Fill automatic rings around the versions already on the canvas."),
    Edge("version-groups", "completion", "Exclude versions of songs already in the destination and replenish from compatible candidates."),
    Edge("track-cooccurrence", "track-neighbor-ranker", "Retrieve neighbors in the collaborative space."),
    Edge("content", "track-neighbor-ranker", "Interleave content neighbors, including encoded discoveries."),
    Edge("metadata", "track-neighbor-ranker", "Use shared canonical artist credits as a collaborative proxy.",
         "Empty blend and seed lacks a collaborative vector"),
    Edge("track-neighbor-ranker", "similar-songs", "Supply ranked recordings. Resolve a currently playable Library or Discovery YouTube video for each result."),
    Edge("track-cooccurrence", "cluster-expansion", "Score seed affinity in the collaborative space."),
    Edge("content", "cluster-expansion", "Blend compatible content ranks into an existing collaborative ring.", "Positive content weight and collaborative vectors available"),
    Edge("taxonomy", "cluster-expansion", "Restrict candidates to the requested genre selection.", "Genre selection supplied"),
    Edge("cluster-expansion", "clusters", "Pass ranked recordings to the ring. Resolve current playable YouTube videos and apply the variety rules."),
    Edge("track-cooccurrence", "cluster-connections", "Measure branch similarity and find a bridge with positive cosine to both ends."),
    Edge("metadata", "cluster-connections", "Match individual artist identities across recording credits. Use stored releases and dates for album and era explanations."),
    Edge("listening-evidence", "cluster-connections", "Identify recordings heard on the same day."),
    Edge("taxonomy", "cluster-connections", "Identify shared genre families."),
    Edge("cluster-connections", "clusters", "Show the match score and the available reasons for a connection.", "Connection requested"),
    Edge("related-artists", "road-trip-ranker", "Use the selected artist's provider page and acquire eligible neighbors of that artist."),
    Edge("content", "road-trip-ranker", "Measure passenger affinity and Blend overlap against recordings matched by artist credit or exact provider identity, and against explicit genre seeds.", "Compatible content and passenger seed vectors"),
    Edge("personalized-track-scoring", "road-trip-ranker", "Apply the driver's effective taste to library and Blend draws. Supported listening steers both collaborative and content-only candidates."),
    Edge("listening-evidence", "road-trip-ranker", "Use play counts and likes to place library songs on the familiarity scale."),
    Edge("metadata", "road-trip-ranker", "Use provider popularity and match library recordings to selected artist credits."),
    Edge("taxonomy", "road-trip-ranker", "Constrain passenger candidate neighborhoods to the relevant genre regions."),
    Edge("road-trip-ranker", "road-trip-allocation", "Supply weighted candidates and identify content matches for Blend."),
    Edge("metadata", "road-trip-allocation", "Resolve duration, genre, era and credits for shares and artist spacing."),
    Edge("taxonomy", "road-trip-allocation", "Use shared genre-family membership as one source of Blend overlap."),
    Edge("road-trip-allocation", "road-trip", "Return selected songs, library shares across Yours and Blend, and any unmet mix, genre or era targets."),
    Edge("musical-profile", "playlist-sequencing", "Provide available energy for sound-based journeys."),
    Edge("taxonomy", "playlist-sequencing", "Provide genre families and distances for transitions."),
    Edge("metadata", "playlist-sequencing", "Provide release dates and canonical credits for era arcs and artist spacing."),
    Edge("listening-evidence", "playlist-sequencing", "Provide last-play times for Rediscovery and counts for Deep Dive."),
    Edge("playlist-sequencing", "mix-tape-preparation", "Apply a selected journey after picking tracks and before returning the mixes."),
    Edge("playlist-sequencing", "road-trip-allocation", "Interleave the two sides and repair artist adjacency after track selection, before the allocator returns."),
    Edge("playlist-sequencing", "clusters", "Apply the selected DJ Journey to kept library and Discovery recordings. Use canonical credits for spacing and order even a two-song mix by era when the decades differ.", "When saving the mix"),
    Edge("playlist-sequencing", "on-air-ranker",
         "Guide the next choice among closely ranked eligible tracks. Keep the chosen song and its skipped-prefix exclusions through queue recovery, then apply the latest style to the continuation.",
         "DJ style selected"),
)
