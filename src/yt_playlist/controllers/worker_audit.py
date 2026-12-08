"""Human-readable inventory of recurring background work for the local audit page."""
from datetime import datetime

from yt_playlist.rec.worker_queue import Job


# Keep recommendation entries keyed by the scheduler's real job names. The
# inventory test catches new jobs that need a purpose and schedule here.
GROOM_SCHEDULE = "At startup and every 15 minutes."
RECOMMENDATION_JOBS = {
    Job.RATINGS: ("Ratings", "Reads likes, dislikes and removed ratings confirmed by YouTube and updates the saved rating for each song. These ratings help the app suggest music you like and keep disliked songs out of its choices.", GROOM_SCHEDULE),
    Job.TASTE: ("Taste learning", "Publishes current listening preferences before advancing older listening history.", GROOM_SCHEDULE),
    Job.PREPARE: ("Song preparation", "Reads changed song details, measurements of the audio, and artist or album information to estimate how each song sounds and which vibes it suits. Saves those estimates for choosing songs and filtering by vibe.", GROOM_SCHEDULE),
    Job.FULL: ("Recommendations", "Compares songs and artists using playlists, genres, release dates and what is known about how the music sounds. Saves predictions of which songs go together, then asks Songs ready for mixes to update its song lists.", GROOM_SCHEDULE),
    Job.BUNDLES: ("Songs ready for mixes", "Produces the saved song lists used to make Mix Tapes and On Air streams. Uses song similarities, your settings and recent listening to order saved and unfamiliar songs for familiar listening, exploration, revisiting music and new discoveries, and saves which songs match each vibe. Mix Tapes are assembled from these lists when opened.", GROOM_SCHEDULE),
    Job.TRENDS: ("Listening trends", "Totals your recorded plays by month, artist, genre and era. Saves those totals so the listening recap can show how your listening has changed.", "When listening changes."),
    Job.CLEANUP: ("Library organization", "Compares your saved playlists to find overlapping songs and possible ways to organize them. Saves the suggestions for Home's cleanup card; changing a playlist still requires your action.", "When the library changes."),
    Job.ANALYTICS: ("Listening charts", "Totals your recorded plays, likes, dislikes, skips and removed ratings over time. Saves the results shown in Listening charts.", "When listening changes, if charts are enabled."),
    Job.HOME: ("Home collections", "Uses suggested songs, listening history and album details to choose albums, discoveries and music to revisit on Home. Saves these choices and album notes, and updates reports about your selections. Mix Tape song lists are put together when Home opens.", GROOM_SCHEDULE),
    Job.TV: ("TV music", "Looks for playable YouTube videos of the songs chosen for TV. Saves the list of videos to play and looks up pictures of their artists.", "At startup, every 15 minutes, or on request."),
    Job.ARTWORK: ("Artist artwork", "Receives a list of artists with missing pictures and searches the connected music services for them. Saves picture links for the app's artist displays.", "When artist pictures need another lookup."),
    Job.STORIES: ("Listening stories", "Checks your recent plays and song details for artists or kinds of music you have returned to. Saves the stories shown in the recent-listening section.", GROOM_SCHEDULE),
    Job.EVIDENCE_STORAGE: ("Saved listening history", "Maintains the saved records of choices you were shown and how you responded. Finishes interrupted file changes and removes expired records and unused files, leaving the remaining history available for learning and reports.", "Checked twice a second; work runs when due."),
    Job.RETENTION: ("Old data cleanup", "Checks which saved recommendation calculations and temporary histories are still needed, then removes old data that is no longer used. Also updates the report comparing a song's predicted vibes with measurements of its audio.", "Checked twice a second; work runs when due."),
    Job.CHOICES: ("Daily listening choices", "Compares the choices shown to you with your later plays, skips and ratings to find recurring listening preferences. Saves reports about those patterns and compares ways of recommending music, using later listening to choose which one to use next.", GROOM_SCHEDULE),
    Job.GROUPS: ("Song groups", "Compares how songs sound and how closely they are related, then organizes them into sets of music that fit together. Saves which songs belong together and which sets are related, updating them as the music changes. Mix Tapes and On Air use these sets to choose music.", GROOM_SCHEDULE),
    Job.MODEL_HEALTH: ("Recommendation check", "Uses your earlier listening to predict songs you would play later, then compares those predictions with what you actually played. Saves the results in Taste Model so you can see how well recommendations worked.", "When requested and the underlying songs change."),
    Job.LIBRARY_TASTE: ("Library taste", "Uses play counts, genres and release years to calculate the variety and age of the music you listen to. Saves the library taste summary and Home's genre choices.", "When the library changes."),
    Job.ECLECTICISM: ("Eclecticism", "Combines current likes, continued listening in the past year, and musical details across the Library-plus-Discovery catalog to prepare your eclecticism score and six-axis musical fingerprint for Taste profile.", "When likes, listening, or musical details change."),
}

