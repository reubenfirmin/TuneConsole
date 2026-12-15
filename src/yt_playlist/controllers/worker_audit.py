"""Human-readable inventory of recurring background work for the local audit page."""
from datetime import datetime

from yt_playlist.rec.worker_queue import Job


# Single canonical job registry. Every entry defines key, category, frequency group,
# title, concise summary, detailed description, and schedule together.
GROOM_SCHEDULE = "At startup and every 15 minutes."
_FREQUENCY_GROUPS_ORDER = (
    'Frequent checks',
    'Regular maintenance',
    'After music changes',
    'On request or occasionally',
)

_JOB_REGISTRY = (
    # Frequent checks (recommendation + other)
    (Job.EVIDENCE_STORAGE.value, 'recommendation', 'Frequent checks', "Saved listening history",
     'Maintain listening records',
     "Maintains the saved records of choices you were shown and how you responded. Finishes interrupted file changes and removes expired records and unused files, leaving the remaining history available for learning and reports.",
     "Checked twice a second; work runs when due."),
    (Job.RETENTION.value, 'recommendation', 'Frequent checks', "Old data cleanup",
     'Remove unused saved data',
     "Checks which saved recommendation calculations and temporary histories are still needed, then removes old data that is no longer used. Also updates the report comparing a song's predicted vibes with measurements of its audio.",
     "Checked twice a second; work runs when due."),
    ("catalog_groom", 'other', 'Frequent checks', "Song relationships",
     'Link versions of a song',
     "Reads official album song lists and known links between versions of a song. Saves those links for excluding repeated songs from generated playlists, and marks YouTube sources described as mixed or unmixed. Different recordings stay separate, and your corrections are preserved.",
     "Checks every five seconds; works on a few songs at a time and revisits saved music hourly."),
    ("catalog_work_evidence", 'other', 'Frequent checks', "Find related song versions",
     'Find versions of a song',
     "Searches MusicBrainz for a song and compares possible matches with its YouTube title, artists, album and length. Saves confirmed links between versions of the same song, so a playlist can avoid repeating a song as a cover or another performance.",
     "Checks one song at a time in the background and revisits possible matches weekly."),
    ("enrichment", 'other', 'Frequent checks', "Song details",
     'Find missing song details',
     "Checks songs with missing or old details against connected music services for genres, release dates, credits and information about how the audio sounds. Saves each result and where it came from, for song pages and recommendations.",
     "When songs need details; checks again after three idle seconds."),
    ("library_sync", 'other', 'Frequent checks', "YouTube library updates",
     'Check YouTube for changes',
     "Checks your connected YouTube Music library for changes to playlists, songs and ratings. Saves those changes in TuneConsole and sends newly found songs to Song details for more information.",
     "On connection, then checks every 30 seconds; full refresh is due daily."),
    ("playlist_mirror", 'other', 'Frequent checks', "YouTube playlist copies",
     'Keep YouTube copies updated',
     "Compares a playlist in TuneConsole with its YouTube copy and applies requested song or order changes. Saves which changes YouTube has confirmed so the app can play the matching playlist.",
     "On startup or change; checks every 30 seconds."),
    ("playlist_deletion", 'other', 'Frequent checks', "Playlist removal",
     'Finish playlist removals',
     "Checks unfinished requests to remove playlists from the connected account. Completes the removal or confirms that the playlist is already gone, then clears the saved request.",
     "On startup or change; checks every 30 seconds."),
    ("update_check", 'other', 'Frequent checks', "Update check",
     'Look for app updates',
     "Compares your installed TuneConsole version with the latest published release. Saves the available version and its download link for the app's update controls.",
     "Checks every 30 seconds whether another release lookup is due."),
    ("album_feedback", 'other', 'Frequent checks', "Album feedback",
     'Record album responses',
     "Matches your saved responses to album suggestions with the albums you were offered. Records each response once so the app can learn from your selections and include them in recommendation reports.",
     "When feedback is pending; checked twice a second."),
    ("playback_feedback", 'other', 'Frequent checks', "Playback feedback",
     'Record plays and ratings',
     "Reads saved reports from the player and ratings confirmed by YouTube. Updates listening history, song ratings and your responses to suggested music, marking each report as handled so it is not counted twice.",
     "When a captured observation is pending; applied in bounded batches."),

    # Regular maintenance
    ("discovery", 'other', 'Regular maintenance', "Find new music",
     'Find unfamiliar music',
     "Uses artists you listen to and what the app knows about your taste to search for unfamiliar albums and related artists. Saves them as suggestions and removes suggestions you have since added to your collection.",
     "Every 30 minutes while background work is enabled."),
    ("generated_cleanup", 'other', 'Regular maintenance', "Old generated playlists",
     'Remove expired playlists',
     "Checks the expiry dates of playlists made by the app and whether you are playing them or chose to keep them. Removes expired temporary playlists and their YouTube copies, saving any unfinished removals to try again later.",
     "Shortly after startup, then a full sweep daily."),
    ("discovery_cleanup", 'other', 'Regular maintenance', "Old discoveries",
     'Remove expired suggestions',
     "Checks how long suggested songs, albums and artists have been waiting. Removes expired suggestions, keeping songs that are still needed by an active playlist made by the app.",
     "Shortly after startup, then daily."),
    ("collection_recovery", 'other', 'Regular maintenance', "Unfinished cleanup",
     'Finish interrupted cleanup',
     "Reads unfinished changes to your collection and checks which saved files are still needed. Finishes cleanup interrupted earlier and removes files that no longer have any data using them.",
     "Shortly after startup, then daily or sooner while work remains."),
    ("local_scan", 'on_demand', 'Regular maintenance', "Local music scan",
     'Find music files',
     "Checks registered music folders for changed audio files and reads their song details and length. Saves where each playable file is and which song it belongs to, then sends files needing identification to Identify local songs.",
     "On request and when the minute-based folder check finds changed files."),
    (Job.RATINGS.value, 'recommendation', 'Regular maintenance', "Ratings",
     'Update song ratings',
     "Reads likes, dislikes and removed ratings confirmed by YouTube and updates the saved rating for each song. These ratings help the app suggest music you like and keep disliked songs out of its choices.",
     GROOM_SCHEDULE),
    (Job.TASTE.value, 'recommendation', 'Regular maintenance', "Taste learning",
     'Learn from current listening',
     "Publishes current listening preferences before advancing older listening history.",
     GROOM_SCHEDULE),
    (Job.PREPARE.value, 'recommendation', 'Regular maintenance', "Song preparation",
     'Estimate song vibes',
     "Reads changed song details, measurements of the audio, and artist or album information to estimate how each song sounds and which vibes it suits. Saves those estimates for choosing songs and filtering by vibe.",
     GROOM_SCHEDULE),
    (Job.FULL.value, 'recommendation', 'Regular maintenance', "Recommendations",
     'Find songs that fit together',
     "Compares songs and artists using playlists, genres, release dates and what is known about how the music sounds. Saves predictions of which songs go together, then asks Songs ready for mixes to update its song lists.",
     GROOM_SCHEDULE),
    (Job.BUNDLES.value, 'recommendation', 'Regular maintenance', "Songs ready for mixes",
     'Keep song lists ready',
     "Produces the saved song lists used to make Mix Tapes and On Air streams. Uses song similarities, your settings and recent listening to order saved and unfamiliar songs for familiar listening, exploration, revisiting music and new discoveries, and saves which songs match each vibe. Mix Tapes are assembled from these lists when opened.",
     GROOM_SCHEDULE),
    (Job.TV.value, 'recommendation', 'Regular maintenance', "TV music",
     'Find music videos for TV',
     "Looks for playable YouTube videos of the songs chosen for TV. Saves the list of videos to play and looks up pictures of their artists.",
     "At startup, every 15 minutes, or on request."),
    (Job.HOME.value, 'recommendation', 'Regular maintenance', "Home collections",
     'Choose Home suggestions',
     "Uses suggested songs, listening history and album details to choose albums, discoveries and music to revisit on Home. Saves these choices and album notes, and updates reports about your selections. Mix Tape song lists are put together when Home opens.",
     GROOM_SCHEDULE),
    (Job.STORIES.value, 'recommendation', 'Regular maintenance', "Listening stories",
     'Find recent listening stories',
     "Checks your recent plays and song details for artists or kinds of music you have returned to. Saves the stories shown in the recent-listening section.",
     GROOM_SCHEDULE),
    (Job.CHOICES.value, 'recommendation', 'Regular maintenance', "Daily listening choices",
     'Learn listening preferences',
     "Compares the choices shown to you with your later plays, skips and ratings to find recurring listening preferences. Saves reports about those patterns and compares ways of recommending music, using later listening to choose which one to use next.",
     GROOM_SCHEDULE),
    (Job.GROUPS.value, 'recommendation', 'Regular maintenance', "Song groups",
     'Organize songs that fit',
     "Compares how songs sound and how closely they are related, then organizes them into sets of music that fit together. Saves which songs belong together and which sets are related, updating them as the music changes. Mix Tapes and On Air use these sets to choose music.",
     GROOM_SCHEDULE),
    ("mix_listening", 'other', 'Regular maintenance', "Mix listening",
     'Summarize current listening',
     "Looks at songs heard in this session and today, along with other songs related to them. Saves a summary of the music you are listening to now, which Mix Tapes and On Air use when choosing songs.",
     GROOM_SCHEDULE),
    ("personal_scores", 'other', 'Regular maintenance', "Personal track scores",
     'Prepare personal track scores',
     "Calculates personal ranking scores across modeled songs using your saved taste, recent listening, and current preferences so Taste previews, comparisons, and Road Trip edits do not repeat model-wide scoring.",
     GROOM_SCHEDULE),

    # After music changes
    (Job.TRENDS.value, 'recommendation', 'After music changes', "Listening trends",
     'Summarize listening changes',
     "Totals your recorded plays by month, artist, genre and era. Saves those totals so the listening recap can show how your listening has changed.",
     "When listening changes."),
    (Job.CLEANUP.value, 'recommendation', 'After music changes', "Library organization",
     'Suggest playlist cleanup',
     "Compares your saved playlists to find overlapping songs and possible ways to organize them. Saves the suggestions for Home's cleanup card; changing a playlist still requires your action.",
     "When the library changes."),
    (Job.ANALYTICS.value, 'recommendation', 'After music changes', "Listening charts",
     'Update listening charts',
     "Totals your recorded plays, likes, dislikes, skips and removed ratings over time. Saves the results shown in Listening charts.",
     "When listening changes, if charts are enabled."),
    (Job.ARTWORK.value, 'recommendation', 'After music changes', "Artist artwork",
     'Find artist pictures',
     "Receives a list of artists with missing pictures and searches the connected music services for them. Saves picture links for the app's artist displays.",
     "When artist pictures need another lookup."),
    (Job.MODEL_HEALTH.value, 'recommendation', 'After music changes', "Recommendation check",
     'Check recommendation accuracy',
     "Uses your earlier listening to predict songs you would play later, then compares those predictions with what you actually played. Saves the results in Taste Model so you can see how well recommendations worked.",
     "When requested and the underlying songs change."),
    (Job.LIBRARY_TASTE.value, 'recommendation', 'After music changes', "Library taste",
     'Summarize your music taste',
     "Uses play counts, genres and release years to calculate the variety and age of the music you listen to. Saves the library taste summary and Home's genre choices.",
     "When the library changes."),
    (Job.ECLECTICISM.value, 'recommendation', 'After music changes', "Eclecticism",
     'Measure your musical range',
     "Combines current likes, continued listening in the past year, and musical details across the Library-plus-Discovery catalog to prepare your eclecticism score and six-axis musical fingerprint for Taste profile.",
     "When likes, listening, or musical details change."),

    # On request or occasionally
    ("manual_sync", 'on_demand', 'On request or occasionally', "Refresh YouTube library",
     'Refresh music from YouTube',
     "Reads the latest playlists, songs and ratings from your connected YouTube Music account. Saves the changes in TuneConsole and sends newly found songs to Song details, just as automatic library updates do.",
     "When Sync is requested."),
    ("playlist_enrichment", 'on_demand', 'On request or occasionally', "Playlist and album details",
     'Find playlist song details',
     "Checks the songs in the playlist or album you selected against connected music services. Saves missing genres, release dates, credits and other song details.",
     "When more details are requested for that playlist or album."),
    ("fresh_pool", 'on_demand', 'On request or occasionally', "New songs for mixes",
     'Find new songs for mixes',
     "Searches for unfamiliar artists and songs using the genres you requested or Home's saved genre choices. Adds suitable songs to Discovery and asks for ordered song lists that Mix Tapes can use to introduce new music.",
     "When a mix needs unfamiliar songs."),
    ("library_pool", 'on_demand', 'On request or occasionally', "Saved songs for mixes",
     'Rank saved songs for mixes',
     "Uses your requested mix settings to order songs from your Library when the saved song list is missing. Saves that list so Mix Tapes can choose its songs without repeating the calculation.",
     "When a mix needs songs from your library."),
    ("road_trip", 'on_demand', 'On request or occasionally', "Road Trip draft",
     'Choose music for a trip',
     "Uses the trip length, your music and passengers' artist or genre choices to find suitable songs. Balances your familiar music, shared interests and passengers' choices, then saves a Road Trip playlist you can edit.",
     "When a Road Trip draft is requested."),
    ("radio_prepare", 'on_demand', 'On request or occasionally', "On Air preparation",
     'Choose On Air starting songs',
     "Restores a saved On Air session if one is available. Otherwise uses suggested songs, related kinds of music and your recent listening to save starting-song choices for On Air.",
     "When On Air needs a new session or starting songs."),
    ("radio_launch", 'on_demand', 'On request or occasionally', "On Air playlist creation",
     'Save the new On Air session',
     "Saves the clicked song as its own playlist and creates it in YouTube Music before the first song plays, then publishes the current session.",
     "When an On Air session starts."),
    ("radio_tuning", 'on_demand', 'On request or occasionally', "On Air tuning",
     'Apply On Air tuning',
     "Prepares the selected tuning controls while playback continues, then requests independent stream updates.",
     "When On Air tuning changes."),
    ("radio_session", 'on_demand', 'On request or occasionally', "On Air session",
     'Continue the active stream',
     "Follows playback and the stream you selected, adding one song at a time while that stream stays active. Updates the other stream choices in turn and saves the session so you can resume it.",
     "While an On Air session is active."),
    ("radio_now", 'on_demand', 'On request or occasionally', "On Air listening refresh",
     'Update On Air song rankings',
     "Reads what you have just listened to and updates how well suggested songs fit that listening. Saves the updated song order and listening summary for later On Air choices while the selected stream continues.",
     "During an On Air session when recent listening changes."),
    ("radio_preview_refill", 'on_demand', 'On request or occasionally', "On Air stream refill",
     'Refill the selected stream',
     "Prepares more songs for the selected stream and saves each completed preview while playback continues.",
     "After playback or the saved On Air queue changes."),
    ("radio_stream_replacement", 'on_demand', 'On request or occasionally', "On Air stream choices",
     'Prepare alternative streams',
     "Replaces expired or invalidated alternative streams one at a time, independently of the selected stream.",
     "After an On Air stream needs replacement."),
    ("radio_queue_refill", 'on_demand', 'On request or occasionally', "On Air saved queue",
     'Continue the saved On Air queue',
     "Chooses and saves the next songs in the current playlist, retaining the current song and heard history.",
     "After playback advances or the selected stream changes."),
    ("first_sounds", 'on_demand', 'On request or occasionally', "First sounds",
     'Extend the starter playlist',
     "Uses the starter playlist, what is playing and available song suggestions to find more music for your first listening session. Adds songs when needed and saves how far the playlist has progressed.",
     "While the starter playlist needs songs."),
    ("local_identification", 'on_demand', 'On request or occasionally', "Identify local songs",
     'Match files to known songs',
     "Uses the audio and saved details of files found in your music folder to look up possible song matches. Saves the matches and the information supporting them; a confirmed match lets the file play as that song through the usual controls.",
     "After a scan or when another identification attempt is due."),
    ("spotify_transfer", 'on_demand', 'On request or occasionally', "Spotify transfer",
     'Match your Spotify music',
     "Imports the playlists and albums you select from your Spotify account-data file. Reuses matching catalog recordings, searches YouTube Music for the rest, and saves the actual results and a spreadsheet of music that could not be imported.",
     "When a transfer is requested."),
    ("custom_command", 'on_demand', 'On request or occasionally', "Saved command",
     'Run your saved command',
     "Runs a command you saved under Tools, using the songs you selected or the music event that started it. Saves when it ran, the text it produced and its exit code, which indicates whether it finished successfully.",
     "When a saved command is started or one of its enabled events occurs."),
    ("cluster_scan", 'on_demand', 'On request or occasionally', "Find clusters",
     'Find related sets of songs',
     "Compares the songs you selected using what is known about how they sound and which songs go together. Returns sets of related songs for the Clusters screen.",
     "When a Clusters scan is requested."),
    ("history_import", 'on_demand', 'On request or occasionally', "Import listening history",
     'Import past listening',
     "Reads the listening-history file you opened and adds its plays and any artists the app has not seen before. Saves that history and requests updated listening summaries.",
     "When listening history is imported."),
    ("home_followup", 'on_demand', 'On request or occasionally', "Home follow-up",
     'Record your Home visit',
     "After Home displays its cards, saves your visit and the choices you were shown. The app uses those records to vary future cards and learn from what you choose later.",
     "After Home displays its cards."),
)

