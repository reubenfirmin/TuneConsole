"""Recording identity shared by saved playlist reads and mirror projection."""

# An unidentified local recording is a placeholder for its saved file. Once
# that file is identified, follow the file's current recording; otherwise keep
# the saved recording choice. In either case, follow a recording redirect.
def resolved_recording_id_sql(source='s'):
    return f'''CASE
        WHEN origin.identity_key IN ('@local-recording:'||i.recording_reference,
                                     '@musicbrainz-recording:'||i.recording_reference)
             AND {source}.source_type='local'
        THEN COALESCE(current.redirect_recording_id,current.id)
        ELSE COALESCE(origin.redirect_recording_id,origin.id) END'''


# The playlist, Merge and cleanup share the same recording even if the
# selected upload has since been associated with a different recording.
PLAYLIST_RECORDINGS_SQL = f'''
    FROM playlist_items i JOIN track_sources s ON s.id=i.track_source_id
    JOIN recordings origin ON origin.id=COALESCE(i.recording_id,s.recording_id)
    JOIN recordings current ON current.id=s.recording_id
    JOIN recordings saved ON saved.id={resolved_recording_id_sql()}
'''