OTHER_JOBS = (
    ("catalog_groom", "Song relationships", "Reads official album song lists and known links between versions of a song. Saves those links for excluding repeated songs from generated playlists, and marks YouTube sources described as mixed or unmixed. Different recordings stay separate, and your corrections are preserved.",
     "Checks every five seconds; works on a few songs at a time and revisits saved music hourly."),
    ("catalog_work_evidence", "Find related song versions", "Searches MusicBrainz for a song and compares possible matches with its YouTube title, artists, album and length. Saves confirmed links between versions of the same song, so a playlist can avoid repeating a song as a cover or another performance.",
     "Checks one song at a time in the background and revisits possible matches weekly."),
    ("enrichment", "Song details", "Checks songs with missing or old details against connected music services for genres, release dates, credits and information about how the audio sounds. Saves each result and where it came from, for song pages and recommendations.",
     "When songs need details; checks again after three idle seconds."),
    ("library_sync", "YouTube library updates", "Checks your connected YouTube Music library for changes to playlists, songs and ratings. Saves those changes in TuneConsole and sends newly found songs to Song details for more information.",
     "On connection, then checks every 30 seconds; full refresh is due daily."),
    ("playlist_mirror", "YouTube playlist copies", "Compares a playlist in TuneConsole with its YouTube copy and applies requested song or order changes. Saves which changes YouTube has confirmed so the app can play the matching playlist.",
     "On startup or change; checks every 30 seconds."),
    ("playlist_deletion", "Playlist removal", "Checks unfinished requests to remove playlists from the connected account. Completes the removal or confirms that the playlist is already gone, then clears the saved request.",
     "On startup or change; checks every 30 seconds."),
    ("update_check", "Update check", "Compares your installed TuneConsole version with the latest published release. Saves the available version and its download link for the app's update controls.",
     "Checks every 30 seconds whether another release lookup is due."),
    ("discovery", "Find new music", "Uses artists you listen to and what the app knows about your taste to search for unfamiliar albums and related artists. Saves them as suggestions and removes suggestions you have since added to your collection.",
     "Every 30 minutes while background work is enabled."),
    ("generated_cleanup", "Old generated playlists", "Checks the expiry dates of playlists made by the app and whether you are playing them or chose to keep them. Removes expired temporary playlists and their YouTube copies, saving any unfinished removals to try again later.",
     "Shortly after startup, then a full sweep daily."),
    ("discovery_cleanup", "Old discoveries", "Checks how long suggested songs, albums and artists have been waiting. Removes expired suggestions, keeping songs that are still needed by an active playlist made by the app.",
     "Shortly after startup, then daily."),
    ("collection_recovery", "Unfinished cleanup", "Reads unfinished changes to your collection and checks which saved files are still needed. Finishes cleanup interrupted earlier and removes files that no longer have any data using them.",
     "Shortly after startup, then daily or sooner while work remains."),
    ("album_feedback", "Album feedback", "Matches your saved responses to album suggestions with the albums you were offered. Records each response once so the app can learn from your selections and include them in recommendation reports.",
     "When feedback is pending; checked twice a second."),
    ("playback_feedback", "Playback feedback", "Reads saved reports from the player and ratings confirmed by YouTube. Updates listening history, song ratings and your responses to suggested music, marking each report as handled so it is not counted twice.",
     "When a captured observation is pending; applied in bounded batches."),
    ("mix_listening", "Mix listening", "Looks at songs heard in this session and today, along with other songs related to them. Saves a summary of the music you are listening to now, which Mix Tapes and On Air use when choosing songs.",
     GROOM_SCHEDULE),
    ("personal_scores", "Personal track scores", "Calculates personal ranking scores across modeled songs using your saved taste, recent listening, and current preferences so Taste previews, comparisons, and Road Trip edits do not repeat model-wide scoring.",
     GROOM_SCHEDULE),
    ("mix_selection", "Mix audio choice", "Reads the known YouTube versions of each song and saves its album, length, release year and whether a playable version is available. Mix Tapes use those saved details when choosing songs; the version to play is chosen when playback starts.",
     "Once per database connection when background work starts."),
)