_BY_KEY = {row[0]: row for row in _JOB_REGISTRY}
RECOMMENDATION_JOBS = {
    job: (_BY_KEY[job.value][3], _BY_KEY[job.value][5], _BY_KEY[job.value][6])
    for job in Job
}
OTHER_JOBS = tuple(
    (key, title, purpose, schedule)
    for key, category, _group, title, _summary, purpose, schedule in _JOB_REGISTRY
    if category == 'other'
)
ON_DEMAND_JOBS = tuple(
    (key, title, purpose, schedule)
    for key, category, _group, title, _summary, purpose, schedule in _JOB_REGISTRY
    if category == 'on_demand'
)
FREQUENCY_GROUPS = tuple(
    (group, tuple(row[0] for row in _JOB_REGISTRY if row[2] == group))
    for group in _FREQUENCY_GROUPS_ORDER
)
PURPOSE_SUMMARIES = {row[0]: row[4] for row in _JOB_REGISTRY}


def _row(key, title, purpose, schedule):
    return dict(key=key, title=title, purpose=purpose, purpose_summary=PURPOSE_SUMMARIES[key], schedule=schedule,
                last_ran=None, duration=None, duration_seconds=None, result=None,
                runs_24h=None, runtime_24h=None, runtime_24h_seconds=None,
                read_percent=None, finalize_percent=None, max_finalize=None, max_finalize_seconds=None)