ON_DEMAND_JOBS = (
    ("manual_sync", "Refresh YouTube library", "Reads the latest playlists, songs and ratings from your connected YouTube Music account. Saves the changes in TuneConsole and sends newly found songs to Song details, just as automatic library updates do.",
     "When Sync is requested."),
    ("playlist_enrichment", "Playlist and album details", "Checks the songs in the playlist or album you selected against connected music services. Saves missing genres, release dates, credits and other song details.",
     "When more details are requested for that playlist or album."),
    ("fresh_pool", "New songs for mixes", "Searches for unfamiliar artists and songs using the genres you requested or Home's saved genre choices. Adds suitable songs to Discovery and asks for ordered song lists that Mix Tapes can use to introduce new music.",
     "When a mix needs unfamiliar songs."),
    ("library_pool", "Saved songs for mixes", "Uses your requested mix settings to order songs from your Library when the saved song list is missing. Saves that list so Mix Tapes can choose its songs without repeating the calculation.",
     "When a mix needs songs from your library."),
    ("road_trip", "Road Trip draft", "Uses the trip length, your music and passengers' artist or genre choices to find suitable songs. Balances your familiar music, shared interests and passengers' choices, then saves a Road Trip playlist you can edit.",
     "When a Road Trip draft is requested."),
    ("radio_prepare", "On Air preparation", "Restores a saved On Air session if one is available. Otherwise uses suggested songs, related kinds of music and your recent listening to save starting-song choices for On Air.",
     "When On Air needs a new session or starting songs."),
    ("radio_launch", "On Air playlist creation", "Saves the clicked song as its own playlist and creates it in YouTube Music before the first song plays, then publishes the current session.",
     "When an On Air session starts."),
    ("radio_tuning", "On Air tuning", "Prepares the selected tuning controls while playback continues, then requests independent stream updates.",
     "When On Air tuning changes."),
    ("radio_session", "On Air session", "Follows playback and the stream you selected, adding one song at a time while that stream stays active. Updates the other stream choices in turn and saves the session so you can resume it.",
     "While an On Air session is active."),
    ("radio_now", "On Air listening refresh", "Reads what you have just listened to and updates how well suggested songs fit that listening. Saves the updated song order and listening summary for later On Air choices while the selected stream continues.",
     "During an On Air session when recent listening changes."),
    ("radio_preview_refill", "On Air stream refill", "Prepares more songs for the selected stream and saves each completed preview while playback continues.",
     "After playback or the saved On Air queue changes."),
    ("radio_stream_replacement", "On Air stream choices", "Replaces expired or invalidated alternative streams one at a time, independently of the selected stream.",
     "After an On Air stream needs replacement."),
    ("radio_queue_refill", "On Air saved queue", "Chooses and saves the next songs in the current playlist, retaining the current song and heard history.",
     "After playback advances or the selected stream changes."),
    ("first_sounds", "First sounds", "Uses the starter playlist, what is playing and available song suggestions to find more music for your first listening session. Adds songs when needed and saves how far the playlist has progressed.",
     "While the starter playlist needs songs."),
    ("local_scan", "Local music scan", "Checks registered music folders for changed audio files and reads their song details and length. Saves where each playable file is and which song it belongs to, then sends files needing identification to Identify local songs.",
     "On request and when the minute-based folder check finds changed files."),
    ("local_identification", "Identify local songs", "Uses the audio and saved details of files found in your music folder to look up possible song matches. Saves the matches and the information supporting them; a confirmed match lets the file play as that song through the usual controls.",
     "After a scan or when another identification attempt is due."),
    ("spotify_transfer", "Spotify transfer", "Imports the playlists and albums you select from your Spotify account-data file. Reuses matching catalog recordings, searches YouTube Music for the rest, and saves the actual results and a spreadsheet of music that could not be imported.",
     "When a transfer is requested."),
    ("custom_command", "Saved command", "Runs a command you saved under Tools, using the songs you selected or the music event that started it. Saves when it ran, the text it produced and its exit code, which indicates whether it finished successfully.",
     "When a saved command is started or one of its enabled events occurs."),
    ("cluster_scan", "Find clusters", "Compares the songs you selected using what is known about how they sound and which songs go together. Returns sets of related songs for the Clusters screen.",
     "When a Clusters scan is requested."),
    ("history_import", "Import listening history", "Reads the listening-history file you opened and adds its plays and any artists the app has not seen before. Saves that history and requests updated listening summaries.",
     "When listening history is imported."),
    ("home_followup", "Home follow-up", "After Home displays its cards, saves your visit and the choices you were shown. The app uses those records to vary future cards and learn from what you choose later.",
     "After Home displays its cards."),
)


# Group by when work is normally considered, not by which worker owns it.
# Keep this list explicit so a new job needs a frequency decision.
FREQUENCY_GROUPS = (
    ('Frequent checks', (
        'evidence_storage', 'retention',
        'catalog_groom', 'catalog_work_evidence', 'enrichment', 'library_sync',
        'playlist_mirror', 'playlist_deletion', 'update_check', 'album_feedback',
        'playback_feedback',
    )),
    ('Regular maintenance', (
        'discovery', 'generated_cleanup', 'discovery_cleanup', 'collection_recovery',
        'local_scan',
        'ratings', 'taste', 'prepare', 'full', 'bundles', 'tv', 'home',
        'stories', 'choices', 'groups', 'mix_listening', 'personal_scores',
    )),
    ('After music changes', (
        'trends', 'cleanup', 'analytics', 'artwork',
        'model_health', 'library_taste', 'eclecticism',
    )),
    ('On request or occasionally', (
        'mix_selection', 'manual_sync', 'playlist_enrichment', 'fresh_pool',
        'library_pool', 'road_trip', 'radio_prepare', 'radio_launch', 'radio_tuning', 'radio_session',
        'radio_now', 'radio_preview_refill', 'radio_stream_replacement', 'radio_queue_refill', 'first_sounds',
        'local_identification', 'spotify_transfer', 'custom_command',
        'cluster_scan', 'history_import', 'home_followup',
    )),
)


PURPOSE_SUMMARIES = {
    'ratings': 'Update song ratings',
    'taste': 'Learn from current listening',
    'prepare': 'Estimate song vibes',
    'full': 'Find songs that fit together',
    'bundles': 'Keep song lists ready',
    'trends': 'Summarize listening changes',
    'cleanup': 'Suggest playlist cleanup',
    'analytics': 'Update listening charts',
    'home': 'Choose Home suggestions',
    'tv': 'Find music videos for TV',
    'artwork': 'Find artist pictures',
    'stories': 'Find recent listening stories',
    'evidence_storage': 'Maintain listening records',
    'retention': 'Remove unused saved data',
    'choices': 'Learn listening preferences',
    'groups': 'Organize songs that fit',
    'model_health': 'Check recommendation accuracy',
    'library_taste': 'Summarize your music taste',
    'eclecticism': 'Measure your musical range',
    'catalog_groom': 'Link versions of a song',
    'catalog_work_evidence': 'Find versions of a song',
    'enrichment': 'Find missing song details',
    'library_sync': 'Check YouTube for changes',
    'playlist_mirror': 'Keep YouTube copies updated',
    'playlist_deletion': 'Finish playlist removals',
    'update_check': 'Look for app updates',
    'discovery': 'Find unfamiliar music',
    'generated_cleanup': 'Remove expired playlists',
    'discovery_cleanup': 'Remove expired suggestions',
    'collection_recovery': 'Finish interrupted cleanup',
    'album_feedback': 'Record album responses',
    'playback_feedback': 'Record plays and ratings',
    'mix_listening': 'Summarize current listening',
    'personal_scores': 'Prepare personal track scores',
    'mix_selection': 'Save playable song details',
    'manual_sync': 'Refresh music from YouTube',
    'playlist_enrichment': 'Find playlist song details',
    'fresh_pool': 'Find new songs for mixes',
    'library_pool': 'Rank saved songs for mixes',
    'road_trip': 'Choose music for a trip',
    'radio_prepare': 'Choose On Air starting songs',
    'radio_launch': 'Save the new On Air session',
    'radio_tuning': 'Apply On Air tuning',
    'radio_session': 'Continue the active stream',
    'radio_now': 'Update On Air song rankings',
    'radio_preview_refill': 'Refill the selected stream',
    'radio_stream_replacement': 'Prepare alternative streams',
    'radio_queue_refill': 'Continue the saved On Air queue',
    'first_sounds': 'Extend the starter playlist',
    'local_scan': 'Find music files',
    'local_identification': 'Match files to known songs',
    'spotify_transfer': 'Match your Spotify music',
    'custom_command': 'Run your saved command',
    'cluster_scan': 'Find related sets of songs',
    'history_import': 'Import past listening',
    'home_followup': 'Record your Home visit',
}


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