def inventory(runs, *, now, timing=None):
    """Every job uses actual execution records from the same ledger."""
    recommendation = [_row(job.value, *RECOMMENDATION_JOBS[job]) for job in Job]
    other = [_row(*entry) for entry in OTHER_JOBS]
    on_demand = [_row(*entry) for entry in ON_DEMAND_JOBS]
    rows = {row['key']: row for row in (*recommendation, *other, *on_demand)}
    latest = {}
    for run in runs:
        row = rows.get(run['job'])
        if row is None:
            continue
        previous = latest.get(run['job'])
        if previous is None or run['finished_at'] >= previous['finished_at']:
            latest[run['job']] = run
        if row['runs_24h'] is None:
            row['runs_24h'], row['runtime_24h'] = 0, 0.
        if now - 86400 <= run['finished_at'] <= now:
            row['runs_24h'] += 1
            row['runtime_24h'] += run['duration']
    for key, run in latest.items():
        row = rows[key]
        timestamp = datetime.fromtimestamp(run['started_at']).astimezone()
        row['last_ran'] = dict(text=timestamp.strftime('%Y-%m-%d %H:%M:%S'),
                               iso=timestamp.isoformat(), timestamp=run['started_at'])
        row['duration'] = _duration(run['duration'])
        row['duration_seconds'] = run['duration']
        row['result'] = run['status'].replace('_', ' ').capitalize()
        if run.get('result'):
            row['result'] += ': ' + run['result']
    for row in rows.values():
        if row['runtime_24h'] is not None:
            row['runtime_24h_seconds'] = row['runtime_24h']
            row['runtime_24h'] = _duration(row['runtime_24h'])
    for key, measured in (timing or {}).items():
        if key in rows:
            row = rows[key]
            row['read_percent'] = measured['read_percent']
            row['finalize_percent'] = measured['finalize_percent']
            row['max_finalize_seconds'] = measured['max_finalize']
            if measured['max_finalize'] is not None:
                row['max_finalize'] = _duration(measured['max_finalize'])
    return tuple((name, [rows[key] for key in keys]) for name, keys in FREQUENCY_GROUPS)


def page(runs, phases, *, now):
    from yt_playlist.controllers.worker_timing import hourly_phases
    bars, timing = hourly_phases(phases, now=now)
    return dict(groups=inventory(runs, now=now, timing=timing),
                phase_chart=[dict(bar, duration=_duration(bar['seconds'])) for bar in bars])


def _duration(seconds):
    if seconds < 1:
        return f'{seconds * 1000:,.1f} ms'
    if seconds < 60:
        return f'{seconds:,.2f} s'
    minutes, seconds = divmod(round(seconds, 1), 60)
    return f'{minutes:,.0f} min {seconds:.1f} s'
